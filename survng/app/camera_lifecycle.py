"""Camera runtime state and coordinated worker lifecycle."""

from __future__ import annotations

import logging
import sys
import threading
import time
import traceback
from contextlib import contextmanager
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from .camera_capture import CameraCaptureService
    from .motion_runtime import MotionRuntimeService

from .onvif_events import OnvifEventListener, OnvifStopTicket
from .security import redact_secret_text

LOGGER = logging.getLogger(__name__)
MOTION_THREAD_STOP_TIMEOUT_SECONDS = 22.0
# OpenCV's FFmpeg calls cannot be interrupted safely from another thread.
# Keep their own deadlines below stop()'s join budget so a stop request can
# always regain control after a blocked open/read operation.
CAPTURE_STOP_TIMEOUT_SECONDS = 8.0


class DetectionShutdownIncomplete(RuntimeError):
    """Detection admission is disabled, but owned workers still need cleanup."""


class CameraLifecyclePhase(StrEnum):
    """Observable phases for one camera runtime generation."""

    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    FAILED = "failed"
    CLOSED = "closed"


@dataclass(frozen=True, slots=True)
class CameraStopTicket:
    """Identity of one camera generation's idempotent stop transaction."""

    camera_id: str
    generation: int
    requested_at_monotonic: float


@dataclass(slots=True)
class _PendingCameraShutdown:
    ticket: CameraStopTicket
    errors: list[tuple[str, BaseException]]
    final_phase: CameraLifecyclePhase
    failure: str
    preserve_push: bool


@dataclass(slots=True)
class CameraRuntimeState:
    """Mutable camera lifecycle state shared through one explicit owner."""

    # This lock protects only small in-memory state transitions. Blocking I/O,
    # joins, and resource cleanup must never execute while it is held.
    lock: threading.Lock = field(default_factory=threading.Lock)
    detection_generation: int = 0
    _detection_work_count: int = 0
    _detection_idle: threading.Condition = field(init=False)
    stop_event: threading.Event = field(default_factory=threading.Event)
    phase: CameraLifecyclePhase = CameraLifecyclePhase.STOPPED
    enabled: bool = False
    detection_enabled: bool = True
    accepting_motion_events: bool = False
    generation: int = 0
    transition_count: int = 0
    last_transition_at: str = ""
    phase_started_at_monotonic: float = field(default_factory=time.monotonic)
    last_phase_duration_ms: float = 0.0
    last_failure: str = ""

    def __post_init__(self) -> None:
        self._detection_idle = threading.Condition(self.lock)
        self.stop_event.set()

    @contextmanager
    def detection_work(self) -> Iterator[bool]:
        """Lease detection work without serializing capture behind FOV decoding."""
        with self._detection_idle:
            admitted = self.detection_enabled
            if admitted:
                self._detection_work_count += 1
        try:
            yield admitted
        finally:
            if admitted:
                with self._detection_idle:
                    self._detection_work_count -= 1
                    self._detection_idle.notify_all()

    def wait_detection_idle(self, timeout: float) -> bool:
        with self._detection_idle:
            return self._detection_idle.wait_for(
                lambda: self._detection_work_count == 0, timeout=max(0.0, timeout),
            )


