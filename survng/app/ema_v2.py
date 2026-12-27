"""EMAv2 signal qualification and unified motion-episode admission.

The image pipeline answers whether visual motion is credible.  This module owns
the two policy boundaries that follow that answer:

* :class:`EmaSignalConditioner` converts sampled scores into one qualified edge.
* :class:`MotionEpisodeController` merges qualified EMA and camera notices into
  one episode and reserves at most one object-detection request at a time.

Neither class owns a thread, queue, detector, or incident store.  Callers must
explicitly acknowledge whether a reserved request was admitted so an observed
ONVIF notice can never hide an EMA rescue whose work was actually lost.
"""

from __future__ import annotations

import math
import re
import threading
import uuid
from collections import deque
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Iterable

from .motion import MotionQualificationResult
VISUAL_BACKUP_EXCLUDED_REASONS = frozenset({
    "global_illumination_change",
    "illumination_change",
    "insect_like_motion",
    "persistent_scene_motion",
    "stationary_foreground",
    "stationary_region",
})
UNSTABLE_BASELINE_REASONS = frozenset({
    "global_illumination_change",
    "illumination_change",
    "insufficient_frames",
    "validation_unavailable_fail_open",
})


@dataclass(frozen=True, slots=True)
class EmaPolicy:
    warmup_seconds: float
    grace_seconds: float
    minimum_score: float
    score_margin: float
    minimum_consecutive: int
    cooldown_seconds: float
    maximum_triggers_5m: int
    sample_fps: float
    background_fps: float


class EmaSignalAction(StrEnum):
    DISABLED = "disabled"
    LEARNING = "learning"
    REJECTED = "rejected"
    ACCUMULATING = "accumulating"
    QUALIFIED = "qualified"


@dataclass(frozen=True, slots=True)
class EmaQualified:
    camera_id: str
    captured_at: float
    observed_monotonic: float
    result: MotionQualificationResult
    required_score: float
    qualifying_samples: int
    window_samples: int
    candidate_started_at: float
    evidence_frame_at_epoch: float | None = None
    evidence_frame_sequence: int = 0
    evidence_capture_generation: int = 0


@dataclass(frozen=True, slots=True)
class EmaSignalDecision:
    action: EmaSignalAction
    result: MotionQualificationResult
    required_score: float
    scene_ready: bool
    qualifying_samples: int = 0
    window_samples: int = 0
    qualified: EmaQualified | None = None
    readiness_audit_needed: bool = False
    count_nonpromotion: bool = False


@dataclass(frozen=True, slots=True)
class _SignalSample:
    captured_at: float
    strong: bool


class EmaSignalConditioner:
    """Turn raw EMA scores into a tolerant, deterministic qualified edge.

    Readiness is based on elapsed learning time and observed samples rather than
    requiring a quiet scene.  Persistence uses a bounded k-of-n window so one
    borderline frame cannot erase an otherwise continuous real-world episode.
    """

    def __init__(self, camera_id: str) -> None:
        self.camera_id = camera_id
        self.reset()

    def reset(self) -> None:
        self.analysis_started_at: float | None = None
        self.observation_count = 0
        self.scene_ready = False
        self.readiness_audited = False
        self._samples: deque[_SignalSample] = deque()

    def clear_candidate(self) -> None:
        """Forget only pending persistence while preserving scene readiness."""
        self._samples.clear()

    def evaluate(
        self,
        result: MotionQualificationResult,
        captured_at: float,
        observed_monotonic: float,
        policy: EmaPolicy,
        *,
        detection_enabled: bool,
    ) -> EmaSignalDecision:
        self._validate_clock(captured_at, "captured_at")
        self._validate_clock(observed_monotonic, "observed_monotonic")
        required_score = max(
            policy.minimum_score,
            float(result.threshold) + policy.score_margin,
        )
        if not detection_enabled:
            self._samples.clear()
            return EmaSignalDecision(
                EmaSignalAction.DISABLED,
                result,
                required_score,
                self.scene_ready,
            )

        if self.analysis_started_at is None or captured_at < self.analysis_started_at:
            self.reset()
            self.analysis_started_at = captured_at
        self.observation_count += 1
        minimum_learning_samples = max(3, policy.minimum_consecutive)
        if (
            captured_at - self.analysis_started_at >= policy.warmup_seconds
            and self.observation_count >= minimum_learning_samples
        ):
            self.scene_ready = True

        strong = bool(
            result.accepted
            and result.score >= required_score
            and result.reason not in VISUAL_BACKUP_EXCLUDED_REASONS
        )
        if not self.scene_ready:
            audit_needed = bool(strong and not self.readiness_audited)
            self.readiness_audited = self.readiness_audited or audit_needed
            self._samples.clear()
            return EmaSignalDecision(
                EmaSignalAction.LEARNING,
                result,
                required_score,
                False,
                readiness_audit_needed=audit_needed,
            )

        expected_interval = 1.0 / max(
            0.5, min(policy.sample_fps, policy.background_fps)
        )
        if (
            self._samples
            and captured_at - self._samples[-1].captured_at > expected_interval * 2.5
        ):
            self._samples.clear()
        self._samples.append(_SignalSample(captured_at, strong))
        # Keep enough history to represent the configured elapsed grace period.
        # A fixed ``minimum_consecutive + 1`` window made longer grace values
        # impossible to satisfy regardless of how long motion persisted.
        grace_samples = math.ceil(policy.grace_seconds / expected_interval) + 2
        maximum_samples = max(
            policy.minimum_consecutive + 1,
            grace_samples,
            3,
        )
        while len(self._samples) > maximum_samples:
            self._samples.popleft()

        qualifying = sum(sample.strong for sample in self._samples)
        strong_times = [sample.captured_at for sample in self._samples if sample.strong]
        persistence = (
            strong_times[-1] - strong_times[0] if len(strong_times) >= 2 else 0.0
        )
        if (
            qualifying >= policy.minimum_consecutive
            and persistence >= policy.grace_seconds
        ):
            qualified = EmaQualified(
                camera_id=self.camera_id,
                captured_at=captured_at,
                observed_monotonic=observed_monotonic,
                result=result,
                required_score=required_score,
                qualifying_samples=qualifying,
                window_samples=len(self._samples),
                candidate_started_at=strong_times[0],
            )
            self._samples.clear()
            return EmaSignalDecision(
                EmaSignalAction.QUALIFIED,
                result,
                required_score,
                True,
                qualifying_samples=qualifying,
                window_samples=qualified.window_samples,
                qualified=qualified,
            )
        if strong or any(sample.strong for sample in self._samples):
            return EmaSignalDecision(
                EmaSignalAction.ACCUMULATING,
                result,
                required_score,
                True,
                qualifying_samples=qualifying,
                window_samples=len(self._samples),
            )
        # Preserve only a short weak sample as dropout context; a known nuisance
        # or unstable baseline must not accumulate toward a later qualification.
        if (
            result.reason in VISUAL_BACKUP_EXCLUDED_REASONS
            or result.reason in UNSTABLE_BASELINE_REASONS
        ):
            self._samples.clear()
        return EmaSignalDecision(
            EmaSignalAction.REJECTED,
            result,
            required_score,
            True,
            window_samples=len(self._samples),
            count_nonpromotion=bool(result.accepted),
        )

    def snapshot(self) -> dict[str, object]:
        return {
            "scene_ready": self.scene_ready,
            "learning_observations": self.observation_count,
            "candidate_samples": len(self._samples),
            "candidate_qualifying_samples": sum(
                sample.strong for sample in self._samples
            ),
        }

    @staticmethod
    def _validate_clock(value: float, name: str) -> None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError(f"{name} must be numeric")
        if not math.isfinite(float(value)):
            raise ValueError(f"{name} must be finite")


