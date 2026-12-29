"""Admission and normalization of external camera motion notifications."""

from __future__ import annotations

import hashlib
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Protocol

from .motion import MotionQualificationResult
from .camera_semantics import camera_semantic_reports
from .motion_events import MotionEventCoordinator, MotionEventTiming, MotionTrigger
from .domain_events import MotionObserved
from .ema_v2 import (
    CameraNotice, DetectionIntent, EpisodeDecision, EpisodeDecisionReason,
    MotionEpisodeController, MotionSource,
)
from .motion_topics import (
    ADAPTIVE_MOTION_TOPIC,
    ADAPTIVE_VISUAL_BACKUP_TOPIC,
    DOORBELL_TOPIC,
    SPEECH_TOPIC,
    is_manual_topic,
)


class MotionIngressQualification(Protocol):
    def settings(self) -> tuple[str, str, int]: ...
    def observe_event(
        self,
        topic: str,
        message: str,
        event_at: datetime,
        received_at: float,
    ) -> None: ...


class MotionIngressState(Protocol):
    def begin_ingress(self) -> int | None: ...
    def end_ingress(self, generation: int) -> None: ...
    def wait_ingress_idle(self, timeout: float) -> bool: ...
    def ingress_in_flight(self) -> int: ...
    def publish_event(self, event_type: str, payload: dict[str, Any]) -> None: ...
    def set_last_motion_at(self, value: str) -> None: ...
    def increment_stat(self, name: str, amount: int = 1) -> None: ...
    def lifecycle_generation(self) -> int: ...


@dataclass(frozen=True, slots=True)
class PushHistory:
    """Process-local observations only. Never retain a worker or its queues."""

    camera_id: str
    clock_deltas: tuple[float, ...]
    accepted_presses: tuple[float, ...]
    last_timing: MotionEventTiming | None = None
    sibling_timings: tuple[MotionEventTiming, ...] = ()


_TIMING_REASONS = frozenset({
    "camera_time_missing", "clock_model_warming", "camera_clock_discontinuity",
    "camera_time_conflict", "camera_time_reversed", "camera_time_repeated",
    "plausible_camera_time", "future_camera_time_clamped", "camera_clock_corrected",
    "camera_clock_corrected_clamped", "manual_time", "speech_time",
})


