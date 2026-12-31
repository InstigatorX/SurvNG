from __future__ import annotations

import math
import queue
import threading
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Callable, Iterable, Iterator, Protocol

from .motion import MotionQualificationResult
from .ema_v2 import CameraNotice, DetectionIntent, EmaQualified, MotionEpisodeController

StatCallback = Callable[[str], None]
TerminalRetryCallback = Callable[["MotionTriggerBatch"], None]

RecordedWindow = Callable[[datetime, dict[str, Any]], tuple[float, float]]


class MotionTriggerStore(Protocol):
    def update_motion_evidence(
        self, job_id: str, camera_id: str, evidence: dict[str, Any], *, lease_owner: str,
    ) -> None: ...
    def enqueue_motion_trigger(self, *, job_id: str, camera_id: str, payload: dict[str, Any]) -> bool: ...
    def claim_motion_trigger(
        self, camera_id: str, job_id: str | None = None, *, lease_seconds: float = 60.0,
        lease_owner: str = "", after_route: str = "",
    ) -> dict[str, Any] | None: ...
    def complete_motion_trigger(
        self, job_id: str, *, lease_owner: str = "", retain_receipt: bool = False,
    ) -> None: ...
    def release_motion_trigger(self, job_id: str, *, lease_owner: str = "") -> None: ...
    def fail_motion_trigger(self, job_id: str, error: str, *, payload: dict[str, Any] | None = None, maximum_attempts: int = 5, lease_owner: str = "") -> bool | None: ...
    def motion_trigger_status(self, camera_id: str) -> dict[str, int]: ...


class RetryDisposition(StrEnum):
    SCHEDULED = "scheduled"
    DROPPED = "dropped"
    STOPPED = "stopped"


@dataclass(frozen=True, slots=True)
class MotionEventTiming:
    """Explicit source, receipt, and media-sampling clocks for one trigger."""

    sampling_at: datetime
    received_at: datetime
    camera_event_at: datetime | None = None
    camera_to_receive_delta_seconds: float | None = None
    estimated_clock_offset_seconds: float | None = None
    estimated_delivery_delay_seconds: float | None = None
    selection_reason: str = "receipt_time"

    def to_payload(self) -> dict[str, Any]:
        return {
            "sampling_at": self.sampling_at.isoformat(),
            "received_at": self.received_at.isoformat(),
            "camera_event_at": (
                self.camera_event_at.isoformat()
                if self.camera_event_at is not None
                else None
            ),
            "camera_to_receive_delta_seconds": self.camera_to_receive_delta_seconds,
            "estimated_clock_offset_seconds": self.estimated_clock_offset_seconds,
            "estimated_delivery_delay_seconds": self.estimated_delivery_delay_seconds,
            "selection_reason": self.selection_reason,
        }


