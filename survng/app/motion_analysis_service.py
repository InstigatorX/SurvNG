from __future__ import annotations

import logging
import math
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Callable, Protocol

import cv2
import numpy as np

from .motion import ContinuousMotionFailure, MotionQualificationResult, preprocess_motion_frame
from .config import MotionQualificationConfig
from .detection_watch import DetectionWatch, RouteWatchProvider
from .domain_events import MotionObserved
from .ema_v2 import (
    DetectionIntent,
    EmaPolicy,
    EmaQualified,
    EmaSignalDecision,
    EmaSignalAction,
    EmaSignalConditioner,
    EpisodeDecision,
    EpisodeDecisionReason,
    VISUAL_BACKUP_EXCLUDED_REASONS,
    MotionSource,
)
from .ema_route_cache import EmaCandidateSubmitResult
from .inference_runtime.types import MAX_INFERENCE_FRAME_BYTES
from .motion_analysis import FairMotionAnalysisLimiter
from .motion_decisions import (
    MotionAuditRecorder,
    audit_features,
    should_verify_suppression,
)
from .motion_events import MotionEventCoordinator, MotionTrigger
from .motion_pipeline import MotionDebugSnapshotStore, MotionEvidenceRepository
from .motion_topics import (
    ADAPTIVE_ACTIVE_FOLLOWUP_TOPIC,
    ADAPTIVE_MOTION_TOPIC,
    ADAPTIVE_VISUAL_BACKUP_TOPIC,
)

LOGGER = logging.getLogger(__name__)
# Per-camera cap on full-resolution live frames referenced by the evidence
# ring. The references share capture buffers (no copy); the cap bounds how
# long those buffers stay alive. Older entries keep only the analysis frame.
EVIDENCE_SOURCE_FRAME_BUDGET_BYTES = 64 * 1024 * 1024
CACHED_PREPROCESSOR_IMPLEMENTATION = "gray_blur"
# Localized scene change worth a discovery sample, including sub-threshold and
# stationary foreground. Illumination, insects, foliage and jitter are left to
# the discovery heartbeat.
SCENE_CHANGE_REASONS = frozenset({
    "qualified",
    "coherent_edge_track",
    "low_persistence",
    "low_score",
    "stationary_foreground",
    "stationary_region",
    "edge_motion",
    "fragmented_motion",
    "erratic_motion",
})


class MotionAnalysisQualification(Protocol):
    def frame_analysis_required(self) -> bool: ...
    def settings(self) -> tuple[str, str, int]: ...
    def preprocessor_implementation(self) -> str: ...
    def observe_frame(self, frame: np.ndarray, captured_at: float) -> None: ...
    def continuous_primary_required(self) -> bool: ...
    def continuous_primary_due(self, captured_at: float, previous: float) -> bool: ...
    def run_pipeline(self, *args: Any, **kwargs: Any) -> MotionQualificationResult: ...
    def pipeline_generation(self) -> int: ...
    def illumination_filter_enabled(self) -> bool: ...
    def trigger_mode(self) -> str: ...
    def with_source_evidence(
        self, result: MotionQualificationResult, *args: Any, **kwargs: Any
    ) -> MotionQualificationResult: ...
    def visual_backup_settings(self) -> dict[str, float | int]: ...
    def visual_backup_policy(self) -> EmaPolicy: ...
    def suppression_verification_rate(self) -> float: ...
    def reset_qualification_runtime(self) -> None: ...
    def reset_runtime(self, **kwargs: Any) -> None: ...


class MotionAnalysisState(Protocol):
    def detection_enabled(self) -> bool: ...
    def publish_event(self, event_type: str, payload: dict[str, Any]) -> None: ...
    def set_last_motion_at(self, value: str) -> None: ...
    def increment_stat(self, name: str, amount: int = 1) -> None: ...
    def record_analysis_wait(self, wait_ms: float) -> None: ...
    def lifecycle_generation(self) -> int: ...


class MotionAnalysisMedia(Protocol):
    def sample_rejected_motion(
        self, event_at: datetime, result: MotionQualificationResult
    ) -> str: ...

    def sample_rejected_motion_frame(
        self,
        event_at: datetime,
        result: MotionQualificationResult,
        frame: np.ndarray,
    ) -> str: ...


@dataclass(frozen=True, slots=True)
class MotionFrameSubmission:
    """A stable captured frame handed to the latest-only analysis mailbox."""

    image: np.ndarray
    captured_at_epoch: float
    captured_at_monotonic: float
    sequence: int = 0
    capture_sequence: int = 0
    capture_generation: int = 0
    lifecycle_generation: int = 0


@dataclass(frozen=True, slots=True)
class MotionEvidenceFrame:
    """Bounded, generation-qualified color evidence retained for fast detection.

    ``image`` is the analysis-width frame EMA scored. ``source_image`` is the
    read-only live capture it was derived from, retained for recent entries
    only (see ``EVIDENCE_SOURCE_FRAME_BUDGET_BYTES``) so the fast object check
    can run at full live resolution on the exact frame EMA saw.
    """

    image: np.ndarray
    captured_at_epoch: float
    captured_at_monotonic: float
    sequence: int
    capture_generation: int
    lifecycle_generation: int
    source_image: np.ndarray | None = None

    @property
    def detection_image(self) -> np.ndarray:
        """Return the highest-resolution retained image inference accepts.

        A live frame above the inference worker's frame limit (about 6300 px
        wide at 16:9 BGR) would be rejected outright, so the analysis-width
        copy of the same frame is used instead.
        """
        source = self.source_image
        if source is not None and source.nbytes <= MAX_INFERENCE_FRAME_BYTES:
            return source
        return self.image


@dataclass(frozen=True, slots=True)
class _AnalysisSlotWakeup:
    """Mailbox signal emitted when a fair qualification slot becomes available."""


ANALYSIS_SLOT_WAKEUP = _AnalysisSlotWakeup()


@dataclass(slots=True)
class _VisualBackupNonpromotionEpisode:
    """One bounded episode of credible EMA motion below its rescue gate."""

    started_at: float
    last_seen_at: float
    observation_count: int
    peak_at: float
    peak_result: MotionQualificationResult
    peak_required_score: float
    peak_frame: np.ndarray


