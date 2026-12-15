from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
import threading
import time
from typing import Any

import numpy as np

from ..evidence_work import EvidenceWorkPreempted, check_evidence_cancellation, evidence_wait_timeout, inference_source, optional_evidence_work_active
from ..config import DetectorConfig
from ..perf_samples import RollingLatencySamples
from .process import load_detector_labels, stop_multiprocessing_resource_tracker
from .types import (
    INCIDENT_INITIAL_ADMISSION_TIMEOUT_SECONDS,
    INCIDENT_INITIAL_WORKER_TIMEOUT_SECONDS,
    INFERENCE_REQUEST_TIMEOUT_SECONDS,
    INFERENCE_STATUS_TIMEOUT_SECONDS,
    LOGGER,
    MAX_INFERENCE_FRAME_BYTES,
    PERSON_REID_REQUEST_TIMEOUT_SECONDS,
    InferenceRollbackIncomplete,
    InferenceShed,
    InferenceUnavailable,
    InferenceWorkload,
)
from .worker import _InferenceWorker

# Source names are code constants; the cap only guards against misuse.
MAX_ENRICHMENT_SOURCES = 16

# At the measured ~35 ms per inference this accommodates a ten-frame burst
# and a short incident drain. Bound both the frame references and their age.
MAX_OPTIONAL_OBJECT_WAITERS = 16
OPTIONAL_OBJECT_WAIT_SECONDS = 0.65


@dataclass
class _OptionalObjectRoute:
    """Eligible peers left for this frame, plus its one reserved worker."""

    candidates: list[_InferenceWorker] = field(default_factory=list)
    worker: _InferenceWorker | None = None

    def reserve(self, occupied: set[_InferenceWorker]) -> bool:
        # Busy peers remain eligible if this attempt fails. Only remove
        # the peer actually reserved, so each worker is tried at most once.
        for index, candidate in enumerate(self.candidates):
            if candidate not in occupied:
                occupied.add(candidate)
                self.worker = self.candidates.pop(index)
                return True
        return False

    def release(self, occupied: set[_InferenceWorker]) -> None:
        if self.worker is not None:
            occupied.remove(self.worker)
            self.worker = None


