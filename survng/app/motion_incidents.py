from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from dataclasses import dataclass, replace
from functools import partial
import copy
import errno
import hashlib
import logging
import math
import queue
import sqlite3
import threading
import time
import uuid
from typing import Any, Callable, Protocol

from .database_polling import database_polling_session
from .durable_payload import durable_json_copy
from .evidence_work import EvidenceWorkPreempted, cancellable_evidence_work
from .event_store.jobs import (
    DETECTION_EVENT_JOB_MAXIMUM_AGE_SECONDS,
    DETECTION_JOB_MAXIMUM_AGE_SECONDS,
    route_check_key,
    route_watch_of_check,
)
from .event_store.scene_acquisition import SCENE_PRIORITY_ATTEMPTS, SceneCandidateLeaseLost
from .motion_audits import RECORDED_MISSES
from .motion_pipeline.decision_handler import MotionDecisionOutcome
from .motion_pipeline.recorded_evidence import SamplingFailure
from .perf_samples import RollingLatencySamples
from .security import redact_secret_text


LOGGER = logging.getLogger(__name__)
REFINEMENT_MAXIMUM_ATTEMPTS = 5
REFINEMENT_COMPLETION_RETRY_SECONDS = 2.0
REFINEMENT_COMPLETION_MAXIMUM_ATTEMPTS = 2_147_483_647
REFINEMENT_STORE_RETRY_SECONDS = 2.0
# A quarter of the 60-second claims it keeps alive.
LEASE_RENEWAL_SECONDS = 15.0

# Only one extra confirmation may run alongside ordinary camera work in
# this process. One ticket per busy camera, in readiness order. A camera
# cannot reacquire the slot ahead of a ready waiter on its next claim.
_CONFIRMATION_LOCK = threading.Lock()
_CONFIRMATION_TURNS: deque[threading.Event] = deque()


@contextmanager
def _confirmation_turn(cancelled: Callable[[], bool]):
    """Queue only after the recording probe, before taking a durable lease."""
    turn = threading.Event()

    def reserve() -> bool:
        with _CONFIRMATION_LOCK:
            if not _CONFIRMATION_TURNS:
                turn.set()
            _CONFIRMATION_TURNS.append(turn)
        while not cancelled():
            if turn.wait(0.1):
                return not cancelled()
        return False

    try:
        yield reserve
    finally:
        with _CONFIRMATION_LOCK:
            if turn in _CONFIRMATION_TURNS:
                _CONFIRMATION_TURNS.remove(turn)
                if _CONFIRMATION_TURNS:
                    _CONFIRMATION_TURNS[0].set()


@dataclass(frozen=True, slots=True)
class _SceneReadiness:
    """A due check needs a new turn. Only a verified early window can skip a probe."""
    window: tuple[float, float, float] | None = None
    expires: float = 0.0

    def matches(self, requested: tuple[float, float, float]) -> bool:
        return self.window == requested and time.monotonic() < self.expires


class MotionDecisionProcessor(Protocol):
    def activity_status(self) -> dict[str, Any]: ...

    def recover_recorded_activity(self, event: dict[str, Any], intent_id: str) -> None: ...

    def handle(
        self,
        topic: str,
        message: str,
        event_at: datetime,
        qualification: dict[str, Any],
        *,
        require_eligible_object: bool = False,
        require_motion_correlation: bool = False,
    ) -> MotionDecisionOutcome: ...


class DetectionJobStore(Protocol):
    def enqueue_detection_job(
        self, *, job_id: str, camera_id: str, dedupe_key: str,
        payload: dict[str, Any], available_at: float | None = None,
    ) -> str: ...
    def claim_detection_job(
        self, camera_id: str, *, lease_seconds: float = 60.0, lease_owner: str = "",
        maximum_age_seconds: float = DETECTION_JOB_MAXIMUM_AGE_SECONDS,
        event_maximum_age_seconds: float | None = None,
    ) -> dict[str, Any] | None: ...
    def complete_detection_job(self, job_id: str, event_id: int | None, *, lease_owner: str = "") -> bool | None: ...
    def checkpoint_detection_job(
        self, job_id: str, payload: dict[str, Any], *, lease_owner: str = "",
    ) -> bool: ...
    def defer_detection_job(self, job_id: str, *, lease_owner: str) -> bool: ...
    def reschedule_detection_job(
        self, job_id: str, payload: dict[str, Any], *, available_at: float, lease_owner: str,
    ) -> bool: ...
    def retry_detection_job(
        self, job_id: str, error: str, *, retry_delay_seconds: float = 2.0,
        maximum_attempts: int = 5,
        lease_owner: str = "",
    ) -> bool | None: ...
    def expire_stale_detection_jobs(
        self, camera_id: str, *, maximum_age_seconds: float,
        event_maximum_age_seconds: float | None = None,
    ) -> int: ...
    def detection_job_status(self, camera_id: str) -> dict[str, int | float]: ...
    def pending_detection_job_ids(self, camera_id: str) -> set[str]: ...
    def next_camera_work_delay_seconds(
        self, camera_id: str, *, scene_probe_seconds: float | None = None,
    ) -> float | None: ...

    def refine(
        self,
        topic: str,
        message: str,
        event_at: datetime,
        qualification: dict[str, Any],
        *,
        existing_event_id: int | None,
        require_eligible_object: bool = False,
        require_motion_correlation: bool = False,
    ) -> MotionDecisionOutcome: ...


RefinementCallback = Callable[[MotionDecisionOutcome], None]
RefinementCompletionHandler = Callable[[MotionDecisionOutcome, dict[str, Any]], None]
REFINEMENT_MAX_QUEUE_AGE_SECONDS = DETECTION_JOB_MAXIMUM_AGE_SECONDS
REFINEMENT_EVENT_MAX_QUEUE_AGE_SECONDS = DETECTION_EVENT_JOB_MAXIMUM_AGE_SECONDS
REFINEMENT_STALE_EXPIRY_INTERVAL_SECONDS = 5.0
REFINEMENT_RECOVERY_POLL_SECONDS = 5.0
SCENE_PROBE_INTERVAL_SECONDS = 1.0
# Matches the retired durable discovery expiry. The retained live frame stays
# usable, but an older sample no longer describes the current scene.
SCENE_DISCOVERY_MAX_AGE_SECONDS = 60.0
# After detection turns off, already-recorded work gets this long to finish
# before the remainder is closed out.
DETECTION_DRAIN_MAX_SECONDS = 600.0
REFINEMENT_WORKER_STAGES = (
    "claim", "refine", "checkpoint", "completion", "complete",
    "reschedule", "verification", "cover", "discovery", "best_cover",
)


def _compact_refinement_qualification(
    qualification: dict[str, Any],
) -> dict[str, Any]:
    """Copy decision evidence without repeating the large pipeline graph."""
    compact = copy.deepcopy(qualification)
    telemetry = compact.get("telemetry")
    if isinstance(telemetry, dict):
        compact["telemetry"] = {
            "schema_version": telemetry.get("schema_version"),
            "origins": copy.deepcopy(telemetry.get("origins", {})),
            "compacted_for_refinement": True,
        }
    compact["refinement_payload_compacted"] = True
    return compact


def _outcome_payload(outcome: MotionDecisionOutcome) -> dict[str, Any]:
    return {
        **outcome.as_dict(),
        "detected_objects": list(outcome.detected_objects),
        **({"sampled_window": outcome.sampled_window} if outcome.sampled_window else {}),
        **({"sampled_look": outcome.sampled_look} if outcome.sampled_look else {}),
    }


def _outcome_from_payload(payload: dict[str, Any]) -> MotionDecisionOutcome:
    return MotionDecisionOutcome(
        event_id=(int(payload["event_id"]) if payload.get("event_id") is not None else None),
        snapshot_path=str(payload.get("snapshot_path") or ""),
        object_detected=payload.get("object_detected"),
        detected_objects=tuple(payload.get("detected_objects") or ()),
        sampled_look=payload.get("sampled_look"),
        sampled_window=tuple(payload["sampled_window"]) if payload.get("sampled_window") else None,
        rejection_reason=str(payload.get("rejection_reason") or ""),
        motion_correlation=payload.get("motion_correlation"),
        refinement_pending=bool(payload.get("refinement_pending")),
        processing_timing=payload.get("processing_timing"),
        object_activity=payload.get("object_activity"),
        depth_attribution=payload.get("depth_attribution"),
        cover_promoted=bool(payload.get("cover_promoted")),
        cover_promotion_reason=str(payload.get("cover_promotion_reason") or ""),
        refinement_event_id=(
            int(payload["refinement_event_id"])
            if payload.get("refinement_event_id") is not None
            else None
        ),
    )