class MotionSource(StrEnum):
    CAMERA = "camera"
    EMA = "ema"
    MANUAL = "manual"
    # Confirmed speech from the camera's audio. Kept apart from CAMERA so it
    # never replaces a retained ONVIF notice or counts as camera motion.
    SPEECH = "speech"


# Some cameras (Tapo) repeat "motion is on" every second instead of sending it
# once. From this many identical notices, each within the gap of the one before,
# they are one continuing motion rather than new starts.
CAMERA_REPEAT_MINIMUM_NOTICES = 3
CAMERA_REPEAT_GAP_SECONDS = 5.0
CAMERA_REPEAT_MAXIMUM_KEYS = 32
# Raw XML only. The parsed fallback text embeds object addresses, so repeats
# rarely look identical there and keep being checked each time.
_NOTICE_TIME = re.compile(r"""\bUtcTime\s*=\s*(?:"[^"]*"|'[^']*')""")


@dataclass(slots=True)
class _CameraRepeat:
    count: int
    seen_monotonic: float
    # When this very notice last started a request; None while it never has.
    checked_monotonic: float | None = None


class DetectionRequestStatus(StrEnum):
    RESERVED = "reserved"
    ADMITTED = "admitted"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    ABORTED = "aborted"


class EpisodeDecisionReason(StrEnum):
    REQUEST_RESERVED = "request_reserved"
    MERGED_WITH_REQUEST = "merged_with_request"
    COOLDOWN_ACTIVE = "cooldown_active"
    REQUEST_ABORTED = "request_aborted"
    REQUEST_ADMITTED = "request_admitted"
    REQUEST_RUNNING = "request_running"
    REQUEST_COMPLETED = "request_completed"
    DETECTOR_FAILED = "detector_failed"
    FOLLOWUP_RESERVED = "followup_reserved"
    FOLLOWUP_DUPLICATE = "followup_duplicate"
    FOLLOWUP_RATE_LIMITED = "followup_rate_limited"
    FOLLOWUP_LIMIT_REACHED = "followup_limit_reached"
    EMA_RATE_LIMITED = "ema_rate_limited"
    STALE_GENERATION = "stale_generation"


@dataclass(frozen=True, slots=True)
class CameraNotice:
    camera_id: str
    event_at: float
    observed_monotonic: float
    topic: str
    message: str = ""
    manual: bool = False


@dataclass(frozen=True, slots=True)
class DetectionIntent:
    intent_id: str
    episode_id: str
    camera_id: str
    generation: int
    event_at: float
    created_monotonic: float
    primary_source: MotionSource
    sources: tuple[MotionSource, ...]
    followup: bool = False
    ema: EmaQualified | None = None
    camera_notice: CameraNotice | None = None
    speech_notice: CameraNotice | None = None
    # A live-frame-only recheck of an episode that has not produced an
    # incident. It bypasses EMA cooldown/budget and recorded refinement.
    live_probe: bool = False


@dataclass(frozen=True, slots=True)
class EpisodeTransition:
    episode_id: str
    generation: int
    occurred_monotonic: float
    reason: EpisodeDecisionReason
    source: MotionSource
    intent_id: str | None = None