class InferenceSupervisor:
    def __init__(self, config: DetectorConfig) -> None:
        self._config_lock = threading.RLock()
        self.config = config
        self.labels = load_detector_labels(config)
        self.enabled = bool(
            config.enabled
            and (config.resolved_model_path() or config.resolved_coreml_model_path())
        )
        self._object_route_lock = threading.Lock()
        self._object_route_cursor = 0
        self._device_condition = threading.Condition(threading.Lock())
        self._device_accepting = True
        self._object_model_unavailable = False
        self._stopping = False
        # Only restoration of every affected role may release a rollback fence.
        self._recovery_roles: set[str] = set()
        self._security_waiting = 0
        self._security_active = 0
        self._initial_waiting = 0
        self._initial_active = 0
        self._refinement_active = 0
        self._optional_active = 0
        self._optional_object_workers: set[_InferenceWorker] = set()
        self._optional_object_waiters: list[object] = []
        self._optional_queue_stats = {
            "queued": 0,
            "expired": 0,
            "overflow": 0,
            "cancelled": 0,
            "fenced": 0,
            "priority_deferred": 0,
        }
        self._interactive_active = 0
        self._offline_active = 0
        self._device_workload_stats: dict[InferenceWorkload, dict[str, float | int]] = {
            workload: {
                "admitted": 0,
                "completed": 0,
                "shed": 0,
                "timed_out": 0,
                "wait_total_ms": 0.0,
                "wait_max_ms": 0.0,
            }
            for workload in InferenceWorkload
        }
        self._device_wait_samples = {
            workload: RollingLatencySamples()
            for workload in InferenceWorkload
        }
        # Enrichment is one priority class shared by several jobs. Count each
        # job's admissions so the class total can be attributed.
        self._enrichment_source_stats: dict[str, dict[str, int]] = {}
        self._object_workers = self._build_object_workers(config)
        # Preserve the long-standing primary-worker handle for compatibility
        # with lifecycle diagnostics and focused tests.
        self._object = self._object_workers[0]
        self._face = _InferenceWorker(
            config,
            "face",
            self._base_face_status(),
            start_enabled=config.face_worker_enabled(),
        )
        self._reid = _InferenceWorker(
            config,
            "reid",
            self._base_reid_status(),
            start_enabled=bool(config.tracking.appearance_reid_enabled),
        )
        self._depth = _InferenceWorker(
            config,
            "depth",
            self._base_depth_status(),
            start_enabled=bool(config.depth.enabled and config.depth.resolved_model_path()),
        )
        # The depth role has one process/infer request. Do not let optional
        # tracking or replay callers build a FIFO in front of later security
        # inference; callers can retry with a fresh frame.
        self._depth_optional_slot = threading.BoundedSemaphore(1)

    @staticmethod
    def _effective_object_worker_count(config: DetectorConfig) -> int:
        return config.effective_object_worker_count()

    def _build_object_workers(self, config: DetectorConfig) -> list[_InferenceWorker]:
        return [
            _InferenceWorker(config, "object", self._base_detector_status())
            for _index in range(self._effective_object_worker_count(config))
        ]

    @staticmethod
    def _object_pool_ready(config: DetectorConfig, workers: list[_InferenceWorker]) -> bool:
        # IPC readiness alone is sufficient for disabled detector probes.
        # For detection, one loaded peer suffices for request failover.
        return not config.enabled or any(worker.object_model_loaded() for worker in workers)

    def _ordered_object_workers(
        self,
        workload: InferenceWorkload = InferenceWorkload.INCIDENT_INITIAL,
    ) -> list[_InferenceWorker]:
        """Order workers by pressure while rotating equal-load workers fairly."""
        with self._config_lock:
            workers = list(self._object_workers)
        with self._object_route_lock:
            if workload >= InferenceWorkload.TRACKING and len(workers) > 1:
                # Worker zero is the protected incident lane. Lower-priority
                # work remains on the rest of the pool and cannot queue ahead
                # of a newly received security event.
                workers = workers[1:]
            count = len(workers)
            start = self._object_route_cursor % count
            ordered = [
                (start + offset) % count
                for offset in range(count)
            ]
            ordered.sort(
                key=lambda index: workers[index].pending_requests()
            )
            self._object_route_cursor = (ordered[0] + 1) % count
            return [workers[index] for index in ordered]

    @staticmethod
    def _security_workload(workload: InferenceWorkload) -> bool:
        return workload <= InferenceWorkload.INCIDENT_REFINEMENT

    def _max_concurrent_refinements(self) -> int:
        with self._config_lock:
            return int(self.config.max_concurrent_refinements)

    def _enter_device_workload(
        self,
        workload: InferenceWorkload,
        *,
        shed_optional: bool = True,
        timeout: float = INFERENCE_REQUEST_TIMEOUT_SECONDS,
        source: str = "",
        route: _OptionalObjectRoute | None = None,
    ) -> bool:
        """Admit device work; attribute enrichment admissions to their job.

        ``source`` names the operation; a job scope set by the caller (scene
        confirmation, cover retry, backfill) takes precedence over it.
        """
        admitted = False
        try:
            admitted = self._admit_device_workload(
                workload,
                shed_optional=shed_optional,
                timeout=timeout,
                route=route,
            )
            return admitted
        finally:
            if workload is InferenceWorkload.ENRICHMENT:
                self._count_enrichment_source(
                    inference_source() or source or "unattributed",
                    admitted,
                )

    def _count_enrichment_source(self, source: str, admitted: bool) -> None:
        with self._device_condition:
            stats = self._enrichment_source_stats
            if source not in stats and len(stats) >= MAX_ENRICHMENT_SOURCES:
                source = "other"
            counts = stats.setdefault(source, {"admitted": 0, "rejected": 0})
            counts["admitted" if admitted else "rejected"] += 1

    def _reserve_optional_object_locked(
        self, workload: InferenceWorkload, route: _OptionalObjectRoute, deadline: float,
    ) -> bool:
        """Reserve a peer in FIFO order without blocking incident admission."""
        waiters = self._optional_object_waiters
        route.candidates = self._ordered_object_workers(workload)
        interactive = workload is InferenceWorkload.INTERACTIVE
        if (interactive or not waiters) and route.reserve(self._optional_object_workers):
            return True
        # Keep interactive probes and preemptible evidence jobs opportunistic.
        if interactive or optional_evidence_work_active():
            return False

        stats = self._optional_queue_stats
        if len(waiters) >= MAX_OPTIONAL_OBJECT_WAITERS:
            stats["overflow"] += 1
            return False
        token = object()
        waiters.append(token)
        stats["queued"] += 1
        try:
            while True:
                if waiters is not self._optional_object_waiters or not self._device_accepting:
                    stats["fenced"] += 1
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    stats["expired"] += 1
                    return False
                if (
                    waiters[0] is token
                    and not self._security_waiting
                    and not self._security_active
                    and not self._offline_active
                    and route.reserve(self._optional_object_workers)
                ):
                    return True
                self._device_condition.wait(evidence_wait_timeout(remaining))
                # A cancellation callback may consult application state.
                # Keep it outside the gate, then recheck every predicate.
                self._device_condition.release()
                try:
                    check_evidence_cancellation()
                finally:
                    self._device_condition.acquire()
        except EvidenceWorkPreempted:
            stats["cancelled"] += 1
            raise
        finally:
            waiters.remove(token)
            self._device_condition.notify_all()

    def _admit_device_workload(
        self,
        workload: InferenceWorkload,
        *,
        shed_optional: bool,
        timeout: float,
        route: _OptionalObjectRoute | None = None,
    ) -> bool:
        """Cooperatively keep optional GPU work behind security inference."""
        check_evidence_cancellation()
        started = time.monotonic()
        deadline = started + max(0.0, timeout)
        security = self._security_workload(workload)
        with self._device_condition:
            if not self._device_accepting:
                self._device_workload_stats[workload]["shed"] += 1
                return False
            if security:
                self._security_waiting += 1
                initial = workload is InferenceWorkload.INCIDENT_INITIAL
                if initial:
                    self._initial_waiting += 1
                try:
                    # Initials may enter while refinements are already active so
                    # they can reach the worker priority heap. Refinements still
                    # yield to waiting/active initials and are capped so a burst
                    # cannot monopolize device admission.
                    while True:
                        check_evidence_cancellation()
                        if not self._device_accepting:
                            self._device_workload_stats[workload]["shed"] += 1
                            return False
                        blocked_by_optional = self._optional_active > 0
                        blocked_by_initial = (not initial) and (
                            self._initial_waiting > 0 or self._initial_active > 0
                        )
                        blocked_by_refinement_cap = (not initial) and (
                            self._refinement_active
                            >= self._max_concurrent_refinements()
                        )
                        if not (
                            blocked_by_optional
                            or blocked_by_initial
                            or blocked_by_refinement_cap
                        ):
                            break
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            self._device_workload_stats[workload]["timed_out"] += 1
                            return False
                        self._device_condition.wait(evidence_wait_timeout(remaining))
                    self._security_active += 1
                    if initial:
                        self._initial_active += 1
                    else:
                        self._refinement_active += 1
                finally:
                    self._security_waiting = max(0, self._security_waiting - 1)
                    if initial:
                        self._initial_waiting = max(0, self._initial_waiting - 1)
                    self._device_condition.notify_all()
            else:
                offline = workload is InferenceWorkload.OFFLINE
                interactive = workload is InferenceWorkload.INTERACTIVE
                if shed_optional and (
                    self._security_waiting
                    or self._security_active
                    or self._offline_active
                    or (interactive and self._interactive_active)
                ):
                    if route is not None and (self._security_waiting or self._security_active):
                        self._optional_queue_stats["priority_deferred"] += 1
                    self._device_workload_stats[workload]["shed"] += 1
                    return False
                while (
                    self._security_waiting
                    or self._security_active
                    or (offline and self._optional_active)
                    or (not offline and self._offline_active)
                ):
                    check_evidence_cancellation()
                    if not self._device_accepting:
                        self._device_workload_stats[workload]["shed"] += 1
                        return False
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self._device_workload_stats[workload]["timed_out"] += 1
                        return False
                    self._device_condition.wait(evidence_wait_timeout(remaining))
                # Waiting in a worker queue must not count as running on the
                # device. Reserve just one eligible peer before admission.
                if route is not None and not self._reserve_optional_object_locked(
                    workload, route, min(deadline, started + OPTIONAL_OBJECT_WAIT_SECONDS),
                ):
                    self._device_workload_stats[workload]["shed"] += 1
                    return False
                self._optional_active += 1
                if interactive:
                    self._interactive_active += 1
                if offline:
                    self._offline_active += 1
            wait_ms = max(0.0, (time.monotonic() - started) * 1000.0)
            stats = self._device_workload_stats[workload]
            stats["admitted"] += 1
            stats["wait_total_ms"] += wait_ms
            stats["wait_max_ms"] = max(float(stats["wait_max_ms"]), wait_ms)
            self._device_wait_samples[workload].add(wait_ms)
            return True

    def _leave_device_workload(
        self, workload: InferenceWorkload, route: _OptionalObjectRoute | None = None,
    ) -> None:
        with self._device_condition:
            if route is not None:
                route.release(self._optional_object_workers)
            if self._security_workload(workload):
                self._security_active = max(0, self._security_active - 1)
                if workload is InferenceWorkload.INCIDENT_INITIAL:
                    self._initial_active = max(0, self._initial_active - 1)
                else:
                    self._refinement_active = max(0, self._refinement_active - 1)
            else:
                self._optional_active = max(0, self._optional_active - 1)
                if workload is InferenceWorkload.INTERACTIVE:
                    self._interactive_active = max(0, self._interactive_active - 1)
                if workload is InferenceWorkload.OFFLINE:
                    self._offline_active = max(0, self._offline_active - 1)
            self._device_workload_stats[workload]["completed"] += 1
            self._device_condition.notify_all()

    @contextmanager
    def offline_device_lease(self):
        """Serialize unmanaged offline inference behind security workloads."""
        workload = InferenceWorkload.OFFLINE
        if not self._enter_device_workload(workload, shed_optional=False, timeout=60.0):
            raise InferenceUnavailable("offline inference timed out waiting for production")
        try:
            yield
        finally:
            self._leave_device_workload(workload)

    def workload_status(self) -> dict[str, Any]:
        with self._device_condition:
            result = {
                "security_waiting": self._security_waiting,
                "security_active": self._security_active,
                "initial_waiting": self._initial_waiting,
                "initial_active": self._initial_active,
                "refinement_active": self._refinement_active,
                "max_concurrent_refinements": self._max_concurrent_refinements(),
                "optional_active": self._optional_active,
                "optional_object_queue": {
                    "waiting": len(self._optional_object_waiters),
                    **self._optional_queue_stats,
                },
                "interactive_active": self._interactive_active,
                "offline_active": self._offline_active,
                "accepting": self._device_accepting,
                "classes": {},
            }
            for workload, raw in self._device_workload_stats.items():
                admitted = int(raw["admitted"])
                wait_samples = self._device_wait_samples[workload]
                result["classes"][workload.name.lower()] = {
                    "admitted": admitted,
                    "completed": int(raw["completed"]),
                    "shed": int(raw["shed"]),
                    "timed_out": int(raw["timed_out"]),
                    "average_wait_ms": round(
                        float(raw["wait_total_ms"]) / max(1, admitted), 3
                    ),
                    "max_wait_ms": round(float(raw["wait_max_ms"]), 3),
                    "admission_wait_ms_p95": wait_samples.percentile(95),
                    "admission_wait_ms_p99": wait_samples.percentile(99),
                }
            result["enrichment_sources"] = {
                name: dict(counts)
                for name, counts in self._enrichment_source_stats.items()
            }
            return result

    def _base_detector_status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "configured_backend": self.config.backend,
            "loaded_backend": "",
            "configured_device": self.config.device,
            "loaded_device": "",
            "input_shape": [],
            "output_format": "unknown",
            "labels": len(self.labels),
            "coreml_loaded": False,
            "coreml_input_name": "",
            "coreml_image_input": False,
            "openvino_loaded": False,
            "opencv_loaded": False,
            "cache_enabled": self.config.cache_enabled,
            "cache_dir": "",
            "mmap_enabled": True,
            "performance_hint": "",
            "num_streams": None,
            "model_load_ms": None,
            "warmup_enabled": self.config.warmup_enabled,
            "warmup_ms": None,
            "warmup_error": "",
            "runtime": {
                "last_inference_ms": None,
                "average_inference_ms": None,
                "detection_fps": 0.0,
                "queue_depth": 0,
                "pending_frames": 0,
                "active_inferences": 0,
                "last_inference_at": "",
                "last_detection_at": "",
                "last_detection_age_seconds": None,
                "last_detection_labels": [],
                "total_inferences": 0,
                "failed_inferences": 0,
                "object_hit_inferences": 0,
                "stages": {"last_ms": {}, "average_ms": {}},
            },
        }

    def update_runtime_config(self, config: DetectorConfig) -> None:
        """Hot-swap policy data without restarting active inference workers."""
        next_config = config.model_copy(deep=True)
        next_labels = load_detector_labels(next_config)
        next_enabled = bool(
            next_config.enabled
            and (
                next_config.resolved_model_path()
                or next_config.resolved_coreml_model_path()
            )
        )
        with self._config_lock:
            for worker in (*self._object_workers, self._face, self._reid, self._depth):
                worker.update_config_reference(next_config)
            self.config = next_config
            self.labels = next_labels
            self.enabled = next_enabled

    def object_model_unavailable(self) -> bool:
        with self._device_condition:
            return self._object_model_unavailable

    def _fence_device_locked(self) -> None:
        self._device_accepting = False
        # Invalidate queued routes even if admission reopens before wakeup.
        self._optional_object_waiters = []
        self._device_condition.notify_all()

    def reconfigure_roles(
        self,
        config: DetectorConfig,
        roles: set[str],
        *,
        restore_degraded: bool = False,
    ) -> None:
        """Fence new inference while replacing process generations."""
        with self._device_condition:
            previously_accepting = self._device_accepting
            self._fence_device_locked()
        resume_admission = previously_accepting
        completed = False
        try:
            self._reconfigure_roles_unfenced(config, roles, restore_degraded=restore_degraded)
            unavailable = restore_degraded and not self._object_pool_ready(config, self._object_workers)
            completed = True
        except InferenceRollbackIncomplete:
            # A partially restored pool must remain fenced until an explicit
            # successful restart/reconfiguration proves it is healthy.
            resume_admission = False
            with self._device_condition:
                if not self._stopping:
                    self._recovery_roles.update(roles)
            raise
        finally:
            with self._device_condition:
                if completed and "object" in roles:
                    self._object_model_unavailable = unavailable
                if completed and self._recovery_roles:
                    self._recovery_roles.difference_update(roles)
                    resume_admission = not self._recovery_roles
                self._device_accepting = resume_admission and not self._stopping
                self._device_condition.notify_all()

    def _reconfigure_roles_unfenced(
        self,
        config: DetectorConfig,
        roles: set[str],
        *,
        restore_degraded: bool,
    ) -> None:
        """Restart only selected inference processes, transactionally."""
        invalid = roles - {"object", "face", "reid", "depth"}
        if invalid:
            raise ValueError(f"unknown inference roles: {', '.join(sorted(invalid))}")
        if not roles:
            self.update_runtime_config(config)
            return
        next_config = config.model_copy(deep=True)
        # Validate all file-backed metadata before changing supervisor or worker
        # references. A rejected labels file must leave the active runtime intact.
        next_labels = load_detector_labels(next_config)
        next_enabled = bool(
            next_config.enabled
            and (
                next_config.resolved_model_path()
                or next_config.resolved_coreml_model_path()
            )
        )

        with self._config_lock:
            previous_config = self.config.model_copy(deep=True)
            previous_labels = list(self.labels)
            previous_enabled = self.enabled
            restore_object_engine = "object" in roles and self._object_pool_ready(
                previous_config, self._object_workers,
            )
            completed: list[str] = []

            def apply_supervisor_config(
                value: DetectorConfig,
                labels: list[str],
                enabled: bool,
            ) -> None:
                self.config = value
                self.labels = labels
                self.enabled = enabled

            def role_settings(role: str) -> tuple[_InferenceWorker, dict[str, Any], bool]:
                if role == "face":
                    return (
                        self._face,
                        self._base_face_status(),
                        self.config.face_worker_enabled(),
                    )
                if role == "depth":
                    return (
                        self._depth,
                        self._base_depth_status(),
                        bool(
                            self.config.depth.enabled
                            and self.config.depth.resolved_model_path()
                        ),
                    )
                return (
                    self._reid,
                    self._base_reid_status(),
                    bool(self.config.tracking.appearance_reid_enabled),
                )

            apply_supervisor_config(next_config, next_labels, next_enabled)
            try:
                for role in ("object", "face", "reid", "depth"):
                    if role not in roles:
                        continue
                    if role == "object":
                        self._reconfigure_object_workers(next_config, require_loaded=not restore_degraded)
                    else:
                        worker, status, start_enabled = role_settings(role)
                        worker.reconfigure(
                            next_config,
                            status,
                            start_enabled=start_enabled,
                        )
                    completed.append(role)
                if "object" not in roles:
                    for worker in self._object_workers:
                        worker.update_config_reference(next_config)
                if "face" not in roles:
                    self._face.update_config_reference(next_config)
                if "reid" not in roles:
                    self._reid.update_config_reference(next_config)
                if "depth" not in roles:
                    self._depth.update_config_reference(next_config)
            except BaseException as reconfigure_error:
                apply_supervisor_config(
                    previous_config,
                    previous_labels,
                    previous_enabled,
                )
                rollback_failures: list[str] = []
                for role in reversed(completed):
                    try:
                        if role == "object":
                            self._reconfigure_object_workers(previous_config, require_loaded=restore_object_engine)
                        else:
                            worker, status, start_enabled = role_settings(role)
                            worker.reconfigure(
                                previous_config,
                                status,
                                start_enabled=start_enabled,
                            )
                    except Exception as exc:
                        rollback_failures.append(role)
                        LOGGER.error(
                            "failed to roll back %s inference role (%s)",
                            role,
                            type(exc).__name__,
                        )
                if "object" not in completed:
                    for worker in self._object_workers:
                        worker.update_config_reference(previous_config)
                if restore_object_engine and not self._object_pool_ready(previous_config, self._object_workers):
                    rollback_failures.append("object model")
                if "face" not in completed:
                    self._face.update_config_reference(previous_config)
                if "reid" not in completed:
                    self._reid.update_config_reference(previous_config)
                if "depth" not in completed:
                    self._depth.update_config_reference(previous_config)
                if rollback_failures:
                    raise InferenceRollbackIncomplete(
                        "inference rollback incomplete: "
                        + ", ".join(rollback_failures)
                    ) from reconfigure_error
                raise

    def _reconfigure_object_workers(self, config: DetectorConfig, *, require_loaded: bool) -> None:
        """Transactionally apply object-engine settings, including pool size."""
        expected = self._effective_object_worker_count(config)
        current = list(self._object_workers)
        if len(current) == expected:
            previous_config = current[0].config
            completed: list[_InferenceWorker] = []
            try:
                for worker in current:
                    worker.reconfigure(
                        config,
                        self._base_detector_status(),
                        start_enabled=True,
                    )
                    completed.append(worker)
                if require_loaded and not self._object_pool_ready(config, current):
                    raise InferenceUnavailable("No object inference worker loaded the configured model.")
            except BaseException as error:
                rollback_errors: list[BaseException] = []
                for worker in reversed(completed):
                    try:
                        worker.reconfigure(
                            previous_config,
                            self._base_detector_status(),
                            start_enabled=True,
                        )
                    except BaseException as rollback_error:
                        rollback_errors.append(rollback_error)
                if rollback_errors:
                    raise InferenceRollbackIncomplete(
                        "object inference pool rollback failed."
                    ) from error
                raise
            return

        previous_config = current[0].config
        stopped: list[_InferenceWorker] = []
        try:
            for worker in reversed(current):
                worker.stop()
                stopped.append(worker)
        except BaseException as stop_error:
            restore_errors: list[BaseException] = []
            for worker in reversed(stopped):
                try:
                    if not worker.start():
                        raise InferenceUnavailable(
                            worker.isolation_status().get("last_error")
                            or "object inference worker failed to restore after stop failure"
                        )
                except BaseException as restore_error:
                    restore_errors.append(restore_error)
            if restore_errors:
                raise InferenceRollbackIncomplete(
                    "object inference pool stop rollback failed."
                ) from stop_error
            raise
        replacements = [
            _InferenceWorker(config, "object", self._base_detector_status())
            for _index in range(expected)
        ]
        try:
            for worker in replacements:
                if not worker.start():
                    raise InferenceUnavailable(
                        worker.isolation_status().get("last_error")
                        or "object inference worker failed to start"
                    )
            if require_loaded and not self._object_pool_ready(config, replacements):
                raise InferenceUnavailable("No object inference worker loaded the configured model.")
        except BaseException as error:
            for worker in reversed(replacements):
                try:
                    worker.stop()
                except Exception:
                    LOGGER.exception("replacement object inference cleanup failed")
            restore_errors: list[BaseException] = []
            for worker in current:
                worker.update_config_reference(previous_config)
                try:
                    if not worker.start():
                        raise InferenceUnavailable(
                            worker.isolation_status().get("last_error")
                            or "object inference worker failed to restore"
                        )
                except BaseException as restore_error:
                    restore_errors.append(restore_error)
            if restore_errors:
                raise InferenceRollbackIncomplete(
                    "object inference pool restore failed: "
                    + "; ".join(str(item) for item in restore_errors)
                ) from error
            raise
        self._object_workers = replacements
        self._object = replacements[0]
        self._object_route_cursor = 0

    def _base_face_status(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.config.face_capture_enabled),
            "ready": False,
            "error": "Face inference worker has not started.",
        }

    def _base_reid_status(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.config.tracking.appearance_reid_enabled),
            "ready": False,
            "error": "Person ReID inference worker has not started.",
            "device": self.config.tracking.reid_device,
            "model_path": self.config.tracking.reid_model_path,
            "model_fingerprint": "",
            "input_shape": [],
            "embedding_size": 0,
            "model_load_ms": None,
            "match_threshold": self.config.tracking.reid_match_threshold,
            "person": {
                "enabled": bool(self.config.tracking.reid_enabled),
                "ready": False,
                "model_path": self.config.tracking.reid_model_path,
            },
            "vehicle": {
                "enabled": bool(self.config.tracking.vehicle_reid_enabled),
                "ready": False,
                "device": self.config.tracking.vehicle_reid_device,
                "model_path": self.config.tracking.vehicle_reid_model_path,
                "labels": list(self.config.tracking.vehicle_reid_labels),
                "match_threshold": self.config.tracking.vehicle_reid_match_threshold,
            },
        }

    def _base_depth_status(self) -> dict[str, Any]:
        depth = self.config.depth
        return {
            "enabled": bool(depth.enabled and depth.resolved_model_path()),
            "ready": False,
            "error": "Depth inference worker has not started.",
            "configured_device": depth.device,
            "loaded_device": "",
            "model_path": depth.resolved_model_path(),
            "input_shape": [depth.input_size, depth.input_size],
            "model_load_ms": None,
            "last_inference_ms": None,
            "min_distance_m": depth.min_distance_m,
            "max_distance_m": depth.max_distance_m,
            "max_incident_distance_m": depth.max_incident_distance_m,
            "store_heatmap": depth.store_heatmap,
        }

    def maintenance_retry_needed(self, *, core_ready: bool) -> bool:
        """Recheck model readiness after a request-driven worker restart."""
        with self._device_condition:
            if self._stopping or self._recovery_roles:
                return False
            if not core_ready:
                return True
            if not self._device_accepting or not self.config.enabled:
                return False
            if not all(worker.live_object_model_unloaded() for worker in self._object_workers):
                return False
            self._object_model_unavailable = True
            return True

    def start(self) -> bool:
        with self._device_condition:
            retry_model = self._object_model_unavailable
            self._fence_device_locked()
        object_ready = True
        for worker in self._object_workers:
            if retry_model:
                # A live, unloaded worker can inspect models but will not
                # reload one until the next maintenance attempt respawns it.
                worker.stop()
            object_ready = worker.start() and object_ready
        model_ready = self._object_pool_ready(self.config, self._object_workers)
        face_ready = self._face.start()
        reid_ready = self._reid.start()
        depth_ready = self._depth.start()
        transport_ready = object_ready and face_ready and reid_ready and depth_ready
        ready = transport_ready and model_ready
        with self._device_condition:
            self._stopping = False
            self._object_model_unavailable = not model_ready
            if ready:
                self._recovery_roles.clear()
            # Do not strand model inspection, device probes or unrelated
            # inference roles when only the configured object model failed.
            self._device_accepting = bool(transport_ready and not self._recovery_roles)
            self._device_condition.notify_all()
        return ready

    def stop(self) -> None:
        with self._device_condition:
            self._stopping = True
            self._recovery_roles.clear()
            self._fence_device_locked()
        failures: list[tuple[str, BaseException]] = []
        workers = [
            ("depth", self._depth),
            ("reid", self._reid),
            ("face", self._face),
            *(
                (f"object-{index + 1}", worker)
                for index, worker in reversed(list(enumerate(self._object_workers)))
            ),
        ]
        for role, worker in workers:
            try:
                worker.stop()
            except BaseException as exc:
                failures.append((role, exc))
                LOGGER.exception("%s inference worker shutdown failed", role.capitalize())
        if failures:
            roles = ", ".join(role for role, _exc in failures)
            first_error = failures[0][1]
            if not isinstance(first_error, Exception):
                raise first_error
            raise RuntimeError(f"inference worker shutdown failed for: {roles}") from first_error

    def stop_resource_tracker(self) -> bool:
        alive = [
            role
            for role, status in self.worker_status().items()
            if status.get("worker_alive")
        ]
        if alive:
            LOGGER.error(
                "not stopping multiprocessing resource tracker while inference workers remain alive: %s",
                ", ".join(alive),
            )
            return False
        return stop_multiprocessing_resource_tracker()

    def detect(
        self,
        frame: np.ndarray,
        confidence_threshold: float | None = None,
    ) -> list[dict[str, Any]]:
        """Interactive compatibility boundary; security callers must be explicit."""
        return self._detect_for_workload(
            frame,
            confidence_threshold,
            InferenceWorkload.INTERACTIVE,
        )

    def detect_initial(
        self,
        frame: np.ndarray,
        confidence_threshold: float | None = None,
    ) -> list[dict[str, Any]]:
        return self._detect_for_workload(
            frame,
            confidence_threshold,
            InferenceWorkload.INCIDENT_INITIAL,
        )

    def detect_refinement(
        self,
        frame: np.ndarray,
        confidence_threshold: float | None = None,
    ) -> list[dict[str, Any]]:
        return self._detect_for_workload(
            frame,
            confidence_threshold,
            InferenceWorkload.INCIDENT_REFINEMENT,
        )

    def detect_interactive(
        self,
        frame: np.ndarray,
        confidence_threshold: float | None = None,
    ) -> list[dict[str, Any]]:
        return self.detect(frame, confidence_threshold)

    def detect_tracking(
        self,
        frame: np.ndarray,
        confidence_threshold: float | None = None,
    ) -> list[dict[str, Any]]:
        return self._detect_for_workload(
            frame,
            confidence_threshold,
            InferenceWorkload.TRACKING,
        )

    def detect_enrichment(
        self,
        frame: np.ndarray,
        confidence_threshold: float | None = None,
    ) -> list[dict[str, Any]]:
        return self._detect_for_workload(
            frame,
            confidence_threshold,
            InferenceWorkload.ENRICHMENT,
            source="tracking_cover_verification",
        )

    def _detect_for_workload(
        self,
        frame: np.ndarray,
        confidence_threshold: float | None,
        workload: InferenceWorkload,
        *,
        source: str = "",
    ) -> list[dict[str, Any]]:
        if self.object_model_unavailable():
            return [{"status": "detector_unavailable"}]
        recovering_cover = optional_evidence_work_active()
        if recovering_cover:
            # Cover recovery shares the sampler, but must yield to security
            # jobs from every camera at each inference admission boundary.
            workload = InferenceWorkload.ENRICHMENT
            source = "evidence_unattributed"
        shed_optional = workload in {
            InferenceWorkload.INTERACTIVE,
            InferenceWorkload.TRACKING,
            InferenceWorkload.ENRICHMENT,
        }
        route = _OptionalObjectRoute() if shed_optional else None
        if not self._enter_device_workload(
            workload,
            shed_optional=shed_optional,
            source=source,
            route=route,
        ):
            return self._deferred_detection(workload, recovering_cover)
        unavailable: list[str] = []
        engine_unavailable = False
        try:
            attempts: Iterator[_InferenceWorker]
            if route is None:
                workers = self._ordered_object_workers(workload)
                fast_failover = workload is InferenceWorkload.INCIDENT_INITIAL and len(workers) > 1
                attempts = iter(workers)
            else:
                fast_failover = False
                attempts = self._optional_object_attempts(route)
            for worker in attempts:
                check_evidence_cancellation()
                try:
                    result = list(
                        worker.request(
                            "detect",
                            frame=frame,
                            confidence_threshold=confidence_threshold,
                            workload=workload,
                            timeout=(
                                INCIDENT_INITIAL_WORKER_TIMEOUT_SECONDS
                                if fast_failover
                                else INFERENCE_REQUEST_TIMEOUT_SECONDS
                            ),
                            admission_timeout=(
                                INCIDENT_INITIAL_ADMISSION_TIMEOUT_SECONDS
                                if fast_failover
                                else None
                            ),
                        )
                        or []
                    )
                    if any(
                        isinstance(item, dict)
                        and item.get("status") == "detector_unavailable"
                        for item in result
                    ):
                        # An unloaded engine still answers IPC successfully.
                        # Try the next eligible worker, just as for a dead one.
                        engine_unavailable = True
                        continue
                    return result
                except InferenceUnavailable as exc:
                    unavailable.append(str(exc))
                    continue
                except EvidenceWorkPreempted:
                    raise
                except Exception as exc:
                    LOGGER.error(
                        "Isolated object detection unavailable (%s)",
                        type(exc).__name__,
                    )
                    return [{
                        "status": "detector_unavailable",
                        "error": "Object detection failed in the isolated worker.",
                    }]
            if engine_unavailable:
                return [{"status": "detector_unavailable"}]
            error = "; ".join(dict.fromkeys(unavailable)) or "all object inference workers unavailable"
            LOGGER.error("Isolated object detection unavailable: %s", error)
            return [{"status": "detector_unavailable", "error": error}]
        except InferenceShed:
            return self._deferred_detection(workload, recovering_cover)
        finally:
            self._leave_device_workload(workload, route)

    def _optional_object_attempts(self, route: _OptionalObjectRoute) -> Iterator[_InferenceWorker]:
        while route.worker is not None:
            yield route.worker
            if not route.candidates:
                return
            # A failed peer is not permission to queue on a busy peer or
            # prolong an incident's wait. Transfer the reservation atomically.
            with self._device_condition:
                route.release(self._optional_object_workers)
                if (
                    not self._device_accepting
                    or self._security_waiting
                    or not route.reserve(self._optional_object_workers)
                ):
                    raise InferenceShed("optional object failover deferred")

    @staticmethod
    def _deferred_detection(
        workload: InferenceWorkload, recovering_cover: bool,
    ) -> list[dict[str, Any]]:
        if recovering_cover:
            raise EvidenceWorkPreempted()
        if workload >= InferenceWorkload.TRACKING:
            return [{
                "status": "inference_deferred",
                "error": f"{workload.name.lower()} inference deferred for device capacity",
            }]
        return [{
            "status": "detector_unavailable",
            "error": f"{workload.name.lower()} inference admission timed out",
        }]

    def face_capture_unavailable(self) -> str:
        """Why face capture cannot run, from the face worker's last status; "" when it may.

        Reads cached status only (no IPC). A worker that has not reported a
        capture engine yet is given the request, which starts it.
        """
        if not self.config.face_capture_enabled:
            return "Face capture is disabled."
        capture = self._face.cached_status().get("capture")
        if isinstance(capture, dict) and capture.get("ready") is False:
            return f"Face capture models are unavailable: {capture.get('error') or 'not loaded'}"
        return ""

    def capture_faces(self, crop: np.ndarray, *, embed: bool = True) -> list[dict[str, Any]]:
        """Faces in an upper-body crop with landmarks, AdaFace norm and embedding.

        ``embed=False`` only detects. Optional enrichment: shed for incident
        inference (``InferenceUnavailable``).
        """
        reason = self.face_capture_unavailable()
        if reason:
            raise InferenceUnavailable(reason)
        workload = InferenceWorkload.ENRICHMENT
        if not self._enter_device_workload(workload, source="face_capture"):
            raise InferenceShed("face capture shed for incident inference")
        try:
            return list(self._face.request("capture_faces", frame=crop, embed=embed, workload=workload) or [])
        finally:
            self._leave_device_workload(workload)

    def embed_person(self, person: np.ndarray) -> np.ndarray:
        if not self.config.tracking.reid_enabled:
            raise InferenceUnavailable("Person ReID is disabled.")
        workload = InferenceWorkload.ENRICHMENT
        if not self._enter_device_workload(workload, source="person_reid"):
            raise InferenceUnavailable("person ReID shed for incident inference")
        try:
            result = self._reid.request(
                "embed_person",
                frame=person,
                timeout=PERSON_REID_REQUEST_TIMEOUT_SECONDS,
                workload=workload,
            )
            return np.asarray(result, dtype=np.float32)
        finally:
            self._leave_device_workload(workload)

    def embed_reid(self, label: str, crop: np.ndarray) -> np.ndarray:
        label = str(label or "").strip().lower()
        if not self.config.tracking.reid_enabled_for_label(label):
            raise InferenceUnavailable(f"ReID is disabled for label {label!r}.")
        workload = InferenceWorkload.ENRICHMENT
        source = "person_reid" if label == "person" else "vehicle_reid"
        if not self._enter_device_workload(workload, source=source):
            raise InferenceUnavailable("object ReID shed for incident inference")
        try:
            result = self._reid.request(
                "embed_reid",
                frame=crop,
                label=label,
                timeout=PERSON_REID_REQUEST_TIMEOUT_SECONDS,
                workload=workload,
            )
            return np.asarray(result, dtype=np.float32)
        finally:
            self._leave_device_workload(workload)

    def estimate_depth_for_objects(
        self,
        frame: np.ndarray,
        objects: list[dict[str, Any]],
        *,
        frame_offset_s: float | None = None,
        include_heatmap: bool = False,
        workload: InferenceWorkload = InferenceWorkload.ENRICHMENT,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        depth = self.config.depth
        if not depth.enabled or not depth.resolved_model_path():
            return list(objects), {}
        workload = InferenceWorkload(workload)
        optional_slot = workload >= InferenceWorkload.INTERACTIVE
        if optional_slot and not self._depth_optional_slot.acquire(blocking=False):
            return list(objects), {"status": "depth_deferred"}
        try:
            entered = self._enter_device_workload(
                workload,
                shed_optional=True,
                source="depth",
            )
        except BaseException:
            if optional_slot:
                self._depth_optional_slot.release()
            raise
        if not entered:
            if optional_slot:
                self._depth_optional_slot.release()
            return list(objects), {"status": "depth_deferred"}
        try:
            result = dict(
                self._depth.request(
                    "estimate_depth",
                    frame=frame,
                    objects=objects,
                    frame_offset_s=frame_offset_s,
                    include_heatmap=include_heatmap,
                    workload=workload,
                )
                or {}
            )
            enriched = list(result.get("objects") or objects)
            metadata = dict(result.get("metadata") or {})
            return enriched, metadata
        except EvidenceWorkPreempted:
            raise
        except Exception as exc:
            LOGGER.warning(
                "Depth estimation unavailable (%s)",
                type(exc).__name__,
            )
            return list(objects), {
                "status": "depth_error",
                "error": "Depth estimation failed in the isolated worker.",
            }
        finally:
            self._leave_device_workload(workload)
            if optional_slot:
                self._depth_optional_slot.release()

    def depth_status(self) -> dict[str, Any]:
        status = self._depth.status()
        status["enabled"] = bool(
            self.config.depth.enabled and self.config.depth.resolved_model_path()
        )
        status["configured_device"] = self.config.depth.device
        status["max_incident_distance_m"] = self.config.depth.max_incident_distance_m
        return status

    @staticmethod
    def _aggregate_object_status(statuses: list[dict[str, Any]]) -> dict[str, Any]:
        if not statuses:
            return {}
        status = dict(statuses[0])
        runtimes = [dict(item.get("runtime") or {}) for item in statuses]
        total_inferences = sum(int(item.get("total_inferences") or 0) for item in runtimes)

        def average(key: str) -> float | None:
            values = [float(item[key]) for item in runtimes if item.get(key) is not None]
            return round(sum(values) / len(values), 2) if values else None

        latest_runtime = max(
            runtimes,
            key=lambda item: str(item.get("last_inference_at") or ""),
            default={},
        )
        latest_detection = max(
            runtimes,
            key=lambda item: str(item.get("last_detection_at") or ""),
            default={},
        )
        stage_names = {
            str(name)
            for runtime in runtimes
            for name in dict((runtime.get("stages") or {}).get("average_ms") or {})
        }
        candidate_names = {
            str(name)
            for runtime in runtimes
            for name in dict((runtime.get("candidates") or {}).get("average") or {})
        }
        runtime = {
            "last_inference_ms": latest_runtime.get("last_inference_ms"),
            "average_inference_ms": average("average_inference_ms"),
            "detection_fps": round(sum(float(item.get("detection_fps") or 0.0) for item in runtimes), 2),
            "queue_depth": sum(int(item.get("queue_depth") or 0) for item in runtimes),
            "pending_frames": sum(int(item.get("pending_frames") or 0) for item in runtimes),
            "active_inferences": sum(int(item.get("active_inferences") or 0) for item in runtimes),
            "last_inference_at": latest_runtime.get("last_inference_at") or "",
            "last_detection_at": latest_detection.get("last_detection_at") or "",
            "last_detection_age_seconds": latest_detection.get("last_detection_age_seconds"),
            "last_detection_labels": list(latest_detection.get("last_detection_labels") or []),
            "total_inferences": total_inferences,
            "failed_inferences": sum(int(item.get("failed_inferences") or 0) for item in runtimes),
            "object_hit_inferences": sum(int(item.get("object_hit_inferences") or 0) for item in runtimes),
            "stages": {
                "last_ms": dict((latest_runtime.get("stages") or {}).get("last_ms") or {}),
                "average_ms": {
                    name: (
                        round(sum(values) / len(values), 2)
                        if (values := [
                            float(value)
                            for item in runtimes
                            if (value := dict((item.get("stages") or {}).get("average_ms") or {}).get(name)) is not None
                        ])
                        else None
                    )
                    for name in stage_names
                },
                "percentiles_ms": dict(
                    (latest_runtime.get("stages") or {}).get("percentiles_ms") or {}
                ),
            },
            "candidates": {
                "last": dict((latest_runtime.get("candidates") or {}).get("last") or {}),
                "average": {
                    name: (
                        round(sum(values) / len(values), 1)
                        if (values := [
                            float(value)
                            for item in runtimes
                            if (value := dict((item.get("candidates") or {}).get("average") or {}).get(name)) is not None
                        ])
                        else None
                    )
                    for name in candidate_names
                },
            },
            "workers": [
                {
                    "index": index + 1,
                    "last_inference_ms": item.get("last_inference_ms"),
                    "average_inference_ms": item.get("average_inference_ms"),
                    "detection_fps": item.get("detection_fps"),
                    "queue_depth": item.get("queue_depth"),
                    "active_inferences": item.get("active_inferences"),
                    "total_inferences": item.get("total_inferences"),
                    "failed_inferences": item.get("failed_inferences"),
                }
                for index, item in enumerate(runtimes)
            ],
        }
        status["runtime"] = runtime
        status["openvino_loaded"] = any(bool(item.get("openvino_loaded")) for item in statuses)
        status["opencv_loaded"] = any(bool(item.get("opencv_loaded")) for item in statuses)
        status["coreml_loaded"] = any(bool(item.get("coreml_loaded")) for item in statuses)
        status["object_worker_count"] = len(statuses)
        return status

    def status(self) -> dict[str, Any]:
        # Each isolated worker owns its IPC lock and timeout. Poll the bounded
        # pool concurrently so one unhealthy process costs one timeout window,
        # rather than multiplying that delay by the configured worker count.
        with self._config_lock:
            object_workers = tuple(self._object_workers)
            reid_worker = self._reid
        with ThreadPoolExecutor(
            max_workers=len(object_workers) + 1,
            thread_name_prefix="inference-status",
        ) as executor:
            object_futures = [executor.submit(worker.status) for worker in object_workers]
            reid_future = executor.submit(reid_worker.status)
            statuses = [future.result() for future in object_futures]
            reid_status = reid_future.result()
        status = self._aggregate_object_status(statuses)
        runtime = dict(status.get("runtime") or {})
        isolation = self.isolation_status()
        pending = isolation["pending_requests"]
        runtime["queue_depth"] = max(int(runtime.get("queue_depth") or 0), pending)
        runtime["pending_frames"] = runtime["queue_depth"]
        runtime["workloads"] = self.workload_status()
        status["runtime"] = runtime
        status["isolation"] = isolation
        status["configured_device"] = self.config.device
        status["reid"] = self._current_reid_status(reid_status)
        status["workers"] = self.worker_status()
        return status

    def object_inference_idle(self) -> bool:
        """Read only scheduling counters. Never wait on a worker IPC lock."""
        return not any(worker.pending_requests() for worker in self._object_workers)

    def cached_object_status(self) -> dict[str, Any]:
        """Read cached diagnostics. Scheduling uses object_inference_idle to avoid IPC locks."""
        statuses = [worker.cached_status() for worker in self._object_workers]
        status = self._aggregate_object_status(statuses)
        runtime = dict(status.get("runtime") or {})
        pending = self.isolation_status()["pending_requests"]
        runtime["queue_depth"] = max(int(runtime.get("queue_depth") or 0), pending)
        runtime["pending_frames"] = runtime["queue_depth"]
        runtime["workloads"] = self.workload_status()
        status["runtime"] = runtime
        return status

    def reid_status(self) -> dict[str, Any]:
        return self._current_reid_status(self._reid.status())

    def cached_reid_status(self) -> dict[str, Any]:
        return self._current_reid_status(self._reid.cached_status())

    def _current_reid_status(self, status: dict[str, Any]) -> dict[str, Any]:
        """Overlay hot matching policy on engine-owned worker status."""
        current = dict(status)
        current["enabled"] = bool(self.config.tracking.appearance_reid_enabled)
        current["match_threshold"] = self.config.tracking.reid_match_threshold
        person = current.get("person")
        if isinstance(person, dict):
            current["person"] = {
                **person,
                "enabled": bool(self.config.tracking.reid_enabled),
                "match_threshold": self.config.tracking.reid_match_threshold,
            }
        vehicle = current.get("vehicle")
        if isinstance(vehicle, dict):
            current["vehicle"] = {
                **vehicle,
                "enabled": bool(self.config.tracking.vehicle_reid_enabled),
                "labels": list(self.config.tracking.vehicle_reid_labels),
                "match_threshold": self.config.tracking.vehicle_reid_match_threshold,
            }
        return current

    def probe_devices(self) -> dict[str, Any]:
        try:
            with self.offline_device_lease():
                worker = self._ordered_object_workers(InferenceWorkload.OFFLINE)[0]
                return dict(
                    worker.request(
                        "probe_devices",
                        timeout=INFERENCE_STATUS_TIMEOUT_SECONDS,
                        workload=InferenceWorkload.OFFLINE,
                    )
                    or {}
                )
        except Exception as exc:
            LOGGER.warning("OpenVINO device probe failed (%s)", type(exc).__name__)
            return {"devices": [], "error": "OpenVINO device probe failed."}

    def inspect_model(self, path: str) -> dict[str, Any]:
        try:
            with self.offline_device_lease():
                worker = self._ordered_object_workers(InferenceWorkload.OFFLINE)[0]
                return dict(
                    worker.request(
                        "inspect_model",
                        path=path,
                        timeout=10.0,
                        workload=InferenceWorkload.OFFLINE,
                    )
                    or {}
                )
        except Exception as exc:
            LOGGER.warning("OpenVINO model inspection failed (%s)", type(exc).__name__)
            return {
                "input_shape": [],
                "output_shapes": [],
                "error": "OpenVINO model inspection failed.",
            }

    def isolation_status(self) -> dict[str, Any]:
        instances = [worker.isolation_status() for worker in self._object_workers]
        alive = [item for item in instances if item.get("worker_alive")]
        errors = [str(item.get("last_error") or "") for item in instances]
        return {
            "enabled": any(bool(item.get("enabled")) for item in instances),
            "role": "object",
            "configured_device": self.config.device,
            "worker_pid": alive[0].get("worker_pid") if alive else None,
            "worker_pids": [item.get("worker_pid") for item in alive],
            "worker_alive": bool(alive),
            "all_workers_alive": len(alive) == len(instances),
            "configured_workers": len(instances),
            "alive_workers": len(alive),
            "generation": max((int(item.get("generation") or 0) for item in instances), default=0),
            "restart_count": sum(int(item.get("restart_count") or 0) for item in instances),
            "crash_count": sum(int(item.get("crash_count") or 0) for item in instances),
            "last_exit_code": next((item.get("last_exit_code") for item in reversed(instances) if item.get("last_exit_code") is not None), None),
            "last_exit_at": max((str(item.get("last_exit_at") or "") for item in instances), default=""),
            "last_error": "; ".join(dict.fromkeys(error for error in errors if error)),
            "pending_requests": sum(int(item.get("pending_requests") or 0) for item in instances),
            "fallback_active": any(bool(item.get("fallback_active")) for item in instances),
            "fallback_seconds_remaining": max((float(item.get("fallback_seconds_remaining") or 0.0) for item in instances), default=0.0),
            "request_timeout_seconds": INFERENCE_REQUEST_TIMEOUT_SECONDS,
            "max_frame_bytes": MAX_INFERENCE_FRAME_BYTES,
            "instances": [
                {"index": index + 1, **item}
                for index, item in enumerate(instances)
            ],
        }

    def worker_status(self) -> dict[str, dict[str, Any]]:
        return {
            "object": self.isolation_status(),
            "face": self._face.isolation_status(),
            "reid": self._reid.isolation_status(),
            "depth": self._depth.isolation_status(),
        }