@dataclass(slots=True)
class MotionTrigger:
    """Typed observation submitted to the motion-decision workflow."""

    topic: str
    message: str
    event_at: datetime
    received_at: float
    prequalified: MotionQualificationResult | None = None
    decision_id: str = ""
    retry_count: int = 0
    retry_batch: tuple[MotionTrigger, ...] | None = None
    retry_qualification_result: MotionQualificationResult | None = None
    retry_diagnostics: dict[str, Any] | None = None
    audit_snapshot_path: str | None = None
    event_timing: MotionEventTiming | None = None
    episode_id: str = ""
    detection_intent_id: str = ""
    lifecycle_generation: int = 0
    evidence_frame_at_epoch: float | None = None
    evidence_frame_sequence: int = 0
    evidence_capture_generation: int = 0
    delivery_job_id: str = ""
    camera_semantics: dict[str, Any] | None = None
    # The camera's own topic when ``topic`` is a SurvNG-owned notice topic,
    # such as a doorbell press. Provenance only; it never changes the class.
    source_topic: str = ""
    # Scheduling hints belong to one claim, never to its durable identity.
    overtook_route: bool = False
    route_backlog: bool = False
    peer_notices: tuple[CameraNotice, ...] = ()
    peer_ema: EmaQualified | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.topic, str) or not self.topic.strip():
            raise ValueError("motion trigger topic must be a non-empty string")
        if not isinstance(self.message, str):
            raise TypeError("motion trigger message must be a string")
        if not isinstance(self.event_at, datetime):
            raise TypeError("motion trigger event_at must be a datetime")
        if self.event_at.utcoffset() is None:
            raise ValueError("motion trigger event_at must include a timezone")
        if isinstance(self.received_at, bool) or not isinstance(
            self.received_at, (int, float)
        ):
            raise TypeError("motion trigger received_at must be numeric")
        self.received_at = float(self.received_at)
        if not math.isfinite(self.received_at):
            raise ValueError("motion trigger received_at must be finite")
        if self.event_timing is not None and not isinstance(
            self.event_timing, MotionEventTiming
        ):
            raise TypeError("motion trigger event timing has an invalid type")
        if isinstance(self.retry_count, bool) or not isinstance(self.retry_count, int):
            raise TypeError("motion trigger retry_count must be an integer")
        if self.retry_count < 0:
            raise ValueError("motion trigger retry_count cannot be negative")
        if self.prequalified is not None and not isinstance(
            self.prequalified, MotionQualificationResult
        ):
            raise TypeError("motion trigger prequalified result has an invalid type")
        if not isinstance(self.decision_id, str):
            raise TypeError("motion trigger decision ID must be a string")
        if not isinstance(self.episode_id, str):
            raise TypeError("motion trigger episode ID must be a string")
        if not isinstance(self.detection_intent_id, str):
            raise TypeError("motion trigger detection intent ID must be a string")
        if isinstance(self.lifecycle_generation, bool) or not isinstance(
            self.lifecycle_generation, int
        ):
            raise TypeError("motion trigger lifecycle generation must be an integer")
        if not isinstance(self.delivery_job_id, str):
            raise TypeError("motion trigger delivery job ID must be a string")
        if self.camera_semantics is not None and not isinstance(
            self.camera_semantics, dict
        ):
            raise TypeError("motion trigger camera semantics must be a dictionary")
        if self.evidence_frame_at_epoch is not None:
            if isinstance(self.evidence_frame_at_epoch, bool) or not isinstance(
                self.evidence_frame_at_epoch, (int, float)
            ):
                raise TypeError("motion trigger evidence frame time must be numeric")
            self.evidence_frame_at_epoch = float(self.evidence_frame_at_epoch)
            if not math.isfinite(self.evidence_frame_at_epoch):
                raise ValueError("motion trigger evidence frame time must be finite")
        for name in ("evidence_frame_sequence", "evidence_capture_generation"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise TypeError(f"motion trigger {name} must be a non-negative integer")
        if self.retry_batch is not None and (
            not isinstance(self.retry_batch, tuple)
            or not all(isinstance(item, MotionTrigger) for item in self.retry_batch)
        ):
            raise TypeError("motion trigger retry batch must contain typed triggers")
        if self.retry_qualification_result is not None and not isinstance(
            self.retry_qualification_result, MotionQualificationResult
        ):
            raise TypeError("motion trigger retry result has an invalid type")
        if self.retry_diagnostics is not None and not isinstance(
            self.retry_diagnostics, dict
        ):
            raise TypeError("motion trigger retry diagnostics must be a dictionary")
        if self.audit_snapshot_path is not None and not isinstance(
            self.audit_snapshot_path, str
        ):
            raise TypeError("motion trigger audit snapshot path must be a string")

    @property
    def route_occurrence(self) -> bool:
        return bool(
            self.detection_intent_id and self.prequalified
            and self.prequalified.features.get("route_detection_watch")
        )

    def delivery_identity(self) -> str:
        """A route watch can report many frames. Replays keep the source frame time."""
        if self.delivery_job_id:
            return self.delivery_job_id
        if self.route_occurrence:
            return uuid.uuid5(uuid.NAMESPACE_URL, "\0".join((
                self.detection_intent_id, self.topic, self.event_at.astimezone(timezone.utc).isoformat(),
            ))).hex
        return self.detection_intent_id or uuid.uuid4().hex

    @staticmethod
    def peer_payload(
        notices: tuple[CameraNotice, ...], ema: EmaQualified | None,
    ) -> dict[str, Any]:
        return {
            "count": len(notices) + int(ema is not None),
            "notices": [
                {"camera_id": n.camera_id, "topic": n.topic, "message": n.message,
                 "manual": n.manual, "event_at": n.event_at}
                for n in notices
            ],
            "ema": asdict(ema) if ema else None,
        }

    def durable_payload(self) -> dict[str, Any]:
        return {
            "topic": self.topic,
            "message": self.message,
            "event_at": self.event_at.isoformat(),
            "received_at": self.received_at,
            "prequalified": self.prequalified.as_dict() if self.prequalified else None,
            "decision_id": self.decision_id,
            "retry_qualification_result": (
                self.retry_qualification_result.as_dict()
                if self.retry_qualification_result is not None
                else None
            ),
            "retry_diagnostics": self.retry_diagnostics,
            "audit_snapshot_path": self.audit_snapshot_path,
            "event_timing": self.event_timing.to_payload() if self.event_timing else None,
            "episode_id": self.episode_id,
            "detection_intent_id": self.detection_intent_id,
            "lifecycle_generation": self.lifecycle_generation,
            "evidence_frame_at_epoch": self.evidence_frame_at_epoch,
            "evidence_frame_sequence": self.evidence_frame_sequence,
            "evidence_capture_generation": self.evidence_capture_generation,
            "camera_semantics": self.camera_semantics,
            "source_topic": self.source_topic,
            **({"peer_evidence": self.peer_payload(self.peer_notices, self.peer_ema)}
               if self.peer_notices else {}),
        }

    @classmethod
    def from_durable_payload(
        cls,
        payload: dict[str, Any],
        job_id: str,
        *,
        retry_count: int = 0,
    ) -> "MotionTrigger":
        peers = payload.get("peer_evidence") or {}
        if not isinstance(peers, dict):
            raise ValueError("invalid peer evidence")
        notices = tuple(
            CameraNotice(**item, observed_monotonic=0.0) for item in peers.get("notices", ())
        )
        ema = None
        if peers.get("ema"):
            values = dict(peers["ema"])
            values["result"] = MotionQualificationResult(**values["result"])
            ema = EmaQualified(**values)
        prequalified = payload.get("prequalified")
        retry_qualification = payload.get("retry_qualification_result")
        timing = payload.get("event_timing")
        for result in (prequalified, retry_qualification):
            if result and (not isinstance(result, dict) or not isinstance(result.get("features"), dict)):
                raise ValueError("invalid motion qualification features")
        return cls(
            topic=str(payload["topic"]),
            peer_notices=notices,
            peer_ema=ema,
            message=str(payload.get("message") or ""),
            event_at=datetime.fromisoformat(str(payload["event_at"])),
            received_at=float(payload["received_at"]),
            prequalified=(MotionQualificationResult(**prequalified) if prequalified else None),
            decision_id=str(payload.get("decision_id") or ""),
            retry_count=retry_count,
            retry_qualification_result=(
                MotionQualificationResult(**retry_qualification)
                if retry_qualification
                else None
            ),
            retry_diagnostics=(
                dict(payload["retry_diagnostics"])
                if isinstance(payload.get("retry_diagnostics"), dict)
                else None
            ),
            audit_snapshot_path=payload.get("audit_snapshot_path"),
            event_timing=(
                MotionEventTiming(
                    sampling_at=datetime.fromisoformat(str(timing["sampling_at"])),
                    received_at=datetime.fromisoformat(str(timing["received_at"])),
                    camera_event_at=(datetime.fromisoformat(str(timing["camera_event_at"])) if timing.get("camera_event_at") else None),
                    camera_to_receive_delta_seconds=timing.get("camera_to_receive_delta_seconds"),
                    estimated_clock_offset_seconds=timing.get("estimated_clock_offset_seconds"),
                    estimated_delivery_delay_seconds=timing.get("estimated_delivery_delay_seconds"),
                    selection_reason=str(timing.get("selection_reason") or "receipt_time"),
                ) if timing else None
            ),
            episode_id=str(payload.get("episode_id") or ""),
            detection_intent_id=str(payload.get("detection_intent_id") or ""),
            lifecycle_generation=int(payload.get("lifecycle_generation") or 0),
            evidence_frame_at_epoch=(
                float(payload["evidence_frame_at_epoch"])
                if payload.get("evidence_frame_at_epoch") is not None
                else None
            ),
            evidence_frame_sequence=int(payload.get("evidence_frame_sequence") or 0),
            evidence_capture_generation=int(
                payload.get("evidence_capture_generation") or 0
            ),
            camera_semantics=(
                dict(payload["camera_semantics"])
                if isinstance(payload.get("camera_semantics"), dict)
                else None
            ),
            source_topic=str(payload.get("source_topic") or "")[:1024],
            delivery_job_id=job_id,
        )

@dataclass(frozen=True, slots=True)
class MotionTriggerBatch:
    """An immutable, ordered motion burst delivered as one decision unit."""

    triggers: tuple[MotionTrigger, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if not self.triggers:
            raise ValueError("motion trigger batch cannot be empty")
        if not all(isinstance(item, MotionTrigger) for item in self.triggers):
            raise TypeError("motion trigger batch must contain typed triggers")

    @classmethod
    def coerce(
        cls,
        values: MotionTriggerBatch | Iterable[MotionTrigger],
    ) -> MotionTriggerBatch:
        if isinstance(values, cls):
            return values
        return cls(tuple(values))

    def __iter__(self) -> Iterator[MotionTrigger]:
        return iter(self.triggers)

    def __len__(self) -> int:
        return len(self.triggers)

    def __getitem__(self, index: int) -> MotionTrigger:
        return self.triggers[index]


def _starts_own_route_decision(
    trigger: MotionTrigger, triggers: list[MotionTrigger], window: RecordedWindow | None,
) -> bool:
    """A shared decision must be able to inspect the route trigger's footage."""
    if not trigger.prequalified or not trigger.prequalified.features.get("route_detection_watch"):
        return False
    if window is None:
        return any(item.event_at != trigger.event_at for item in triggers)
    epoch = trigger.event_at.timestamp()
    qualification = {"features": trigger.prequalified.features, "route_trigger_at_epoch": epoch}
    # Camera and doorbell priority can select a different anchor from
    # the oldest trigger. Bound both ends before sharing a decision.
    times = [item.event_at for item in triggers]
    earliest = min(*times, trigger.event_at)
    latest = max(times)
    start, end = window(earliest, qualification)
    if latest != earliest:
        start, _ = window(latest, qualification)
    return start > earliest.timestamp() or end < max(epoch, latest.timestamp())


class MotionEventCoordinator:
    """Owns motion trigger admission, coalescing state, and retry scheduling.

    Camera-specific qualification and incident policy are deliberately supplied by
    the caller. This object owns only the concurrent runtime used to deliver a
    stable batch of triggers to that policy.
    """

    def __init__(
        self,
        *,
        queue_size: int,
        retry_limit: int,
        camera_id: str = "camera",
        durable_store: MotionTriggerStore | None = None,
        recorded_window: RecordedWindow | None = None,
    ) -> None:
        self.queue: queue.Queue[MotionTrigger | None] = queue.Queue(
            maxsize=queue_size
        )
        self.retry_batches: deque[MotionTrigger] = deque()
        self._active_triggers: MotionTriggerBatch | None = None
        self.episode_controller = MotionEpisodeController(camera_id)
        self.camera_id = camera_id
        self.durable_store = durable_store
        self.recorded_window = recorded_window
        self._lease_owner = uuid.uuid4().hex
        self._retry_limit = retry_limit
        self._last_route = ""
        self._lock = threading.RLock()
        self._runtime_metrics = {
            "enqueued": 0,
            "evicted": 0,
            "rejected": 0,
            "queue_high_water": 0,
            "retries_scheduled": 0,
            "retries_dropped": 0,
            "retry_high_water": 0,
            # Compatibility counter. Durable overflow defers without eviction.
            "durable_wake_evictions": 0,
            "durable_deferred": 0,
        }

    def retain_peer_evidence(self, intent: DetectionIntent | None) -> None:
        """Persist a growing set of observations without a second queue wake."""
        if self.durable_store is None or intent is None or intent.observation_count < 2:
            return
        self.durable_store.update_motion_evidence(
            intent.intent_id, self.camera_id,
            MotionTrigger.peer_payload(intent.camera_notices, intent.ema),
            lease_owner=self._lease_owner,
        )

    def enqueue(
        self,
        trigger: MotionTrigger,
        *,
        evict_oldest: bool = True,
        on_trigger: StatCallback | None = None,
        on_drop: StatCallback | None = None,
    ) -> bool:
        if not isinstance(trigger, MotionTrigger):
            raise TypeError("motion coordinator accepts only MotionTrigger values")
        if on_trigger is not None:
            on_trigger("triggers")
        if self.durable_store is not None:
            trigger.delivery_job_id = trigger.delivery_identity()
            inserted = self.durable_store.enqueue_motion_trigger(
                job_id=trigger.delivery_job_id,
                camera_id=self.camera_id,
                payload=trigger.durable_payload(),
            )
            if not inserted:
                # The durable record already exists. Adding a
                # second in-memory wake for it lets this worker reclaim its
                # own lease while the first delivery is still active.
                return True
        try:
            self.queue.put_nowait(trigger)
            self._record_enqueue()
            return True
        except queue.Full:
            if self.durable_store is not None:
                # Keep the oldest wake in memory so the fast path preserves the
                # durable store's FIFO order. The new row remains recoverable
                # and will be claimed as soon as the wake queue drains.
                self._record_durable_deferred()
                return True
            if not evict_oldest:
                self._record_rejected()
                if on_drop is not None:
                    on_drop("dropped_triggers")
                return False
            dropped = 0
            try:
                self.queue.get_nowait()
                dropped += 1
            except queue.Empty:
                pass
            try:
                self.queue.put_nowait(trigger)
                queued = True
                self._record_enqueue(evicted=dropped)
            except queue.Full:
                dropped += 1
                queued = False
                self._record_rejected(evicted=max(0, dropped - 1))
            if on_drop is not None:
                for _ in range(dropped):
                    on_drop("dropped_triggers")
            return queued

    def clear(self) -> None:
        with self._lock:
            self.retry_batches.clear()
        while True:
            try:
                self.queue.get_nowait()
            except queue.Empty:
                return

    def signal_stop(self) -> None:
        try:
            self.queue.put_nowait(None)
        except queue.Full:
            # The shared stop event remains authoritative. A full queue cannot
            # strand the consumer because its timed get observes that event.
            pass

    def next_trigger(self, timeout: float) -> MotionTrigger | None:
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            with self._lock:
                if self.retry_batches:
                    return self.retry_batches.popleft()
            remaining = max(0.0, deadline - time.monotonic())
            from_queue = True
            try:
                item = self.queue.get(timeout=min(remaining, 0.1))
            except queue.Empty:
                from_queue = False
                item = None
                if self.durable_store is None:
                    raise
            if self.durable_store is None or (from_queue and item is None):
                return item
            trigger = self._claim_trigger(after_route=self._last_route)
            if trigger is not None:
                return trigger
            if time.monotonic() >= deadline:
                raise queue.Empty

    def _claim_trigger(self, *, after_route: str = "") -> MotionTrigger | None:
        assert self.durable_store is not None
        claimed = self.durable_store.claim_motion_trigger(
            self.camera_id, lease_owner=self._lease_owner, after_route=after_route,
        )
        if claimed is None:
            return None
        job_id = str(claimed["id"])
        try:
            trigger = MotionTrigger.from_durable_payload(
                dict(claimed["payload"]), job_id,
                retry_count=max(0, int(claimed.get("attempts") or 1) - 1),
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            # A valid JSON object can still be an unreadable trigger. Fail
            # only its lease, keeping any batch already being assembled.
            self.durable_store.fail_motion_trigger(
                job_id, "invalid_motion_trigger_payload", maximum_attempts=1, lease_owner=self._lease_owner,
            )
            return None
        trigger.overtook_route = bool(claimed.get("overtook_route"))
        trigger.route_backlog = bool(claimed.get("route_backlog"))
        return trigger

    def complete_deliveries(self, triggers: MotionTriggerBatch) -> None:
        if self.durable_store is None:
            return
        deliveries = {item.delivery_job_id: item for item in triggers if item.delivery_job_id}
        for job_id, trigger in deliveries.items():
            self.durable_store.complete_motion_trigger(
                job_id, lease_owner=self._lease_owner, retain_receipt=trigger.route_occurrence,
            )

    def release_deliveries(self, triggers: MotionTriggerBatch) -> None:
        if self.durable_store is None:
            return
        for job_id in {item.delivery_job_id for item in triggers if item.delivery_job_id}:
            self.durable_store.release_motion_trigger(
                job_id, lease_owner=self._lease_owner
            )

    def release_postponed(self) -> None:
        """On stop, return a trigger that was kept for a decision of its own."""
        if self.durable_store is None:
            return
        with self._lock:
            postponed = tuple(self.retry_batches)
            self.retry_batches.clear()
        if postponed:
            self.release_deliveries(MotionTriggerBatch(postponed))

    def retry_queue_depth(self) -> int:
        with self._lock:
            return len(self.retry_batches)

    def coalesce(
        self,
        first: MotionTrigger,
        *,
        quiet_seconds: float,
        stop_event: threading.Event,
    ) -> MotionTriggerBatch | None:
        if first.retry_batch is not None:
            return MotionTriggerBatch(first.retry_batch)
        if first.overtook_route:
            # Do not fold an older route into the notice that just passed it.
            return MotionTriggerBatch((first,))
        triggers = [first]
        quiet_deadline = time.monotonic() + quiet_seconds
        hard_deadline = time.monotonic() + max(2.0, quiet_seconds * 4)
        while not stop_event.is_set():
            # A route watch owns a separate occurrence. Close the burst at its
            # first route trigger so the decision cannot acknowledge another
            # occurrence without evaluating it. Later deliveries stay queued
            # (and, for durable delivery, unclaimed) until their own turn.
            if triggers[-1].prequalified is not None and isinstance(
                triggers[-1].prequalified.features.get("route_detection_watch"), dict
            ):
                break
            remaining = min(quiet_deadline, hard_deadline) - time.monotonic()
            if remaining <= 0:
                break
            try:
                item = self.queue.get(timeout=remaining)
            except queue.Empty:
                break
            if item is None:
                # The stop sentinel exits before the decision worker owns an
                # active batch. Return every claim made so far to the store.
                self.release_deliveries(MotionTriggerBatch(tuple(triggers)))
                return None
            if self.durable_store is not None:
                item = self._claim_trigger()
                if item is None:
                    continue
            if _starts_own_route_decision(item, triggers, self.recorded_window):
                # It keeps its claim and is the very next one decided.
                with self._lock:
                    self.retry_batches.appendleft(item)
                break
            triggers.append(item)
            quiet_deadline = min(hard_deadline, time.monotonic() + quiet_seconds)
        return MotionTriggerBatch(tuple(triggers))

    def schedule_retry(
        self,
        triggers: MotionTriggerBatch | Iterable[MotionTrigger],
        *,
        stop_event: threading.Event,
        on_retry: StatCallback | None = None,
        on_drop: StatCallback | None = None,
        on_terminal: TerminalRetryCallback | None = None,
        error: str = "motion decision failed",
    ) -> RetryDisposition:
        batch = MotionTriggerBatch.coerce(triggers)
        delivery_job_ids = {
            item.delivery_job_id for item in batch if item.delivery_job_id
        }
        if self.durable_store is not None and delivery_job_ids:
            retrying_job_ids: set[str] = set()
            terminal_job_ids: set[str] = set()
            stale_job_ids: set[str] = set()
            for job_id in delivery_job_ids:
                trigger = next(
                    item for item in batch if item.delivery_job_id == job_id
                )
                retrying = self.durable_store.fail_motion_trigger(
                    job_id,
                    error,
                    payload=trigger.durable_payload(),
                    maximum_attempts=self._retry_limit + 1,
                    lease_owner=self._lease_owner,
                )
                if retrying is None:
                    stale_job_ids.add(job_id)
                elif retrying:
                    retrying_job_ids.add(job_id)
                else:
                    terminal_job_ids.add(job_id)
            retrying_intent_ids = {
                item.detection_intent_id
                for item in batch
                if item.delivery_job_id in retrying_job_ids
                and item.detection_intent_id
            }
            terminal_triggers = tuple(
                item
                for item in batch
                if item.delivery_job_id in terminal_job_ids
                and item.detection_intent_id not in retrying_intent_ids
            )
            with self._lock:
                if retrying_job_ids:
                    self._runtime_metrics["retries_scheduled"] += 1
                if terminal_job_ids:
                    self._runtime_metrics["retries_dropped"] += 1
            if retrying_job_ids and on_retry is not None:
                on_retry("event_retries")
            if terminal_job_ids and on_drop is not None:
                on_drop("event_retry_drops")
            if terminal_triggers and on_terminal is not None:
                on_terminal(MotionTriggerBatch(terminal_triggers))
            return (
                RetryDisposition.SCHEDULED
                if retrying_job_ids or stale_job_ids
                else RetryDisposition.DROPPED
            )
        retry_count = max(
            (item.retry_count for item in batch),
            default=0,
        ) + 1
        if retry_count > self._retry_limit:
            with self._lock:
                self._runtime_metrics["retries_dropped"] += 1
            if on_drop is not None:
                on_drop("event_retry_drops")
            if on_terminal is not None:
                on_terminal(batch)
            return RetryDisposition.DROPPED
        retry_triggers = [
            replace(item, retry_count=retry_count)
            for item in batch
        ]
        if stop_event.wait(0.25 * retry_count):
            return RetryDisposition.STOPPED
        wrapper = MotionTrigger(
            topic="internal/retry_batch",
            message=f"motion event retry {retry_count}",
            event_at=min(item.event_at for item in retry_triggers),
            received_at=min(item.received_at for item in retry_triggers),
            retry_batch=tuple(retry_triggers),
            episode_id=next(
                (item.episode_id for item in retry_triggers if item.episode_id), ""
            ),
            detection_intent_id=next(
                (
                    item.detection_intent_id
                    for item in retry_triggers
                    if item.detection_intent_id
                ),
                "",
            ),
            lifecycle_generation=max(
                (item.lifecycle_generation for item in retry_triggers), default=0
            ),
            evidence_frame_at_epoch=next(
                (
                    item.evidence_frame_at_epoch
                    for item in retry_triggers
                    if item.evidence_frame_at_epoch is not None
                ),
                None,
            ),
            evidence_frame_sequence=next(
                (
                    item.evidence_frame_sequence
                    for item in retry_triggers
                    if item.evidence_frame_sequence > 0
                ),
                0,
            ),
            evidence_capture_generation=next(
                (
                    item.evidence_capture_generation
                    for item in retry_triggers
                    if item.evidence_capture_generation > 0
                ),
                0,
            ),
        )
        with self._lock:
            self.retry_batches.append(wrapper)
            self._runtime_metrics["retries_scheduled"] += 1
            self._runtime_metrics["retry_high_water"] = max(
                self._runtime_metrics["retry_high_water"],
                len(self.retry_batches),
            )
        if on_retry is not None:
            on_retry("event_retries")
        return RetryDisposition.SCHEDULED

    def runtime_status(self) -> dict[str, Any]:
        with self._lock:
            status = {
                **self._runtime_metrics,
                "queue_depth": self.queue.qsize(),
                "queue_capacity": self.queue.maxsize,
                "retry_queue_depth": len(self.retry_batches),
                "episode": self.episode_controller.snapshot(),
            }
        if self.durable_store is not None:
            status["durable_delivery"] = self.durable_store.motion_trigger_status(
                self.camera_id
            )
        return status

    def _record_enqueue(
        self,
        *,
        evicted: int = 0,
    ) -> None:
        # qsize() is an observational value because Queue owns its own lock and
        # the consumer may drain immediately after admission. A successful
        # enqueue nevertheless establishes a minimum sampled depth of one.
        observed_depth = max(1, self.queue.qsize())
        with self._lock:
            self._runtime_metrics["enqueued"] += 1
            self._runtime_metrics["evicted"] += max(0, evicted)
            self._runtime_metrics["queue_high_water"] = max(
                self._runtime_metrics["queue_high_water"],
                observed_depth,
            )

    def _record_durable_deferred(self) -> None:
        with self._lock:
            self._runtime_metrics["enqueued"] += 1
            self._runtime_metrics["durable_deferred"] += 1

    def _record_rejected(self, *, evicted: int = 0) -> None:
        with self._lock:
            self._runtime_metrics["rejected"] += 1
            self._runtime_metrics["evicted"] += max(0, evicted)

    def set_active(self, batch: MotionTriggerBatch | None) -> None:
        with self._lock:
            self._active_triggers = batch
            if batch:
                # Give another lane a turn even if this attempt fails. An
                # unsuccessful search for other work also buys one FIFO turn.
                self._last_route = (
                    batch[-1].detection_intent_id
                    if batch[-1].route_occurrence and self._last_route != batch[-1].detection_intent_id
                    else ""
                )

    def take_failed_active(self) -> MotionTriggerBatch | None:
        with self._lock:
            failed = self._active_triggers
            self._active_triggers = None
            return failed

    def current_episode_sequence(self, intent_id: str = "") -> int:
        with self._lock:
            return self.episode_controller.current_sequence(intent_id)

    def link_incident(
        self,
        event_id: int | None,
        *,
        expected_sequence: int | None = None,
    ) -> bool:
        return self.episode_controller.link_incident(
            event_id, expected_sequence=expected_sequence
        )

    def active_incident_event_id(self) -> int | None:
        return self.episode_controller.active_incident_event_id()

    def episode_snapshot(self) -> dict[str, Any]:
        return self.episode_controller.snapshot()

    def reset(self) -> None:
        self.clear()
        with self._lock:
            self._active_triggers = None
        self.episode_controller.reset()

    def reset_timebase(self) -> None:
        """Discard wall-clock histories without disturbing queued work."""
        self.episode_controller.reset_timebase()

    # Transitional properties keep callers source-compatible while all episode
    # state now has one coordinator-owned source of truth.
    @property
    def active_triggers(self) -> MotionTriggerBatch | None:
        with self._lock:
            return self._active_triggers

    @active_triggers.setter
    def active_triggers(self, value: MotionTriggerBatch | None) -> None:
        with self._lock:
            self._active_triggers = value