@dataclass(slots=True)
class _Episode:
    episode_id: str
    sequence: int
    generation: int
    started_monotonic: float
    updated_monotonic: float
    # Observations explain the episode; only admitted sources are allowed to
    # influence the authority of detector work downstream.
    sources: set[MotionSource] = field(default_factory=set)
    admitted_sources: set[MotionSource] = field(default_factory=set)
    failed_admission_sources: set[MotionSource] = field(default_factory=set)
    pending_sources: set[MotionSource] = field(default_factory=set)
    ema: EmaQualified | None = None
    camera_notice: CameraNotice | None = None
    speech_notice: CameraNotice | None = None
    intent: DetectionIntent | None = None
    status: DetectionRequestStatus | None = None
    admission_acknowledged: bool = False
    completed_monotonic: float | None = None
    request_count: int = 0
    intent_sequence: int = 0
    followup_count: int = 0
    live_probe_count: int = 0
    last_request_monotonic: float = 0.0
    known_track_ids: set[int] = field(default_factory=set)
    covered_regions: list[tuple[float, float, float, float]] = field(
        default_factory=list
    )
    incident_event_id: int | None = None


@dataclass(frozen=True, slots=True)
class EpisodeDecision:
    reason: EpisodeDecisionReason
    episode_id: str
    intent: DetectionIntent | None = None