@dataclass(frozen=True, slots=True)
class _RefinementJob:
    topic: str
    message: str
    event_at: datetime
    qualification: dict[str, Any]
    existing_event_id: int | None
    require_eligible_object: bool
    require_motion_correlation: bool
    callback: RefinementCallback | None
    completion_context: dict[str, Any] | None
    refined_outcome: MotionDecisionOutcome | None = None
    # When recorded evidence is predicted to exist. Claim and freshness are
    # measured from here, not from admission, so segment closure is not
    # charged against the job's age.
    evidence_ready_epoch: float | None = None

    def dedupe_key(self) -> str:
        # Once the fast path persists an incident, that canonical event—not the
        # route probe that happened to discover it—owns recorded refinement.
        # This keeps an earlier no-object attempt for the same route intent
        # from coalescing with or colliding against the event's cover job.
        if self.existing_event_id is not None:
            return f"event:{self.existing_event_id}"
        intent_id = str(self.qualification.get("detection_intent_id") or "").strip()
        if intent_id:
            occurrence = self.qualification.get("route_occurrence_id")
            if occurrence:
                return route_check_key(str(occurrence))
            return f"intent:{intent_id}"
        # Legacy/manual callers without a durable intent may still refine, but
        # a runtime-local episode sequence is never a safe durable identity.
        return f"time:{round(self.event_at.timestamp(), 3)}"

    def job_id(self, camera_id: str) -> str:
        return hashlib.sha256(
            f"{camera_id}\0{self.dedupe_key()}".encode("utf-8")
        ).hexdigest()

    def payload(self) -> dict[str, Any]:
        return {
            "topic": self.topic,
            "message": self.message,
            "event_at": self.event_at.isoformat(),
            "qualification": durable_json_copy(self.qualification),
            "existing_event_id": self.existing_event_id,
            "require_eligible_object": self.require_eligible_object,
            "require_motion_correlation": self.require_motion_correlation,
            "completion_context": durable_json_copy(self.completion_context or {}),
            "refined_outcome": (
                _outcome_payload(self.refined_outcome)
                if self.refined_outcome is not None
                else None
            ),
            **(
                {"evidence_ready_epoch": self.evidence_ready_epoch}
                if self.evidence_ready_epoch is not None
                else {}
            ),
        }

    @classmethod
    def from_payload(
        cls,
        payload: dict[str, Any],
        callback: RefinementCallback | None,
    ) -> "_RefinementJob":
        return cls(
            topic=str(payload.get("topic") or ""),
            message=str(payload.get("message") or ""),
            event_at=datetime.fromisoformat(str(payload["event_at"])),
            qualification=dict(payload.get("qualification") or {}),
            existing_event_id=(
                int(payload["existing_event_id"])
                if payload.get("existing_event_id") is not None else None
            ),
            require_eligible_object=bool(payload.get("require_eligible_object")),
            require_motion_correlation=bool(payload.get("require_motion_correlation")),
            callback=callback,
            completion_context=(dict(payload.get("completion_context") or {}) or None),
            refined_outcome=(
                _outcome_from_payload(dict(payload["refined_outcome"]))
                if isinstance(payload.get("refined_outcome"), dict)
                else None
            ),
            evidence_ready_epoch=(
                float(payload["evidence_ready_epoch"])
                if payload.get("evidence_ready_epoch") is not None
                else None
            ),
        )


