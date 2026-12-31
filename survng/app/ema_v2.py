"""EMAv2 signal qualification and unified motion-episode admission.

The image pipeline answers whether visual motion is credible.  This module owns
the two policy boundaries that follow that answer:

* :class:`EmaSignalConditioner` converts sampled scores into one qualified edge.
* :class:`MotionEpisodeController` merges qualified EMA and camera notices into
  one episode. Only work still awaiting classification may absorb new claims.

Neither class owns a thread, queue, detector, or incident store.  Callers must
explicitly acknowledge whether a reserved request was admitted so an observed
ONVIF notice can never hide an EMA rescue whose work was actually lost.
"""

from __future__ import annotations

import logging
import math
import threading
import uuid
from collections import deque
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Callable, Iterable

from .camera_semantics import camera_notice_admission
from .motion import MotionQualificationResult
from .motion_correlation import intersects_motion_region

LOGGER = logging.getLogger(__name__)

# Frame and background admission allow for camera cadence jitter.
MIN_SAMPLE_INTERVAL_RATIO = 0.85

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
    credible: bool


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

        excluded = (
            result.reason in VISUAL_BACKUP_EXCLUDED_REASONS
            or result.reason in UNSTABLE_BASELINE_REASONS
        )
        credible = result.accepted and not excluded and result.score >= result.threshold
        strong = credible and result.score >= required_score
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

        if excluded:
            self.clear_candidate()
            return EmaSignalDecision(EmaSignalAction.REJECTED, result, required_score, True)

        expected_interval = 1.0 / max(
            0.5, min(policy.sample_fps, policy.background_fps)
        )
        # Allow one missing sample in a pass. Separate weak pulses with
        # sustained quiet between them are independent candidates.
        if self._samples and (
            captured_at - self._samples[-1].captured_at > expected_interval * 2.5
            or (not credible and not self._samples[-1].credible)
        ):
            self.clear_candidate()
        self._samples.append(_SignalSample(captured_at, strong, credible))

        # Strong motion needs K of the last K+1 samples. Only weaker motion
        # needs extra visual evidence over time. Both use the same history
        # regardless of ONVIF health or the arrival order of camera reports.
        minimum = policy.minimum_consecutive
        # Live windows can arrive ahead of the nominal background cadence.
        # Keep enough history for the elapsed interval, bounded by sampling FPS.
        maximum_samples = math.ceil(policy.grace_seconds * policy.sample_fps / MIN_SAMPLE_INTERVAL_RATIO) + 2
        while len(self._samples) > minimum + 1 and (
            len(self._samples) > maximum_samples
            or self._samples[1].captured_at <= captured_at - policy.grace_seconds
        ):
            self._samples.popleft()

        recent = list(self._samples)[-(minimum + 1):]
        times = [s.captured_at for s in recent if s.strong]
        window_samples = len(recent)
        eligible = strong and len(times) >= minimum
        if not eligible and credible and len(self._samples) >= minimum:
            accepted_times = [s.captured_at for s in self._samples if s.credible]
            eligible = (
                len(accepted_times) >= minimum
                and captured_at - accepted_times[0] >= policy.grace_seconds
            )
            if eligible:
                times = accepted_times
                window_samples = len(self._samples)
                required_score = float(result.threshold)
                result = replace(
                    result,
                    features={
                        **result.features,
                        "security_verification": True,
                        "security_verification_reason": "persistent_ema",
                    },
                )
        qualifying = len(times)
        if eligible:
            qualified = EmaQualified(
                camera_id=self.camera_id,
                captured_at=captured_at,
                observed_monotonic=observed_monotonic,
                result=result,
                required_score=required_score,
                qualifying_samples=qualifying,
                window_samples=window_samples,
                candidate_started_at=times[0],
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
        if qualifying:
            return EmaSignalDecision(
                EmaSignalAction.ACCUMULATING,
                result,
                required_score,
                True,
                qualifying_samples=qualifying,
                window_samples=window_samples,
            )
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
    categories: tuple[str, ...] = field(init=False)

    def __post_init__(self) -> None:
        # Use the same affirmative claims as the worker. Rule names alone
        # and generic movement must never confer detector authority.
        admission = camera_notice_admission(self.topic, self.message)
        object.__setattr__(self, "categories", tuple(admission.get("categories", ())))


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
    camera_notices: tuple[CameraNotice, ...] = ()

    @property
    def observation_count(self) -> int:
        return len(self.camera_notices) + int(self.ema is not None)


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
    camera_ended: bool = False
    ema_at: float | None = None
    camera_at: float | None = None
    agreement: bool | None = None
    # Keep the latest qualified position apart from the immutable frame in
    # the worker's request. A later ONVIF report needs the current position.
    latest_ema: EmaQualified | None = None
    camera_regions: tuple[tuple[float, float, float, float], ...] = ()
    camera_track: int | None = None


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
        incarnation_id: str | None = None,
        evidence_window_seconds: float = 2.5,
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
        self._lock = threading.RLock()
        self._generation = 0
        self._sequence = 0
        self._episode: _Episode | None = None
        # A new request may be queued while the worker is deciding its
        # predecessor. Keep that immutable request addressable until settled.
        self._processing: dict[str, _Episode] = {}
        self.evidence_window_seconds = evidence_window_seconds
        self.on_agreement: Callable[[str, float, bool], None] | None = None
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
                self._processing.clear()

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
            intent = episode.intent
            running = episode.status is DetectionRequestStatus.RUNNING
            pending = episode.status in {
                DetectionRequestStatus.RESERVED, DetectionRequestStatus.ADMITTED,
            }
            # Compare capture and normalized event clocks. Network and worker
            # delay can change arrival order without changing the evidence.
            peer_time = intent.event_at if intent else event_at
            if intent and ema and intent.camera_notice:
                peer_time = intent.camera_notice.event_at
            elif intent and camera_notice and intent.ema and episode.latest_ema:
                peer_time = episode.latest_ema.captured_at
            nearby = abs(event_at - peer_time) <= self.evidence_window_seconds
            # A second visitor can pass the same camera before the first
            # delivery is claimed. Never attach that person's claim to old
            # footage. Keep a reserved producer's handoff atomic.
            queued = episode.status is DetectionRequestStatus.ADMITTED
            separate = False
            if intent and (queued or running):
                if camera_notice or (ema and intent.camera_notice and not intent.ema):
                    separate = episode.camera_ended or (queued and not nearby)
                elif ema and episode.camera_ended:
                    separate = self._new_track(episode, ema)
            if separate:
                self._processing[intent.intent_id] = episode
                self._episode = None
                episode = self._episode_for(observed_monotonic)
                pending = running = queued = False
                intent = None
            episode.sources.add(source)
            episode.failed_admission_sources.discard(source)
            episode.updated_monotonic = max(episode.updated_monotonic, observed_monotonic)
            if ema and not episode.camera_ended and self._same_visual_track(episode, ema):
                self._update_position(episode, ema)
            # A claimed request is immutable. The first usable visual region
            # and generic notice can still establish zone motion in either order.
            # A semantic claim cannot confer authority on a different check.
            peer = intent and nearby and not episode.camera_ended
            first_region = bool(
                peer and not pending and ema and not intent.ema and intent.camera_notice and not intent.camera_notice.manual
            )
            # A qualified track can move between zones while the worker is
            # busy. Leave its queued frame intact and pair the new position.
            first_generic = bool(
                peer and camera_notice and not camera_notice.categories and not camera_notice.manual
                and intent.ema and episode.latest_ema and not intent.camera_notice
                and (not pending or (queued and episode.latest_ema.captured_at > intent.ema.captured_at))
            )
            if first_region and episode.status is not DetectionRequestStatus.FAILED and self._camera_covers(episode, ema):
                self._record_agreement(episode, ema, None)
                self._remember_ema(episode, ema)
                return self._decision(
                    EpisodeDecisionReason.FOLLOWUP_DUPLICATE, source, observed_monotonic, episode, intent,
                )
            # One queue item holds exactly one EMA frame. A distinct track
            # must pass the same follow-up checks before and after claim.
            occupied = bool(queued and ema and intent and intent.ema)
            covered = (
                (running or occupied) and not first_region and not first_generic
                and not self._needs_new_check(episode, intent, camera_notice, ema, event_at)
            )
            if intent and ((pending and not occupied and not first_generic) or covered):
                notices = intent.camera_notices
                if camera_notice is not None:
                    notices = self._merge_notices(notices, camera_notice)
                if not running:
                    episode.pending_sources.add(source)
                    episode.ema = episode.ema or ema
                    episode.camera_notice = notices[0] if notices else None
                    episode.speech_notice = episode.speech_notice or speech_notice
                    episode.intent = replace(
                        intent,
                        event_at=min(intent.event_at, event_at),
                        sources=tuple(sorted(set(intent.sources) | {source}, key=str)),
                        ema=episode.ema,
                        camera_notice=episode.camera_notice,
                        camera_notices=notices,
                        speech_notice=episode.speech_notice,
                    )
                if episode.admission_acknowledged:
                    episode.admitted_sources.add(source)
                    if ema is not None and not running and not occupied:
                        self._remember_ema(episode, ema)
                    self._record_agreement(episode, ema, camera_notice)
                if camera_notice is not None:
                    episode.camera_ended = False
                return self._decision(
                    EpisodeDecisionReason.MERGED_WITH_REQUEST, source,
                    observed_monotonic, episode, episode.intent,
                )
            # The next decision has its own evidence. Episode-wide history
            # is only for track coverage, diagnostics and budget accounting.
            retained = None
            if first_generic:
                retained = MotionSource.EMA
            elif first_region and not intent.camera_notice.categories:
                retained = MotionSource.CAMERA
            episode.ema = episode.latest_ema if retained is MotionSource.EMA else ema
            episode.camera_notice = intent.camera_notice if retained is MotionSource.CAMERA else camera_notice
            episode.speech_notice = speech_notice
            bypass_ema_limits = bool(
                ema is not None
                and ema.result.features.get("security_verification_bypass_limits")
            )
            live_probe_allowed = False
            distinct_track = bool((running or occupied) and ema and self._new_track(episode, ema))
            if (
                camera_notice and intent and not episode.camera_ended
                and not camera_notice.manual and episode.status is DetectionRequestStatus.COMPLETED
                and any((n.event_at, n.topic, n.message) == (
                    camera_notice.event_at, camera_notice.topic, camera_notice.message
                ) for n in intent.camera_notices)
            ):
                return self._decision(
                    EpisodeDecisionReason.FOLLOWUP_DUPLICATE, source, observed_monotonic, episode, intent,
                )
            if ema and (first_region or episode.status in {
                DetectionRequestStatus.COMPLETED,
                DetectionRequestStatus.FAILED,
            }):
                live_probe_allowed = self._live_probe_allowed(
                    episode, observed_monotonic
                )
                followup_reason = self._followup_reason(
                    episode, ema, observed_monotonic, first_region=first_region,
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
                distinct_track = True
            if (
                source is MotionSource.EMA
                and not bypass_ema_limits
                and not distinct_track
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
                return self._decision(
                    EpisodeDecisionReason.EMA_RATE_LIMITED,
                    source,
                    observed_monotonic,
                    episode,
                )
            decision = self._reserve_intent(
                episode,
                source=source,
                event_at=event_at,
                observed_monotonic=observed_monotonic,
                generation=generation,
                sources=(retained,) if retained else (),
            )
            if retained:
                # The retained peer already delivered. Only the current
                # producer can fail admission or trigger a retry here.
                episode.pending_sources.discard(retained)
            return decision

    @staticmethod
    def _merge_notices(
        notices: tuple[CameraNotice, ...], incoming: CameraNotice,
    ) -> tuple[CameraNotice, ...]:
        # One notice per new class plus the first generic report. Put a
        # specific claim first so failed enqueue can replay it on its own.
        if not notices:
            return (incoming,)
        if incoming.categories:
            seen = {key for notice in notices for key in notice.categories}
            if seen.issuperset(incoming.categories):
                return notices
            return (incoming, *notices)
        if any(not item.categories and item.manual == incoming.manual for item in notices):
            return notices
        return (*notices, incoming)

    def mark_camera_covered(self, intent_id: str, regions: object, track: object = None) -> None:
        """Retain only the area checked by this specific camera claim."""
        with self._lock:
            episode = self._processing.get(intent_id, self._episode)
            if episode and episode.intent and episode.intent.intent_id == intent_id:
                episode.camera_regions = tuple(self._regions(regions))
                episode.camera_track = self._track_id(track)

    def _camera_covers(self, episode: _Episode, ema: EmaQualified) -> bool:
        track = self._track_id(ema.result.features.get("motion_region_track_id"))
        if track and episode.camera_track and track != episode.camera_track:
            return False
        regions = self._regions(ema.result.features.get("motion_regions"))
        if episode.intent and episode.intent.camera_notice and episode.intent.camera_notice.categories:
            # A person can occupy only a small part of a motion region.
            # Use the detector's live box-to-motion test for object coverage.
            return any(intersects_motion_region(box, regions[-1:]) for box in episode.camera_regions)
        return bool(regions and self._region_covered(episode.camera_regions, regions[-1]))

    def _same_visual_track(self, episode: _Episode, ema: EmaQualified) -> bool:
        track = self._track_id(ema.result.features.get("motion_region_track_id"))
        return bool(track and episode.latest_ema and track == self._track_id(
            episode.latest_ema.result.features.get("motion_region_track_id")
        ))

    @staticmethod
    def _update_position(episode: _Episode, ema: EmaQualified) -> None:
        if episode.latest_ema is None or ema.captured_at >= episode.latest_ema.captured_at:
            episode.latest_ema = ema
            episode.ema_at = ema.captured_at

    def _new_track(self, episode: _Episode, ema: EmaQualified) -> bool:
        track = self._track_id(ema.result.features.get("motion_region_track_id"))
        gap = (ema.captured_at - episode.latest_ema.captured_at if episode.latest_ema
               else ema.observed_monotonic - episode.last_request_monotonic)
        return bool(
            track is not None and track not in episode.known_track_ids
            and (episode.camera_ended or gap > self.evidence_window_seconds)
        )

    def _needs_new_check(
        self, episode: _Episode, intent: DetectionIntent, notice: CameraNotice | None,
        ema: EmaQualified | None, event_at: float,
    ) -> bool:
        if notice is not None:
            seen = {key for item in intent.camera_notices for key in item.categories}
            return bool(
                notice.manual or episode.camera_ended or not seen.issuperset(notice.categories)
                or abs(event_at - intent.event_at) >= self.minimum_followup_interval_seconds
            )
        if ema is None:
            return False
        if (
            intent.ema is None and not episode.camera_ended
            and abs(event_at - intent.event_at) <= self.evidence_window_seconds
        ):
            return False
        return self._followup_reason(
            episode, ema, ema.observed_monotonic,
        ) == EpisodeDecisionReason.FOLLOWUP_RESERVED

    def _record_agreement(
        self, episode: _Episode, ema: EmaQualified | None, camera: CameraNotice | None,
    ) -> None:
        if episode.agreement is True or self.on_agreement is None:
            return
        if ema is not None:
            episode.ema_at = ema.captured_at
        if camera is not None and not camera.manual:
            episode.camera_at = camera.event_at
        if episode.ema_at is None:
            return
        matched = episode.camera_at is not None and abs(
            episode.camera_at - episode.ema_at
        ) <= self.evidence_window_seconds
        if episode.agreement == matched:
            return
        episode.agreement = matched
        try:
            self.on_agreement(episode.episode_id, episode.ema_at, matched)
        except Exception:
            LOGGER.exception("Cannot record motion agreement for %s", self.camera_id)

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
                if first_admission:
                    self._record_agreement(episode, intent.ema, intent.camera_notice)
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
        if episode.status in {DetectionRequestStatus.RUNNING, DetectionRequestStatus.ADMITTED} and episode.intent:
            # A late claim or distinct track uses the usual durable queue.
            # Completing the first job must not settle the queued successor.
            self._processing[episode.intent.intent_id] = replace(episode)
        episode.request_count += 1
        episode.intent_sequence += 1
        followup = live_probe or episode.request_count > 1
        pending_sources = set(sources or ()) | {source}
        camera = episode.camera_notice if pending_sources.intersection(
            {MotionSource.CAMERA, MotionSource.MANUAL}
        ) else None
        if source is MotionSource.CAMERA or (source is MotionSource.EMA and not live_probe):
            episode.camera_ended = False
        intent = DetectionIntent(
            intent_id=f"{episode.episode_id}:request:{episode.intent_sequence}",
            episode_id=episode.episode_id,
            camera_id=self.camera_id,
            generation=generation,
            event_at=event_at,
            created_monotonic=observed_monotonic,
            primary_source=source,
            sources=tuple(sorted(pending_sources, key=str)),
            followup=followup,
            ema=episode.ema if MotionSource.EMA in pending_sources else None,
            camera_notice=camera,
            camera_notices=(camera,) if camera else (),
            speech_notice=episode.speech_notice if MotionSource.SPEECH in pending_sources else None,
            live_probe=live_probe,
        )
        episode.intent = intent
        episode.status = DetectionRequestStatus.RESERVED
        episode.admission_acknowledged = False
        episode.camera_regions = ()
        episode.camera_track = None
        episode.pending_sources = pending_sources
        episode.last_request_monotonic = observed_monotonic
        if live_probe:
            episode.live_probe_count += 1
        elif followup and source is MotionSource.EMA:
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
        if intent_id in self._processing:
            return None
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
        if new_status is not DetectionRequestStatus.RUNNING and episode.intent:
            self._processing.pop(episode.intent.intent_id, None)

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
            if episode.status is DetectionRequestStatus.RESERVED:
                # A consumer can claim before the producer acknowledges.
                self.acknowledge_admission(intent_id, admitted=True, occurred_monotonic=occurred_monotonic)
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
            if MotionSource.EMA in episode.intent.sources:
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
            if MotionSource.EMA in episode.intent.sources:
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
            episode = self._processing.get(intent_id, self._episode)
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

    def current_sequence(self, intent_id: str = "") -> int:
        with self._lock:
            episode = self._processing.get(intent_id, self._episode)
            return episode.sequence if episode else self._sequence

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
            self._processing.clear()
            self._sequence += 1

    def reset(self) -> None:
        with self._lock:
            self._episode = None
            self._last_completed_monotonic = None
            self._ema_admitted_times.clear()
            self._processing.clear()
            self._transitions.clear()

    def note_motion_inactive(
        self,
        *,
        observed_monotonic: float,
        generation: int,
    ) -> None:
        """Apply an ONVIF motion-end without reserving detection work.

        A clear ends camera activity only. Ongoing visual coverage and
        in-flight requests keep their own completion and track history.
        """
        del observed_monotonic  # reserved for future end-signal telemetry
        with self._lock:
            if generation != self._generation:
                return
            episode = self._episode
            if episode is None:
                return
            episode.camera_ended = True
            episode.camera_at = None
            episode.ema_at = None
            episode.latest_ema = None
            if not episode.known_track_ids and MotionSource.EMA not in episode.admitted_sources and episode.status in {
                DetectionRequestStatus.COMPLETED,
                DetectionRequestStatus.FAILED,
                DetectionRequestStatus.ABORTED,
            }:
                self._episode = None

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
    def _refund_reservation(
        episode: _Episode,
        intent: DetectionIntent,
    ) -> None:
        episode.request_count = max(0, episode.request_count - 1)
        if intent.live_probe:
            episode.live_probe_count = max(0, episode.live_probe_count - 1)
        elif intent.followup and intent.primary_source is MotionSource.EMA:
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
        episode = self._processing.get(intent_id, self._episode)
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
        *,
        first_region: bool = False,
    ) -> EpisodeDecisionReason:
        if episode.followup_count >= self.maximum_followups:
            return EpisodeDecisionReason.FOLLOWUP_LIMIT_REACHED
        if (
            observed_monotonic - episode.last_request_monotonic
            < self.minimum_followup_interval_seconds
            and not first_region
            and not self._new_track(episode, ema)
        ):
            return EpisodeDecisionReason.FOLLOWUP_RATE_LIMITED
        track_id = self._track_id(ema.result.features.get("motion_region_track_id"))
        regions = self._regions(ema.result.features.get("motion_regions"))
        if track_id is not None and track_id in episode.known_track_ids:
            return EpisodeDecisionReason.FOLLOWUP_DUPLICATE
        if not regions:
            return EpisodeDecisionReason.FOLLOWUP_DUPLICATE
        if not self._new_track(episode, ema) and self._region_covered(episode.covered_regions, regions[-1]):
            return EpisodeDecisionReason.FOLLOWUP_DUPLICATE
        return EpisodeDecisionReason.FOLLOWUP_RESERVED

    def _region_covered(
        self, regions: Iterable[tuple[float, float, float, float]], candidate: tuple[float, float, float, float],
    ) -> bool:
        return any(
            self._intersection_over_union(candidate, known) > self.followup_maximum_overlap
            or self._center_distance(candidate, known) < self.followup_minimum_center_distance
            for known in regions
        )

    @classmethod
    def _remember_ema(cls, episode: _Episode, ema: EmaQualified) -> None:
        cls._update_position(episode, ema)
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