class CameraLifecycleService:
    """Start, stop, and close the workers composing one camera runtime."""

    def __init__(
        self,
        *,
        camera_id: str,
        state: CameraRuntimeState,
        capture: CameraCaptureService,
        onvif: OnvifEventListener,
        motion_runtime: MotionRuntimeService,
    ) -> None:
        self.camera_id = camera_id
        self.state = state
        self.capture = capture
        self.onvif = onvif
        self.motion_runtime = motion_runtime
        # Serialize lifecycle commands without blocking state readers. This may
        # be held across joins and camera I/O; state.lock may not.
        self._operation_lock = threading.Lock()
        self._pending_shutdown: _PendingCameraShutdown | None = None
        self._detection_recovery_required = False
        self._disabled_cutoff: float | None = None
        self._pending_detection_join: tuple[int, int] | None = None

    def _uses_push(self) -> bool:
        settings = getattr(getattr(self.onvif, "camera", None), "onvif", None)
        return settings is not None and settings.transport == "push"

    def _pending_push(self) -> bool:
        return getattr(self.onvif, "handoff", None) is not None and self.onvif.handoff.pending is True

    def start(self) -> None:
        with self._operation_lock:
            with self.state.lock:
                if self.state.phase is CameraLifecyclePhase.RUNNING:
                    return
                if self.state.phase is CameraLifecyclePhase.CLOSED:
                    raise RuntimeError(f"camera {self.camera_id} is closed")
                if self.state.phase in {
                    CameraLifecyclePhase.STARTING,
                    CameraLifecyclePhase.STOPPING,
                }:
                    raise RuntimeError(
                        f"cannot start camera {self.camera_id} while lifecycle "
                        f"phase is {self.state.phase.value}"
                    )
            residual_workers = self._residual_workers(starting=True)
            if residual_workers:
                message = (
                    f"cannot start camera {self.camera_id} while stale workers remain: "
                    f"{', '.join(residual_workers)}"
                )
                with self.state.lock:
                    self._transition_locked(
                        CameraLifecyclePhase.FAILED,
                        failure=message,
                    )
                raise RuntimeError(message)
            with self.state.lock:
                self.state.enabled = True
                self.state.accepting_motion_events = True
                self.state.stop_event.clear()
                self.state.generation += 1
                detection_enabled = self.state.detection_enabled
                self._transition_locked(CameraLifecyclePhase.STARTING)
            try:
                # Clear previous-run state before any producer can enqueue new work.
                if detection_enabled:
                    self.motion_runtime.start(threading.Event())
                if not self.capture.start():
                    raise RuntimeError(
                        f"camera source did not start for {self.camera_id}"
                    )
                # ONVIF events only feed object-detection admission. Preserve
                # live capture for a detection-disabled camera without holding
                # a camera subscription that cannot produce useful work.
                if detection_enabled:
                    self.onvif.start()
                    if self._pending_push():
                        self.onvif.handoff.resume(self.onvif)
                elif self._pending_push():
                    self.onvif.stop()
            except BaseException as startup_error:
                try:
                    self._stop_runtime(
                        final_phase=CameraLifecyclePhase.FAILED,
                        failure=f"{type(startup_error).__name__}: {startup_error}",
                    )
                except BaseException as rollback_error:
                    LOGGER.error(
                        "camera startup rollback was incomplete for %s: %s",
                        self.camera_id,
                        redact_secret_text(rollback_error),
                    )
                if not isinstance(startup_error, Exception):
                    raise
                raise RuntimeError(
                    redact_secret_text(
                        f"{type(startup_error).__name__}: {startup_error}"
                    )
                ) from None
            with self.state.lock:
                self._transition_locked(CameraLifecyclePhase.RUNNING)
            self._detection_recovery_required = False
            self._pending_detection_join = None
            self._disabled_cutoff = None if detection_enabled else time.time()
            if not detection_enabled:
                try:
                    self._start_disabled_drain()
                except Exception:
                    self._detection_recovery_required = True
                    LOGGER.exception("pending detection drain failed to start for %s", self.camera_id)

    def stop(self) -> None:
        with self._operation_lock:
            self._stop_runtime()

    def request_stop(self) -> CameraStopTicket | None:
        """Broadcast a nonblocking stop request for every owned component."""
        with self._operation_lock:
            return self._request_stop_runtime()

    def wait_stopped(
        self,
        deadline: float,
        ticket: CameraStopTicket | None = None,
    ) -> bool:
        """Wait for a requested stop using one fleet-owned absolute deadline."""
        with self._operation_lock:
            return self._wait_stop_runtime(deadline, ticket)

    def _stop_runtime(
        self,
        *,
        final_phase: CameraLifecyclePhase = CameraLifecyclePhase.STOPPED,
        failure: str = "",
    ) -> None:
        ticket = self._request_stop_runtime(
            final_phase=final_phase,
            failure=failure,
        )
        if ticket is None:
            return
        deadline = time.monotonic() + max(
            MOTION_THREAD_STOP_TIMEOUT_SECONDS,
            CAPTURE_STOP_TIMEOUT_SECONDS,
        )
        if not self._wait_stop_runtime(deadline, ticket):
            raise RuntimeError(f"camera {self.camera_id} did not stop cleanly")

    def _request_stop_runtime(
        self,
        *,
        final_phase: CameraLifecyclePhase = CameraLifecyclePhase.STOPPED,
        failure: str = "",
    ) -> CameraStopTicket | None:
        shutdown_errors: list[tuple[str, BaseException]] = []

        def attempt(label: str, operation: Callable[[], Any]) -> Any:
            try:
                return operation()
            except BaseException as error:
                shutdown_errors.append((label, error))
                LOGGER.error(
                    "%s stop failed for %s: %s",
                    label,
                    self.camera_id,
                    redact_secret_text(error),
                )
                return None

        with self.state.lock:
            if self.state.phase is CameraLifecyclePhase.CLOSED:
                return None
            if self.state.phase is CameraLifecyclePhase.STOPPING:
                pending = self._pending_shutdown
                if pending is None:
                    raise RuntimeError(
                        f"camera {self.camera_id} is stopping without a stop ticket"
                    )
                return pending.ticket
            ticket = CameraStopTicket(
                camera_id=self.camera_id,
                generation=self.state.generation,
                requested_at_monotonic=time.monotonic(),
            )
            self.state.enabled = False
            self.state.accepting_motion_events = False
            self.state.stop_event.set()
            self._transition_locked(CameraLifecyclePhase.STOPPING)
            self._pending_detection_join = None
            self._disabled_cutoff = None

        # Broadcast first so all independent workers consume the same later
        # wait budget instead of nesting their individual timeout budgets.
        preserve_push = (
            final_phase is CameraLifecyclePhase.FAILED
            and self._pending_push() and self.onvif.running
        )
        # Revoke the Push route first. PullPoint keeps its existing
        # capture-first cancellation order.
        push = self._uses_push()
        if preserve_push:
            self.onvif.handoff.retry_pending = True
        elif push:
            attempt("ONVIF", self.onvif.request_stop)
        attempt("capture", self.capture.request_stop)
        if not push and not preserve_push:
            attempt("ONVIF", self.onvif.request_stop)
        attempt("motion runtime", self.motion_runtime.request_stop)
        self._pending_shutdown = _PendingCameraShutdown(
            ticket=ticket,
            errors=shutdown_errors,
            preserve_push=preserve_push,
            final_phase=final_phase,
            failure=failure,
        )
        return ticket

    def _wait_stop_runtime(
        self,
        deadline: float,
        ticket: CameraStopTicket | None = None,
    ) -> bool:
        with self.state.lock:
            if self.state.phase is CameraLifecyclePhase.CLOSED:
                return True
            pending = self._pending_shutdown
            if pending is None:
                return self.state.phase is CameraLifecyclePhase.STOPPED
            expected = ticket or pending.ticket
            if (
                expected.camera_id != self.camera_id
                or expected != pending.ticket
                or expected.generation != self.state.generation
                or self.state.phase is not CameraLifecyclePhase.STOPPING
            ):
                return False
        shutdown_errors = pending.errors

        def remaining() -> float:
            return max(0.0, deadline - time.monotonic())

        def attempt(label: str, operation: Callable[[], Any]) -> Any:
            try:
                return operation()
            except BaseException as error:
                shutdown_errors.append((label, error))
                LOGGER.error(
                    "%s stop failed for %s: %s",
                    label,
                    self.camera_id,
                    redact_secret_text(error),
                )
                return None

        motion_workers_stopped = attempt(
            "motion runtime wait",
            lambda: self.motion_runtime.wait_stopped(
                analysis_timeout=remaining(),
                decision_timeout=remaining(),
            ),
        ) is True
        if not motion_workers_stopped:
            LOGGER.error("motion workers did not stop for %s", self.camera_id)
        alive_threads = attempt(
            "capture wait",
            lambda: self.capture.wait_stopped(remaining()),
        )
        if not isinstance(alive_threads, dict):
            alive_threads = {}
        alive = sorted(alive_threads)
        self._log_alive_capture_threads(alive_threads)

        onvif_stopped = pending.preserve_push or attempt(
            "ONVIF wait",
            lambda: self.onvif.wait_stopped(remaining()),
        ) is True

        shutdown_failures: list[str] = []
        if alive:
            shutdown_failures.append(f"capture sources: {', '.join(alive)}")
        if not motion_workers_stopped:
            shutdown_failures.append("motion workers")
        if not onvif_stopped or (
            not pending.preserve_push and attempt("ONVIF status", lambda: self.onvif.running) is not False
        ):
            shutdown_failures.append("ONVIF worker")
        shutdown_failures.extend(
            f"{label} cleanup"
            for label, _error in shutdown_errors
            if f"{label} cleanup" not in shutdown_failures
        )
        if shutdown_failures:
            message = (
                f"camera {self.camera_id} did not stop cleanly "
                f"({'; '.join(shutdown_failures)})"
            )
            with self.state.lock:
                self._transition_locked(
                    CameraLifecyclePhase.FAILED,
                    failure=message,
                )
            stop_error = RuntimeError(message)
            if shutdown_errors:
                first_error = shutdown_errors[0][1]
                if not isinstance(first_error, Exception):
                    raise first_error
                raise stop_error from None
            raise stop_error
        with self.state.lock:
            if (
                self._pending_shutdown is not pending
                or self.state.generation != pending.ticket.generation
                or self.state.phase is not CameraLifecyclePhase.STOPPING
            ):
                return False
            self._transition_locked(
                pending.final_phase,
                failure=pending.failure,
            )
            self._pending_shutdown = None
        if not pending.preserve_push:
            self._reset_push_history()
        return True

    def _reset_push_history(self) -> None:
        if not self._uses_push():
            return
        ingress = getattr(self.motion_runtime, "ingress", None)
        reset = getattr(ingress, "reset_push_history", None)
        if callable(reset):
            reset()

    def stop_onvif_events(self) -> None:
        with self._operation_lock:
            self.onvif.stop()

    def request_onvif_stop(self) -> OnvifStopTicket:
        return self.onvif.request_stop()

    def wait_onvif_stopped(
        self,
        deadline: float,
        ticket: OnvifStopTicket | None = None,
    ) -> bool:
        return self.onvif.wait_stopped(
            max(0.0, deadline - time.monotonic()),
            ticket,
        )

    def active_workers(self) -> list[str]:
        return self._residual_workers()

    def close(self) -> None:
        with self._operation_lock:
            with self.state.lock:
                if self.state.phase is CameraLifecyclePhase.CLOSED:
                    return
                if self.state.phase in {
                    CameraLifecyclePhase.STARTING,
                    CameraLifecyclePhase.RUNNING,
                    CameraLifecyclePhase.STOPPING,
                }:
                    raise RuntimeError(
                        f"cannot close camera {self.camera_id} while lifecycle "
                        f"phase is {self.state.phase.value}"
                    )
            residual = self._residual_workers()
            cleanup_error: BaseException | None = None
            if residual:
                try:
                    self._stop_runtime()
                except BaseException as error:
                    cleanup_error = error
                residual = self._residual_workers()
            if cleanup_error is not None and not isinstance(cleanup_error, Exception):
                raise cleanup_error
            if residual:
                message = (
                    f"cannot close camera {self.camera_id} while owned workers "
                    f"remain: {', '.join(residual)}"
                )
                with self.state.lock:
                    self._transition_locked(
                        CameraLifecyclePhase.FAILED,
                        failure=message,
                    )
                close_error = RuntimeError(message)
                if cleanup_error is not None:
                    if not isinstance(cleanup_error, Exception):
                        raise cleanup_error
                    raise close_error from None
                raise close_error
            failures: list[BaseException] = []
            try:
                self.motion_runtime.close()
            except BaseException as error:
                failures.append(error)
            try:
                self.capture.close()
            except BaseException as error:
                failures.append(error)
                LOGGER.error(
                    "capture cleanup failed for %s: %s",
                    self.camera_id,
                    redact_secret_text(error),
                )
            if failures:
                first_error = failures[0]
                with self.state.lock:
                    self._transition_locked(
                        CameraLifecyclePhase.FAILED,
                        failure=f"{type(first_error).__name__}: {first_error}",
                    )
                if not isinstance(first_error, Exception):
                    raise first_error
                raise RuntimeError(
                    f"one or more camera resources failed to close for "
                    f"{self.camera_id}"
                ) from None
            with self.state.lock:
                self.state.enabled = False
                self.state.accepting_motion_events = False
                self.state.stop_event.set()
                self._transition_locked(CameraLifecyclePhase.CLOSED)

    def _start_disabled_drain(self) -> None:
        # An attempted enable may stop this worker and fail. Keep the same
        # evidence boundary until ON commits or the camera generation ends.
        if self._disabled_cutoff is not None:
            self.motion_runtime.start_drain(self._disabled_cutoff)

    def reap_detection_stop(self) -> None:
        """Finish a timed-out OFF after its original workers have exited.

        The monitor never queues behind a lifecycle operation or joins a live
        worker. Other failures still need an explicit retry of the command.
        """
        if not self._operation_lock.acquire(blocking=False):
            return
        try:
            if self._pending_detection_join is None:
                return
            with self.state.lock:
                if (
                    self._pending_detection_join != (self.state.generation, self.state.detection_generation)
                    or self.state.phase is not CameraLifecyclePhase.RUNNING
                    or self.state.detection_enabled
                    or self.state.stop_event.is_set()
                ):
                    return
            if self.motion_runtime.active_workers():
                return
            # One attempt per timed-out join. Preserve the cleanup flag and
            # original cutoff for an explicit retry if reset or handoff fails.
            self._pending_detection_join = None
            if not self.motion_runtime.wait_stopped(analysis_timeout=0, decision_timeout=0):
                return
            self._start_disabled_drain()
            self._detection_recovery_required = False
            LOGGER.info("completed delayed detection shutdown for %s", self.camera_id)
        except Exception as error:
            self._pending_detection_join = None
            LOGGER.error(
                "delayed detection cleanup failed for %s: %s",
                self.camera_id, redact_secret_text(error),
            )
        finally:
            self._operation_lock.release()

    def _stop_detection_runtime(self, *, reap_after_exit: bool = False) -> None:
        self.motion_runtime.request_stop()
        if not self.motion_runtime.wait_stopped(
            analysis_timeout=MOTION_THREAD_STOP_TIMEOUT_SECONDS,
            decision_timeout=MOTION_THREAD_STOP_TIMEOUT_SECONDS,
        ):
            if reap_after_exit:
                with self.state.lock:
                    self._pending_detection_join = (self.state.generation, self.state.detection_generation)
            raise RuntimeError(f"motion runtime did not stop for {self.camera_id}")

    def set_detection_enabled(self, enabled: bool) -> None:
        with self._operation_lock:
            desired = bool(enabled)
            with self.state.lock:
                previous = self.state.detection_enabled
                phase = self.state.phase
                if previous is desired and not self._detection_recovery_required:
                    return
                self._pending_detection_join = None
                if previous and not desired and phase is CameraLifecyclePhase.RUNNING:
                    # Bound saved evidence at admission close, even if the
                    # worker returns after the join deadline or OFF is retried.
                    self._disabled_cutoff = time.time()
                # Recovery must drain the old generation before admitting frames.
                self.state.detection_enabled = desired and not self._detection_recovery_required
                self.state.detection_generation += 1
            motion_changed = False
            try:
                push_disabled = (
                    not desired and (phase is CameraLifecyclePhase.RUNNING or self._pending_push())
                    and self._uses_push()
                )
                if push_disabled:
                    # Revoke delivery even if unrelated frame work cannot drain.
                    self.onvif.handoff.stop_reason = "detection_disabled"
                    self.onvif.stop()
                if not desired or self._detection_recovery_required:
                    # Whether retrying OFF or requesting ON after a timeout,
                    # finish the old generation with admission still closed.
                    self.motion_runtime.request_stop()
                    if not self.state.wait_detection_idle(MOTION_THREAD_STOP_TIMEOUT_SECONDS):
                        raise RuntimeError(f"detection frame work did not stop for {self.camera_id}")
                    if phase is CameraLifecyclePhase.RUNNING or self._detection_recovery_required:
                        if not push_disabled:
                            self.onvif.stop()
                        self._stop_detection_runtime(
                            reap_after_exit=phase is CameraLifecyclePhase.RUNNING,
                        )
                    if not desired:
                        self._reset_push_history()
                        if phase is CameraLifecyclePhase.RUNNING:
                            self._start_disabled_drain()
                        self._detection_recovery_required = False
                        return
                    with self.state.lock:
                        self.state.detection_enabled = True
                        self.state.detection_generation += 1
                if phase is CameraLifecyclePhase.RUNNING:
                    motion_changed = True
                    # Motion cancellation must not stop live capture.
                    self.motion_runtime.start(threading.Event())
                    self.onvif.start()
                self._disabled_cutoff = None
                self._detection_recovery_required = False
            except BaseException as error:
                if not desired:
                    self._detection_recovery_required = True
                    workers = ", ".join(self._residual_workers()) or "unknown"
                    message = (
                        f"detection cleanup failed for {self.camera_id}; "
                        f"detection remains disabled; workers={workers}; "
                        f"reason={redact_secret_text(error)}"
                    )
                    LOGGER.error("%s", message)
                    if not isinstance(error, Exception):
                        raise
                    raise DetectionShutdownIncomplete(message) from None
                with self.state.lock:
                    if not self.state.detection_enabled:
                        # Recovery failed before ON could begin. Keep the
                        # original stop ticket and do not wait a second time.
                        raise
                    self.state.detection_enabled = previous
                    self.state.detection_generation += 1
                rollback_failed = False
                if phase is CameraLifecyclePhase.RUNNING:
                    if motion_changed:
                        try:
                            self._stop_detection_runtime()
                            if previous:
                                self.motion_runtime.start(threading.Event())
                        except BaseException:
                            rollback_failed = True
                            LOGGER.exception(
                                "motion eligibility rollback failed for %s",
                                self.camera_id,
                            )
                    try:
                        if previous:
                            self.onvif.start()
                        else:
                            self.onvif.stop()
                    except BaseException:
                        rollback_failed = True
                        LOGGER.exception(
                            "detection runtime rollback failed for %s",
                            self.camera_id,
                        )
                    # Both starting a new generation and recovering a timed-out
                    # OFF retire the old drain. Restore it after a clean stop.
                    if not previous and not rollback_failed and (motion_changed or self._detection_recovery_required):
                        try:
                            self._start_disabled_drain()
                        except BaseException as drain_error:
                            rollback_failed = True
                            LOGGER.error(
                                "detection drain rollback failed for %s: %s",
                                self.camera_id, redact_secret_text(drain_error),
                            )
                self._detection_recovery_required = rollback_failed
                raise

    def runtime_status(self) -> dict[str, Any]:
        """Return a non-blocking lifecycle baseline for telemetry."""
        with self.state.lock:
            enabled = self.state.enabled
            detection_enabled = self.state.detection_enabled
            accepting_motion_events = self.state.accepting_motion_events
            phase = self.state.phase
            generation = self.state.generation
            transition_count = self.state.transition_count
            last_transition_at = self.state.last_transition_at
            phase_age_seconds = max(
                0.0,
                time.monotonic() - self.state.phase_started_at_monotonic,
            )
            last_phase_duration_ms = self.state.last_phase_duration_ms
            last_failure = self.state.last_failure
        workers = self._residual_workers()
        return {
            "phase": phase.value,
            "enabled": enabled,
            "detection_enabled": detection_enabled,
            "detection_cleanup_required": self._detection_recovery_required,
            "accepting_motion_events": accepting_motion_events,
            "generation": generation,
            "transition_count": transition_count,
            "last_transition_at": last_transition_at,
            "phase_age_seconds": round(phase_age_seconds, 3),
            "last_phase_duration_ms": round(last_phase_duration_ms, 3),
            "last_failure": last_failure,
            "active_workers": workers,
            "active_worker_count": len(workers),
        }

    def _transition_locked(
        self,
        phase: CameraLifecyclePhase,
        *,
        failure: str = "",
    ) -> None:
        """Record a phase transition while the short-lived state lock is held."""
        allowed = {
            CameraLifecyclePhase.STOPPED: {
                CameraLifecyclePhase.STARTING,
                CameraLifecyclePhase.STOPPING,
                CameraLifecyclePhase.FAILED,
                CameraLifecyclePhase.CLOSED,
            },
            CameraLifecyclePhase.STARTING: {
                CameraLifecyclePhase.RUNNING,
                CameraLifecyclePhase.STOPPING,
                CameraLifecyclePhase.FAILED,
            },
            CameraLifecyclePhase.RUNNING: {
                CameraLifecyclePhase.STOPPING,
                CameraLifecyclePhase.FAILED,
            },
            CameraLifecyclePhase.STOPPING: {
                CameraLifecyclePhase.STOPPED,
                CameraLifecyclePhase.FAILED,
            },
            CameraLifecyclePhase.FAILED: {
                CameraLifecyclePhase.STARTING,
                CameraLifecyclePhase.STOPPING,
                CameraLifecyclePhase.CLOSED,
            },
            CameraLifecyclePhase.CLOSED: set(),
        }
        if phase is self.state.phase:
            if failure:
                self.state.last_failure = redact_secret_text(failure)[:1000]
            return
        if phase not in allowed[self.state.phase]:
            raise RuntimeError(
                f"invalid camera lifecycle transition for {self.camera_id}: "
                f"{self.state.phase.value} -> {phase.value}"
            )
        transitioned_at_monotonic = time.monotonic()
        self.state.last_phase_duration_ms = max(
            0.0,
            (
                transitioned_at_monotonic
                - self.state.phase_started_at_monotonic
            )
            * 1000.0,
        )
        self.state.phase_started_at_monotonic = transitioned_at_monotonic
        self.state.phase = phase
        self.state.transition_count += 1
        self.state.last_transition_at = datetime.now(timezone.utc).isoformat()
        if failure:
            self.state.last_failure = redact_secret_text(failure)[:1000]
        elif phase in {
            CameraLifecyclePhase.STARTING,
            CameraLifecyclePhase.RUNNING,
            CameraLifecyclePhase.STOPPED,
            CameraLifecyclePhase.CLOSED,
        }:
            self.state.last_failure = ""

    def _residual_workers(self, *, starting: bool = False) -> list[str]:
        workers = list(self.motion_runtime.active_workers())
        workers.extend(
            label
            for label, running in (
                (
                    "capture",
                    any(
                        thread.is_alive()
                        for thread in self.capture.threads().values()
                    ),
                ),
                ("ONVIF", self.onvif.running and not (starting and self._pending_push())),
            )
            if running
        )
        return workers

    def _log_alive_capture_threads(
        self,
        alive_threads: dict[str, threading.Thread],
    ) -> None:
        if not alive_threads:
            return
        runtime_logger = logging.getLogger("uvicorn.error")
        runtime_logger.error(
            "camera capture threads did not stop for %s: %s",
            self.camera_id,
            ", ".join(sorted(alive_threads)),
        )
        current_frames = sys._current_frames()
        for source, thread in alive_threads.items():
            if thread.ident is None:
                continue
            frame = current_frames.get(thread.ident)
            if frame is not None:
                runtime_logger.error(
                    "camera capture thread stack for %s/%s:\n%s",
                    self.camera_id,
                    source,
                    "".join(traceback.format_stack(frame)),
                )