class MotionIncidentService:
    """Persists a qualified incident and owns its durable recorded refinement.

    Detection and persistence remain the decision processor's responsibility.
    """

    def __init__(
        self,
        *,
        camera_id: str,
        decision_processor: MotionDecisionProcessor,
        refinement_store: DetectionJobStore,
        evidence_ready_at: Callable[[datetime, dict[str, Any]], float | None] | None = None,
        scene_evidence_ready: Callable[[float, float, float], bool] | None = None,
        sampled_look_current: Callable[[datetime, dict[str, Any], object], bool] | None = None,
        best_cover_pass: Callable[[Callable[[], bool]], bool] | None = None,
    ) -> None:
        self.best_cover_pass = best_cover_pass
        self.camera_id = camera_id
        self.decision_processor = decision_processor
        self.evidence_ready_at = evidence_ready_at
        self.scene_evidence_ready = scene_evidence_ready
        self._next_scene_probe = 0.0
        self._confirmation: threading.Thread | None = None
        self._cancel_confirmation_wait = threading.Event()
        self._confirmation_exit = threading.Event()
        self._confirmation_claiming = False
        self._ready_window: _SceneReadiness | None = None
        self._next_confirmation_start = 0.0
        self._last_confirmation_failure_log = float("-inf")
        self.sampled_look_current = sampled_look_current
        self.refinement_store = refinement_store
        self._status_lock = threading.Lock()
        self._refinement_queue: queue.Queue[bool] = queue.Queue(maxsize=1)
        self._lease_owner = uuid.uuid4().hex
        self._security_work_pending = threading.Event()
        self._refinement_callbacks: dict[str, RefinementCallback] = {}
        self._refinement_progress: dict[str, _RefinementJob] = {}
        self._refinement_completion_handler: RefinementCompletionHandler | None = None
        self._refinement_thread: threading.Thread | None = None
        self._refinement_stop: threading.Event | None = None
        self._active_refinement: dict[str, Any] | None = None
        self._refinement_accepting = False
        self._drain_deadline: float | None = None
        self._last_drain: tuple[float, float] | None = None
        self._refinements_queued = 0
        self._refinements_completed = 0
        self._refinements_coalesced = 0
        self._refinements_resumed = 0
        self._pending_scene_discovery: datetime | None = None
        self._scene_discovery_counts = {
            "offered": 0, "superseded": 0, "stale": 0, "completed": 0, "failed": 0,
        }
        self._last_scene_discovery_failure_log = float("-inf")
        self._last_recovery_hint_failure_log = float("-inf")
        self._refinement_failures = 0
        self._refinement_timeouts = 0
        self._last_refinement_failure: dict[str, Any] | None = None
        self._refinement_callback_failures = 0
        self._last_refinement_callback_failure: dict[str, Any] | None = None
        self._timing_samples = 0
        self._timing_totals_ms: dict[str, float] = {}
        self._timing_counts: dict[str, int] = {}
        self._last_timing_ms: dict[str, float] = {}
        self._live_workflow_samples = RollingLatencySamples()
        self._refine_workflow_samples = RollingLatencySamples()
        self._worker_stage_samples = {
            stage: RollingLatencySamples() for stage in REFINEMENT_WORKER_STAGES
        }

    def status(self) -> dict[str, Any]:
        durable = self.refinement_store.detection_job_status(self.camera_id)
        lock_status = getattr(self.refinement_store, "lock_wait_status", None)
        lock_wait = lock_status() if callable(lock_status) else None
        with self._status_lock:
            return {
                "refinements_queued": self._refinements_queued,
                "refinements_completed": self._refinements_completed,
                "refinements_coalesced": self._refinements_coalesced,
                "refinements_resumed": self._refinements_resumed,
                "worker_stage_ms": {
                    stage: samples.snapshot()
                    for stage, samples in self._worker_stage_samples.items()
                },
                "store_lock_wait": lock_wait,
                "scene_discovery": {
                    **self._scene_discovery_counts,
                    "pending": self._pending_scene_discovery is not None,
                },
                "refinement_failures": self._refinement_failures,
                "refinement_timeouts": self._refinement_timeouts,
                "last_refinement_failure": (
                    dict(self._last_refinement_failure)
                    if self._last_refinement_failure is not None
                    else None
                ),
                "refinement_callback_failures": self._refinement_callback_failures,
                "last_refinement_callback_failure": (
                    dict(self._last_refinement_callback_failure)
                    if self._last_refinement_callback_failure is not None
                    else None
                ),
                "refinement_queue_depth": int(durable.get("queued", 0)),
                "refinement_pending_episodes": int(durable.get("queued", 0))
                + int(durable.get("running", 0)),
                "refinement_durable": True,
                "refinement_jobs": durable,
                "oldest_refinement_age_ms": float(durable.get("oldest_age_ms", 0.0)),
                "refinement_worker_alive": bool(
                    self._refinement_thread and self._refinement_thread.is_alive()
                ),
                "object_detection_timing": {
                    "samples": self._timing_samples,
                    "last_ms": dict(self._last_timing_ms),
                    "average_ms": {
                        key: round(value / max(1, self._timing_counts.get(key, 0)), 3)
                        for key, value in self._timing_totals_ms.items()
                    },
                    "live_workflow_ms_p95": self._live_workflow_samples.percentile(95),
                    "refine_workflow_ms_p95": self._refine_workflow_samples.percentile(95),
                    "refinement_timeouts": self._refinement_timeouts,
                    "oldest_refinement_age_ms": float(
                        durable.get("oldest_age_ms", 0.0)
                    ),
                },
                "object_activity_attribution": self.decision_processor.activity_status(),
            }

    def set_refinement_completion_handler(
        self,
        handler: RefinementCompletionHandler | None,
    ) -> None:
        """Register finalization that can be rebuilt from a durable payload."""
        with self._status_lock:
            self._refinement_completion_handler = handler

    def start(self, stop_event: threading.Event) -> None:
        with self._status_lock:
            if self._refinement_thread is not None and self._refinement_thread.is_alive():
                return
            self._refinement_stop = stop_event
            self._refinement_accepting = not stop_event.is_set() and self._drain_deadline is None
            thread = threading.Thread(
                target=self._run_refinements,
                name=f"motion-refine-{self.camera_id}",
                daemon=False,
            )
            self._refinement_thread = thread
        try:
            thread.start()
        except Exception:
            with self._status_lock:
                if self._refinement_thread is thread:
                    self._refinement_thread = None
                    self._refinement_stop = None
                    self._refinement_accepting = False
                    self._drain_deadline = None
            raise

    def start_drain(self, cutoff_epoch: float, seconds: float = DETECTION_DRAIN_MAX_SECONDS) -> bool:
        """Finish durable work for footage recorded before detection turned off.

        Nothing new is admitted. Recorded refinement, verification and cover
        work continue until they are done or the bound expires; the remainder
        is then closed out. ``cutoff_epoch`` identifies the detection stop.
        """
        with self._status_lock:
            if self._refinement_thread is not None and self._refinement_thread.is_alive():
                return False
            self._pending_scene_discovery = None
            cutoff = float(cutoff_epoch)
            deadline = time.monotonic() + max(0.0, float(seconds))
            # Retrying the same OFF after a failed enable must not renew
            # the time budget when the recorded worker changes hands.
            if self._last_drain is not None and self._last_drain[0] == cutoff:
                deadline = min(deadline, self._last_drain[1])
            self._drain_deadline = deadline
            self._last_drain = (cutoff, deadline)
        LOGGER.info("finishing pending detection work for %s after detection turned off", self.camera_id)
        self.start(threading.Event())
        return True

    def stop_drain(self, timeout: float) -> bool:
        """Yield to a fresh detection generation; durable work stays queued."""
        with self._status_lock:
            draining = self._drain_deadline is not None
        if not draining:
            return True
        self.request_stop()
        return self.wait_stopped(timeout)

    def request_stop(self) -> None:
        # Close admission before publishing the sentinel.
        with self._status_lock:
            self._refinement_accepting = False
            self._security_work_pending.set()
            # A drain owns its stop event; the motion runtime does not set it.
            if self._drain_deadline is not None and self._refinement_stop is not None:
                self._refinement_stop.set()
        try:
            self._refinement_queue.put_nowait(True)
        except queue.Full:
            pass

    def _recovery_wait_seconds(self, drain_deadline: float | None) -> float:
        timeout = REFINEMENT_RECOVERY_POLL_SECONDS
        next_due = getattr(self.refinement_store, "next_camera_work_delay_seconds", None)
        if callable(next_due):
            try:
                if self.scene_evidence_ready is not None and drain_deadline is None and self._confirmation is None:
                    # An unrelated wake during the cooldown must not restart it.
                    remaining = self._next_scene_probe - time.monotonic()
                    delay = next_due(
                        self.camera_id, scene_probe_seconds=remaining if remaining > 0 else SCENE_PROBE_INTERVAL_SECONDS,
                    )
                else:
                    delay = next_due(self.camera_id)
                if delay is not None and math.isfinite(float(delay)):
                    timeout = min(timeout, max(0.05, float(delay)))
            except Exception:
                now = time.monotonic()
                if now - self._last_recovery_hint_failure_log >= 60.0:
                    self._last_recovery_hint_failure_log = now
                    LOGGER.exception("durable-work deadline lookup failed for %s", self.camera_id)
        if drain_deadline is not None:
            timeout = min(timeout, max(0.05, drain_deadline - time.monotonic()))
        return timeout

    def _set_refinement_stage(self, stage: str) -> None:
        with self._status_lock:
            if self._active_refinement is not None:
                self._active_refinement["stage"] = stage

    def wait_stopped(self, timeout: float) -> bool:
        thread = self._refinement_thread
        if thread is None:
            return True
        # request_stop() may have published its wake just before the shared
        # runtime stop event was set. Wake once more at the join boundary so
        # the worker observes that event instead of sleeping for the recovery
        # polling interval.
        try:
            self._refinement_queue.put_nowait(True)
        except queue.Full:
            pass
        thread.join(max(0.0, timeout))
        if thread.is_alive():
            with self._status_lock:
                active = dict(self._active_refinement or {})
            started = active.pop("started_monotonic", time.monotonic())
            LOGGER.error(
                "refinement shutdown timeout camera=%s job=%s stage=%s elapsed_seconds=%.3f",
                self.camera_id, active.get("job_id", "unknown"),
                active.get("stage", "idle"), time.monotonic() - started,
            )
            return False
        with self._status_lock:
            self._refinement_thread = None
            self._refinement_stop = None
            self._refinement_accepting = False
            self._drain_deadline = None
        self._clear_refinements()
        return True

    def running(self) -> bool:
        return bool(self._refinement_thread and self._refinement_thread.is_alive())

    def discard_queued_work(self, reason: str = "camera_disabled") -> int:
        """Drop unstarted inference that a drain could not finish in time."""
        with self._status_lock:
            self._pending_scene_discovery = None
        cancel = getattr(self.refinement_store, "cancel_queued_detection_jobs", None)
        if not callable(cancel):
            return 0
        cancelled = int(cancel(self.camera_id, reason=reason))
        self._forget_terminal_refinements()
        if cancelled:
            LOGGER.info(
                "discarded %d queued detection job(s) for %s: %s",
                cancelled, self.camera_id, reason,
            )
        return cancelled

    def offer_scene_discovery(self, event_at: datetime) -> str:
        """Hold one whole-scene sample for the worker's idle time.

        Discovery is opportunistic: only the newest offer is kept, it is never
        persisted, and every durable job runs first.
        """
        with self._status_lock:
            self._scene_discovery_counts["offered"] += 1
            admission = "queued"
            if self._pending_scene_discovery is not None:
                self._scene_discovery_counts["superseded"] += 1
                admission = "superseded"
            self._pending_scene_discovery = event_at
            wake = self._refinement_accepting
        if wake:
            try:
                self._refinement_queue.put_nowait(True)
            except queue.Full:
                pass
        return admission

    def _run_scene_discovery(self) -> bool:
        if self._security_work_pending.is_set():
            return False
        with self._status_lock:
            event_at = self._pending_scene_discovery
            self._pending_scene_discovery = None
        if event_at is None:
            return False
        if time.time() - event_at.timestamp() > SCENE_DISCOVERY_MAX_AGE_SECONDS:
            with self._status_lock:
                self._scene_discovery_counts["stale"] += 1
            return True
        qualification = {
            "scene_discovery": True,
            "trigger_source": "scene_discovery",
            "detection_intent_id": f"scene:{self.camera_id}:{event_at.timestamp():.6f}",
        }
        try:
            with cancellable_evidence_work(
                lambda: bool(self._refinement_stop and self._refinement_stop.is_set()),
                source="scene_discovery",
            ):
                outcome = self.decision_processor.refine(
                    "scene/discovery", "Scene observation", event_at, qualification,
                    existing_event_id=None, require_eligible_object=False,
                    require_motion_correlation=False,
                )
        except EvidenceWorkPreempted:
            return True
        except Exception:
            with self._status_lock:
                self._scene_discovery_counts["failed"] += 1
            now = time.monotonic()
            if now - self._last_scene_discovery_failure_log >= 60.0:
                self._last_scene_discovery_failure_log = now
                LOGGER.exception("scene discovery failed for %s", self.camera_id)
            return True
        self._record_timing(outcome, kind="refine")
        with self._status_lock:
            self._scene_discovery_counts["completed"] += 1
        return True

    def process(
        self,
        topic: str,
        message: str,
        event_at: datetime,
        qualification: dict[str, Any],
        *,
        require_eligible_object: bool = False,
        require_motion_correlation: bool = False,
        refinement_callback: RefinementCallback | None = None,
        refinement_completion_context: dict[str, Any] | None = None,
    ) -> MotionDecisionOutcome:
        outcome = self.decision_processor.handle(
            topic,
            message,
            event_at,
            qualification,
            require_eligible_object=require_eligible_object,
            require_motion_correlation=require_motion_correlation,
        )
        self._record_timing(outcome, kind="live")
        if (
            outcome.refinement_pending
            and qualification.get("live_probe")
            and outcome.event_id is None
        ):
            # Bounded live probes buy coverage of an unresolved episode; a
            # miss must not add recorded work to the shared refinement queue.
            outcome = replace(outcome, refinement_pending=False)
        if outcome.refinement_pending:
            if refinement_completion_context and "result" in refinement_completion_context:
                # A fast worker can complete before the live audit lands.
                # Carry the original observation through that race and restart.
                refinement_completion_context = {
                    **refinement_completion_context,
                    "live_object_detected": outcome.object_detected,
                    "live_snapshot_path": outcome.snapshot_path,
                    "live_event_id": outcome.event_id,
                }
            self._queue_refinement(
                _RefinementJob(
                    topic=topic,
                    message=message,
                    event_at=event_at,
                    qualification=_compact_refinement_qualification(qualification),
                    existing_event_id=(
                        outcome.refinement_event_id
                        if outcome.refinement_event_id is not None
                        else outcome.event_id
                    ),
                    require_eligible_object=require_eligible_object,
                    require_motion_correlation=require_motion_correlation,
                    callback=refinement_callback,
                    completion_context=refinement_completion_context,
                )
            )
        return outcome

    def _queue_refinement(self, job: _RefinementJob) -> str:
        if self.evidence_ready_at is not None and job.evidence_ready_epoch is None:
            try:
                ready = self.evidence_ready_at(job.event_at, job.qualification)
            except Exception:
                LOGGER.debug("evidence readiness unavailable for %s", self.camera_id, exc_info=True)
                ready = None
            if ready is not None and math.isfinite(ready):
                job = replace(job, evidence_ready_epoch=float(ready))
        with self._status_lock:
            stop = self._refinement_stop
            worker_available = bool(
                self._refinement_accepting
                and stop is not None
                and not stop.is_set()
                and self._refinement_thread is not None
                and self._refinement_thread.is_alive()
            )
            job_id = job.job_id(self.camera_id)
            admission = self.refinement_store.enqueue_detection_job(
                job_id=job_id,
                camera_id=self.camera_id,
                dedupe_key=job.dedupe_key(),
                payload=job.payload(),
                **(
                    {"available_at": job.evidence_ready_epoch}
                    if job.evidence_ready_epoch is not None
                    else {}
                ),
            )
            if admission == "coalesced":
                self._refinements_coalesced += 1
                return admission
            # Wake the worker to recompute its sleep on every admission, but
            # only preempt running work when the new job can actually run.
            # _priority_check also polls for jobs becoming due without a wake.
            if job.evidence_ready_epoch is None or job.evidence_ready_epoch <= time.time():
                self._security_work_pending.set()
            if job.callback is not None:
                self._refinement_callbacks[job_id] = job.callback
            self._refinements_queued += 1
        if worker_available:
            try:
                self._refinement_queue.put_nowait(True)
            except queue.Full:
                pass
        return "queued"

    def _run_refinements(self) -> None:
        """Recover ledger I/O without starting a second consumer or losing leases."""
        last_log: float | None = None
        try:
            while (stop := self._refinement_stop) is not None and not stop.is_set():
                try:
                    self._run_refinements_until_error()
                    return
                except Exception as error:
                    retryable = self._retryable_store_error(error)
                    with self._status_lock:
                        self._refinement_failures += 1
                        self._last_refinement_failure = {
                            "timestamp": datetime.now(timezone.utc).isoformat(),
                            "error": redact_secret_text(error)[:500],
                            "error_type": type(error).__name__,
                        }
                    now = time.monotonic()
                    if not retryable or last_log is None or now - last_log >= 60.0:
                        last_log = now
                        LOGGER.exception(
                            "motion refinement worker %s for %s",
                            "retrying ledger I/O" if retryable else "stopped after unexpected failure",
                            self.camera_id,
                        )
                    if not retryable or stop.wait(REFINEMENT_STORE_RETRY_SECONDS):
                        return
        finally:
            with self._status_lock:
                self._refinement_accepting = False
                self._drain_deadline = None

    def _drain_finished(self) -> bool:
        """End a drain once its work is done or its bound has passed."""
        with self._status_lock:
            deadline = self._drain_deadline
        if deadline is None:
            return False
        if time.monotonic() < deadline:
            # The worker has tried every due queue. Future confirmations
            # and required covers also own a turn within this drain.
            if self.refinement_store.next_camera_work_delay_seconds(self.camera_id) is not None:
                return False
            LOGGER.info("finished pending detection work for %s", self.camera_id)
            return True
        detections = self.discard_queued_work("camera_disabled")
        close_evidence = getattr(self.refinement_store, "close_camera_evidence", None)
        evidence = close_evidence(self.camera_id, reason="camera_disabled") if callable(close_evidence) else 0
        LOGGER.warning(
            "closed out %d detection job(s) and %d evidence job(s) for %s; "
            "detection was off longer than the drain limit",
            detections, evidence, self.camera_id,
        )
        return True

    @staticmethod
    def _retryable_store_error(error: Exception) -> bool:
        if isinstance(error, sqlite3.OperationalError):
            code = getattr(error, "sqlite_errorcode", 0) & 0xFF
            return code in {
                sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_IOERR,
                sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_FULL, sqlite3.SQLITE_PROTOCOL,
            } or (not code and str(error).lower() in {
                "database is locked", "database table is locked", "disk i/o error",
                "unable to open database file", "database or disk is full",
            })
        return isinstance(error, OSError) and error.errno in {
            errno.EAGAIN, errno.EINTR, errno.EIO, errno.ENOSPC,
            errno.ESTALE, errno.ETIMEDOUT,
        }

    def _finish_failed_speech_looks(self) -> None:
        finish = getattr(self.refinement_store, "finish_failed_speech_looks", None)
        if callable(finish):
            finish(self.camera_id)

    def _forget_terminal_refinements(self) -> None:
        with self._status_lock:
            local_ids = set(self._refinement_callbacks) | set(self._refinement_progress)
        if not local_ids:
            return
        pending = self.refinement_store.pending_detection_job_ids(self.camera_id)
        with self._status_lock:
            for job_id in local_ids:
                if job_id not in pending:
                    self._refinement_callbacks.pop(job_id, None)
                    self._refinement_progress.pop(job_id, None)

    def _lease_heartbeat(self, renew: Callable[..., Any] | None, *args: Any, **owner: Any) -> Callable[[], None]:
        """Renew a claim from the cancellation checks its own work already makes.

        Decoding and waiting for inference can outlast one lease on a busy
        system. Without renewal the finished evidence was refused at commit.
        """
        due = time.monotonic() + LEASE_RENEWAL_SECONDS

        def beat() -> None:
            nonlocal due
            now = time.monotonic()
            if callable(renew) and now >= due:
                due = now + LEASE_RENEWAL_SECONDS
                if renew(*args, **owner) is False:
                    raise EvidenceWorkPreempted("evidence lease expired or superseded")

        return beat

    def _refinement_stopped(self) -> bool:
        return bool(self._refinement_stop and self._refinement_stop.is_set())

    def _yield_to_security(self) -> bool:
        return self._security_work_pending.is_set() or self._refinement_stopped()

    def _priority_check(self, beat: Callable[[], None] | None = None) -> Callable[[], bool]:
        next_priority_check = 0.0

        def preempted() -> bool:
            nonlocal next_priority_check
            if beat is not None:
                beat()
            if self._yield_to_security():
                return True
            # A durable retry can become due without a new in-memory enqueue.
            # Bound the read frequency while decoding/awaiting capacity.
            now = time.monotonic()
            if now >= next_priority_check:
                next_priority_check = now + 0.25
                due = getattr(self.refinement_store, "has_due_detection_job", None)
                if callable(due) and due(self.camera_id):
                    self._security_work_pending.set()
                    return True
            return False

        return preempted

    def _scene_ready(self, captured: float, start: float, end: float, *, priority_only: bool = False) -> bool:
        if self._refinement_stop and self._refinement_stop.is_set():
            return False
        self._next_scene_probe = time.monotonic() + SCENE_PROBE_INTERVAL_SECONDS
        try:
            if self.scene_evidence_ready is None or self.scene_evidence_ready(captured, start, end) is not True:
                return False
            if priority_only:
                return not (self._refinement_stop and self._refinement_stop.is_set())
            preempted = self._priority_check()
            return not preempted()
        except Exception:
            LOGGER.debug("scene readiness unavailable for %s", self.camera_id, exc_info=True)
            return False

    def _may_probe_scene(self) -> bool:
        return (self.scene_evidence_ready is not None and self._drain_deadline is None
                and time.monotonic() >= self._next_scene_probe)

    def _claim_scene_candidate(
        self, *, priority_only: bool, before_claim: Callable[[], bool] | None = None,
        probe: Callable[[float, float, float], bool] | None = None,
    ):
        """Verify a retained acquisition without inventing an event to own work."""
        claim = getattr(self.refinement_store, "claim_scene_candidate", None)
        if not callable(claim) or (not priority_only and self._security_work_pending.is_set()):
            return None
        return claim(self.camera_id, lease_owner=self._lease_owner, early_ready=probe, priority_only=priority_only,
                     **({"before_claim": before_claim} if before_claim is not None else {}))

    def _take_scene_readiness(self) -> _SceneReadiness | None:
        # The idle worker and its parallel helper consume the same hint.
        # The ledger checks eligibility and generation again under the writer.
        with self._status_lock:
            hint, self._ready_window = self._ready_window, None
        return hint

    def _run_scene_candidate(self, *, priority_only: bool = False, allow_probe: bool = True) -> bool:
        # A one-shot caller may check readiness directly. The continuous
        # worker only consumes hints so it can service newly arriving jobs.
        hint = None if allow_probe else self._take_scene_readiness()
        probe = None
        if allow_probe:
            probe = partial(self._scene_ready, priority_only=priority_only) if self._may_probe_scene() else None
        elif hint is not None and hint.window is not None:
            def probe(*requested):
                return hint.matches(requested) and not self._priority_check()()

        job = self._claim_scene_candidate(priority_only=priority_only, probe=probe)
        if job is None:
            if hint is not None and self._security_work_pending.is_set():
                # Admission preempted the idle claim. Let the busy helper
                # try the same window with its original expiry.
                with self._status_lock:
                    self._ready_window = hint
            return False
        return self._verify_scene_candidate(job, priority_only=priority_only)

    def _verify_scene_candidate(self, job: dict, *, priority_only: bool) -> bool:
        # A potential first alert uses the bounded incident-refinement GPU pool.
        # Background follow-ups and drain work must still yield to live alerts.
        first = (self._drain_deadline is None and not job["decision_id"]
                 and job["attempts"] <= SCENE_PRIORITY_ATTEMPTS)
        owner = {"lease_owner": self._lease_owner, "lease_token": job["lease_token"]}
        beat = self._lease_heartbeat(getattr(self.refinement_store, "renew_scene_candidate", None), job["id"], **owner)

        def defer(reason: str, *, resume_at: float | None = None, sampling: str = "") -> None:
            # The job row retains only its most recent reason. Keep a scoped
            # record of each failed claim, including those without a decision.
            LOGGER.info(
                "scene verification deferred camera=%s candidate=%s generation=%s attempt=%s "
                "early=%s index_only=%s reason=%s sampling=%s",
                self.camera_id, job["id"], job["lease_generation"], job["attempts"],
                bool(job.get("early")), resume_at is not None, reason, sampling or "-",
            )
            # Speculation preserves the original due time. An unchanged gap
            # keeps its scheduled index check even if processing took time.
            retry_at = job["available_at_epoch"] if job.get("early") else resume_at
            self.refinement_store.defer_scene_candidate(job["id"], reason=reason, **owner, retry_at_epoch=retry_at)

        try:
            if priority_only and self._refinement_stopped():
                raise EvidenceWorkPreempted()
            seed = self.refinement_store.scene_sample(job["seed_sample_ids"][0])
            if seed is None:
                raise LookupError("candidate acquisition unavailable")
            qualification = {
                "scene_confirmation": True, "trigger_source": "scene_confirmation",
                "scene_candidate_id": job["id"], "scene_candidate_lease_owner": self._lease_owner,
                "scene_candidate_lease_token": job["lease_token"],
                "scene_seed_sample_ids": job["seed_sample_ids"],
                "scene_deadline_epoch": job["deadline_epoch"], "scene_retry_reason": job.get("reason", ""),
                "scene_confirmation_window": {"start_epoch": job["start_epoch"], "end_epoch": job["end_epoch"]},
                "detection_intent_id": "scene-confirmation:" + job["id"] + ":" + str(job["lease_generation"]),
            }
            if job.get("early"):
                qualification["early_scene_confirmation"] = True
            event_at = datetime.fromtimestamp(seed["captured_epoch"], timezone.utc)
            admitted = self.refinement_store.scene_candidate_admission(job["id"], job["lease_generation"])
            if admitted:
                self.decision_processor.recover_recorded_activity(admitted, qualification["detection_intent_id"])
                outcome = MotionDecisionOutcome(
                    event_id=admitted["id"],
                    snapshot_path="",
                    object_detected=True,
                    scene_activity_decision_id=admitted["decision_id"],
                )
            else:
                yield_early = job.get("early") and not priority_only
                with cancellable_evidence_work(
                    self._yield_to_security if yield_early else self._refinement_stopped,
                    poll=self._priority_check(beat) if yield_early else beat,
                    optional=not first, source="scene_confirmation", admission_wait=0.65 if first else None,
                ):
                    outcome = self.decision_processor.refine(
                        "scene/confirmation", "Verification of observed activity", event_at,
                        qualification, existing_event_id=None,
                        require_eligible_object=False, require_motion_correlation=False,
                    )
            decision_id = outcome.scene_activity_decision_id
            if not decision_id and outcome.refinement_resume_at is not None and job.get("reason") in (
                SamplingFailure.BEFORE_START, SamplingFailure.GAP,
            ):
                defer(job["reason"], resume_at=outcome.refinement_resume_at)
                return True
            if not decision_id and job.get("early") and outcome.retry_recording:
                defer(outcome.rejection_reason or "verification_incomplete")
                return True
            if not decision_id:
                raise RuntimeError("verification did not persist an activity decision")
            decision = self.refinement_store.scene_activity_decision(decision_id)
            if decision["verdict"] in {"pending", "incomplete"}:
                reason = outcome.rejection_reason
                gap = reason in (SamplingFailure.BEFORE_START, SamplingFailure.GAP)
                defer(reason if gap else decision["reason"], sampling=reason if reason in tuple(SamplingFailure) else "")
            else:
                self.refinement_store.finish_scene_candidate(job["id"], decision_id=decision_id, **owner)
            self._record_timing(outcome, kind="refine")
        except EvidenceWorkPreempted:
            defer("verification_preempted")
        except SceneCandidateLeaseLost:
            # The claim that replaced this one, or the deadline, settles the job.
            LOGGER.info("scene verification for %s candidate %s ended after its deadline or a newer claim",
                        self.camera_id, job["id"])
        except Exception as error:
            defer("verification_failed:" + type(error).__name__)
            LOGGER.exception("scene verification failed for %s candidate %s", self.camera_id, job["id"])
        return True

    def _run_cover_requirement(self) -> bool:
        claim = getattr(self.refinement_store, "claim_cover_requirement", None)
        if not callable(claim):
            return False
        if self._security_work_pending.is_set():
            return False
        requirement = claim(self.camera_id, lease_owner=self._lease_owner)
        if requirement is None:
            return False
        event_id = int(requirement["event_id"])
        reason = "cover_attempt_failed"
        beat = self._lease_heartbeat(
            getattr(self.refinement_store, "renew_cover_requirement", None), event_id, lease_owner=self._lease_owner)

        preempted = self._priority_check(beat)
        try:
            payload = requirement["payload"]
            qualification = copy.deepcopy(payload.get("qualification") or {})
            qualification["cover_only"] = True
            qualification["cover_requirement_lease_owner"] = self._lease_owner
            qualification["evidence_sampling"] = {
                "minimum_last_offset_seconds": min(12.0, 4.0 * int(requirement["attempts"])),
                "timeout_seconds": max(0.1, min(20.0, float(requirement["deadline_epoch"]) - time.time())),
            }
            with cancellable_evidence_work(self._yield_to_security, poll=preempted, source="cover_retry"):
                outcome = self.decision_processor.refine(
                    str(payload.get("topic") or ""),
                    str(payload.get("message") or ""),
                    datetime.fromisoformat(payload["event_at"]),
                    qualification,
                    existing_event_id=event_id,
                    require_eligible_object=True,
                    require_motion_correlation=True,
                )
            reason = outcome.cover_promotion_reason or outcome.rejection_reason or "cover_not_satisfied"
        except EvidenceWorkPreempted:
            self.refinement_store.defer_cover_requirement(
                event_id, lease_owner=self._lease_owner, reason="security_work_preempted",
            )
            return True
        except Exception as error:
            reason = f"cover_attempt_failed:{type(error).__name__}"
            LOGGER.exception("cover recovery failed for %s event %d", self.camera_id, event_id)
        self.refinement_store.finish_cover_attempt(
            event_id, lease_owner=self._lease_owner, reason=reason,
        )
        return True

    def _run_best_cover(self) -> bool:
        """Lowest-priority presentation work: one whole-episode cover job."""
        run = self.best_cover_pass
        if run is None or self._security_work_pending.is_set():
            return False
        preempted = self._priority_check()
        try:
            with cancellable_evidence_work(self._yield_to_security, poll=preempted, source="best_cover"):
                return bool(run(preempted))
        except EvidenceWorkPreempted:
            # The pass defers its own lease; a preemption outside it holds none.
            return True

    def _confirmation_error(self, error: Exception) -> None:
        with self._status_lock:
            self._refinement_failures += 1
            self._last_refinement_failure = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "error": redact_secret_text(error)[:500],
                "error_type": type(error).__name__,
            }
        now = time.monotonic()
        self._next_confirmation_start = now + SCENE_PROBE_INTERVAL_SECONDS
        if now - self._last_confirmation_failure_log >= 60:
            self._last_confirmation_failure_log = now
            LOGGER.exception("parallel scene confirmation failed for %s", self.camera_id)

    def _confirmation_pending(self) -> bool:
        pending = getattr(self.refinement_store, "has_priority_scene_candidate", None)
        if not callable(pending) or time.monotonic() < self._next_confirmation_start:
            return False
        try:
            return pending(self.camera_id, allow_early=self._may_probe_scene())
        except Exception as error:
            self._confirmation_error(error)
            return False

    def _confirmation_cancelled(self) -> bool:
        return self._cancel_confirmation_wait.is_set() or bool(
            self._refinement_stop and self._refinement_stop.is_set()
        )

    @database_polling_session()
    def _try_confirmation(self, inherited: _SceneReadiness | None) -> _SceneReadiness | None:
        """Hand back unclaimed work when eligibility outlives a change of owner."""
        def probe(*window):
            nonlocal probed, hint
            if inherited is not None and inherited.matches(window):
                hint = inherited
                return True
            if not self._may_probe_scene():
                return False
            probed = True
            if self._scene_ready(*window, priority_only=True):
                hint = _SceneReadiness(window, time.monotonic() + SCENE_PROBE_INTERVAL_SECONDS)
                return True
            return False

        def claim_turn() -> bool:
            nonlocal hint
            # The store requests a turn both for successful early probes
            # and for checks whose scheduled time has passed. Transfer
            # the latter as a wakeup only. The ledger still decides eligibility.
            if hint is None:
                hint = _SceneReadiness()
            if self._confirmation_cancelled() or not reserve():
                return False
            # Serialize handoff with the ordinary worker becoming idle.
            # No service lock is held during a probe, wait or transaction.
            with self._status_lock:
                self._confirmation_claiming = not self._confirmation_cancelled()
                return self._confirmation_claiming

        with _confirmation_turn(self._confirmation_cancelled) as reserve:
            while not self._confirmation_exit.is_set():
                probed, hint = False, None
                job = self._claim_scene_candidate(
                    priority_only=True, before_claim=claim_turn,
                    probe=probe if inherited is not None or self._may_probe_scene() else None,
                )
                if job is not None:
                    started = time.monotonic()
                    self._verify_scene_candidate(job, priority_only=True)
                    self._record_worker_stage("verification", started)
                    return None
                if hint is not None:
                    return None if self._confirmation_claiming else hint
                # Reuse this helper only while a fresh window is waiting
                # on storage. Every pass rechecks the durable queue.
                if not probed or self._confirmation_exit.wait(SCENE_PROBE_INTERVAL_SECONDS):
                    return None
        return None

    def _confirm_alongside_refinement(self) -> None:
        try:
            hint = self._take_scene_readiness()
            while not self._confirmation_exit.is_set():
                hint = self._try_confirmation(hint)
                if hint is None:
                    return
                with self._status_lock:
                    if self._confirmation_cancelled():
                        # Publish and retire atomically with the owner's
                        # transition to busy. It can now collect this hint.
                        self._ready_window = hint
                        self._confirmation_exit.set()
                        return
                # We became busy while declining a turn. Revalidate the
                # original hint and queue again behind other ready cameras.
        except Exception as error:
            self._confirmation_error(error)
        finally:
            # Mark the helper retired before waking its owner. Otherwise a
            # fast wake can see a still-live helper and skip the next probe.
            self._confirmation_exit.set()
            try:
                self._refinement_queue.put_nowait(True)
            except queue.Full:
                pass

    def _start_confirmation(self, *, parallel: bool = True) -> None:
        # The worker owns at most one helper. Only a busy camera authorizes
        # a parallel claim. An idle camera needs just the readiness result.
        self._confirmation_exit.clear()
        self._confirmation_claiming = False
        if parallel:
            self._cancel_confirmation_wait.clear()
        else:
            self._cancel_confirmation_wait.set()
        try:
            task = threading.Thread(target=self._confirm_alongside_refinement,
                                    name=f"confirm-{self.camera_id}", daemon=False)
            task.start()
            self._confirmation = task
        except Exception as error:
            self._confirmation_error(error)

    def _reap_confirmation(self) -> None:
        if self._confirmation is not None and self._confirmation_exit.is_set():
            self._confirmation.join()
            self._confirmation = None

    def _allow_parallel_confirmation(self, pending: bool) -> None:
        # An idle probe may have completed while leasing ordinary work.
        # Either this worker sees the hint, or the helper sees permission.
        with self._status_lock:
            self._cancel_confirmation_wait.clear()
            ready = self._ready_window is not None
        self._reap_confirmation()
        if self._confirmation is None and (pending or ready) and time.monotonic() >= self._next_confirmation_start:
            self._start_confirmation()

    def _run_refinements_until_error(self) -> None:
        try:
            self._refinement_loop()
        finally:
            # Never retire or reuse the camera generation while a child still
            # owns the detector, its lease or a pending event transaction.
            if self._confirmation is not None:
                self._cancel_confirmation_wait.set()
                self._confirmation_exit.set()
                self._confirmation.join()
                self._confirmation = None
            self._ready_window = None

    @database_polling_session()
    def _refinement_loop(self) -> None:
        last_prune = 0.0
        last_stale_expiry = 0.0
        while True:
            stop = self._refinement_stop
            if stop is None or stop.is_set():
                return
            with self._status_lock:
                drain_deadline = self._drain_deadline
            draining = drain_deadline is not None
            if drain_deadline is not None and time.monotonic() >= drain_deadline:
                self._drain_finished()
                return
            prune = getattr(self.refinement_store, "prune_detection_jobs", None)
            now = time.monotonic()
            if callable(prune) and now - last_prune >= 60.0:
                last_prune = now
                try:
                    prune()
                except Exception:
                    LOGGER.exception(
                        "terminal detection-job pruning failed for %s",
                        self.camera_id,
                    )
            if now - last_stale_expiry >= REFINEMENT_STALE_EXPIRY_INTERVAL_SECONDS:
                last_stale_expiry = now
                expire_stale = getattr(
                    self.refinement_store,
                    "expire_stale_detection_jobs",
                    None,
                )
                if callable(expire_stale):
                    try:
                        expired = int(expire_stale(
                            self.camera_id,
                            maximum_age_seconds=REFINEMENT_MAX_QUEUE_AGE_SECONDS,
                            event_maximum_age_seconds=(
                                REFINEMENT_EVENT_MAX_QUEUE_AGE_SECONDS
                            ),
                        ))
                        self._forget_terminal_refinements()
                        if expired:
                            LOGGER.info(
                                "expired %d stale motion refinement job(s) for %s",
                                expired,
                                self.camera_id,
                            )
                    except Exception:
                        LOGGER.exception(
                            "stale motion refinement expiration failed for %s",
                            self.camera_id,
                        )
                # Also recover terminal exceptions and failures persisted by a
                # previous runtime. Main-DB failures leave the job unacknowledged.
                self._finish_failed_speech_looks()
            # Clear before inspecting the durable queue. Admission after this
            # point sets the token, including the race between claim and cover.
            with self._status_lock:
                self._security_work_pending.clear()
            self._reap_confirmation()
            # Read the ledger hint before leasing ordinary work. Only a
            # plausible first confirmation warrants starting a helper.
            parallel = not draining and self._confirmation is None and self._confirmation_pending()
            started = time.monotonic()
            claimed = self.refinement_store.claim_detection_job(
                self.camera_id,
                lease_owner=self._lease_owner,
                maximum_age_seconds=REFINEMENT_MAX_QUEUE_AGE_SECONDS,
                event_maximum_age_seconds=(
                    REFINEMENT_EVENT_MAX_QUEUE_AGE_SECONDS
                ),
            )
            if claimed is None:
                if self._confirmation is not None:
                    # An unleased probe cannot delay a due verification or
                    # new ordinary work. A granted turn retains ownership.
                    with self._status_lock:
                        self._cancel_confirmation_wait.set()
                        claiming = self._confirmation_claiming
                    if claiming:
                        self._confirmation.join(timeout=0.1)
                        continue
                started = time.monotonic()
                if self._run_scene_candidate(allow_probe=False):
                    self._record_worker_stage("verification", started)
                    continue
                if parallel and not stop.is_set():
                    self._start_confirmation(parallel=False)
                # The event owns cover completion independently of terminal
                # security jobs. Poll its durable requirements only after
                # ordinary refinement has had first access to this worker.
                started = time.monotonic()
                if self._run_cover_requirement():
                    self._record_worker_stage("cover", started)
                    continue
                started = time.monotonic()
                if not draining and self._run_scene_discovery():
                    self._record_worker_stage("discovery", started)
                    continue
                # Presentation only, after every security and acquisition stage.
                started = time.monotonic()
                if not draining and self._run_best_cover():
                    self._record_worker_stage("best_cover", started)
                    continue
                if draining and self._drain_finished():
                    return
                try:
                    self._refinement_queue.get(timeout=self._recovery_wait_seconds(drain_deadline))
                except queue.Empty:
                    pass
                continue
            self._record_worker_stage("claim", started)
            if not draining and not stop.is_set():
                self._allow_parallel_confirmation(parallel)
            job_id = str(claimed["id"])
            with self._status_lock:
                callback = self._refinement_callbacks.get(job_id)
                completion_handler = self._refinement_completion_handler
            try:
                durable_job = _RefinementJob.from_payload(
                    dict(claimed["payload"]), callback
                )
            except (KeyError, TypeError, ValueError, OverflowError) as error:
                # This claimed occurrence cannot be processed. Quarantine it
                # under our lease so later valid work can proceed immediately.
                self.refinement_store.retry_detection_job(
                    job_id,
                    f"invalid_refinement_payload: {redact_secret_text(error)[:500]}",
                    maximum_attempts=1,
                    lease_owner=self._lease_owner,
                )
                with self._status_lock:
                    self._refinement_callbacks.pop(job_id, None)
                    self._refinement_progress.pop(job_id, None)
                    self._refinement_failures += 1
                    self._last_refinement_failure = {
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "error": "invalid_refinement_payload",
                        "error_type": type(error).__name__,
                    }
                LOGGER.exception("invalid refinement job %s for %s", job_id, self.camera_id)
                continue
            with self._status_lock:
                local_progress = self._refinement_progress.get(job_id)
            job = durable_job
            if local_progress is not None and durable_job.refined_outcome is None:
                # The cached verdict belongs to its original inference
                # attempt even when saving it required a fresh lease.
                job = replace(
                    durable_job,
                    refined_outcome=local_progress.refined_outcome,
                    completion_context=local_progress.completion_context,
                )
            refinement_qualification = dict(job.qualification)
            # A recording check belongs to the same watch as its live decision.
            # Other recorded events still use the durable job as their idempotency key.
            route_check = route_watch_of_check(claimed["payload"]) is not None
            if not route_check:
                refinement_qualification["detection_intent_id"] = job_id
            else:
                refinement_qualification["route_refinement_attempt"] = int(claimed["attempts"])
                refinement_qualification["route_siblings_pending"] = bool(claimed.get("route_siblings_pending"))
                # A crash can leave our own committed acquisition without
                # a jobs checkpoint. Prefer it to a sibling's empty interval.
                if claimed.get("sampled_by"):
                    occurrence = job.qualification.get("route_occurrence_id")
                    lookup = getattr(self.refinement_store, "route_occurrence_result", None)
                    if occurrence and callable(lookup) and isinstance(lookup(
                        self.camera_id, occurrence, True, watch_id=job.qualification.get("detection_intent_id"),
                    ), dict):
                        claimed.pop("sampled_by")
            reschedule = getattr(self.refinement_store, "reschedule_detection_job", None)
            if callable(reschedule) and job.refined_outcome is None:
                refinement_qualification["refinement_split_allowed"] = True
            completed = False
            with self._status_lock:
                self._active_refinement = {
                    "job_id": job_id, "stage": "recorded_refinement",
                    "started_monotonic": time.monotonic(),
                }
            try:
                try:
                    if job.refined_outcome is not None:
                        outcome = job.refined_outcome
                        if (outcome.object_detected is False and outcome.rejection_reason in RECORDED_MISSES
                                and (self.sampled_look_current is None or not self.sampled_look_current(
                                    job.event_at, refinement_qualification, outcome.sampled_look,
                                ))):
                            # Only completion was interrupted. Do not repeat
                            # acquisition or publish an unverified negative.
                            outcome = MotionDecisionOutcome(
                                outcome.event_id, "", None, rejection_reason=SamplingFailure.INCOMPLETE,
                            )
                    elif (
                        claimed.get("sampled_by") and self.sampled_look_current is not None
                        and self.sampled_look_current(job.event_at, refinement_qualification, claimed.get("sampled_look"))
                    ):
                        # Reuse a completed negative but finish this occurrence's
                        # own audit and callback, including after restart.
                        outcome = MotionDecisionOutcome(
                            None, "", False, rejection_reason="route_interval_already_sampled",
                            sampled_look=claimed.get("sampled_look"),
                        )
                        with self._status_lock:
                            self._refinements_coalesced += 1
                    else:
                        started = time.monotonic()
                        with cancellable_evidence_work(
                            stop.is_set, optional=False,
                            stage_reporter=self._set_refinement_stage,
                            source="incident_refinement",
                        ):
                            outcome = self.decision_processor.refine(
                                job.topic,
                                job.message,
                                job.event_at,
                                refinement_qualification,
                                existing_event_id=job.existing_event_id,
                                require_eligible_object=job.require_eligible_object,
                                require_motion_correlation=job.require_motion_correlation,
                            )
                        self._record_worker_stage("refine", started)
                except EvidenceWorkPreempted:
                    self.refinement_store.defer_detection_job(
                        job_id, lease_owner=self._lease_owner,
                    )
                    return
                except Exception as error:
                    failure = {
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "error": redact_secret_text(error)[:500],
                        "error_type": type(error).__name__,
                        "event_at": job.event_at.isoformat(),
                        "existing_event_id": job.existing_event_id,
                    }
                    with self._status_lock:
                        self._refinement_failures += 1
                        if self._is_refinement_timeout_error(error):
                            self._refinement_timeouts += 1
                        self._last_refinement_failure = failure
                    retrying = self.refinement_store.retry_detection_job(
                        job_id,
                        failure["error"],
                        lease_owner=self._lease_owner,
                    )
                    LOGGER.exception(
                        "motion refinement failed for %s (%s): %s: %s",
                        self.camera_id,
                        "retrying" if retrying else "terminal",
                        type(error).__name__,
                        redact_secret_text(error)[:500],
                    )
                    if retrying:
                        try:
                            self._refinement_queue.put_nowait(True)
                        except queue.Full:
                            pass
                    else:
                        self._finish_failed_speech_looks()
                        with self._status_lock:
                            self._refinement_callbacks.pop(job_id, None)
                    continue

                if outcome.refinement_resume_at is not None and callable(reschedule):
                    # The recording it needs next is not indexed yet: free the
                    # worker instead of sleeping on it.
                    resumed = replace(
                        job,
                        qualification={
                            **job.qualification,
                            "refinement_resume_stage": outcome.refinement_resume_stage,
                            "sampled_look": outcome.sampled_look,
                            **(
                                {
                                    "evidence_sampling": outcome.refinement_resume_sampling,
                                    # The second look may be the first pass to
                                    # reach an unindexed tail. Start its budget
                                    # when the recording is expected to exist.
                                    "route_gap_since": outcome.refinement_resume_at,
                                }
                                if outcome.refinement_resume_sampling
                                else {}
                            ),
                        },
                        evidence_ready_epoch=outcome.refinement_resume_at,
                    )
                    started = time.monotonic()
                    rescheduled = reschedule(
                        job_id, resumed.payload(),
                        available_at=outcome.refinement_resume_at,
                        lease_owner=self._lease_owner,
                    )
                    self._record_worker_stage("reschedule", started)
                    if rescheduled:
                        with self._status_lock:
                            self._refinements_resumed += 1
                    else:
                        LOGGER.warning(
                            "paused motion refinement %s for %s lost its lease",
                            job_id, self.camera_id,
                        )
                    continue

                with self._status_lock:
                    self._active_refinement["stage"] = "completion"
                if stop.is_set():
                    self.refinement_store.defer_detection_job(job_id, lease_owner=self._lease_owner)
                    return
                reused_checkpoint = job.refined_outcome is not None
                if not reused_checkpoint:
                    self._record_timing(outcome, kind="refine")
                if self._is_refinement_timeout_outcome(outcome):
                    with self._status_lock:
                        self._refinement_timeouts += 1
                # A terminal unknown must update the same audit as the live
                # decision. Checkpoint it exactly like a completed negative,
                # but with no sampled window and no fabricated detector verdict.
                terminal_unknown = (
                    (route_check or outcome.rejection_reason in SamplingFailure)
                    and (not outcome.retry_recording or outcome.rejection_reason == SamplingFailure.FILE_MISSING
                         or int(claimed["attempts"]) >= REFINEMENT_MAXIMUM_ATTEMPTS)
                )
                if outcome.object_detected is None and not terminal_unknown and not reused_checkpoint:
                    retrying = self.refinement_store.retry_detection_job(
                        job_id,
                        outcome.rejection_reason or "refinement returned no terminal evidence",
                        maximum_attempts=REFINEMENT_MAXIMUM_ATTEMPTS,
                        lease_owner=self._lease_owner,
                    )
                    if retrying:
                        try:
                            self._refinement_queue.put_nowait(True)
                        except queue.Full:
                            pass
                    else:
                        with self._status_lock:
                            self._refinement_callbacks.pop(job_id, None)
                    continue
                if job.refined_outcome is not outcome:
                    context = job.completion_context
                    if not reused_checkpoint and context and "result" in context:
                        attempt = refinement_qualification.get("route_refinement_attempt") if route_check else None
                        context = {**context, "refinement_attempt": int(attempt or claimed["attempts"])}
                    job = replace(job, refined_outcome=outcome, completion_context=context)
                    if outcome.rejection_reason != "route_target_already_admitted":
                        # A skip depends on a mutable route admission. After
                        # a failed checkpoint a new lease must look it up again.
                        with self._status_lock:
                            self._refinement_progress[job_id] = job
                if (
                    durable_job.refined_outcome is not job.refined_outcome
                    and not self._checkpoint_refinement_progress(job_id, job)
                ):
                    continue
                durable_completion = job.completion_context is not None
                if durable_completion:
                    try:
                        if stop.is_set():
                            raise RuntimeError(
                                "refinement completion deferred during shutdown"
                            )
                        if completion_handler is None:
                            raise RuntimeError(
                                "refinement completion handler is unavailable"
                            )
                        completion_started = time.monotonic()
                        completion_handler(outcome, job.completion_context or {})
                        self._record_worker_stage("completion", completion_started)
                    except Exception as error:
                        self._record_refinement_completion_failure(job, error)
                        self._retry_refinement_completion(job_id, error)
                        continue
                elif job.callback is not None and not stop.is_set():
                    # Compatibility-only callbacks have no durable replay
                    # context. Preserve their historical best-effort behavior.
                    try:
                        job.callback(outcome)
                    except Exception as error:
                        self._record_refinement_completion_failure(job, error)
                        LOGGER.exception(
                            "motion refinement callback failed for %s: %s: %s",
                            self.camera_id,
                            type(error).__name__,
                            redact_secret_text(error)[:500],
                        )
                try:
                    complete_started = time.monotonic()
                    transitioned = self.refinement_store.complete_detection_job(
                        job_id,
                        outcome.event_id,
                        lease_owner=self._lease_owner,
                    )
                    self._record_worker_stage("complete", complete_started)
                    if transitioned is False:
                        if outcome.rejection_reason == "route_target_already_admitted":
                            LOGGER.debug("Superseded route skip relinquished completion for %s", job_id)
                            continue
                        raise RuntimeError("refinement completion lost its owner lease")
                except Exception as error:
                    self._record_refinement_completion_failure(job, error)
                    self._retry_refinement_completion(job_id, error)
                    continue
                completed = True
                with self._status_lock:
                    self._refinements_completed += 1
            finally:
                with self._status_lock:
                    self._active_refinement = None
                    if completed:
                        self._refinement_callbacks.pop(job_id, None)
                        self._refinement_progress.pop(job_id, None)

    def _checkpoint_refinement_progress(
        self,
        job_id: str,
        job: _RefinementJob,
    ) -> bool:
        try:
            started = time.monotonic()
            checkpointed = self.refinement_store.checkpoint_detection_job(
                job_id,
                job.payload(),
                lease_owner=self._lease_owner,
            )
            self._record_worker_stage("checkpoint", started)
        except Exception as error:
            self._record_refinement_completion_failure(job, error)
            retrying = self._retry_refinement_completion(job_id, error)
            if not retrying:
                with self._status_lock:
                    self._refinement_progress.pop(job_id, None)
            return False
        if checkpointed:
            return True
        if job.refined_outcome and job.refined_outcome.rejection_reason == "route_target_already_admitted":
            LOGGER.debug("Superseded route skip relinquished its checkpoint for %s", job_id)
            return False
        error = RuntimeError("refinement result checkpoint lost its lease")
        self._record_refinement_completion_failure(job, error)
        with self._status_lock:
            self._refinement_progress.pop(job_id, None)
        LOGGER.error(
            "motion refinement checkpoint rejected for %s: %s",
            self.camera_id,
            error,
        )
        return False

    def _record_refinement_completion_failure(
        self,
        job: _RefinementJob,
        error: Exception,
    ) -> None:
        failure = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "error": redact_secret_text(error)[:500],
            "error_type": type(error).__name__,
            "event_at": job.event_at.isoformat(),
            "existing_event_id": job.existing_event_id,
        }
        with self._status_lock:
            self._refinement_callback_failures += 1
            self._last_refinement_callback_failure = failure

    def _retry_refinement_completion(
        self,
        job_id: str,
        error: Exception,
    ) -> bool:
        try:
            retrying = self.refinement_store.retry_detection_job(
                job_id,
                redact_secret_text(error)[:500],
                retry_delay_seconds=REFINEMENT_COMPLETION_RETRY_SECONDS,
                maximum_attempts=REFINEMENT_COMPLETION_MAXIMUM_ATTEMPTS,
                lease_owner=self._lease_owner,
            )
        except Exception as retry_error:
            if not self._retryable_store_error(retry_error):
                raise
            # Keep the successful result in memory. The same owner can reclaim
            # its running lease and retry the checkpoint without inference.
            LOGGER.exception(
                "motion refinement retry write failed for %s",
                self.camera_id,
            )
            stop = self._refinement_stop
            if stop is not None:
                stop.wait(REFINEMENT_COMPLETION_RETRY_SECONDS)
            return True
        LOGGER.exception(
            "motion refinement completion failed for %s (%s): %s: %s",
            self.camera_id,
            "retrying" if retrying else "terminal",
            type(error).__name__,
            redact_secret_text(error)[:500],
        )
        if retrying:
            try:
                self._refinement_queue.put_nowait(True)
            except queue.Full:
                pass
        else:
            with self._status_lock:
                self._refinement_callbacks.pop(job_id, None)
                self._refinement_progress.pop(job_id, None)
        return retrying

    @staticmethod
    def _is_refinement_timeout_error(error: Exception) -> bool:
        text = str(error).strip().lower()
        return any(
            marker in text
            for marker in (
                "timed out",
                "timeout",
                "deadline expired",
                "decode process budget unavailable",
                "decode budget unavailable",
            )
        )

    @staticmethod
    def _is_refinement_timeout_outcome(outcome: MotionDecisionOutcome) -> bool:
        timeout_values = {
            "decode_budget_timeout", "recording_decode_timeout",
            "deadline_expired",
            "refinement_timeout",
        }
        if str(outcome.rejection_reason or "").strip().lower() in timeout_values:
            return True
        for item in outcome.detected_objects:
            if not isinstance(item, dict):
                continue
            status = str(item.get("status") or "").strip().lower()
            reason = str(item.get("reason") or "").strip().lower()
            if status in timeout_values or reason in timeout_values:
                return True
            if status == "cancelled" and reason == "deadline_expired":
                return True
        return False

    def _record_timing(
        self,
        outcome: MotionDecisionOutcome,
        *,
        kind: str,
    ) -> None:
        timing = outcome.processing_timing
        if not isinstance(timing, dict):
            return
        flattened: dict[str, float] = {}
        for key in ("workflow_ms", "decision_queue_wait_ms"):
            value = timing.get(key)
            if isinstance(value, (int, float)):
                flattened[key] = max(0.0, float(value))
        phases = timing.get("phases_ms")
        if isinstance(phases, dict):
            for key, value in phases.items():
                if isinstance(value, (int, float)):
                    flattened[str(key)] = max(0.0, float(value))
        if not flattened:
            return
        workflow_ms = flattened.get("workflow_ms")
        if workflow_ms is not None:
            (
                self._refine_workflow_samples
                if kind == "refine"
                else self._live_workflow_samples
            ).add(workflow_ms)
        with self._status_lock:
            self._timing_samples += 1
            self._last_timing_ms = dict(flattened)
            for key, value in flattened.items():
                self._timing_totals_ms[key] = self._timing_totals_ms.get(key, 0.0) + value
                self._timing_counts[key] = self._timing_counts.get(key, 0) + 1

    def _record_worker_stage(self, stage: str, started: float) -> None:
        self._worker_stage_samples[stage].add((time.monotonic() - started) * 1000.0)

    def _clear_refinements(self) -> None:
        while True:
            try:
                self._refinement_queue.get_nowait()
            except queue.Empty:
                return