def _tag(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()[:16]


@dataclass(slots=True)
class _IngressObservation:
    """One direct call. Only the projected row goes into the local ring."""

    kind: str
    generation: int | None
    received_epoch: float | None = None
    timing: MotionEventTiming | None = None
    clock_samples: int | None = None
    clock_vote: bool | None = None
    sibling_reused: bool | None = None
    intent_id: str | None = None
    episode_reason: str | None = None
    outcome: str = "failed"

    def clock(self, samples: int, *, vote: bool = False, sibling: bool = False) -> None:
        self.clock_samples = samples
        self.clock_vote = vote
        self.sibling_reused = sibling


class MotionEventClock:
    """Estimate camera clock offset separately from notification delivery delay."""

    # One accepted Push batch carries at most 64 notifications. Also bound
    # the cache for other ingress paths that can supply the same receipt.
    _SIBLING_LIMIT = 64

    def __init__(self, *, history_size: int = 32, warmup_samples: int = 3) -> None:
        self._deltas: deque[float] = deque(maxlen=max(4, history_size))
        self._last: MotionEventTiming | None = None
        self._siblings: dict[datetime, MotionEventTiming] = {}
        self._warmup_samples = max(2, warmup_samples)
        self._lock = threading.Lock()

    def snapshot(self) -> tuple[tuple[float, ...], MotionEventTiming | None, tuple[MotionEventTiming, ...]]:
        with self._lock:
            return tuple(self._deltas), self._last, tuple(self._siblings.values())

    def restore(
        self, deltas: tuple[float, ...], last: MotionEventTiming | None,
        siblings: tuple[MotionEventTiming, ...] = (),
    ) -> None:
        with self._lock:
            self._deltas.clear()
            self._deltas.extend(deltas)
            self._last = last
            self._siblings.clear()
            if last is not None:
                for timing in (siblings or (last,))[:self._SIBLING_LIMIT]:
                    if timing.received_at == last.received_at and timing.camera_event_at is not None:
                        self._siblings[timing.camera_event_at] = timing

    def resolve(
        self,
        camera_event_at: datetime | None,
        received_epoch: float,
        *,
        _observation: _IngressObservation | None = None,
    ) -> MotionEventTiming:
        received_at = datetime.fromtimestamp(received_epoch, timezone.utc)
        if camera_event_at is None:
            if _observation is not None:
                with self._lock:
                    _observation.clock(len(self._deltas))
            return MotionEventTiming(
                sampling_at=received_at,
                received_at=received_at,
                selection_reason="camera_time_missing",
            )
        camera_at = MotionEventIngressService._utc(camera_event_at)
        delta = received_epoch - camera_at.timestamp()
        with self._lock:
            last = self._last
            # Sibling topics from one Notify must share both the vote and decision.
            if last is None or received_at != last.received_at:
                self._siblings.clear()
            elif camera_at in self._siblings:
                # Other clock domains may have reset the model in between.
                # Reuse the published decision without undoing that reset.
                if _observation is not None:
                    _observation.clock(len(self._deltas), sibling=True)
                return self._siblings[camera_at]

            prior = sorted(self._deltas)
            baseline = prior[max(0, int(len(prior) * 0.1) - 1)] if prior else None
            reason = "clock_model_warming"
            if baseline is not None and abs(delta - baseline) > 30.0:
                reason = "camera_clock_discontinuity"
            elif last and received_at <= last.received_at:
                reason = "camera_time_conflict"
            elif last and last.camera_event_at is not None:
                if camera_at < last.camera_event_at:
                    reason = "camera_time_reversed"
                elif camera_at == last.camera_event_at:
                    reason = "camera_time_repeated"

            if reason != "clock_model_warming":
                # Coarse clocks can repeat across adjacent callbacks. Ignore that
                # vote, but require fresh evidence after a reversal or domain jump.
                if reason != "camera_time_repeated":
                    self._deltas.clear()
                baseline = None
            else:
                self._deltas.append(delta)
            if _observation is not None:
                _observation.clock(len(self._deltas), vote=reason == "clock_model_warming")

            if last is None and abs(delta) <= 5.0:
                sampling_at = min(camera_at, received_at)
                estimated_offset = 0.0
                delivery_delay = max(0.0, delta)
                reason = (
                    "plausible_camera_time"
                    if camera_at <= received_at
                    else "future_camera_time_clamped"
                )
            elif baseline is not None and len(prior) >= self._warmup_samples:
                estimated_offset = baseline
                delivery_delay = max(0.0, delta - baseline)
                corrected_epoch = camera_at.timestamp() + baseline
                if corrected_epoch > received_epoch:
                    corrected_epoch = received_epoch
                    reason = "camera_clock_corrected_clamped"
                else:
                    reason = "camera_clock_corrected"
                sampling_at = datetime.fromtimestamp(corrected_epoch, timezone.utc)
            else:
                sampling_at = received_at
                estimated_offset = None
                delivery_delay = None
            self._last = MotionEventTiming(
                sampling_at=sampling_at,
                received_at=received_at,
                camera_event_at=camera_at,
                camera_to_receive_delta_seconds=round(delta, 3),
                estimated_clock_offset_seconds=(
                    round(estimated_offset, 3) if estimated_offset is not None else None
                ),
                estimated_delivery_delay_seconds=(
                    round(delivery_delay, 3) if delivery_delay is not None else None
                ),
                selection_reason=reason,
            )
            if len(self._siblings) < self._SIBLING_LIMIT:
                self._siblings[camera_at] = self._last
            return self._last

    def status(self) -> dict[str, float | int | None]:
        with self._lock:
            ordered = sorted(self._deltas)
        baseline = (
            ordered[max(0, int(len(ordered) * 0.1) - 1)]
            if ordered
            else None
        )
        return {
            "samples": len(ordered),
            "estimated_clock_offset_seconds": (
                round(baseline, 3) if baseline is not None else None
            ),
        }


class MotionEventIngressService:
    """Convert external notifications into evidence and queued typed triggers."""

    def __init__(
        self,
        *,
        camera_id: str,
        events: MotionEventCoordinator,
        qualification: MotionIngressQualification,
        state: MotionIngressState,
        epoch_now: Callable[[], float] = time.time,
        model_labels: Callable[[], list[str]] | None = None,
    ) -> None:
        self.camera_id = camera_id
        self.events = events
        self.qualification = qualification
        self.state = state
        self.epoch_now = epoch_now
        self.model_labels = model_labels or (lambda: [])
        self.event_clock = MotionEventClock()
        self._doorbell_lock = threading.Lock()
        self._doorbell_accepted: deque[float] = deque()
        self._activity_lock = threading.Lock()
        self._activity_instance = uuid.uuid4().hex
        self._sequence = 0
        self._projection_failures = 0
        self._activity: deque[dict[str, Any]] = deque(maxlen=32)

    def ingress_activity(self, limit: int = 32) -> dict[str, Any]:
        """Owner socket only. Sequence is completion order, independent of Push history."""
        with self._activity_lock:
            sequence = self._sequence
            failures = self._projection_failures
            rows = list(self._activity)
        count = min(len(rows), max(0, limit))
        return {
            "instance": self._activity_instance,
            "sequence": sequence,
            "evicted": sequence - len(rows),
            "projection_failures": failures,
            "truncated": count < len(rows),
            "rows": [row.copy() for row in rows[len(rows) - count:]],
        }

    def _finish_ingress(
        self, observation: _IngressObservation, topic: str,
        active: bool = True, event_at: datetime | None = None,
    ) -> None:
        try:
            self._record(observation, topic, active, event_at)
        except Exception:
            # Diagnostics must never alter admission or mask a pipeline error.
            # Keep a count only, since the exception could contain raw input.
            with self._activity_lock:
                self._projection_failures = min(2**63 - 1, self._projection_failures + 1)
        finally:
            if observation.generation is not None:
                self.state.end_ingress(observation.generation)

    def _record(
        self, observation: _IngressObservation, topic: str, active: bool, event_at: datetime | None,
    ) -> None:
        timing = observation.timing
        if timing is not None:
            receipt, camera = timing.received_at, timing.camera_event_at
        else:
            # A doorbell can be suppressed before resolution. Preserve its clocks
            # without resolving it or adding a vote. Never mask an invalid receipt.
            received = observation.received_epoch
            try:
                receipt = datetime.fromtimestamp(received, timezone.utc) if received is not None else None
                camera = (
                    self._utc(event_at) if observation.kind in ("camera", "doorbell")
                    and isinstance(event_at, datetime) else None
                )
            except (ValueError, OverflowError, OSError, TypeError):
                receipt = camera = None
        reason = timing.selection_reason if timing else None
        row = {
            "kind": observation.kind,
            "generation": observation.generation,
            "active": bool(active),
            "topic_tag": _tag(str(topic or "")),
            "intent_tag": _tag(observation.intent_id) if observation.intent_id is not None else None,
            "outcome": observation.outcome if observation.generation is not None else "not_accepting",
            "episode_reason": observation.episode_reason,
            "clock_samples": observation.clock_samples,
            "clock_vote": observation.clock_vote,
            "sibling_reused": observation.sibling_reused,
            "received_at": receipt.isoformat() if receipt else None,
            "camera_event_at": camera.isoformat() if camera else None,
            "sampling_at": timing.sampling_at.isoformat() if timing else None,
            "selection_reason": reason if reason in _TIMING_REASONS else None,
            "camera_to_receive_delta_seconds": timing.camera_to_receive_delta_seconds if timing else None,
            "estimated_clock_offset_seconds": timing.estimated_clock_offset_seconds if timing else None,
            "estimated_delivery_delay_seconds": timing.estimated_delivery_delay_seconds if timing else None,
        }
        with self._activity_lock:
            sequence = self._sequence + 1
            row["sequence"] = sequence
            self._activity.append(row)
            self._sequence = sequence

    def push_history(self) -> PushHistory:
        """Capture after the listener has fenced and drained the old target."""
        with self._doorbell_lock:
            accepted = tuple(self._doorbell_accepted)
        deltas, last, siblings = self.event_clock.snapshot()
        return PushHistory(self.camera_id, deltas, accepted, last, siblings)

    def restore_push_history(self, history: PushHistory) -> None:
        """Restore before replay, after the caller checks endpoint and policy."""
        if history.camera_id != self.camera_id:
            raise ValueError("ONVIF history belongs to a different camera")
        self.event_clock.restore(history.clock_deltas, history.last_timing, history.sibling_timings)
        with self._doorbell_lock:
            self._doorbell_accepted.clear()
            self._doorbell_accepted.extend(history.accepted_presses)

    def reset_push_history(self) -> None:
        self.restore_push_history(PushHistory(self.camera_id, (), ()))

    def handle(
        self,
        topic: str = "manual",
        message: str = "",
        event_at: datetime | None = None,
        *,
        active: bool = True,
        received_epoch: float | None = None,
    ) -> None:
        generation = self.state.begin_ingress()
        observation = _IngressObservation("camera", generation, received_epoch)
        try:
            manual = is_manual_topic(topic)
            if manual:
                observation.kind = "manual"
            if generation is None:
                return
            received_at = self.epoch_now() if received_epoch is None else received_epoch
            observation.received_epoch = received_at
            receipt_time = datetime.fromtimestamp(received_at, timezone.utc)
            self.state.set_last_motion_at(receipt_time.isoformat())
            if manual:
                normalized_event_at = self._utc(event_at or receipt_time)
                event_timing = MotionEventTiming(
                    sampling_at=normalized_event_at,
                    received_at=receipt_time,
                    selection_reason="manual_time",
                )
            else:
                event_timing = self.event_clock.resolve(event_at, received_at, _observation=observation)
                normalized_event_at = event_timing.sampling_at
            observation.timing = event_timing

            if not active:
                self.events.episode_controller.note_motion_inactive(
                    observed_monotonic=time.monotonic(),
                    generation=generation,
                )
                observation.outcome = "inactive"
                return

            self.qualification.observe_event(
                topic, message, normalized_event_at, received_at
            )
            if self.qualification.settings()[0] == "adaptive" and not manual:
                # Camera notices remain diagnostic evidence in visual-trigger mode,
                # but cannot create object-detection jobs.
                observation.outcome = "policy_only"
                return
            self.state.publish_event(
                "motion",
                MotionObserved(
                    camera_id=self.camera_id,
                    timestamp=normalized_event_at.isoformat(),
                    source="manual" if manual else "onvif",
                ).to_payload() | {"event_timing": event_timing.to_payload()},
            )
            episode = self.events.episode_controller.observe_camera(
                CameraNotice(
                    camera_id=self.camera_id,
                    event_at=normalized_event_at.timestamp(),
                    observed_monotonic=time.monotonic(),
                    topic=topic,
                    message=message,
                    manual=manual,
                    received_epoch=received_at,
                    event_timing=event_timing,
                    model_labels=tuple(self.model_labels()) if not manual else (),
                ),
                generation=generation,
            )
            self._submit_reservation(episode, observation)
        finally:
            self._finish_ingress(observation, topic, active, event_at)

    def handle_speech(self, started_at: datetime, *, message: str = "") -> bool:
        """Ask for an incident check because the camera heard confirmed speech.

        Speech is not camera motion: it never sets ``last_motion_at``, never
        publishes a motion activity event (the Home Assistant Motion sensor),
        is not recorded as ONVIF evidence, never feeds the camera clock model
        (its time comes from SurvNG's clock), and is admitted in every
        qualification mode. Returns True when a detection check was queued.
        """
        generation = self.state.begin_ingress()
        observation = _IngressObservation("speech", generation)
        try:
            if generation is None:
                return False
            received_at = self.epoch_now()
            observation.received_epoch = received_at
            receipt_time = datetime.fromtimestamp(received_at, timezone.utc)
            event_at = self._utc(started_at)
            event_timing = MotionEventTiming(
                sampling_at=event_at,
                received_at=receipt_time,
                selection_reason="speech_time",
            )
            observation.timing = event_timing
            episode = self.events.episode_controller.observe_speech(
                CameraNotice(
                    camera_id=self.camera_id,
                    event_at=event_at.timestamp(),
                    observed_monotonic=time.monotonic(),
                    topic=SPEECH_TOPIC,
                    message=message,
                    received_epoch=received_at,
                    event_timing=event_timing,
                ),
                generation=generation,
            )
            return self._submit_reservation(episode, observation)
        finally:
            self._finish_ingress(observation, SPEECH_TOPIC)

    def handle_doorbell(
        self,
        event_at: datetime | None,
        *,
        source_topic: str,
        message: str = "",
        cooldown_seconds: float = 30.0,
        max_per_5m: int = 5,
        received_epoch: float | None = None,
        received_monotonic: float | None = None,
    ) -> bool:
        """Queue an incident check for a recognized doorbell press.

        A press is not camera motion, like speech: it never sets
        ``last_motion_at``, publishes no motion activity event, and is
        admitted in every qualification mode. Unlike speech it goes straight
        to the decision queue instead of through the episode controller, so a
        press can never be folded into a detection request that is already
        running: every accepted press gets its own decision. Returns True when
        the check was queued.
        """
        generation = self.state.begin_ingress()
        observation = _IngressObservation("doorbell", generation, received_epoch)
        reserved_at: float | None = None
        queued = False
        try:
            if generation is None:
                return False
            now = self.epoch_now()
            received_at = now if received_epoch is None else received_epoch
            observation.received_epoch = received_at
            # Replay can drain several presses together. Preserve their receipt
            # spacing without changing the monotonic clock used by live presses.
            monotonic_now = received_monotonic
            if monotonic_now is None:
                monotonic_now = time.monotonic() - max(0.0, now - received_at)
            with self._doorbell_lock:
                accepted = self._doorbell_accepted
                # The configured cooldown can exceed the five-minute budget.
                if accepted and monotonic_now - accepted[-1] < max(0.0, cooldown_seconds):
                    self.state.increment_stat("doorbell_cooldown_dropped", 1)
                    observation.outcome = "cooldown"
                    return False
                while accepted and monotonic_now - accepted[0] > 300.0:
                    accepted.popleft()
                if len(accepted) >= max(1, int(max_per_5m)):
                    self.state.increment_stat("doorbell_rate_limited", 1)
                    observation.outcome = "rate_limited"
                    return False
                accepted.append(monotonic_now)
                reserved_at = monotonic_now
            event_timing = self.event_clock.resolve(event_at, received_at, _observation=observation)
            observation.timing = event_timing
            queued = self.enqueue(MotionTrigger(
                topic=DOORBELL_TOPIC,
                message=message,
                event_at=event_timing.sampling_at,
                received_at=received_at,
                event_timing=event_timing,
                source_topic=str(source_topic or "")[:1024],
            ), evict_oldest=False)
            observation.outcome = "queued" if queued else "rejected"
            return queued
        finally:
            if reserved_at is not None and not queued:
                # Enqueue may raise or finish after another press. Refund
                # only this reservation if the window has not pruned it.
                with self._doorbell_lock:
                    if reserved_at in self._doorbell_accepted:
                        self._doorbell_accepted.remove(reserved_at)
            self._finish_ingress(observation, source_topic, event_at=event_at)

    def wait_idle(self, timeout: float) -> bool:
        """Wait until every callback admitted for this generation has returned."""
        return self.state.wait_ingress_idle(timeout)

    def in_flight(self) -> int:
        return self.state.ingress_in_flight()

    def timing_status(self) -> dict[str, float | int | None]:
        return self.event_clock.status()

    def enqueue(
        self,
        trigger: MotionTrigger | Mapping[str, Any],
        *,
        evict_oldest: bool = True,
    ) -> bool:
        return self.events.enqueue(
            trigger,
            evict_oldest=evict_oldest,
            on_trigger=lambda name: self.state.increment_stat(name, 1),
            on_drop=lambda name: self.state.increment_stat(name, 1),
        )

    def _submit_reservation(
        self, decision: EpisodeDecision, observation: _IngressObservation,
    ) -> bool:
        observation.episode_reason = decision.reason.value
        if decision.intent is not None:
            observation.intent_id = decision.intent.intent_id

        def enqueue(trigger: MotionTrigger) -> bool:
            queued = self.enqueue(trigger, evict_oldest=False)
            # A successful replacement is a different reservation. Do not
            # attribute its queue result to this caller's failed attempt.
            if decision.intent and trigger.detection_intent_id == decision.intent.intent_id:
                observation.outcome = "queued" if queued else "rejected"
            return queued

        queued = submit_episode_reservation(
            decision, self.events.episode_controller, enqueue, self.qualification.settings,
        )
        if decision.reason is EpisodeDecisionReason.MERGED_WITH_REQUEST:
            observation.outcome = "merged"
        elif decision.reason is EpisodeDecisionReason.STALE_GENERATION:
            observation.outcome = "stale_generation"
        elif observation.outcome == "failed":
            observation.outcome = "suppressed"
        return queued

    @staticmethod
    def _utc(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


def submit_episode_reservation(
    decision: EpisodeDecision,
    controller: MotionEpisodeController,
    enqueue: Callable[[MotionTrigger], bool],
    settings: Callable[[], tuple[str, str, int]],
) -> bool:
    """Submit the selected source and settle every reservation, even on errors.

    Return only this source's result. A merged replacement owns its own intent
    and may still be admitted when this caller's queue write failed.
    """
    if decision.reason not in {
        EpisodeDecisionReason.REQUEST_RESERVED,
        EpisodeDecisionReason.FOLLOWUP_RESERVED,
    } or decision.intent is None:
        return False
    intent = decision.intent
    queued = False
    try:
        if intent.primary_source is MotionSource.EMA:
            trigger = _ema_fallback_trigger(intent, settings()[0])
        else:
            trigger = _notice_trigger(intent)
        queued = enqueue(trigger)
        return queued
    finally:
        replacement = controller.acknowledge_admission(
            intent.intent_id,
            admitted=queued,
            occurred_monotonic=time.monotonic(),
            expected_episode_id=intent.episode_id,
        )
        if not queued:
            # The controller excludes failed sources until this chain ends.
            submit_episode_reservation(replacement, controller, enqueue, settings)


def _notice_trigger(intent: DetectionIntent) -> MotionTrigger:
    notice = intent.speech_notice if intent.primary_source is MotionSource.SPEECH else intent.camera_notice
    if notice is None:
        raise ValueError("reserved motion source has no notice")
    timing = notice.event_timing
    received = notice.received_epoch
    if received is None:
        received = timing.received_at.timestamp() if timing else time.time()
    reports = (
        camera_semantic_reports(notice.topic, notice.message, notice.model_labels)
        if intent.primary_source is MotionSource.CAMERA else []
    )
    return MotionTrigger(
        topic=notice.topic,
        message=notice.message,
        event_at=timing.sampling_at if timing else datetime.fromtimestamp(notice.event_at, timezone.utc),
        received_at=received,
        event_timing=timing,
        episode_id=intent.episode_id,
        detection_intent_id=intent.intent_id,
        lifecycle_generation=intent.generation,
        camera_semantics={"reports": reports} if reports else None,
    )


def _ema_fallback_trigger(intent: DetectionIntent, mode: str) -> MotionTrigger:
    qualified = intent.ema
    if qualified is None:
        raise ValueError("reserved EMA source has no evidence")
    result = qualified.result
    fallback_result = MotionQualificationResult(
        accepted=True,
        score=result.score,
        threshold=result.threshold,
        reason=(
            result.reason
            if result.reason == "illumination_verification_probe"
            else "ema_v2_qualified"
        ),
        frame_count=result.frame_count,
        features={
            **result.features,
            "visual_backup": mode == "camera_rescue",
            "active_event_followup": False,
            "ema_v2": True,
            "motion_episode_id": intent.episode_id,
            "visual_backup_required_score": round(
                qualified.required_score, 4
            ),
            "visual_backup_consecutive": qualified.qualifying_samples,
            "visual_backup_window_samples": qualified.window_samples,
            "visual_backup_grace_seconds": max(
                0.0, qualified.captured_at - qualified.candidate_started_at
            ),
        },
        telemetry=dict(result.telemetry),
    )
    return MotionTrigger(
        topic=(
            ADAPTIVE_VISUAL_BACKUP_TOPIC
            if mode == "camera_rescue"
            else ADAPTIVE_MOTION_TOPIC
        ),
        message="EMA fallback after camera admission failure",
        event_at=datetime.fromtimestamp(
            qualified.captured_at, timezone.utc
        ),
        received_at=qualified.captured_at,
        prequalified=fallback_result,
        episode_id=intent.episode_id,
        detection_intent_id=intent.intent_id,
        lifecycle_generation=intent.generation,
        evidence_frame_at_epoch=(
            qualified.evidence_frame_at_epoch
            if qualified.evidence_frame_at_epoch is not None
            else qualified.captured_at
        ),
        evidence_frame_sequence=qualified.evidence_frame_sequence,
        evidence_capture_generation=(
            qualified.evidence_capture_generation
        ),
    )
