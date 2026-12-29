"""Admission and normalization of external camera motion notifications."""

from __future__ import annotations

import time
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Protocol

from .motion import MotionQualificationResult
from .camera_semantics import camera_semantic_reports
from .motion_events import MotionEventCoordinator, MotionEventTiming, MotionTrigger
from .domain_events import MotionObserved
from .ema_v2 import CameraNotice, EpisodeDecision, EpisodeDecisionReason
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
    ) -> MotionEventTiming:
        received_at = datetime.fromtimestamp(received_epoch, timezone.utc)
        if camera_event_at is None:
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
        if generation is None:
            return
        try:
            received_at = self.epoch_now() if received_epoch is None else received_epoch
            receipt_time = datetime.fromtimestamp(received_at, timezone.utc)
            self.state.set_last_motion_at(receipt_time.isoformat())
            manual = is_manual_topic(topic)
            if manual:
                normalized_event_at = self._utc(event_at or receipt_time)
                event_timing = MotionEventTiming(
                    sampling_at=normalized_event_at,
                    received_at=receipt_time,
                    selection_reason="manual_time",
                )
            else:
                event_timing = self.event_clock.resolve(event_at, received_at)
                normalized_event_at = event_timing.sampling_at

            if not active:
                self.events.episode_controller.note_motion_inactive(
                    observed_monotonic=time.monotonic(),
                    generation=generation,
                )
                return

            self.qualification.observe_event(
                topic, message, normalized_event_at, received_at
            )
            if self.qualification.settings()[0] == "adaptive" and not manual:
                # Camera notices remain diagnostic evidence in visual-trigger mode,
                # but cannot create object-detection jobs.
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
                ),
                generation=generation,
            )
            if episode.reason not in {
                EpisodeDecisionReason.REQUEST_RESERVED,
                EpisodeDecisionReason.FOLLOWUP_RESERVED,
            }:
                return
            intent = episode.intent
            if intent is None:
                return
            queued = False
            try:
                semantic_reports = camera_semantic_reports(
                    topic, message, self.model_labels()
                )
                queued = self.enqueue(MotionTrigger(
                    topic=topic,
                    message=message,
                    event_at=normalized_event_at,
                    received_at=received_at,
                    event_timing=event_timing,
                    episode_id=intent.episode_id,
                    detection_intent_id=intent.intent_id,
                    lifecycle_generation=intent.generation,
                    camera_semantics=(
                        {"reports": semantic_reports} if semantic_reports else None
                    ),
                ), evict_oldest=False)
            finally:
                admission = self.events.episode_controller.acknowledge_admission(
                    intent.intent_id,
                    admitted=queued,
                    occurred_monotonic=time.monotonic(),
                )
                if not queued:
                    self._enqueue_ema_fallback(admission)
        finally:
            self.state.end_ingress(generation)

    def handle_speech(self, started_at: datetime, *, message: str = "") -> bool:
        """Ask for an incident check because the camera heard confirmed speech.

        Speech is not camera motion: it never sets ``last_motion_at``, never
        publishes a motion activity event (the Home Assistant Motion sensor),
        is not recorded as ONVIF evidence, never feeds the camera clock model
        (its time comes from SurvNG's clock), and is admitted in every
        qualification mode. Returns True when a detection check was queued.
        """
        generation = self.state.begin_ingress()
        if generation is None:
            return False
        try:
            received_at = self.epoch_now()
            receipt_time = datetime.fromtimestamp(received_at, timezone.utc)
            event_at = self._utc(started_at)
            event_timing = MotionEventTiming(
                sampling_at=event_at,
                received_at=receipt_time,
                selection_reason="speech_time",
            )
            episode = self.events.episode_controller.observe_speech(
                CameraNotice(
                    camera_id=self.camera_id,
                    event_at=event_at.timestamp(),
                    observed_monotonic=time.monotonic(),
                    topic=SPEECH_TOPIC,
                    message=message,
                ),
                generation=generation,
            )
            if episode.reason not in {
                EpisodeDecisionReason.REQUEST_RESERVED,
                EpisodeDecisionReason.FOLLOWUP_RESERVED,
            }:
                return False
            intent = episode.intent
            if intent is None:
                return False
            queued = False
            try:
                queued = self.enqueue(MotionTrigger(
                    topic=SPEECH_TOPIC,
                    message=message,
                    event_at=event_at,
                    received_at=received_at,
                    event_timing=event_timing,
                    episode_id=intent.episode_id,
                    detection_intent_id=intent.intent_id,
                    lifecycle_generation=intent.generation,
                ), evict_oldest=False)
            finally:
                admission = self.events.episode_controller.acknowledge_admission(
                    intent.intent_id,
                    admitted=queued,
                    occurred_monotonic=time.monotonic(),
                )
                if not queued:
                    self._enqueue_ema_fallback(admission)
            return queued
        finally:
            self.state.end_ingress(generation)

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
        if generation is None:
            return False
        try:
            now = self.epoch_now()
            received_at = now if received_epoch is None else received_epoch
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
                    return False
                while accepted and monotonic_now - accepted[0] > 300.0:
                    accepted.popleft()
                if len(accepted) >= max(1, int(max_per_5m)):
                    self.state.increment_stat("doorbell_rate_limited", 1)
                    return False
                accepted.append(monotonic_now)
            event_timing = self.event_clock.resolve(event_at, received_at)
            queued = self.enqueue(MotionTrigger(
                topic=DOORBELL_TOPIC,
                message=message,
                event_at=event_timing.sampling_at,
                received_at=received_at,
                event_timing=event_timing,
                source_topic=str(source_topic or "")[:1024],
            ), evict_oldest=False)
            if not queued:
                # Nothing was queued, so this press must not consume budget.
                with self._doorbell_lock:
                    if self._doorbell_accepted and self._doorbell_accepted[-1] == monotonic_now:
                        self._doorbell_accepted.pop()
            return queued
        finally:
            self.state.end_ingress(generation)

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

    def _enqueue_ema_fallback(self, admission: EpisodeDecision) -> None:
        """Deliver EMA evidence retained behind a failed camera reservation."""
        if admission.reason not in {
            EpisodeDecisionReason.REQUEST_RESERVED,
            EpisodeDecisionReason.FOLLOWUP_RESERVED,
        }:
            return
        intent = admission.intent
        if intent is None or intent.ema is None:
            return
        qualified = intent.ema
        result = qualified.result
        mode = self.qualification.settings()[0]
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
        queued = False
        try:
            queued = self.enqueue(
                MotionTrigger(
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
                ),
                evict_oldest=False,
            )
        finally:
            self.events.episode_controller.acknowledge_admission(
                intent.intent_id,
                admitted=queued,
                occurred_monotonic=time.monotonic(),
            )

    @staticmethod
    def _utc(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