class MotionEpisodeController:
    """Sole owner of cross-source episode identity and detector admission."""

    def __init__(
        self,
        camera_id: str,
        *,
        episode_gap_seconds: float = 30.0,
        cooldown_seconds: float = 0.0,
        maximum_ema_requests_5m: int = 3,
        transition_limit: int = 256,
        maximum_followups: int = 2,
        minimum_followup_interval_seconds: float = 1.5,
        followup_maximum_overlap: float = 0.10,
        followup_minimum_center_distance: float = 0.10,
        maximum_live_probes: int = 12,
        live_probe_interval_seconds: float = 3.0,
        camera_repeat_interval_seconds: float = 3.0,
        incarnation_id: str | None = None,
    ) -> None:
        self.camera_id = camera_id
        # Generations and episode sequences are intentionally runtime-local.
        # Namespace them with a fresh controller incarnation so durable intent
        # identities can never be reused after a process restart or camera
        # runtime replacement.
        self.incarnation_id = incarnation_id or uuid.uuid4().hex
        self.episode_gap_seconds = max(0.1, float(episode_gap_seconds))
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self.maximum_ema_requests_5m = max(1, int(maximum_ema_requests_5m))
        self.maximum_followups = max(0, int(maximum_followups))
        self.minimum_followup_interval_seconds = max(
            0.0, float(minimum_followup_interval_seconds)
        )
        self.followup_maximum_overlap = min(
            1.0, max(0.0, float(followup_maximum_overlap))
        )
        self.followup_minimum_center_distance = min(
            1.0, max(0.0, float(followup_minimum_center_distance))
        )
        self.maximum_live_probes = max(0, int(maximum_live_probes))
        self.live_probe_interval_seconds = max(
            0.0, float(live_probe_interval_seconds)
        )
        # How often a continuing camera motion is checked again. Short, because
        # motion that ends sooner gets no further check from the camera.
        self.camera_repeat_interval_seconds = max(
            0.0, float(camera_repeat_interval_seconds)
        )
        # Identical running notices, by topic and message without its time.
        self._camera_repeats: dict[tuple[str, str], _CameraRepeat] = {}
        self._lock = threading.RLock()
        self._generation = 0
        self._sequence = 0
        self._episode: _Episode | None = None
        self._last_completed_monotonic: float | None = None
        self._ema_admitted_times: deque[float] = deque()
        self._transitions: deque[EpisodeTransition] = deque(
            maxlen=max(16, transition_limit)
        )
        self._decision_counts = {reason.value: 0 for reason in EpisodeDecisionReason}

    def start_generation(self, generation: int) -> None:
        with self._lock:
            if generation < self._generation:
                raise ValueError("motion generation cannot move backwards")
            if generation != self._generation:
                self._generation = generation
                self._episode = None
                self._last_completed_monotonic = None
                self._ema_admitted_times.clear()
                self._camera_repeats.clear()

    def configure_rescue_policy(self, policy: EmaPolicy) -> None:
        """Apply effective per-camera EMA limits at the admission boundary."""
        with self._lock:
            self.cooldown_seconds = max(0.0, float(policy.cooldown_seconds))
            self.maximum_ema_requests_5m = max(
                1, int(policy.maximum_triggers_5m)
            )

    def observe_camera(
        self, notice: CameraNotice, *, generation: int
    ) -> EpisodeDecision:
        if notice.camera_id != self.camera_id:
            raise ValueError("camera notice belongs to another camera")
        source = MotionSource.MANUAL if notice.manual else MotionSource.CAMERA
        return self._observe(
            source,
            event_at=notice.event_at,
            observed_monotonic=notice.observed_monotonic,
            generation=generation,
            camera_notice=notice,
        )

    def observe_speech(
        self, notice: CameraNotice, *, generation: int
    ) -> EpisodeDecision:
        if notice.camera_id != self.camera_id:
            raise ValueError("speech notice belongs to another camera")
        return self._observe(
            MotionSource.SPEECH,
            event_at=notice.event_at,
            observed_monotonic=notice.observed_monotonic,
            generation=generation,
            speech_notice=notice,
        )

    def observe_ema(
        self, qualified: EmaQualified, *, generation: int
    ) -> EpisodeDecision:
        if qualified.camera_id != self.camera_id:
            raise ValueError("EMA evidence belongs to another camera")
        return self._observe(
            MotionSource.EMA,
            event_at=qualified.captured_at,
            observed_monotonic=qualified.observed_monotonic,
            generation=generation,
            ema=qualified,
        )

    def _observe(
        self,
        source: MotionSource,
        *,
        event_at: float,
        observed_monotonic: float,
        generation: int,
        ema: EmaQualified | None = None,
        camera_notice: CameraNotice | None = None,
        speech_notice: CameraNotice | None = None,
    ) -> EpisodeDecision:
        with self._lock:
            if generation != self._generation:
                return self._decision(
                    EpisodeDecisionReason.STALE_GENERATION,
                    source,
                    observed_monotonic,
                )
            episode = self._episode_for(observed_monotonic)
            episode.sources.add(source)
            # A fresh observation may retry a source whose earlier queue
            # admission failed.  Retain failures only long enough to prevent
            # an automatic cross-source handoff from cycling indefinitely.
            episode.failed_admission_sources.discard(source)
            episode.updated_monotonic = max(
                episode.updated_monotonic, observed_monotonic
            )
            if ema is not None:
                episode.ema = ema
            repeat = None
            if camera_notice is not None:
                episode.camera_notice = camera_notice
                repeat = self._count_camera_repeat(camera_notice)
            if speech_notice is not None:
                episode.speech_notice = speech_notice
            bypass_ema_limits = bool(
                ema is not None
                and ema.result.features.get("security_verification_bypass_limits")
            )
            if episode.status in {
                DetectionRequestStatus.RESERVED,
                DetectionRequestStatus.ADMITTED,
                DetectionRequestStatus.RUNNING,
            }:
                if episode.intent is not None:
                    if episode.status is DetectionRequestStatus.RESERVED:
                        episode.pending_sources.add(source)
                        request_sources = set(episode.intent.sources) | {source}
                    else:
                        episode.admitted_sources.add(source)
                        if ema is not None:
                            self._remember_ema(episode, ema)
                        request_sources = set(episode.admitted_sources)
                    episode.intent = DetectionIntent(
                        intent_id=episode.intent.intent_id,
                        episode_id=episode.intent.episode_id,
                        camera_id=episode.intent.camera_id,
                        generation=episode.intent.generation,
                        event_at=min(episode.intent.event_at, event_at),
                        created_monotonic=episode.intent.created_monotonic,
                        primary_source=episode.intent.primary_source,
                        sources=tuple(sorted(request_sources, key=str)),
                        followup=episode.intent.followup,
                        ema=episode.ema,
                        camera_notice=episode.camera_notice,
                        speech_notice=episode.speech_notice,
                        live_probe=episode.intent.live_probe,
                    )
                return self._decision(
                    EpisodeDecisionReason.MERGED_WITH_REQUEST,
                    source,
                    observed_monotonic,
                    episode,
                    episode.intent,
                )
            live_probe_allowed = False
            if episode.status in {
                DetectionRequestStatus.COMPLETED,
                DetectionRequestStatus.FAILED,
            }:
                if ema is None:
                    # Camera-only notices after a terminal request must be able
                    # to reserve new work. Merging them only refreshed the gap
                    # clock and swallowed later intrusions while EMA was quiet.
                    # Only a notice the camera keeps repeating is paced, and
                    # only against the last check that it started itself.
                    if (
                        episode.status is DetectionRequestStatus.COMPLETED
                        and repeat is not None
                        and self._camera_repeat_too_soon(
                            repeat, observed_monotonic
                        )
                    ):
                        return self._decision(
                            EpisodeDecisionReason.FOLLOWUP_RATE_LIMITED,
                            source,
                            observed_monotonic,
                            episode,
                            episode.intent,
                        )
                    return self._reserve_intent(
                        episode,
                        source=source,
                        event_at=event_at,
                        observed_monotonic=observed_monotonic,
                        generation=generation,
                    )
                live_probe_allowed = self._live_probe_allowed(
                    episode, observed_monotonic
                )
                followup_reason = self._followup_reason(
                    episode, ema, observed_monotonic
                )
                if followup_reason is not EpisodeDecisionReason.FOLLOWUP_RESERVED:
                    if live_probe_allowed:
                        return self._reserve_live_probe(
                            episode,
                            event_at=event_at,
                            observed_monotonic=observed_monotonic,
                            generation=generation,
                        )
                    return self._decision(
                        followup_reason,
                        source,
                        observed_monotonic,
                        episode,
                        episode.intent,
                    )
            if (
                source is MotionSource.EMA
                and not bypass_ema_limits
                and self._last_completed_monotonic is not None
                and observed_monotonic - self._last_completed_monotonic
                < self.cooldown_seconds
            ):
                if live_probe_allowed:
                    return self._reserve_live_probe(
                        episode,
                        event_at=event_at,
                        observed_monotonic=observed_monotonic,
                        generation=generation,
                    )
                return self._decision(
                    EpisodeDecisionReason.COOLDOWN_ACTIVE,
                    source,
                    observed_monotonic,
                    episode,
                )
            if (
                source is MotionSource.EMA
                and not bypass_ema_limits
                and self._ema_limit_reached(observed_monotonic)
            ):
                if live_probe_allowed:
                    return self._reserve_live_probe(
                        episode,
                        event_at=event_at,
                        observed_monotonic=observed_monotonic,
                        generation=generation,
                    )
                if ema is not None:
                    self._remember_ema(episode, ema)
                return self._decision(
                    EpisodeDecisionReason.EMA_RATE_LIMITED,
                    source,
                    observed_monotonic,
                    episode,
                )
            return self._reserve_intent(
                episode,
                source=source,
                event_at=event_at,
                observed_monotonic=observed_monotonic,
                generation=generation,
            )

    def acknowledge_admission(
        self,
        intent_id: str,
        *,
        admitted: bool,
        occurred_monotonic: float,
    ) -> EpisodeDecision:
        with self._lock:
            settled = self._settled_admission(intent_id)
            if settled is not None:
                return settled
            episode = self._require_intent(intent_id)
            intent = episode.intent
            source = intent.primary_source
            if admitted:
                first_admission = not episode.admission_acknowledged
                episode.admission_acknowledged = True
                episode.admitted_sources.update(intent.sources)
                # Queue delivery can begin immediately after enqueue returns.
                # A fast worker may therefore advance this reservation before
                # its producer records admission.  Preserve that later state.
                if episode.status is DetectionRequestStatus.RESERVED:
                    episode.status = DetectionRequestStatus.ADMITTED
                episode.intent = self._refresh_intent_sources(
                    intent, episode.admitted_sources
                )
                if first_admission:
                    if source is MotionSource.EMA and not intent.live_probe:
                        self._record_ema_admission(occurred_monotonic)
                    if intent.ema is not None:
                        self._remember_ema(episode, intent.ema)
                else:
                    return EpisodeDecision(
                        EpisodeDecisionReason.REQUEST_ADMITTED,
                        episode.episode_id,
                        episode.intent,
                    )
                reason = EpisodeDecisionReason.REQUEST_ADMITTED
            else:
                if episode.status is not DetectionRequestStatus.RESERVED:
                    return EpisodeDecision(
                        EpisodeDecisionReason.REQUEST_ABORTED,
                        episode.episode_id,
                        episode.intent,
                    )
                episode.status = DetectionRequestStatus.ABORTED
                episode.intent = None
                episode.failed_admission_sources.add(source)
                self._refund_reservation(episode, intent)
                fallback_sources = (
                    episode.pending_sources - episode.failed_admission_sources
                )
                aborted = self._decision(
                    EpisodeDecisionReason.REQUEST_ABORTED,
                    source,
                    occurred_monotonic,
                    episode,
                )
                fallback = self._fallback_reservation(
                    episode,
                    occurred_monotonic=occurred_monotonic,
                    sources=fallback_sources,
                )
                return fallback or aborted
            return self._decision(
                reason,
                source,
                occurred_monotonic,
                episode,
                episode.intent,
            )

    def _reserve_intent(
        self,
        episode: _Episode,
        *,
        source: MotionSource,
        event_at: float,
        observed_monotonic: float,
        generation: int,
        sources: Iterable[MotionSource] | None = None,
        live_probe: bool = False,
    ) -> EpisodeDecision:
        episode.request_count += 1
        episode.intent_sequence += 1
        followup = live_probe or episode.request_count > 1
        pending_sources = set(sources or ()) | {source}
        request_sources = set(episode.admitted_sources) | pending_sources
        intent = DetectionIntent(
            intent_id=f"{episode.episode_id}:request:{episode.intent_sequence}",
            episode_id=episode.episode_id,
            camera_id=self.camera_id,
            generation=generation,
            event_at=event_at,
            created_monotonic=observed_monotonic,
            primary_source=source,
            sources=tuple(sorted(request_sources, key=str)),
            followup=followup,
            ema=episode.ema,
            camera_notice=episode.camera_notice,
            speech_notice=episode.speech_notice,
            live_probe=live_probe,
        )
        episode.intent = intent
        episode.status = DetectionRequestStatus.RESERVED
        episode.admission_acknowledged = False
        episode.pending_sources = pending_sources
        episode.last_request_monotonic = observed_monotonic
        if source is MotionSource.CAMERA and episode.camera_notice is not None:
            repeat = self._camera_repeats.get(
                self._camera_repeat_key(episode.camera_notice)
            )
            if repeat is not None:
                repeat.checked_monotonic = observed_monotonic
        if live_probe:
            episode.live_probe_count += 1
        elif followup:
            episode.followup_count += 1
        return self._decision(
            (
                EpisodeDecisionReason.FOLLOWUP_RESERVED
                if followup
                else EpisodeDecisionReason.REQUEST_RESERVED
            ),
            source,
            observed_monotonic,
            episode,
            intent,
        )

    def _live_probe_allowed(
        self, episode: _Episode, observed_monotonic: float
    ) -> bool:
        return bool(
            episode.incident_event_id is None
            and episode.live_probe_count < self.maximum_live_probes
            and observed_monotonic - episode.last_request_monotonic
            >= self.live_probe_interval_seconds
        )

    def _reserve_live_probe(
        self,
        episode: _Episode,
        *,
        event_at: float,
        observed_monotonic: float,
        generation: int,
    ) -> EpisodeDecision:
        return self._reserve_intent(
            episode,
            source=MotionSource.EMA,
            event_at=event_at,
            observed_monotonic=observed_monotonic,
            generation=generation,
            live_probe=True,
        )

    def _fallback_reservation(
        self,
        episode: _Episode,
        *,
        occurred_monotonic: float,
        sources: set[MotionSource],
    ) -> EpisodeDecision | None:
        if (
            episode.ema is not None
            and MotionSource.EMA in sources
        ):
            return self._reserve_intent(
                episode,
                source=MotionSource.EMA,
                event_at=episode.ema.captured_at,
                observed_monotonic=occurred_monotonic,
                generation=episode.generation,
                sources=sources,
            )
        notice = episode.camera_notice
        camera_source = (
            MotionSource.MANUAL
            if notice is not None and notice.manual
            else MotionSource.CAMERA
        )
        if (
            notice is not None
            and camera_source in sources
        ):
            return self._reserve_intent(
                episode,
                source=camera_source,
                event_at=notice.event_at,
                observed_monotonic=occurred_monotonic,
                generation=episode.generation,
                sources=sources,
            )
        speech = episode.speech_notice
        if speech is not None and MotionSource.SPEECH in sources:
            return self._reserve_intent(
                episode,
                source=MotionSource.SPEECH,
                event_at=speech.event_at,
                observed_monotonic=occurred_monotonic,
                generation=episode.generation,
                sources=sources,
            )
        return None

    def _settled_admission(self, intent_id: str) -> EpisodeDecision | None:
        episode = self._episode
        if episode is None:
            return None
        prefix = f"{episode.episode_id}:request:"
        if not intent_id.startswith(prefix):
            return None
        try:
            attempt = int(intent_id[len(prefix):])
        except ValueError:
            return None
        current_id = episode.intent.intent_id if episode.intent is not None else None
        if (
            attempt <= 0
            or attempt > episode.intent_sequence
            or intent_id == current_id
        ):
            return None
        return EpisodeDecision(
            EpisodeDecisionReason.REQUEST_ABORTED,
            episode.episode_id,
            episode.intent,
        )

    def _transition_request_status(
        self,
        episode: _Episode,
        new_status: DetectionRequestStatus,
        *,
        allowed_from: frozenset[DetectionRequestStatus],
    ) -> None:
        """Apply a detection-request status change with predecessor guards."""
        current = episode.status
        if current is new_status:
            return
        if current not in allowed_from:
            raise ValueError(
                f"invalid detection request transition {current} -> {new_status}"
            )
        episode.status = new_status

    def abort(
        self, intent_id: str, *, occurred_monotonic: float
    ) -> EpisodeDecision:
        with self._lock:
            episode = self._require_intent(intent_id)
            intent = episode.intent
            source = intent.primary_source
            self._transition_request_status(
                episode,
                DetectionRequestStatus.ABORTED,
                allowed_from=frozenset({
                    DetectionRequestStatus.RESERVED,
                    DetectionRequestStatus.ADMITTED,
                    DetectionRequestStatus.RUNNING,
                }),
            )
            episode.intent = None
            self._refund_reservation(episode, intent)
            return self._decision(
                EpisodeDecisionReason.REQUEST_ABORTED,
                source,
                occurred_monotonic,
                episode,
            )

    def mark_running(
        self, intent_id: str, *, occurred_monotonic: float
    ) -> EpisodeDecision:
        with self._lock:
            episode = self._require_intent(intent_id)
            self._transition_request_status(
                episode,
                DetectionRequestStatus.RUNNING,
                allowed_from=frozenset({
                    DetectionRequestStatus.RESERVED,
                    DetectionRequestStatus.ADMITTED,
                }),
            )
            return self._decision(
                EpisodeDecisionReason.REQUEST_RUNNING,
                episode.intent.primary_source,
                occurred_monotonic,
                episode,
                episode.intent,
            )

    def complete(
        self, intent_id: str, *, occurred_monotonic: float
    ) -> EpisodeDecision:
        with self._lock:
            episode = self._require_intent(intent_id)
            self._transition_request_status(
                episode,
                DetectionRequestStatus.COMPLETED,
                allowed_from=frozenset({
                    DetectionRequestStatus.ADMITTED,
                    DetectionRequestStatus.RUNNING,
                }),
            )
            episode.completed_monotonic = occurred_monotonic
            self._last_completed_monotonic = occurred_monotonic
            return self._decision(
                EpisodeDecisionReason.REQUEST_COMPLETED,
                episode.intent.primary_source,
                occurred_monotonic,
                episode,
                episode.intent,
            )

    def fail(
        self, intent_id: str, *, occurred_monotonic: float
    ) -> EpisodeDecision:
        with self._lock:
            episode = self._require_intent(intent_id)
            self._transition_request_status(
                episode,
                DetectionRequestStatus.FAILED,
                allowed_from=frozenset({
                    DetectionRequestStatus.ADMITTED,
                    DetectionRequestStatus.RUNNING,
                }),
            )
            episode.completed_monotonic = occurred_monotonic
            self._last_completed_monotonic = occurred_monotonic
            return self._decision(
                EpisodeDecisionReason.DETECTOR_FAILED,
                episode.intent.primary_source,
                occurred_monotonic,
                episode,
                episode.intent,
            )

    def transitions(self) -> tuple[EpisodeTransition, ...]:
        with self._lock:
            return tuple(self._transitions)

    def intent(self, intent_id: str) -> DetectionIntent | None:
        """Return the latest immutable view of an admitted episode request."""
        with self._lock:
            episode = self._episode
            if (
                episode is None
                or episode.intent is None
                or episode.intent.intent_id != intent_id
            ):
                return None
            return episode.intent

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            episode = self._episode
            return {
                "incarnation_id": self.incarnation_id,
                "generation": self._generation,
                "episode_id": episode.episode_id if episode else None,
                "sequence": episode.sequence if episode else self._sequence,
                "sources": (
                    tuple(sorted(source.value for source in episode.sources))
                    if episode
                    else ()
                ),
                "admitted_sources": (
                    tuple(
                        sorted(
                            source.value for source in episode.admitted_sources
                        )
                    )
                    if episode
                    else ()
                ),
                "request_status": (
                    episode.status.value if episode and episode.status else None
                ),
                "intent_id": (
                    episode.intent.intent_id if episode and episode.intent else None
                ),
                "transition_count": len(self._transitions),
                "request_count": episode.request_count if episode else 0,
                "followup_count": episode.followup_count if episode else 0,
                "live_probe_count": episode.live_probe_count if episode else 0,
                "incident_event_id": episode.incident_event_id if episode else None,
                "decision_counts": dict(self._decision_counts),
            }

    def current_sequence(self) -> int:
        with self._lock:
            return self._episode.sequence if self._episode else self._sequence

    def link_incident(
        self,
        event_id: int | None,
        *,
        expected_sequence: int | None = None,
    ) -> bool:
        with self._lock:
            episode = self._episode
            if episode is None or (
                expected_sequence is not None
                and expected_sequence != episode.sequence
            ):
                return False
            episode.incident_event_id = event_id
            return True

    def active_incident_event_id(self) -> int | None:
        with self._lock:
            return self._episode.incident_event_id if self._episode else None

    def reset_timebase(self) -> None:
        with self._lock:
            self._episode = None
            self._last_completed_monotonic = None
            self._ema_admitted_times.clear()
            self._camera_repeats.clear()
            self._sequence += 1

    def reset(self) -> None:
        with self._lock:
            self._episode = None
            self._last_completed_monotonic = None
            self._ema_admitted_times.clear()
            self._camera_repeats.clear()
            self._transitions.clear()

    def note_motion_inactive(
        self,
        *,
        observed_monotonic: float,
        generation: int,
    ) -> None:
        """Apply an ONVIF motion-end without reserving detection work.

        Terminal episodes are cleared so the next motion start opens a fresh
        episode instead of extending a completed request's gap window.
        In-flight requests are left alone; their lifecycle owns completion.
        The next notice is a new start, never a repeat of the ended motion.
        """
        del observed_monotonic  # reserved for future end-signal telemetry
        with self._lock:
            if generation != self._generation:
                return
            self._camera_repeats.clear()
            episode = self._episode
            if episode is None:
                return
            if episode.status in {
                DetectionRequestStatus.COMPLETED,
                DetectionRequestStatus.FAILED,
                DetectionRequestStatus.ABORTED,
            }:
                self._episode = None

    @staticmethod
    def _camera_repeat_key(notice: CameraNotice) -> tuple[str, str]:
        return notice.topic, _NOTICE_TIME.sub("", notice.message)

    def _count_camera_repeat(self, notice: CameraNotice) -> _CameraRepeat | None:
        """Count how often in a row the camera has sent this notice.

        Only the camera's timestamp may differ. Another topic, rule, source or
        class is counted on its own, so it is never taken for a repeat.
        """
        if notice.manual:
            return None
        now = notice.observed_monotonic
        self._camera_repeats = {
            key: repeat
            for key, repeat in self._camera_repeats.items()
            if 0.0 <= now - repeat.seen_monotonic <= CAMERA_REPEAT_GAP_SECONDS
        }
        key = self._camera_repeat_key(notice)
        repeat = self._camera_repeats.get(key)
        if repeat is not None:
            repeat.count += 1
            repeat.seen_monotonic = now
        elif len(self._camera_repeats) < CAMERA_REPEAT_MAXIMUM_KEYS:
            repeat = self._camera_repeats[key] = _CameraRepeat(1, now)
        return repeat

    def _camera_repeat_too_soon(
        self, repeat: _CameraRepeat, observed_monotonic: float
    ) -> bool:
        return (
            repeat.count >= CAMERA_REPEAT_MINIMUM_NOTICES
            and repeat.checked_monotonic is not None
            and 0.0
            <= observed_monotonic - repeat.checked_monotonic
            < self.camera_repeat_interval_seconds
        )

    def _episode_for(self, observed_monotonic: float) -> _Episode:
        episode = self._episode
        if episode is not None and episode.status in {
            DetectionRequestStatus.RESERVED,
            DetectionRequestStatus.ADMITTED,
            DetectionRequestStatus.RUNNING,
        }:
            # An in-flight request remains addressable until its explicit
            # terminal transition. Ordinary episode rollover cannot orphan it.
            return episode
        if (
            episode is None
            or observed_monotonic < episode.started_monotonic
            or observed_monotonic - episode.updated_monotonic
            > self.episode_gap_seconds
        ):
            self._sequence += 1
            episode = _Episode(
                episode_id=(
                    f"{self.camera_id}:i{self.incarnation_id}:"
                    f"g{self._generation}:e{self._sequence}"
                ),
                sequence=self._sequence,
                generation=self._generation,
                started_monotonic=observed_monotonic,
                updated_monotonic=observed_monotonic,
            )
            self._episode = episode
        return episode

    @staticmethod
    def _refresh_intent_sources(
        intent: DetectionIntent,
        sources: Iterable[MotionSource],
    ) -> DetectionIntent:
        return DetectionIntent(
            intent_id=intent.intent_id,
            episode_id=intent.episode_id,
            camera_id=intent.camera_id,
            generation=intent.generation,
            event_at=intent.event_at,
            created_monotonic=intent.created_monotonic,
            primary_source=intent.primary_source,
            sources=tuple(sorted(set(sources), key=str)),
            followup=intent.followup,
            ema=intent.ema,
            camera_notice=intent.camera_notice,
            speech_notice=intent.speech_notice,
            live_probe=intent.live_probe,
        )

    @staticmethod
    def _refund_reservation(
        episode: _Episode,
        intent: DetectionIntent,
    ) -> None:
        episode.request_count = max(0, episode.request_count - 1)
        if intent.live_probe:
            episode.live_probe_count = max(0, episode.live_probe_count - 1)
        elif intent.followup:
            episode.followup_count = max(0, episode.followup_count - 1)

    def _ema_limit_reached(self, observed_monotonic: float) -> bool:
        self._prune_ema_admissions(observed_monotonic)
        return len(self._ema_admitted_times) >= self.maximum_ema_requests_5m

    def _record_ema_admission(self, occurred_monotonic: float) -> None:
        self._prune_ema_admissions(occurred_monotonic)
        admission_time = (
            max(occurred_monotonic, self._ema_admitted_times[-1])
            if self._ema_admitted_times
            else occurred_monotonic
        )
        self._ema_admitted_times.append(admission_time)

    def _prune_ema_admissions(self, observed_monotonic: float) -> None:
        effective_now = (
            max(observed_monotonic, self._ema_admitted_times[-1])
            if self._ema_admitted_times
            else observed_monotonic
        )
        cutoff = effective_now - 300.0
        while (
            self._ema_admitted_times
            and self._ema_admitted_times[0] <= cutoff
        ):
            self._ema_admitted_times.popleft()

    def _require_intent(self, intent_id: str) -> _Episode:
        episode = self._episode
        if (
            episode is None
            or episode.intent is None
            or episode.intent.intent_id != intent_id
        ):
            raise ValueError("unknown or stale detection intent")
        return episode

    def _followup_reason(
        self,
        episode: _Episode,
        ema: EmaQualified,
        observed_monotonic: float,
    ) -> EpisodeDecisionReason:
        if episode.followup_count >= self.maximum_followups:
            self._remember_ema(episode, ema)
            return EpisodeDecisionReason.FOLLOWUP_LIMIT_REACHED
        if (
            observed_monotonic - episode.last_request_monotonic
            < self.minimum_followup_interval_seconds
        ):
            return EpisodeDecisionReason.FOLLOWUP_RATE_LIMITED
        track_id = self._track_id(ema.result.features.get("motion_region_track_id"))
        regions = self._regions(ema.result.features.get("motion_regions"))
        if track_id is not None and track_id in episode.known_track_ids:
            self._remember_ema(episode, ema)
            return EpisodeDecisionReason.FOLLOWUP_DUPLICATE
        if not regions:
            return EpisodeDecisionReason.FOLLOWUP_DUPLICATE
        candidate = regions[-1]
        overlap = max(
            (self._intersection_over_union(candidate, known) for known in episode.covered_regions),
            default=0.0,
        )
        center_distance = min(
            (self._center_distance(candidate, known) for known in episode.covered_regions),
            default=1.0,
        )
        if episode.covered_regions and (
            overlap > self.followup_maximum_overlap
            or center_distance < self.followup_minimum_center_distance
        ):
            self._remember_ema(episode, ema)
            return EpisodeDecisionReason.FOLLOWUP_DUPLICATE
        return EpisodeDecisionReason.FOLLOWUP_RESERVED

    @classmethod
    def _remember_ema(cls, episode: _Episode, ema: EmaQualified) -> None:
        track_id = cls._track_id(ema.result.features.get("motion_region_track_id"))
        if track_id is not None:
            episode.known_track_ids.add(track_id)
        episode.covered_regions.extend(
            cls._regions(ema.result.features.get("motion_regions"))
        )
        if len(episode.covered_regions) > 32:
            del episode.covered_regions[:-32]

    @staticmethod
    def _track_id(value: object) -> int | None:
        if isinstance(value, bool):
            return None
        try:
            track_id = int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError, OverflowError):
            return None
        return track_id if track_id > 0 else None

    @staticmethod
    def _regions(value: object) -> list[tuple[float, float, float, float]]:
        if not isinstance(value, (list, tuple)):
            return []
        regions: list[tuple[float, float, float, float]] = []
        for item in value:
            if not isinstance(item, (list, tuple)) or len(item) != 4:
                continue
            try:
                x1, y1, x2, y2 = (float(component) for component in item)
            except (TypeError, ValueError, OverflowError):
                continue
            if not all(math.isfinite(component) for component in (x1, y1, x2, y2)):
                continue
            x1, x2 = sorted((min(1.0, max(0.0, x1)), min(1.0, max(0.0, x2))))
            y1, y2 = sorted((min(1.0, max(0.0, y1)), min(1.0, max(0.0, y2))))
            if x2 > x1 and y2 > y1:
                regions.append((x1, y1, x2, y2))
        return regions

    @staticmethod
    def _intersection_over_union(
        left: tuple[float, float, float, float],
        right: tuple[float, float, float, float],
    ) -> float:
        intersection = max(0.0, min(left[2], right[2]) - max(left[0], right[0])) * max(
            0.0, min(left[3], right[3]) - max(left[1], right[1])
        )
        if intersection <= 0.0:
            return 0.0
        left_area = (left[2] - left[0]) * (left[3] - left[1])
        right_area = (right[2] - right[0]) * (right[3] - right[1])
        return intersection / max(1e-9, left_area + right_area - intersection)

    @staticmethod
    def _center_distance(
        left: tuple[float, float, float, float],
        right: tuple[float, float, float, float],
    ) -> float:
        return math.dist(
            ((left[0] + left[2]) / 2.0, (left[1] + left[3]) / 2.0),
            ((right[0] + right[2]) / 2.0, (right[1] + right[3]) / 2.0),
        )

    def _decision(
        self,
        reason: EpisodeDecisionReason,
        source: MotionSource,
        occurred_monotonic: float,
        episode: _Episode | None = None,
        intent: DetectionIntent | None = None,
    ) -> EpisodeDecision:
        episode_id = episode.episode_id if episode is not None else ""
        self._transitions.append(EpisodeTransition(
            episode_id=episode_id,
            generation=self._generation,
            occurred_monotonic=occurred_monotonic,
            reason=reason,
            source=source,
            intent_id=intent.intent_id if intent is not None else None,
        ))
        self._decision_counts[reason.value] += 1
        return EpisodeDecision(reason, episode_id, intent)


def replay_ema_signal(
    camera_id: str,
    policy: EmaPolicy,
    samples: Iterable[tuple[float, float, MotionQualificationResult]],
) -> tuple[EmaSignalDecision, ...]:
    conditioner = EmaSignalConditioner(camera_id)
    return tuple(
        conditioner.evaluate(
            result,
            captured_at,
            observed_monotonic,
            policy,
            detection_enabled=True,
        )
        for captured_at, observed_monotonic, result in samples
    )