class MotionAnalysisService:
    """Own continuous frame-driven motion analysis for one camera."""

    def __init__(
        self,
        *,
        camera_id: str,
        frame_lock: threading.Lock,
        analysis_lock: threading.Lock,
        ring_size: int,
        queue_size: int,
        limiter: FairMotionAnalysisLimiter,
        events: MotionEventCoordinator,
        evidence: MotionEvidenceRepository,
        audit_recorder: MotionAuditRecorder,
        debug_store: MotionDebugSnapshotStore,
        config: MotionQualificationConfig,
        qualification: MotionAnalysisQualification,
        media: MotionAnalysisMedia,
        state: MotionAnalysisState,
    ) -> None:
        self.camera_id = camera_id
        self.frame_lock = frame_lock
        self.analysis_lock = analysis_lock
        self.limiter = limiter
        self.events = events
        self.evidence = evidence
        self.ema_v2 = EmaSignalConditioner(camera_id)
        self.ema_verification = EmaSignalConditioner(camera_id)
        self.audit_recorder = audit_recorder
        self.debug_store = debug_store
        self.config = config
        self.qualification = qualification
        self.media = media
        self.state = state
        self.frames: deque[tuple[float, np.ndarray]] = deque(maxlen=ring_size)
        # Capture and receipt time of the same frames.
        self._receipts: deque[tuple[float, float]] = deque(maxlen=ring_size)
        # A short color window: continuous analysis passes only frames newer
        # than its anchor, and replays this window after a runtime reset.
        self.color_frames: deque[tuple[float, np.ndarray]] = deque(maxlen=4)
        self.evidence_frames: deque[MotionEvidenceFrame] = deque(
            # Enough history to cover the EMA decision/dispatch delay without
            # retaining the full qualification ring as color images.
            maxlen=max(6, min(16, ring_size))
        )
        self.processed_frames: deque[tuple[float, np.ndarray]] = deque(maxlen=4)
        self.qualification_results: deque[
            tuple[float, MotionQualificationResult]
        ] = deque(maxlen=ring_size)
        # Route confirmation may arrive after recorded main-stream refinement.
        # The maximum route horizon is 300s at up to 10 EMA samples per second;
        # retain the full supported window plus scheduling margin.
        self.recent_accepted_results: deque[
            tuple[float, MotionQualificationResult]
        ] = deque(maxlen=4096)
        self.queue: queue.Queue[
            float | MotionFrameSubmission | _AnalysisSlotWakeup | None
        ] = queue.Queue(
            maxsize=queue_size
        )
        self.thread: threading.Thread | None = None
        self.last_sample_clock = 0.0
        self.last_processed_at = 0.0
        self.last_processed_sequence = 0
        self._submission_sequence = 0
        self._last_frame_epoch = 0.0
        self._last_capture_generation = 0
        self.primary_last_processed_at = 0.0
        # Newest frame timestamp, and the qualification runtime generation,
        # already handed to the stateful pipeline (see analyze_continuous).
        self._pipeline_anchor_at = 0.0
        self._pipeline_anchor_generation = 0
        self._pending_analysis_at = 0.0
        self._analysis_request_deferred = False
        self.last_continuous_result: MotionQualificationResult | None = None
        self._continuous_failure: tuple[float, str] | None = None
        self.last_scene_change_at = float("-inf")
        self._visual_lock = threading.Lock()
        self._visual_nonpromotion_episode: _VisualBackupNonpromotionEpisode | None = None
        self._onvif_effectiveness_observer: (
            Callable[[bool, float], None] | None
        ) = None
        self._onvif_effectiveness_provider: Callable[[], dict[str, Any]] | None = None
        self._route_watch_provider: RouteWatchProvider | None = None
        self._ema_candidate_sink: (
            Callable[[str, float, dict[str, Any]], object] | None
        ) = None
        self._ema_candidate_source: (
            Callable[[str, float, float], list[tuple[float, dict[str, Any]]]] | None
        ) = None
        self._is_route_target: Callable[[str], bool] | None = None
        self._last_submitted_ema_candidate_at = 0.0
        self._last_ema_candidate_failure_log_monotonic = -math.inf
        self._stop_event: threading.Event | None = None
        self._stop_requested = threading.Event()
        self._admission_lock = threading.Lock()
        self._accepting_frames = True
        self._telemetry_lock = threading.Lock()
        self._telemetry_started_monotonic = time.monotonic()
        self._telemetry: dict[str, Any] = {
            "mailbox_high_water": 0,
            "mailbox_replacements": 0,
            "analysis_slot_deferrals": 0,
            "clock_discontinuity_resets": 0,
            "stream_switch_resets": 0,
            "raw_frames_submitted": 0,
            "frames_sampled": 0,
            "preprocess_count": 0,
            "preprocess_total_ms": 0.0,
            "preprocess_last_ms": 0.0,
            "preprocess_max_ms": 0.0,
            "derived_frame_count": 0,
            "derived_frame_bytes": 0,
            "identity_color_reuse_count": 0,
            "identity_color_reuse_bytes": 0,
            "capture_to_analysis_count": 0,
            "capture_to_analysis_total_ms": 0.0,
            "capture_to_analysis_last_ms": 0.0,
            "capture_to_analysis_max_ms": 0.0,
            "analysis_cycle_count": 0,
            "analysis_cycle_total_ms": 0.0,
            "analysis_cycle_last_ms": 0.0,
            "analysis_cycle_max_ms": 0.0,
            "qualification_count": 0,
            "qualification_total_ms": 0.0,
            "qualification_last_ms": 0.0,
            "qualification_max_ms": 0.0,
            "copy_count": 0,
            "copy_bytes": 0,
            "copies_by_reason": {},
            "shared_read_count": 0,
            "shared_read_bytes": 0,
            "shared_reads_by_reason": {},
            "cached_derivative_reuse_count": 0,
            "cached_derivative_reuse_bytes": 0,
            # Kept in telemetry for compatibility with existing dashboards. The
            # old pre-pipeline gate starved EMA scene learning and was retired.
            "temporal_filter_skips": 0,
        }
        self._timing_samples_ms: dict[str, deque[float]] = {
            "preprocess": deque(maxlen=600),
            "capture_to_analysis": deque(maxlen=600),
            "analysis_cycle": deque(maxlen=600),
            "qualification": deque(maxlen=600),
        }

    def start(self, stop_event: threading.Event) -> None:
        if self.thread is not None and self.thread.is_alive():
            return
        self.clear_queue()
        self._stop_event = stop_event
        self._stop_requested.clear()
        with self._admission_lock:
            self._accepting_frames = True
        thread = threading.Thread(
            target=self.run,
            args=(stop_event,),
            name=f"motion-analysis-{self.camera_id}",
            daemon=False,
        )
        self.thread = thread
        try:
            thread.start()
        except BaseException:
            self.thread = None
            with self._admission_lock:
                self._accepting_frames = False
            self._stop_requested.set()
            self._stop_event = None
            raise

    def reset_ema_policy_state(self) -> None:
        with self._visual_lock:
            self.ema_v2.reset()
            self.ema_verification.reset()

    def set_onvif_effectiveness_observer(
        self,
        observer: Callable[[bool, float], None] | None,
    ) -> None:
        """Attach diagnostic-only EMA/ONVIF correlation instrumentation."""
        self._onvif_effectiveness_observer = observer

    def set_security_verification_context(
        self,
        *,
        onvif_effectiveness: Callable[[], dict[str, Any]] | None = None,
        route_watch: RouteWatchProvider | None = None,
        record_ema_candidate: (
            Callable[[str, float, dict[str, Any]], object] | None
        ) = None,
        load_ema_candidates: (
            Callable[[str, float, float], list[tuple[float, dict[str, Any]]]] | None
        ) = None,
        is_route_target: Callable[[str], bool] | None = None,
    ) -> None:
        """Attach advisory signals that may accelerate persistent EMA checks."""
        self._onvif_effectiveness_provider = onvif_effectiveness
        self._route_watch_provider = route_watch
        self._ema_candidate_sink = record_ema_candidate
        self._ema_candidate_source = load_ema_candidates
        self._is_route_target = is_route_target

    def request_stop(self) -> None:
        with self._admission_lock:
            self._accepting_frames = False
            self._stop_requested.set()
            self.limiter.cancel(self.camera_id)
            self.clear_queue()
            try:
                self.queue.put_nowait(None)
            except queue.Full:
                pass

    def wait_stopped(self, timeout: float) -> bool:
        thread = self.thread
        if thread is None:
            return True
        thread.join(timeout=timeout)
        if thread.is_alive():
            return False
        self.thread = None
        return True

    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def clear_queue(self) -> None:
        while True:
            try:
                self.queue.get_nowait()
            except queue.Empty:
                return

    def reset(self) -> None:
        self.limiter.cancel(self.camera_id)
        with self.frame_lock:
            self.frames.clear()
            self._receipts.clear()
            self.color_frames.clear()
            self.evidence_frames.clear()
            self.processed_frames.clear()
            self.qualification_results.clear()
            self._continuous_failure = None
            self.recent_accepted_results.clear()
            self._last_submitted_ema_candidate_at = 0.0
            self.last_sample_clock = 0.0
            self.last_continuous_result = None
            self.last_scene_change_at = float("-inf")
            self.last_processed_at = 0.0
            self.last_processed_sequence = 0
            self._last_frame_epoch = 0.0
            self._last_capture_generation = 0
            self.primary_last_processed_at = 0.0
            self._pipeline_anchor_at = 0.0
            self._pending_analysis_at = 0.0
            self._analysis_request_deferred = False
        self.clear_queue()
        with self._visual_lock:
            self.ema_v2.reset()
            self.ema_verification.reset()
            self._visual_nonpromotion_episode = None

    def schedule(self, captured_at: float, stop_event: threading.Event) -> None:
        self._enqueue_latest(captured_at, stop_event)

    def submit_frame(
        self,
        frame: np.ndarray,
        frame_clock: float,
        stop_event: threading.Event,
        captured_at: float | None = None,
        *,
        capture_sequence: int = 0,
        capture_generation: int = 0,
        lifecycle_generation: int = 0,
    ) -> None:
        """Hand a stable raw frame to the analysis worker without preprocessing."""
        if not self._admit_frame(frame_clock, stop_event):
            return
        safe_frame = frame
        if frame.flags.writeable or not frame.flags.owndata:
            safe_frame = frame.copy()
            safe_frame.setflags(write=False)
            self._record_copy(safe_frame, "submission_safety")
        else:
            safe_frame.setflags(write=False)
        frame_epoch = captured_at if captured_at is not None else time.time()
        with self.frame_lock:
            self._submission_sequence += 1
            sequence = self._submission_sequence
        queued = self._enqueue_latest(
            MotionFrameSubmission(
                image=safe_frame,
                captured_at_epoch=frame_epoch,
                captured_at_monotonic=frame_clock,
                sequence=sequence,
                capture_sequence=capture_sequence,
                capture_generation=capture_generation,
                lifecycle_generation=lifecycle_generation,
            ),
            stop_event,
        )
        if queued:
            with self._telemetry_lock:
                self._telemetry["raw_frames_submitted"] += 1

    def _enqueue_latest(
        self,
        work: float | MotionFrameSubmission,
        stop_event: threading.Event,
    ) -> bool:
        with self._admission_lock:
            if stop_event.is_set() or not self._accepting_frames:
                return False
            try:
                self.queue.put_nowait(work)
                self._record_mailbox_depth()
                return True
            except queue.Full:
                dropped = 0
                try:
                    evicted = self.queue.get_nowait()
                    if evicted is not ANALYSIS_SLOT_WAKEUP:
                        dropped += 1
                except queue.Empty:
                    pass
            try:
                self.queue.put_nowait(work)
                self._record_mailbox_depth()
                queued = True
            except queue.Full:
                dropped += 1
                queued = False
        if dropped:
            self.state.increment_stat("analysis_frames_dropped", dropped)
            with self._telemetry_lock:
                self._telemetry["mailbox_replacements"] += dropped
        return queued

    def remember_frame(
        self,
        frame: np.ndarray,
        frame_clock: float,
        stop_event: threading.Event,
        captured_at: float | None = None,
    ) -> None:
        if not self._admit_frame(frame_clock, stop_event):
            return
        frame_epoch = captured_at if captured_at is not None else time.time()
        prepared = self._preprocess_frame(frame, frame_epoch)
        if prepared is None:
            return
        self.schedule(frame_epoch, stop_event)

    def _admit_frame(
        self,
        frame_clock: float,
        stop_event: threading.Event,
    ) -> bool:
        if (
            stop_event.is_set()
            or not self._accepting_frames
            or not self.state.detection_enabled()
            or not self.qualification.frame_analysis_required()
        ):
            return False
        interval = 1.0 / max(1.0, self.config.sample_fps)
        with self.frame_lock:
            if frame_clock - self.last_sample_clock < interval * 0.85:
                return False
            self.last_sample_clock = frame_clock
        return True

    def _preprocess_frame(
        self,
        frame: np.ndarray,
        frame_epoch: float,
        *,
        captured_at_monotonic: float = 0.0,
        capture_sequence: int = 0,
        capture_generation: int = 0,
        lifecycle_generation: int = 0,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray | None] | None:
        self._reset_for_discontinuity(frame_epoch, capture_generation)
        preprocess_started = time.monotonic()
        try:
            height, width = frame.shape[:2]
            frame_width = self.qualification.settings()[2]
            scale = min(1.0, frame_width / max(1, width, height))
            target_width = max(1, round(width * scale))
            target_height = max(1, round(height * scale))
            # Live capture is software bgr24, and submit_frame already keeps a
            # private frozen copy because detection shares the
            # original. A same-size resize is a second color copy. Reuse the
            # frozen buffer. A larger frame still downscales here.
            reuse_color = (
                target_width == width
                and target_height == height
                and frame.ndim == 3
                and frame.shape[2] == 3
                and frame.flags.owndata
                and not frame.flags.writeable
            )
            if reuse_color:
                resized = frame
            else:
                resized = cv2.resize(
                    frame,
                    (target_width, target_height),
                    interpolation=cv2.INTER_AREA,
                )
            gray = cv2.cvtColor(resized, cv2.COLOR_BGR2GRAY)
            processed = (
                preprocess_motion_frame(gray)
                if self.qualification.preprocessor_implementation()
                == CACHED_PREPROCESSOR_IMPLEMENTATION
                else None
            )
        except (cv2.error, ValueError):
            return None
        resized.setflags(write=False)
        gray.setflags(write=False)
        if processed is not None:
            processed.setflags(write=False)
        preprocess_ms = max(0.0, (time.monotonic() - preprocess_started) * 1000.0)
        received_epoch = (
            time.time() - (time.monotonic() - captured_at_monotonic)
            if captured_at_monotonic > 0.0
            else frame_epoch
        )
        with self._telemetry_lock:
            self._record_timing_locked("preprocess", preprocess_ms)
            self._telemetry["frames_sampled"] += 1
            self._telemetry["derived_frame_count"] += (
                int(not reuse_color) + 1 + int(processed is not None)
            )
            self._telemetry["derived_frame_bytes"] += int(
                (0 if reuse_color else resized.nbytes)
                + gray.nbytes
                + (processed.nbytes if processed is not None else 0)
            )
            if reuse_color:
                self._telemetry["identity_color_reuse_count"] += 1
                self._telemetry["identity_color_reuse_bytes"] += int(resized.nbytes)
        with self.frame_lock:
            # A stream or settings change can alter the resized dimensions.
            # Every frame in a comparison window must use the same pixel grid.
            size_changed = bool(self.frames) and self.frames[-1][1].shape != gray.shape
            if size_changed:
                self.frames.clear()
                self.color_frames.clear()
                self.processed_frames.clear()
                self._pipeline_anchor_at = 0.0
                self.primary_last_processed_at = 0.0
                self.last_continuous_result = None
                self._continuous_failure = None
            self.frames.append((frame_epoch, gray))
            self._receipts.append((frame_epoch, received_epoch))
            self.color_frames.append((frame_epoch, resized))
            self.evidence_frames.append(MotionEvidenceFrame(
                image=resized,
                captured_at_epoch=frame_epoch,
                captured_at_monotonic=captured_at_monotonic,
                sequence=capture_sequence,
                capture_generation=capture_generation,
                lifecycle_generation=lifecycle_generation,
                # Only a read-only capture buffer is safe to keep by reference,
                # and only one inference can accept.
                source_image=(
                    frame
                    if frame is not resized
                    and frame.ndim == 3
                    and not frame.flags.writeable
                    and frame.nbytes <= MAX_INFERENCE_FRAME_BYTES
                    else None
                ),
            ))
            self._bound_evidence_source_frames_locked()
            if processed is not None:
                self.processed_frames.append((frame_epoch, processed))
            else:
                self.processed_frames.clear()
        if size_changed:
            # Keep event timing and previously captured evidence intact. Runtime
            # reset takes the analysis lock, so release the frame lock first.
            self.qualification.reset_qualification_runtime()
            self.reset_ema_policy_state()
        return gray, resized, processed

    def _bound_evidence_source_frames_locked(self) -> None:
        """Drop the oldest full-resolution references beyond the byte budget.

        The newest entry always keeps its reference. Call with ``frame_lock``.
        """
        retained = 0
        for index in range(len(self.evidence_frames) - 1, -1, -1):
            item = self.evidence_frames[index]
            if item.source_image is None:
                continue
            retained += int(item.source_image.nbytes)
            if retained > EVIDENCE_SOURCE_FRAME_BUDGET_BYTES and index < len(self.evidence_frames) - 1:
                self.evidence_frames[index] = replace(item, source_image=None)

    def _reset_for_discontinuity(self, frame_epoch: float, capture_generation: int = 0) -> None:
        """Start over when frames stop being comparable with earlier ones.

        That is after the clock went back, and when detection moved to the
        camera's other stream, which capture marks with a new generation.
        """
        with self.frame_lock:
            previous_epoch = self._last_frame_epoch
            self._last_frame_epoch = frame_epoch
            previous_generation = self._last_capture_generation
            self._last_capture_generation = capture_generation
            switched = 0 < previous_generation != capture_generation > 0
            # Only a backward step is a discontinuity. An equal timestamp is a
            # duplicate sample that the stateful stages skip as stale.
            if not switched and (previous_epoch <= 0.0 or frame_epoch >= previous_epoch):
                return
            self.frames.clear()
            self._receipts.clear()
            self.color_frames.clear()
            self.evidence_frames.clear()
            self.processed_frames.clear()
            self.qualification_results.clear()
            self._continuous_failure = None
            self.recent_accepted_results.clear()
            self._last_submitted_ema_candidate_at = 0.0
            self.last_continuous_result = None
            self.last_scene_change_at = float("-inf")
            self.last_processed_at = 0.0
            self.primary_last_processed_at = 0.0
            self._pipeline_anchor_at = 0.0
            self._pending_analysis_at = 0.0
            self._analysis_request_deferred = False
        self.limiter.cancel(self.camera_id)
        with self._visual_lock:
            self.ema_v2.reset()
            self.ema_verification.reset()
        self.events.reset_timebase()
        with self._telemetry_lock:
            self._telemetry["stream_switch_resets" if switched else "clock_discontinuity_resets"] += 1
        self.qualification.reset_runtime(
            clear_observation_evidence=self.evidence.clear,
        )

    def samples(self) -> list[tuple[float, np.ndarray]]:
        with self.frame_lock:
            return [
                (timestamp, self._share_frame(frame, "samples"))
                for timestamp, frame in self.frames
            ]

    def evidence_frame_near(
        self,
        captured_at_epoch: float,
        *,
        sequence: int,
        capture_generation: int,
        lifecycle_generation: int,
        maximum_delta_seconds: float = 1.0,
    ) -> MotionEvidenceFrame | None:
        """Select the intended EMA frame without crossing a capture generation."""
        with self.frame_lock:
            candidates = tuple(self.evidence_frames)
        if sequence > 0:
            exact = next(
                (
                    item
                    for item in candidates
                    if item.sequence == sequence
                    and item.capture_generation == capture_generation
                    and item.lifecycle_generation == lifecycle_generation
                ),
                None,
            )
            if (
                exact is not None
                and abs(exact.captured_at_epoch - captured_at_epoch)
                <= maximum_delta_seconds
            ):
                return exact
        compatible = [
            item
            for item in candidates
            if item.capture_generation == capture_generation
            and item.lifecycle_generation == lifecycle_generation
        ]
        if not compatible:
            return None
        nearest = min(
            compatible,
            key=lambda item: abs(item.captured_at_epoch - captured_at_epoch),
        )
        if abs(nearest.captured_at_epoch - captured_at_epoch) > maximum_delta_seconds:
            return None
        return nearest

    def _attach_evidence_provenance(
        self,
        qualified: EmaQualified,
        *,
        lifecycle_generation: int,
    ) -> tuple[EmaQualified, MotionEvidenceFrame | None]:
        """Bind a qualified edge to the nearest retained capture token."""
        with self.frame_lock:
            compatible = tuple(
                item
                for item in self.evidence_frames
                if item.lifecycle_generation == lifecycle_generation
                and item.capture_generation > 0
            )
        nearest = min(
            compatible,
            key=lambda item: abs(item.captured_at_epoch - qualified.captured_at),
            default=None,
        )
        evidence_frame = (
            nearest
            if nearest is not None
            and abs(nearest.captured_at_epoch - qualified.captured_at) <= 1.0
            else None
        )
        qualified = replace(
            qualified,
            evidence_frame_at_epoch=(
                evidence_frame.captured_at_epoch
                if evidence_frame is not None
                else qualified.captured_at
            ),
            evidence_frame_sequence=(
                evidence_frame.sequence if evidence_frame is not None else 0
            ),
            evidence_capture_generation=(
                evidence_frame.capture_generation
                if evidence_frame is not None
                else 0
            ),
        )
        return qualified, evidence_frame

    def scene_change_since(self, captured_at: float) -> bool:
        """Whether localized change was analysed for a frame after ``captured_at``.

        Without continuous analysis there is no change signal; report change so
        discovery keeps its fixed cadence instead of going blind.
        """
        if not self.qualification.continuous_primary_required():
            return True
        with self.frame_lock:
            return self.last_scene_change_at > captured_at

    def samples_since(self, captured_at: float) -> list[tuple[float, np.ndarray]]:
        with self.frame_lock:
            return [
                (timestamp, self._share_frame(frame, "samples_since"))
                for timestamp, frame in self.frames
                if timestamp >= captured_at
            ]

    def first_captured_since_receipt(self, received_at: float) -> float:
        """Capture time of the first frame received at or after ``received_at``.

        Infinite while newer frames are still to come. Frames reach this process 0.3 to 1 s
        after their video arrived, so the two times are not interchangeable.
        """
        with self.frame_lock:
            if not self._receipts:
                return received_at
            return min(
                (captured for captured, received in self._receipts if received >= received_at),
                default=math.inf,
            )

    def qualification_results_since(
        self,
        captured_at: float,
    ) -> list[tuple[float, MotionQualificationResult]]:
        """Distinguish a pending window from one whose only analysis failed."""
        with self.frame_lock:
            results = [
                (timestamp, result)
                for timestamp, result in self.qualification_results
                if timestamp >= captured_at
            ]
            failure = self._continuous_failure
            if not results and failure is not None and failure[0] >= captured_at:
                raise ContinuousMotionFailure(failure[1])
            return results

    def status(self) -> dict[str, Any]:
        with self.frame_lock:
            buffered_frames = len(self.frames)
            frame_shape = list(self.frames[-1][1].shape[:2]) if self.frames else None
            color_buffered_frames = len(self.color_frames)
            color_frame_shape = (
                list(self.color_frames[-1][1].shape) if self.color_frames else None
            )
            processed_buffered_frames = len(self.processed_frames)
            processed_frame_shape = (
                list(self.processed_frames[-1][1].shape)
                if self.processed_frames
                else None
            )
            last_result = (
                self.last_continuous_result.as_dict()
                if self.last_continuous_result is not None
                else None
            )
        return {
            "queue_depth": self.queue.qsize(),
            "worker_running": bool(self.thread is not None and self.thread.is_alive()),
            "buffered_frames": buffered_frames,
            "frame_shape": frame_shape,
            "color_buffered_frames": color_buffered_frames,
            "color_frame_shape": color_frame_shape,
            "processed_buffered_frames": processed_buffered_frames,
            "processed_frame_shape": processed_frame_shape,
            "continuous_last_result": last_result,
            "telemetry": self.telemetry_snapshot(),
        }

    def telemetry_snapshot(self) -> dict[str, Any]:
        with self._telemetry_lock:
            result = {
                key: (
                    {
                        nested_key: (
                            dict(nested_value)
                            if isinstance(nested_value, dict)
                            else nested_value
                        )
                        for nested_key, nested_value in value.items()
                    }
                    if isinstance(value, dict)
                    else value
                )
                for key, value in self._telemetry.items()
            }
            timing_samples = {
                prefix: sorted(samples)
                for prefix, samples in self._timing_samples_ms.items()
            }
        for prefix in (
            "preprocess",
            "capture_to_analysis",
            "analysis_cycle",
            "qualification",
        ):
            count = int(result.get(f"{prefix}_count") or 0)
            total = float(result.get(f"{prefix}_total_ms") or 0.0)
            result[f"{prefix}_average_ms"] = round(total / count, 3) if count else 0.0
            for suffix in ("total_ms", "last_ms", "max_ms"):
                result[f"{prefix}_{suffix}"] = round(
                    float(result.get(f"{prefix}_{suffix}") or 0.0),
                    3,
                )
            samples = timing_samples[prefix]
            result[f"{prefix}_p95_ms"] = self._percentile(samples, 0.95)
            result[f"{prefix}_p99_ms"] = self._percentile(samples, 0.99)
        elapsed_seconds = max(
            0.001,
            time.monotonic() - self._telemetry_started_monotonic,
        )
        result["copy_mb_per_second"] = round(
            float(result.get("copy_bytes") or 0)
            / 1_000_000.0
            / elapsed_seconds,
            3,
        )
        result["metrics_started_monotonic"] = self._telemetry_started_monotonic
        return result

    def _record_mailbox_depth(self) -> None:
        depth = self.queue.qsize()
        with self._telemetry_lock:
            self._telemetry["mailbox_high_water"] = max(
                int(self._telemetry["mailbox_high_water"]),
                depth,
            )

    def _record_timing(self, prefix: str, duration_ms: float) -> None:
        with self._telemetry_lock:
            self._record_timing_locked(prefix, duration_ms)

    def _record_timing_locked(self, prefix: str, duration_ms: float) -> None:
        self._telemetry[f"{prefix}_count"] += 1
        self._telemetry[f"{prefix}_total_ms"] += duration_ms
        self._telemetry[f"{prefix}_last_ms"] = duration_ms
        self._telemetry[f"{prefix}_max_ms"] = max(
            float(self._telemetry[f"{prefix}_max_ms"]),
            duration_ms,
        )
        self._timing_samples_ms[prefix].append(duration_ms)

    def _share_frame(self, frame: np.ndarray, reason: str) -> np.ndarray:
        frame.setflags(write=False)
        with self._telemetry_lock:
            self._telemetry["shared_read_count"] += 1
            self._telemetry["shared_read_bytes"] += int(frame.nbytes)
            reads_by_reason = self._telemetry["shared_reads_by_reason"]
            reason_stats = reads_by_reason.setdefault(
                reason,
                {"count": 0, "bytes": 0},
            )
            reason_stats["count"] += 1
            reason_stats["bytes"] += int(frame.nbytes)
        return frame

    def _record_copy(self, frame: np.ndarray, reason: str) -> None:
        with self._telemetry_lock:
            self._telemetry["copy_count"] += 1
            self._telemetry["copy_bytes"] += int(frame.nbytes)
            reason_stats = self._telemetry["copies_by_reason"].setdefault(
                reason,
                {"count": 0, "bytes": 0},
            )
            reason_stats["count"] += 1
            reason_stats["bytes"] += int(frame.nbytes)

    @staticmethod
    def _percentile(values: list[float], percentile: float) -> float:
        if not values:
            return 0.0
        index = min(
            len(values) - 1,
            max(0, int(math.ceil(len(values) * percentile) - 1)),
        )
        return round(float(values[index]), 3)

    def visual_backup_snapshot(self) -> dict[str, Any]:
        with self._visual_lock:
            return self.ema_v2.snapshot()

    def visual_backup_readiness(
        self,
        result: MotionQualificationResult,
        captured_at: float,
    ) -> bool:
        with self._visual_lock:
            return self.ema_v2.evaluate(
                result,
                captured_at,
                time.monotonic(),
                self.qualification.visual_backup_policy(),
                detection_enabled=True,
            ).scene_ready

    @property
    def visual_backup_scene_ready(self) -> bool:
        with self._visual_lock:
            return self.ema_v2.scene_ready

    def run(self, stop_event: threading.Event) -> None:
        try:
            self._run(stop_event)
        finally:
            self.limiter.cancel(self.camera_id)
            self._pending_analysis_at = 0.0
            self._analysis_request_deferred = False

    def _run(self, stop_event: threading.Event) -> None:
        self._stop_event = stop_event
        while not self._stopping():
            try:
                work = self.queue.get(timeout=0.5)
            except queue.Empty:
                if self._pending_analysis_at <= 0.0:
                    continue
                try:
                    self._try_execute_pending_analysis()
                except Exception:
                    self.state.increment_stat("analysis_worker_errors", 1)
                    LOGGER.exception(
                        "deferred motion analysis cycle failed for %s",
                        self.camera_id,
                    )
                continue
            if work is None or stop_event.is_set():
                return
            if work is ANALYSIS_SLOT_WAKEUP:
                try:
                    self._try_execute_pending_analysis()
                except Exception:
                    self.state.increment_stat("analysis_worker_errors", 1)
                    LOGGER.exception(
                        "woken motion analysis cycle failed for %s",
                        self.camera_id,
                    )
                continue
            cycle_started = time.monotonic()
            try:
                work = self._take_latest_pending(work)
                if work is None or self._stopping():
                    return
                handoff_ms = (
                    (time.monotonic() - work.captured_at_monotonic) * 1000.0
                    if isinstance(work, MotionFrameSubmission)
                    else (time.time() - work) * 1000.0
                )
                self._record_timing(
                    "capture_to_analysis",
                    max(0.0, handoff_ms),
                )
                sequence = 0
                if isinstance(work, MotionFrameSubmission):
                    prepared = self._preprocess_frame(
                        work.image,
                        work.captured_at_epoch,
                        captured_at_monotonic=work.captured_at_monotonic,
                        capture_sequence=work.capture_sequence,
                        capture_generation=work.capture_generation,
                        lifecycle_generation=work.lifecycle_generation,
                    )
                    if prepared is None:
                        continue
                    captured_at = work.captured_at_epoch
                    sequence = work.sequence
                    frame = self._share_frame(
                        prepared[0],
                        "analysis_latest",
                    )
                else:
                    with self.frame_lock:
                        if not self.frames:
                            continue
                        captured_at, frame = self.frames[-1]
                        frame = self._share_frame(frame, "analysis_latest")
                if sequence > 0:
                    if sequence <= self.last_processed_sequence:
                        continue
                    self.last_processed_sequence = sequence
                elif captured_at <= self.last_processed_at:
                    continue
                self.last_processed_at = captured_at
                self.qualification.observe_frame(frame, captured_at)
                if self.qualification.continuous_primary_required() and (
                    self.qualification.continuous_primary_due(
                        captured_at,
                        self.primary_last_processed_at,
                    )
                ):
                    self._pending_analysis_at = captured_at
                    self._try_execute_pending_analysis()
                if self.debug_store.capture_due():
                    self.capture_debug(captured_at)
            except Exception:
                self.state.increment_stat("analysis_worker_errors", 1)
                LOGGER.exception("motion analysis cycle failed for %s", self.camera_id)
            finally:
                self._record_timing(
                    "analysis_cycle",
                    max(0.0, (time.monotonic() - cycle_started) * 1000.0),
                )

    def _try_execute_pending_analysis(self) -> bool:
        captured_at = self._pending_analysis_at
        if captured_at <= 0.0 or self._stopping():
            return False
        if not self.qualification.continuous_primary_required():
            self._pending_analysis_at = 0.0
            self._analysis_request_deferred = False
            self.limiter.cancel(self.camera_id)
            return False
        with self.limiter.try_acquire(
            self.camera_id,
            on_available=self._wake_for_analysis_slot,
        ) as wait_seconds:
            if wait_seconds is None:
                if not self._analysis_request_deferred:
                    with self._telemetry_lock:
                        self._telemetry["analysis_slot_deferrals"] += 1
                    self._analysis_request_deferred = True
                return False
            self._analysis_request_deferred = False
            self.state.record_analysis_wait(max(0.0, wait_seconds * 1000.0))
            qualification_started = time.monotonic()
            try:
                self.analyze_continuous(captured_at)
            except BaseException:
                if self._pending_analysis_at == captured_at:
                    self._pending_analysis_at = 0.0
                self._analysis_request_deferred = False
                raise
            finally:
                self._record_timing(
                    "qualification",
                    max(
                        0.0,
                        (time.monotonic() - qualification_started) * 1000.0,
                    ),
                )
            if self._pending_analysis_at == captured_at:
                self._pending_analysis_at = 0.0
            self._analysis_request_deferred = False
            return True

    def _wake_for_analysis_slot(self) -> None:
        if self._stopping():
            return
        try:
            self.queue.put_nowait(ANALYSIS_SLOT_WAKEUP)
        except queue.Full:
            # A raw frame already in the latest-only mailbox will wake the
            # worker and retry the same pending qualification request.
            return

    def _take_latest_pending(
        self,
        work: float | MotionFrameSubmission,
    ) -> float | MotionFrameSubmission | None:
        """Replace queued work with the newest pending capture."""
        superseded = 0
        while True:
            try:
                candidate = self.queue.get_nowait()
            except queue.Empty:
                break
            if candidate is None:
                return None
            if candidate is ANALYSIS_SLOT_WAKEUP:
                continue
            work = candidate
            superseded += 1
        if superseded:
            self.state.increment_stat("analysis_frames_dropped", superseded)
            with self._telemetry_lock:
                self._telemetry["mailbox_replacements"] += superseded
        return work

    def analyze_continuous(self, captured_at: float) -> None:
        _mode, sensitivity, _frame_width = self.qualification.settings()
        pipeline_generation = self.qualification.pipeline_generation()
        with self.frame_lock:
            ring = list(self.color_frames)
            if len(ring) < 2:
                return
            history_started_at = ring[0][0]
            history_frame_count = len(ring)
            # The qualification stages are stateful and consume each frame
            # once; older frames in the ring only cost repeated full-frame work
            # that the pipeline then discards. Resume from the newest frame the
            # same runtime generation already processed, keeping it as the
            # pair anchor. A reset runtime, or an anchor that left the ring,
            # replays the whole ring so the scene model warms up as before.
            anchor_index = (
                next(
                    (
                        index
                        for index in range(len(ring) - 1, -1, -1)
                        if ring[index][0] == self._pipeline_anchor_at
                    ),
                    None,
                )
                if self._pipeline_anchor_at > 0.0
                and self._pipeline_anchor_generation == pipeline_generation
                else None
            )
            source_samples = (
                ring
                if anchor_index is None
                else ring[min(anchor_index, len(ring) - 2):]
            )
            samples = [
                (timestamp, self._share_frame(frame, "continuous_samples"))
                for timestamp, frame in source_samples
            ]
            processed_by_timestamp = dict(self.processed_frames)
            cached_processed = [
                processed_by_timestamp[timestamp]
                for timestamp, _frame in samples
                if timestamp in processed_by_timestamp
            ]
            if len(cached_processed) != len(samples):
                cached_processed = []
            else:
                for frame in cached_processed:
                    frame.setflags(write=False)
            gray_by_timestamp = dict(self.frames)
            luminance_frames: list[np.ndarray] = []
            if samples and samples[0][1].ndim == 3:
                for timestamp, color in samples:
                    gray = gray_by_timestamp.get(timestamp)
                    if (
                        gray is None
                        or gray.ndim != 2
                        or gray.shape != color.shape[:2]
                    ):
                        luminance_frames = []
                        break
                    luminance_frames.append(gray)
        if cached_processed:
            with self._telemetry_lock:
                self._telemetry["cached_derivative_reuse_count"] += len(
                    cached_processed
                )
                self._telemetry["cached_derivative_reuse_bytes"] += sum(
                    int(frame.nbytes) for frame in cached_processed
                )
        try:
            with self.analysis_lock:
                result = self.qualification.run_pipeline(
                    [frame for _timestamp, frame in samples],
                    sensitivity,
                    captured_at,
                    [timestamp for timestamp, _frame in samples],
                    isolated=False,
                    capture_debug=self.debug_store.enabled(),
                    include_telemetry=False,
                    processed_frames=cached_processed or None,
                    processed_frame_implementation=(
                        CACHED_PREPROCESSOR_IMPLEMENTATION
                        if cached_processed
                        else ""
                    ),
                    luminance_frames=luminance_frames or None,
                    history_started_at=history_started_at,
                    history_frame_count=history_frame_count,
                )
        except Exception as error:
            # Only the notice-validation thread may fail open. Never put a
            # synthetic accepted result into the EMA or route histories.
            with self.frame_lock:
                self._continuous_failure = (captured_at, type(error).__name__)
            LOGGER.warning(
                "continuous motion analysis failed for %s: %s",
                self.camera_id,
                error,
            )
            return
        candidate = result.accepted and result.reason not in VISUAL_BACKUP_EXCLUDED_REASONS
        with self.frame_lock:
            self._continuous_failure = None
            self.last_continuous_result = result
            self._pipeline_anchor_at = samples[-1][0]
            self._pipeline_anchor_generation = pipeline_generation
            if result.reason in SCENE_CHANGE_REASONS:
                self.last_scene_change_at = max(self.last_scene_change_at, captured_at)
            self.primary_last_processed_at = captured_at
            if (
                self.qualification_results
                and self.qualification_results[-1][0] == captured_at
            ):
                self.qualification_results[-1] = (captured_at, result)
            else:
                self.qualification_results.append((captured_at, result))
            if candidate:
                self.recent_accepted_results.append((captured_at, result))
        self._record_continuous_stats(result)
        if self._stopping():
            return
        trigger_mode = self.qualification.trigger_mode()
        if trigger_mode in {"camera_rescue", "adaptive"}:
            self.consider_visual_backup(
                result,
                samples,
                captured_at,
                trigger_mode=trigger_mode,
            )
            if candidate:
                self._persist_ema_route_candidate(captured_at, result)

    def _persist_ema_route_candidate(
        self,
        captured_at: float,
        result: MotionQualificationResult,
    ) -> None:
        if (
            self._ema_candidate_sink is None
            or captured_at - self._last_submitted_ema_candidate_at < 0.5
        ):
            return
        # Admission has already run. This optional restart cache must never
        # stand in front of immediate detector work or wait materially on the
        # security ledger's writer.
        try:
            if self._is_route_target is not None and not self._is_route_target(self.camera_id):
                return
            self._last_submitted_ema_candidate_at = captured_at
            payload = {
                "accepted": bool(result.accepted),
                "score": float(result.score),
                "threshold": float(result.threshold),
                "reason": str(result.reason),
                "frame_count": int(result.frame_count),
                "features": dict(result.features),
                "telemetry": dict(result.telemetry),
            }
            outcome = self._ema_candidate_sink(self.camera_id, captured_at, payload)
            if outcome in {
                EmaCandidateSubmitResult.STOPPED,
                EmaCandidateSubmitResult.OVERSIZE_DROPPED,
            }:
                self.state.increment_stat("ema_candidate_persist_failures", 1)
            elif outcome is EmaCandidateSubmitResult.OVERFLOW_DROPPED:
                self.state.increment_stat("ema_candidate_overflow_drops", 1)
        except Exception:
            self.state.increment_stat("ema_candidate_persist_failures", 1)
            now_monotonic = time.monotonic()
            if (
                now_monotonic - self._last_ema_candidate_failure_log_monotonic
                >= 60.0
            ):
                self._last_ema_candidate_failure_log_monotonic = now_monotonic
                LOGGER.exception(
                    "could not persist EMA route candidate for %s",
                    self.camera_id,
                )

    def consider_visual_backup(
        self,
        result: MotionQualificationResult,
        samples: list[tuple[float, np.ndarray]],
        captured_at: float,
        *,
        trigger_mode: str = "camera_rescue",
        replay_watch: DetectionWatch | None = None,
    ) -> bool:
        """Return whether a trigger was admitted, including a durable duplicate."""
        if self._stopping():
            return False
        settings = self.qualification.visual_backup_settings()
        illumination_probe_allowed = bool(
            self.state.detection_enabled()
            and result.reason == "illumination_change"
            and result.features.get("illumination_would_reject")
            and should_verify_suppression(
                (
                    f"illumination:{self.camera_id}:"
                    f"{int(captured_at // max(5.0, float(settings['cooldown_seconds'])))}"
                ),
                self.qualification.suppression_verification_rate(),
            )
        )
        if illumination_probe_allowed:
            result = MotionQualificationResult(
                accepted=True,
                score=result.score,
                threshold=result.threshold,
                reason="illumination_verification_probe",
                frame_count=result.frame_count,
                features={**result.features, "illumination_verification_probe": True},
                telemetry=dict(result.telemetry),
            )
        observed_monotonic = time.monotonic()
        if trigger_mode == "adaptive":
            decision = self._adaptive_signal_decision(
                result, captured_at, observed_monotonic,
            )
        else:
            decision = self._rescue_signal_decision(
                result, captured_at, observed_monotonic, replay_watch,
            )
        if decision is None:
            return False
        result = decision.result
        if decision.action in {EmaSignalAction.DISABLED, EmaSignalAction.REJECTED}:
            if decision.count_nonpromotion:
                self.state.increment_stat("visual_backup_not_promoted", 1)
                self._observe_visual_backup_nonpromotion(
                    result,
                    decision.required_score,
                    samples,
                    captured_at,
                    settings,
                )
            else:
                self._flush_visual_backup_nonpromotion(settings)
            return False
        # A stronger candidate, a matching camera notification, or startup
        # learning means the preceding low-score observations were not a
        # completed missed-rescue episode.
        self._discard_visual_backup_nonpromotion()
        if decision.action == EmaSignalAction.LEARNING:
            self.state.increment_stat("visual_backup_not_ready", 1)
            if decision.readiness_audit_needed:
                self.record_visual_backup_readiness_audit(result, captured_at)
            return False
        if decision.action in {EmaSignalAction.ACCUMULATING, EmaSignalAction.QUALIFIED}:
            self.state.increment_stat("visual_backup_candidates", 1)
        if decision.action == EmaSignalAction.ACCUMULATING:
            return False
        if decision.action != EmaSignalAction.QUALIFIED or decision.qualified is None:
            return False
        generation = self.state.lifecycle_generation()
        qualified, evidence_frame = self._attach_evidence_provenance(
            decision.qualified,
            lifecycle_generation=generation,
        )
        decision = replace(decision, qualified=qualified)
        route_details = result.features.get("route_detection_watch")
        standalone_route = bool(
            result.features.get("security_verification_bypass_limits")
            and isinstance(route_details, dict)
            and route_details.get("source_camera_id")
            and route_details.get("source_event_id")
        )
        if replay_watch is not None and not standalone_route:
            return False
        episode = None
        if standalone_route:
            # A route observation represents a distinct physical occurrence.
            # It must not be absorbed by an unrelated request that happens to
            # own the camera's ordinary EMA episode.  The upstream durable
            # event makes this identity stable across retries and restarts.
            route_identity = (
                f"route:{self.camera_id}:"
                f"{route_details['source_camera_id']}:"
                f"{int(route_details['source_event_id'])}"
            )
            intent = DetectionIntent(
                intent_id=route_identity,
                episode_id=route_identity,
                camera_id=self.camera_id,
                generation=generation,
                event_at=captured_at,
                created_monotonic=observed_monotonic,
                primary_source=MotionSource.EMA,
                sources=(MotionSource.EMA,),
                ema=qualified,
            )
        else:
            episode = self.events.episode_controller.observe_ema(
                qualified,
                generation=generation,
            )
            intent = episode.intent
        matched_onvif = bool(
            intent is not None
            and MotionSource.CAMERA in intent.sources
        )
        observer = self._onvif_effectiveness_observer
        if observer is not None and not standalone_route:
            try:
                observer(matched_onvif, captured_at)
            except Exception:
                # Health instrumentation must never interfere with detection.
                LOGGER.exception(
                    "ONVIF effectiveness observer failed for %s",
                    self.camera_id,
                )
        if episode is not None and episode.reason is EpisodeDecisionReason.MERGED_WITH_REQUEST:
            if (
                episode.intent is not None
                and MotionSource.CAMERA in episode.intent.sources
            ):
                self.state.increment_stat("visual_backup_onvif_matches", 1)
            elif trigger_mode == "adaptive":
                self.state.increment_stat("adaptive_triggers_deferred", 1)
            return False
        followup = bool(
            episode is not None
            and episode.reason is EpisodeDecisionReason.FOLLOWUP_RESERVED
        )
        if episode is not None and episode.reason in {
            EpisodeDecisionReason.FOLLOWUP_DUPLICATE,
            EpisodeDecisionReason.FOLLOWUP_RATE_LIMITED,
            EpisodeDecisionReason.FOLLOWUP_LIMIT_REACHED,
        }:
            stat = {
                EpisodeDecisionReason.FOLLOWUP_DUPLICATE: "active_followup_deduplicated",
                EpisodeDecisionReason.FOLLOWUP_RATE_LIMITED: "active_followup_rate_limited",
                EpisodeDecisionReason.FOLLOWUP_LIMIT_REACHED: "active_followup_episode_limited",
            }[episode.reason]
            self.state.increment_stat(stat, 1)
            return False
        if episode is not None and episode.reason is EpisodeDecisionReason.EMA_RATE_LIMITED:
            self.state.increment_stat("visual_backup_rate_limited", 1)
            return False
        if episode is not None and episode.reason not in {
            EpisodeDecisionReason.REQUEST_RESERVED,
            EpisodeDecisionReason.FOLLOWUP_RESERVED,
        }:
            self.state.increment_stat("visual_backup_not_promoted", 1)
            return False
        if intent is None:
            return False

        trigger_enqueued = False
        try:
            if self._stopping():
                return False
            fused, trigger = self._qualified_ema_trigger(
                result=result,
                decision=decision,
                qualified=qualified,
                evidence_frame=evidence_frame,
                intent=intent,
                followup=followup,
                trigger_mode=trigger_mode,
                settings=settings,
                captured_at=captured_at,
            )
            self.last_continuous_result = fused
            event_at = trigger.event_at
            trigger_enqueued = self._enqueue_trigger(trigger)
            if not trigger_enqueued:
                if followup:
                    self.state.increment_stat("active_followup_queue_rejected", 1)
                return False
            self.state.increment_stat(
                "active_followup_triggers" if followup else "visual_backup_triggers",
                1,
            )
            if result.features.get("security_verification"):
                self.state.increment_stat("security_verification_triggers", 1)
                if result.features.get("route_detection_watch"):
                    self.state.increment_stat("route_watch_triggers", 1)
            self.state.increment_stat(
                "illumination_verification_probes",
                int(illumination_probe_allowed),
            )
            self._publish_motion(
                event_at,
                "active_followup"
                if followup
                else "visual_backup"
                if trigger_mode == "camera_rescue"
                else "adaptive",
            )
            return True
        finally:
            if not standalone_route:
                try:
                    replacement = self.events.episode_controller.acknowledge_admission(
                        intent.intent_id,
                        admitted=trigger_enqueued,
                        occurred_monotonic=time.monotonic(),
                    )
                    if not trigger_enqueued:
                        self._enqueue_replacement_camera_notice(replacement)
                except ValueError:
                    pass

    def _qualified_ema_trigger(
        self,
        *,
        result: MotionQualificationResult,
        decision: EmaSignalDecision,
        qualified: EmaQualified,
        evidence_frame: MotionEvidenceFrame | None,
        intent: Any,
        followup: bool,
        trigger_mode: str,
        settings: dict[str, float | int],
        captured_at: float,
    ) -> tuple[MotionQualificationResult, MotionTrigger]:
        """Build the prequalified result and trigger for an admitted EMA edge."""
        fused = MotionQualificationResult(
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
                "visual_backup": trigger_mode == "camera_rescue" and not followup,
                "active_event_followup": followup,
                **({"live_probe": True} if intent.live_probe else {}),
                "ema_v2": True,
                "motion_episode_id": intent.episode_id,
                "visual_backup_required_score": round(
                    decision.required_score, 4
                ),
                "visual_backup_consecutive": decision.qualifying_samples,
                "visual_backup_window_samples": decision.window_samples,
                "visual_backup_grace_seconds": settings["grace_seconds"],
            },
            telemetry=dict(result.telemetry),
        )
        event_at = datetime.fromtimestamp(captured_at, timezone.utc)
        qualified_evidence_at = qualified.evidence_frame_at_epoch
        qualified_evidence_sequence = qualified.evidence_frame_sequence
        qualified_capture_generation = (
            qualified.evidence_capture_generation
        )
        trigger = (
            MotionTrigger(
                topic=(
                    ADAPTIVE_ACTIVE_FOLLOWUP_TOPIC
                    if followup
                    else ADAPTIVE_VISUAL_BACKUP_TOPIC
                    if trigger_mode == "camera_rescue"
                    else ADAPTIVE_MOTION_TOPIC
                ),
                message=(
                    "new credible motion during active EMA episode"
                    if followup
                    else "adaptive visual backup after missing camera notice"
                    if trigger_mode == "camera_rescue"
                    else "adaptive motion episode"
                ),
                event_at=event_at,
                received_at=captured_at,
                prequalified=fused,
                episode_id=intent.episode_id,
                detection_intent_id=intent.intent_id,
                lifecycle_generation=intent.generation,
                evidence_frame_at_epoch=(
                    float(qualified_evidence_at)
                    if qualified_evidence_at is not None
                    else evidence_frame.captured_at_epoch
                    if evidence_frame is not None
                    else captured_at
                ),
                evidence_frame_sequence=(
                    qualified_evidence_sequence
                    or (evidence_frame.sequence if evidence_frame is not None else 0)
                ),
                evidence_capture_generation=(
                    qualified_capture_generation
                    or (
                        evidence_frame.capture_generation
                        if evidence_frame is not None
                        else 0
                    )
                ),
            )
        )
        return fused, trigger

    def _adaptive_signal_decision(
        self,
        result: MotionQualificationResult,
        captured_at: float,
        observed_monotonic: float,
    ) -> EmaSignalDecision | None:
        """In EMA-triggered mode every accepted sample is a qualified edge."""
        if not self.state.detection_enabled() or not result.accepted:
            return None
        qualified = EmaQualified(
            camera_id=self.camera_id,
            captured_at=captured_at,
            observed_monotonic=observed_monotonic,
            result=result,
            required_score=result.threshold,
            qualifying_samples=1,
            window_samples=1,
            candidate_started_at=captured_at,
        )
        decision = EmaSignalDecision(
            action=EmaSignalAction.QUALIFIED,
            result=result,
            required_score=result.threshold,
            scene_ready=True,
            qualifying_samples=1,
            window_samples=1,
            qualified=qualified,
        )
        return decision

    def _rescue_signal_decision(
        self,
        result: MotionQualificationResult,
        captured_at: float,
        observed_monotonic: float,
        replay_watch: DetectionWatch | None = None,
    ) -> EmaSignalDecision | None:
        """Condition EMA backup motion through the rescue and verification lanes."""
        with self._visual_lock:
            watch, effectiveness = self._security_verification_inputs(captured_at, replay_watch)
            if replay_watch is not None and watch is not replay_watch:
                # The requested occurrence may have been consumed while loading
                # cached evidence. Never substitute another watch or ordinary EMA.
                return None
            policy = self.qualification.visual_backup_policy()
            decision = self.ema_v2.evaluate(
                result,
                captured_at,
                observed_monotonic,
                policy,
                detection_enabled=self.state.detection_enabled(),
            )
            onvif_degraded = bool(effectiveness.get("signal_degraded"))
            onvif_unavailable = bool(
                effectiveness.get("signal_effectiveness_status")
                == "transport_unavailable"
            )
            verification_reason = (
                "route_watch"
                if watch is not None
                else "onvif_degraded"
                if onvif_degraded
                else "onvif_unavailable"
                if onvif_unavailable
                else "persistent_ema"
            )
            watch_payload = (
                watch.as_dict()
                if watch is not None and hasattr(watch, "as_dict")
                else {}
            )
            verification_result = MotionQualificationResult(
                accepted=result.accepted,
                score=result.score,
                threshold=result.threshold,
                reason=result.reason,
                frame_count=result.frame_count,
                features={
                    **result.features,
                    "security_verification": True,
                    "security_verification_bypass_limits": watch is not None,
                    "security_verification_reason": verification_reason,
                    "route_detection_watch": watch_payload,
                    "onvif_signal_effectiveness_status": effectiveness.get(
                        "signal_effectiveness_status"
                    ),
                },
                telemetry=dict(result.telemetry),
            )
            # The ordinary edge remains the efficient primary path.  A
            # second conditioner guarantees that accepted, persistent
            # motion is eventually verified even below the operator's
            # rescue score.  Route evidence or proven ONVIF degradation
            # accelerates that verification; otherwise it requires more
            # persistence to keep nuisance cost bounded.
            verification_policy = replace(
                policy,
                minimum_score=min(
                    float(policy.minimum_score),
                    float(result.threshold),
                ),
                score_margin=0.0,
                minimum_consecutive=(
                    1
                    if watch is not None
                    else policy.minimum_consecutive
                    if onvif_degraded or onvif_unavailable
                    else policy.minimum_consecutive + 2
                ),
                grace_seconds=(
                    0.0
                    if watch is not None
                    else policy.grace_seconds
                    if onvif_degraded or onvif_unavailable
                    else policy.grace_seconds + 1.0
                ),
            )
            verification = self.ema_verification.evaluate(
                verification_result,
                captured_at,
                observed_monotonic,
                verification_policy,
                detection_enabled=self.state.detection_enabled(),
            )
            route_verification = bool(
                watch is not None
                and verification_result.accepted
                and verification_result.reason
                not in VISUAL_BACKUP_EXCLUDED_REASONS
                and self.state.detection_enabled()
            )
            if route_verification:
                qualified = EmaQualified(
                    camera_id=self.camera_id,
                    captured_at=captured_at,
                    observed_monotonic=observed_monotonic,
                    result=verification_result,
                    required_score=float(result.threshold),
                    qualifying_samples=1,
                    window_samples=1,
                    candidate_started_at=captured_at,
                )
                decision = EmaSignalDecision(
                    action=EmaSignalAction.QUALIFIED,
                    result=verification_result,
                    required_score=float(result.threshold),
                    scene_ready=True,
                    qualifying_samples=1,
                    window_samples=1,
                    qualified=qualified,
                )
                self.ema_v2.clear_candidate()
                self.ema_verification.clear_candidate()
            elif decision.action is EmaSignalAction.QUALIFIED:
                self.ema_verification.clear_candidate()
            elif verification.action is EmaSignalAction.QUALIFIED:
                self.ema_v2.clear_candidate()
                decision = verification
        return decision

    def _security_verification_inputs(
        self,
        captured_at: float,
        replay_watch: DetectionWatch | None,
    ) -> tuple[DetectionWatch | None, dict[str, Any]]:
        """Return the active route watch and ONVIF effectiveness, failing soft."""
        try:
            provider = self._route_watch_provider
            if provider is None:
                watch = None
            elif replay_watch is None:
                watch = provider(self.camera_id, captured_at)
            else:
                watch = provider(self.camera_id, captured_at, replay_watch)
        except Exception:
            watch = None
            LOGGER.exception(
                "route detection watch lookup failed for %s",
                self.camera_id,
            )
        try:
            effectiveness = (
                self._onvif_effectiveness_provider()
                if self._onvif_effectiveness_provider is not None
                else {}
            )
        except Exception:
            effectiveness = {}
            LOGGER.exception(
                "ONVIF effectiveness lookup failed for %s",
                self.camera_id,
            )
        return watch, effectiveness

    def consider_route_watch(self, watch: Any) -> bool:
        """Replay recent accepted EMA evidence when route confirmation is late."""
        if self._stopping() or getattr(watch, "target_camera_id", "") != self.camera_id:
            return False
        eligible_at = float(getattr(watch, "eligible_at", 0.0))
        expires_at = float(getattr(watch, "expires_at", 0.0))
        with self.frame_lock:
            candidates = [
                item
                for item in self.recent_accepted_results
                if eligible_at <= item[0] <= expires_at
                and item[1].reason not in VISUAL_BACKUP_EXCLUDED_REASONS
            ]
            color_samples = [
                (captured_at, frame)
                for captured_at, frame in self.color_frames
                if eligible_at <= captured_at <= expires_at
            ]
        if self._ema_candidate_source is not None:
            try:
                durable_candidates = self._ema_candidate_source(
                    self.camera_id,
                    eligible_at,
                    expires_at,
                )
            except Exception:
                durable_candidates = []
                LOGGER.exception(
                    "could not load EMA route candidates for %s",
                    self.camera_id,
                )
            known_times = {captured_at for captured_at, _result in candidates}
            for candidate_at, payload in durable_candidates:
                if candidate_at in known_times or not isinstance(payload, dict):
                    continue
                try:
                    restored = MotionQualificationResult(
                        accepted=bool(payload.get("accepted")),
                        score=float(payload.get("score") or 0.0),
                        threshold=float(payload.get("threshold") or 0.0),
                        reason=str(payload.get("reason") or "qualified"),
                        frame_count=int(payload.get("frame_count") or 0),
                        features=(
                            dict(payload.get("features") or {})
                            if isinstance(payload.get("features"), dict)
                            else {}
                        ),
                        telemetry=(
                            dict(payload.get("telemetry") or {})
                            if isinstance(payload.get("telemetry"), dict)
                            else {}
                        ),
                    )
                except (TypeError, ValueError):
                    continue
                if (
                    restored.accepted
                    and restored.reason not in VISUAL_BACKUP_EXCLUDED_REASONS
                ):
                    candidates.append((float(candidate_at), restored))
        if not candidates:
            self.state.increment_stat("route_watch_without_recent_ema", 1)
            return False
        captured_at, result = max(
            candidates,
            key=lambda item: (float(item[1].score), item[0]),
        )
        return self.consider_visual_backup(
            result,
            color_samples,
            captured_at,
            trigger_mode="camera_rescue",
            replay_watch=watch,
        )

    def capture_debug(self, captured_at: float) -> None:
        samples = self.samples()
        frames = [frame for _timestamp, frame in samples]
        if len(frames) < 2:
            return
        self.debug_store.mark_attempt()
        _mode, sensitivity, _frame_width = self.qualification.settings()
        try:
            self.qualification.run_pipeline(
                frames,
                sensitivity,
                captured_at,
                [timestamp for timestamp, _frame in samples],
                isolated=True,
                capture_debug=True,
            )
        except Exception as error:
            LOGGER.warning(
                "motion debug capture failed for %s: %s",
                self.camera_id,
                error,
            )
            self.debug_store.note_error(error)

    def _record_continuous_stats(self, result: MotionQualificationResult) -> None:
        self.state.increment_stat("continuous_frames", 1)
        self.state.increment_stat("continuous_candidates", int(result.accepted))
        illumination_available = bool(
            result.features.get("illumination_evidence_available")
        )
        illumination_candidate = bool(result.features.get("illumination_would_reject"))
        self.state.increment_stat("illumination_evaluations", int(illumination_available))
        self.state.increment_stat("illumination_candidates", int(illumination_candidate))
        self.state.increment_stat(
            "illumination_filtered",
            int(
                illumination_candidate
                and self.qualification.illumination_filter_enabled()
                and not result.accepted
            ),
        )

    def _enqueue_trigger(self, trigger: MotionTrigger) -> bool:
        return self.events.enqueue(
            trigger,
            evict_oldest=False,
            on_trigger=lambda name: self.state.increment_stat(name, 1),
            on_drop=lambda name: self.state.increment_stat(name, 1),
        )

    def _enqueue_replacement_camera_notice(self, decision: EpisodeDecision) -> bool:
        """Admit a retained camera notice after a merged EMA request aborts."""
        if decision.reason not in {
            EpisodeDecisionReason.REQUEST_RESERVED,
            EpisodeDecisionReason.FOLLOWUP_RESERVED,
        }:
            return False
        intent = decision.intent
        if intent is None:
            return False
        # A retained camera notice wins; otherwise replay confirmed speech.
        notice = intent.camera_notice or intent.speech_notice
        if notice is None:
            return False
        admitted = False
        try:
            admitted = self._enqueue_trigger(MotionTrigger(
                topic=notice.topic,
                message=notice.message,
                event_at=datetime.fromtimestamp(notice.event_at, timezone.utc),
                received_at=time.time(),
                episode_id=intent.episode_id,
                detection_intent_id=intent.intent_id,
                lifecycle_generation=intent.generation,
            ))
            return admitted
        finally:
            self.events.episode_controller.acknowledge_admission(
                intent.intent_id,
                admitted=admitted,
                occurred_monotonic=time.monotonic(),
            )

    def record_visual_backup_readiness_audit(
        self,
        result: MotionQualificationResult,
        captured_at: float,
    ) -> None:
        event_at = datetime.fromtimestamp(captured_at, timezone.utc)
        try:
            self.audit_recorder.record_audit(
                snapshot_path=self.media.sample_rejected_motion(event_at, result),
                event_at=event_at,
                mode="camera_rescue",
                sensitivity=self.qualification.settings()[1],
                score=result.score,
                threshold=result.threshold,
                reason="startup_not_ready",
                object_detected=None,
                trigger_count=0,
                features={
                    **audit_features(result),
                    "visual_backup_scene_ready": False,
                    "visual_backup_warmup_seconds": (
                        self.config.visual_backup_warmup_seconds
                    ),
                },
                category="visual_backup",
            )
        except Exception:
            LOGGER.exception(
                "failed to record visual backup readiness audit for %s",
                self.camera_id,
            )

    def _observe_visual_backup_nonpromotion(
        self,
        result: MotionQualificationResult,
        required_score: float,
        samples: list[tuple[float, np.ndarray]],
        captured_at: float,
        settings: dict[str, float | int],
    ) -> None:
        """Accumulate only credible motion that specifically missed the score gate."""
        if result.score >= required_score or not samples:
            self._flush_visual_backup_nonpromotion(settings)
            return
        frame = samples[-1][1]
        expected_interval = 1.0 / max(
            0.5,
            min(self.config.sample_fps, self.config.camera_mode_background_fps),
        )
        episode = self._visual_nonpromotion_episode
        if (
            episode is not None
            and captured_at - episode.last_seen_at > expected_interval * 2.5
        ):
            self._flush_visual_backup_nonpromotion(settings)
            episode = None
        if episode is None:
            self._visual_nonpromotion_episode = _VisualBackupNonpromotionEpisode(
                started_at=captured_at,
                last_seen_at=captured_at,
                observation_count=1,
                peak_at=captured_at,
                peak_result=result,
                peak_required_score=required_score,
                peak_frame=frame,
            )
            return
        episode.last_seen_at = captured_at
        episode.observation_count += 1
        if result.score > episode.peak_result.score:
            episode.peak_at = captured_at
            episode.peak_result = result
            episode.peak_required_score = required_score
            episode.peak_frame = frame

    def _discard_visual_backup_nonpromotion(self) -> None:
        self._visual_nonpromotion_episode = None

    def _flush_visual_backup_nonpromotion(
        self,
        settings: dict[str, float | int],
    ) -> None:
        episode = self._visual_nonpromotion_episode
        self._visual_nonpromotion_episode = None
        if episode is None:
            return
        minimum_observations = max(2, int(settings["minimum_consecutive"]))
        if episode.observation_count < minimum_observations:
            return
        event_at = datetime.fromtimestamp(episode.peak_at, timezone.utc)
        try:
            snapshot_path = self.media.sample_rejected_motion_frame(
                event_at,
                episode.peak_result,
                episode.peak_frame,
            )
            self.audit_recorder.record_audit(
                snapshot_path=snapshot_path,
                event_at=event_at,
                mode="camera_rescue",
                sensitivity=self.qualification.settings()[1],
                score=episode.peak_result.score,
                threshold=episode.peak_result.threshold,
                reason="visual_backup_below_threshold",
                object_detected=None,
                trigger_count=0,
                features={
                    **audit_features(episode.peak_result),
                    "visual_backup_scene_ready": True,
                    "visual_backup_required_score": round(
                        episode.peak_required_score,
                        4,
                    ),
                    "visual_backup_episode_started_at": datetime.fromtimestamp(
                        episode.started_at,
                        timezone.utc,
                    ).isoformat(),
                    "visual_backup_episode_ended_at": datetime.fromtimestamp(
                        episode.last_seen_at,
                        timezone.utc,
                    ).isoformat(),
                    "visual_backup_episode_duration_seconds": round(
                        max(0.0, episode.last_seen_at - episode.started_at),
                        3,
                    ),
                    "visual_backup_credible_frames": episode.observation_count,
                    "visual_backup_peak_at": event_at.isoformat(),
                    "visual_backup_camera_notice_received": False,
                },
                category="visual_backup",
            )
        except Exception:
            LOGGER.exception(
                "failed to record visual backup non-promotion audit for %s",
                self.camera_id,
            )

    def _publish_motion(self, event_at: datetime, source: str) -> None:
        timestamp = event_at.isoformat()
        self.state.set_last_motion_at(timestamp)
        self.state.publish_event(
            "motion",
            MotionObserved(
                camera_id=self.camera_id,
                timestamp=timestamp,
                source=source,
            ).to_payload(),
        )

    def _stopping(self) -> bool:
        return bool(
            self._stop_requested.is_set()
            or (self._stop_event is not None and self._stop_event.is_set())
        )
