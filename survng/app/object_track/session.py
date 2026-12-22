from __future__ import annotations

from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import inspect
import logging
import threading
import time
import uuid
from types import SimpleNamespace
from typing import Any, Callable

import numpy as np

from ..config import CameraConfig, ObjectTrackingConfig
from ..detector import detection_failure
from ..domain_events import TrackingCompleted
from ..evidence_work import EvidenceWorkPreempted, cancellable_inference_wait, check_evidence_cancellation
from ..motion_pipeline.scene_evidence import scene_observation
from ..perf_samples import tracking_writer_ms
from ..scene_activity_evidence import prepare_activity_image, scene_sample_records
from ..object_activity import (
    ObjectActivityAttributor,
    annotate_box_history_motion,
    apply_stationary_alert,
)
from ..scene_zone_admission import (
    effective_activity_attribution,
    effective_stationary_presence,
    effective_stationary_person_suppression,
    establishment_zone_policy,
)
from ..security import redact_secret_text
from ..video_frames import DecodedVideoFrame, VideoFrameReference
from ..visual_quality import image_quality
from ..zones import apply_depth_zone_filters, apply_detection_zones
from .evidence import TrackedEvidenceCollector, save_tracked_evidence
from .geometry import (
    _box,
    _confidence,
    _detect_tracking_objects,
    _encode_appearance,
    _encoder_supports_label,
    _inference_deferred,
    _iou,
    _rescale_detection_boxes,
)
from .registry import ObjectTrackerRegistry, build_builtin_object_tracker_registry
from .types import (
    AppearanceEncoder,
    Box,
    ObjectTrackerBackend,
    AppearanceIndexWriter,
    CatchupFrameProvider,
    FrameProvider,
    FrameSample,
    ObjectDetectorBackend,
    TrackingCoverFrameProvider,
    TrackingCoverPromoter,
    TrackingEvidenceCapacity,
    TrackingEvidenceWriter,
    TrackingPublisher,
    TrackingSnapshotWriter,
    TrackingUpdate,
    TrackingFrameBatch,
)

LOGGER = logging.getLogger("survng.app.object_tracking")
TRACKING_STOP_TIMEOUT_SECONDS = 18.0
# How long catch-up waits at one cursor for media to be written: a segment
# still open, plus finalization. Live tracking follows the main stream only,
# so the seconds before its first main frame lie in such a segment too.
TRACKING_CATCHUP_SETTLE_SECONDS = 15.0
TRACKING_CATCHUP_RETRY_SECONDS = 0.25
# Routine progress commits re-project the whole event under the shared store
# lock. Space them by a multiple of their measured cost, bounded, so a long
# busy event cannot monopolize the store. Track transitions still persist.
# Commits of 1-2 seconds were measured on busy events; a 5 second bound let
# those hold the store a quarter of the time.
TRACKING_PERSIST_COST_MULTIPLIER = 10.0
TRACKING_PERSIST_MAX_INTERVAL_SECONDS = 15.0
# Sightings touch more indexes than empty samples. Flush crowded scenes
# earlier, keeping a complete frame with its cursor even at the boundary.
RECORDED_CHECKPOINT_SAMPLES = 24
RECORDED_CHECKPOINT_SIGHTINGS = 12
RECORDED_CHECKPOINT_ITEMS = 30
# Leave half of the 250 ms target for contention and WAL checkpoints.
COSTLY_SAVE_MS = 125
# A batch can grow this large while a slow disk rests between saves. Larger
# batches rest longer, but each save then holds up the other cameras for longer.
RECORDED_CHECKPOINT_MAXIMUM_ITEMS = 40
# Small open-segment handoff gaps are expected; escalate only when large
# or repeated, or when catch-up itself fails (exception path below).
COVERAGE_GAP_WARNING_SECONDS = 10.0


def _adaptive_tracking_fps(
    config: ObjectTrackingConfig,
    tracked_objects: list[dict[str, Any]],
    summaries: list[dict[str, Any]],
    *,
    important_transition: bool,
    stable_frames: int,
) -> tuple[float, int]:
    person_tracks = sum(
        1
        for item in tracked_objects
        if str(item.get("label") or "").strip().lower() == "person"
        and item.get("track_state") == "confirmed"
    )
    overlapping_people = person_tracks >= config.ambiguity_min_person_tracks
    uncertain = (
        important_transition
        or not tracked_objects
        or overlapping_people
        or any(
            item.get("track_state") != "confirmed"
            for item in tracked_objects
        )
        or any(item.get("state") != "confirmed" for item in summaries)
    )
    next_stable_frames = 0 if uncertain else stable_frames + 1
    if (
        config.adaptive_sampling_enabled
        and next_stable_frames >= config.adaptive_stable_frames
    ):
        return config.stable_sample_fps, next_stable_frames
    return config.sample_fps, next_stable_frames


def _cover_replaces_baseline(
    *,
    baseline_fully_framed: bool,
    baseline_area: float,
    baseline_pixels: float,
    candidate_area: float,
    candidate_pixels: float,
    candidate_clearance: float,
) -> bool:
    """Decide whether a tracked frame is a better picture than the current cover.

    A subject cut off by the frame can be replaced by a later fully framed view
    with more subject pixels. A subject already fully in frame must occupy
    substantially more of the picture.
    """
    if candidate_clearance < 0.01:
        return False
    if baseline_fully_framed:
        return candidate_area >= max(baseline_area * 1.5, baseline_area + 0.0025)
    return candidate_pixels > baseline_pixels


@dataclass
class _RecordedCheckpoint:
    """Choose a sighting limit independently for each recorded tracking run."""

    sighting_limit: int = 8
    cheap_batches: int = 0

    @contextmanager
    def measure(self, sightings: int) -> Iterator[None]:
        # Empty progress saves and small transition batches tell us little
        # about the cost of a full batch. Don't add writes in response to them.
        if sightings < 6:
            yield
            return
        token = tracking_writer_ms.set(0.0)
        try:
            yield
            held = tracking_writer_ms.get()
        finally:
            tracking_writer_ms.reset(token)

        # Cut by a quarter on a costly save. Recover only after several cheap
        # full saves so one fast commit doesn't undo the previous reduction.
        if not held:
            return
        if held >= COSTLY_SAVE_MS:
            self.sighting_limit = max(6, self.sighting_limit * 3 // 4)
            self.cheap_batches = 0
        elif sightings >= self.sighting_limit:
            self.cheap_batches = self.cheap_batches + 1 if held <= 80 else 0
            if self.cheap_batches == 4:
                self.sighting_limit = min(RECORDED_CHECKPOINT_SIGHTINGS, self.sighting_limit + 1)
                self.cheap_batches = 0


def _tracking_persistence_due(
    interval_seconds: float,
    last_persisted_at: float,
    now: float,
    *,
    important_transition: bool,
) -> bool:
    return (
        important_transition
        or interval_seconds == 0
        or now - last_persisted_at >= interval_seconds
    )


@dataclass(slots=True)
class _PendingCatchupBatch:
    """Session-owned decoded samples; never retains a provider iterator."""

    frames: deque[tuple[float, np.ndarray] | DecodedVideoFrame]
    end_epoch: float
    covered_through: float
    interruption: str | None
    empty_prefix: bool
    resume_epoch: float | None = None
    pending_from: float | None = None

    def unread_sample_before(self, epoch: float, cursor: float, step: float) -> bool:
        """Could an unindexed recording still supply a full sample before this point?"""
        if self.pending_from is None:
            return False
        missing_from = max(cursor + step, self.pending_from)
        return epoch >= missing_from + step - 1e-6


@dataclass(frozen=True, slots=True)
class _TrackingCoverCandidate:
    captured_at: float
    tracked_objects: tuple[dict[str, Any], ...]
    primary_track_id: int
    subject_area_ratio: float
    edge_clearance_ratio: float
    quality_score: float
    detection_confidence: float
    fully_framed: bool
    frame_reference: VideoFrameReference | None = None

    @property
    def score(self) -> tuple[int, float, float, float, float]:
        return (
            int(self.fully_framed),
            self.subject_area_ratio,
            self.quality_score,
            self.detection_confidence,
            self.captured_at,
        )

class ObjectTrackingSession:
    def __init__(
        self,
        camera: CameraConfig,
        config: ObjectTrackingConfig,
        detector: ObjectDetectorBackend,
        frame_provider: FrameProvider,
        update_event: TrackingUpdate,
        publisher: TrackingPublisher | None,
        limiter: threading.BoundedSemaphore,
        tracker_registry: ObjectTrackerRegistry | None = None,
        appearance_encoder: AppearanceEncoder | None = None,
        appearance_indexer: AppearanceIndexWriter | None = None,
        catchup_frame_provider: CatchupFrameProvider | None = None,
        cover_frame_provider: TrackingCoverFrameProvider | None = None,
        snapshot_writer: TrackingSnapshotWriter | None = None,
        cover_promoter: TrackingCoverPromoter | None = None,
        cover_revision_provider: Callable[[int], int | None] | None = None,
        window_provider: Callable[[int, datetime], tuple[float, float]] | None = None,
        evidence_capacity: TrackingEvidenceCapacity | None = None,
        evidence_writer: TrackingEvidenceWriter | None = None,
        activity_attributor: ObjectActivityAttributor | None = None,
    ) -> None:
        self.camera = camera
        self.config = config
        self.activity_attributor = activity_attributor
        self.detector = detector
        self.frame_provider = frame_provider
        self.update_event = update_event
        self.publisher = publisher
        self.limiter = limiter
        self.tracker_registry = tracker_registry or build_builtin_object_tracker_registry()
        self.appearance_encoder = appearance_encoder
        self.appearance_indexer = appearance_indexer
        self.catchup_frame_provider = catchup_frame_provider
        # Keep existing four-argument integrations working. Native providers
        # accept the separate cursor so no capture boundary falls between reads.
        self._catchup_accepts_cursor = False
        if catchup_frame_provider is not None:
            try:
                inspect.signature(catchup_frame_provider).bind(0.0, 1.0, 1.0, 1, after_epoch=0.0)
            except (TypeError, ValueError):
                pass  # Legacy provider, or a callable without an inspectable signature.
            else:
                self._catchup_accepts_cursor = True
        self.cover_frame_provider = cover_frame_provider
        self.snapshot_writer = snapshot_writer
        self.cover_promoter = cover_promoter
        self.cover_revision_provider = cover_revision_provider
        self.window_provider = window_provider
        self.evidence_capacity = evidence_capacity
        self.evidence_writer = evidence_writer
        self._evidence = TrackedEvidenceCollector()
        self._evidence_known_frames: list[dict[str, Any]] = []
        self._evidence_status: dict[str, Any] | None = None
        self._lock = threading.RLock()
        self._transition_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._event_id: int | None = None
        self._pending_start: tuple[
            int, datetime, list[dict[str, Any]], np.ndarray | None
        ] | None = None
        self._deadline = 0.0
        self._accepting = False
        self._recorded_only = False
        self._status: dict[str, Any] = self._idle_status()
        self._status["enabled"] = config.enabled
        self._reid_recovery_base = 0
        self._reid_recovery_base_by_label: dict[str, int] = {}
        self._reid_avoided_base = 0
        self._reid_avoided_base_by_label: dict[str, int] = {}
        self._reid_attempt_base = 0
        self._reid_attempt_base_by_reason: dict[str, int] = {}
        self._last_analyzed_epoch: float | None = None
        self._frame_width = 0
        self._frame_height = 0
        self._catchup_frames_processed = 0
        self._persist_interval_floor = 0.0
        self._recorded_window: tuple[float, float] | None = None
        self._analyzed_from: float | None = None
        self._seed_assignments: list[dict[str, Any]] = []
        self._processing_started_at = 0.0
        self._processing_metrics: dict[str, int | float] = {}
        self._scene_coverage_gaps = []
        self._scene_boundary_epoch = None
        self._coverage_gap_count = 0
        self._maximum_coverage_gap_seconds = 0.0
        self._coverage_interruption: str | None = None
        self._completion_reason = ""
        self._effective_sample_fps = config.sample_fps
        self._cover_baseline: _TrackingCoverCandidate | None = None
        self._cover_candidate: _TrackingCoverCandidate | None = None
        self._cover_promotion: dict[str, Any] | None = None
        self._pending_scene_observations: list[dict[str, Any]] = []
        self._pending_scene_samples: dict[str, dict[str, Any]] = {}
        self._activity_previous_sample = None
        self._scene_analysis_job: dict[str, Any] | None = None
        self._scene_run_key = uuid.uuid4().hex
        self._archived_replay_tracks: list[dict[str, Any]] = []
        self._carried_replay_tracks: list[dict[str, Any]] = []
        self._resumed_scene_run = False
        self._replay_run_index = 0

    @staticmethod
    def _idle_status() -> dict[str, Any]:
        return {
            "enabled": False,
            "active": False,
            "event_id": None,
            "track_count": 0,
            "confirmed_tracks": 0,
            "frames_processed": 0,
            "effective_sample_fps": 0.0,
            "catchup_frames_processed": 0,
            "coverage_gap_count": 0,
            "maximum_coverage_gap_seconds": 0.0,
            "coverage_incomplete": False,
            "completion_reason": "",
            "coverage_interruption": None,
            "coverage_interruption_counts": {},
            "last_error": "",
            "reid_failures": 0,
            "reid_attempts": 0,
            "reid_successes": 0,
            "reid_inference_ms": 0.0,
            "reid_average_ms": 0.0,
            "reid_attempts_by_label": {},
            "reid_attempts_by_reason": {},
            "reid_recoveries": 0,
            "reid_recoveries_by_label": {},
            "reid_avoided_geometry_matches": 0,
            "reid_avoided_by_label": {},
            "last_reid_error": "",
            "appearance_vectors_indexed": 0,
            "appearance_index_error": "",
            "capacity_requests": 0,
            "capacity_waits": 0,
            "capacity_timeouts": 0,
            "capacity_wait_seconds_total": 0.0,
            "capacity_wait_seconds_max": 0.0,
            "capacity_wait_seconds_last": 0.0,
            "cover_promoted": False,
            "cover_promotion_attempted": False,
            "cover_promotion_result": "",
            "cover_verification_inference_ms": 0.0,
        }

    def _enrich_tracking_depth(
        self,
        frame: np.ndarray,
        objects: list[dict[str, Any]],
        *,
        frame_offset_s: float,
    ) -> list[dict[str, Any]]:
        """Sample depth for every accepted tracking frame when available.

        The isolated depth supervisor sheds overlapping optional work, so a
        busy device returns the unmodified detections instead of accumulating
        stale tracking samples.
        """
        if not objects or not getattr(
            getattr(self.detector.config, "depth", None),
            "enabled",
            False,
        ):
            return objects
        estimate_depth = getattr(
            self.detector,
            "estimate_depth_for_objects",
            None,
        )
        if not callable(estimate_depth):
            return objects
        enriched, _depth_metadata = estimate_depth(
            frame,
            objects,
            frame_offset_s=frame_offset_s,
        )
        apply_depth_zone_filters(self.camera, enriched)
        return enriched

    def _commit_tracking(self, event_id, payload, tracked_objects):
        """Attach the current zone snapshot when this event does not have one.

        Tracking must not prolong an episode with ignore-only activity. The
        store keeps a snapshot already recorded for the event, so this does not
        replace the zones under which that incident was established.
        """
        require = self.camera.require_incident_zone
        if require is None:
            require = bool(getattr(getattr(self.detector, "config", None), "require_incident_zone", True))
        stamped = dict(payload)
        detector_config = getattr(self.detector, "config", None)
        stamped["establishment_zone_policy"] = establishment_zone_policy(
            self.camera,
            require_incident_zone=bool(require),
            confidence_threshold=getattr(detector_config, "confidence_threshold", None),
            class_confidence_thresholds=getattr(detector_config, "event_class_confidence_thresholds", None),
            detector_config=detector_config,
        )
        return self.update_event(event_id, stamped, tracked_objects)

    def start(
        self,
        event_id: int,
        event_at: datetime,
        initial_objects: list[dict[str, Any]],
        initial_frame: np.ndarray | None = None,
        *, recorded_window: tuple[float, float] | None = None,
        resume_after: float | None = None,
        scene_analysis_job: dict[str, Any] | None = None,
        scene_track_resume: dict[str, Any] | None = None,
    ) -> bool:
        with self._transition_lock:
            return self._start_session(
                event_id, event_at, initial_objects, initial_frame,
                recorded_window=recorded_window, resume_after=resume_after,
                scene_analysis_job=scene_analysis_job,
                scene_track_resume=scene_track_resume,
            )

    def _start_session(
        self,
        event_id: int,
        event_at: datetime,
        initial_objects: list[dict[str, Any]],
        initial_frame: np.ndarray | None,
        *, recorded_window: tuple[float, float] | None = None,
        resume_after: float | None = None,
        scene_analysis_job: dict[str, Any] | None = None,
        scene_track_resume: dict[str, Any] | None = None,
    ) -> bool:
        initial_objects = [
            item
            for item in initial_objects
            if self.config.tracks_label(item.get("label"))
        ]
        if not self.config.enabled or (recorded_window is None and not any(
            item.get("label")
            for item in initial_objects
        )):
            return False
        with self._lock:
            if not self._accepting or (self._recorded_only and recorded_window is None):
                return False
            if self._thread is not None and self._thread.is_alive():
                if recorded_window is not None:
                    return False
                if self._event_id == event_id:
                    self._deadline = max(self._deadline, time.monotonic() + self.config.max_session_seconds)
                    return True
                self._stop.set()
                # A blocked detector/catch-up read can take longer than the
                # handoff caller may wait.  Preserve only the newest incident;
                # the retiring worker starts it after its own cleanup.
                self._pending_start = (
                    event_id,
                    event_at,
                    [dict(item) for item in initial_objects],
                    initial_frame.copy() if initial_frame is not None else None,
                )
                LOGGER.info(
                    "object tracking for %s is stopping; queued latest event %d",
                    self.camera.id,
                    event_id,
                )
                return True
        with self._lock:
            if not self._accepting or (self._recorded_only and recorded_window is None):
                return False
            self._stop = threading.Event()
            self._event_id = event_id
            self._deadline = time.monotonic() + self.config.max_session_seconds
            self._reid_recovery_base = int(self._status.get("reid_recoveries") or 0)
            self._reid_recovery_base_by_label = dict(
                self._status.get("reid_recoveries_by_label") or {}
            )
            self._reid_avoided_base = int(
                self._status.get("reid_avoided_geometry_matches") or 0
            )
            self._reid_avoided_base_by_label = dict(
                self._status.get("reid_avoided_by_label") or {}
            )
            self._reid_attempt_base = int(self._status.get("reid_attempts") or 0)
            self._reid_attempt_base_by_reason = dict(
                self._status.get("reid_attempts_by_reason") or {}
            )
            thread = threading.Thread(
                target=self._run,
                args=(
                    event_id,
                    event_at,
                    [dict(item) for item in initial_objects],
                    initial_frame.copy() if initial_frame is not None else None,
                    self._stop,
                    recorded_window,
                    resume_after,
                    scene_analysis_job,
                    scene_track_resume,
                ),
                name=f"object-tracking-{self.camera.id}",
                daemon=False,
            )
            self._thread = thread
            try:
                thread.start()
            except BaseException:
                self._thread = None
                self._event_id = None
                raise
            return True

    def set_accepting(self, accepting: bool, *, recorded_only: bool = False) -> None:
        """Admit incidents; ``recorded_only`` admits only recorded windows."""
        with self._lock:
            self._accepting = bool(accepting and self.config.enabled)
            self._recorded_only = bool(recorded_only and self._accepting)
            if not self._accepting or self._recorded_only:
                self._pending_start = None
        if not accepting:
            self.stop()

    def stop(self) -> bool:
        self.request_stop()
        return self.wait_stopped(TRACKING_STOP_TIMEOUT_SECONDS)

    def request_stop(self) -> None:
        """Stop accepting work and signal the session without joining it."""
        with self._lock:
            self._accepting = False
            self._pending_start = None
            self._stop.set()

    def wait_stopped(self, timeout: float) -> bool:
        """Wait up to ``timeout`` seconds for the signalled session to exit."""
        with self._lock:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, timeout))
            if thread.is_alive():
                LOGGER.error("object tracking worker did not stop for %s", self.camera.id)
        with self._lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None
                self._event_id = None
            return self._thread is None or not self._thread.is_alive()

    def running(self) -> bool:
        with self._lock:
            return bool(self._thread is not None and self._thread.is_alive())

    def status(self) -> dict[str, Any]:
        with self._lock:
            pending_event_id = (
                int(self._pending_start[0]) if self._pending_start is not None else None
            )
            return {
                **self._status,
                "accepting": self._accepting,
                "worker_running": bool(self._thread is not None and self._thread.is_alive()),
                # Distinct from active event_id: handoff returned True but the
                # successor has not started until the prior worker finishes.
                "pending_event_id": pending_event_id,
            }

    def _consider_cover_candidate(
        self,
        frame: np.ndarray,
        captured_at: float,
        tracked_objects: list[dict[str, Any]],
        primary_track_ids: set[int],
        frame_reference: VideoFrameReference | None = None,
    ) -> None:
        """Remember metadata for the best later view without retaining its frame."""
        if (
            frame is None
            or not frame.size
            or self._frame_width <= 0
            or self._frame_height <= 0
        ):
            return
        primary: list[tuple[dict[str, Any], Box, float]] = []
        frame_area = float(self._frame_width * self._frame_height)
        for item in tracked_objects:
            try:
                track_id = int(item.get("track_id"))
            except (TypeError, ValueError):
                continue
            box = _box(item.get("box"))
            if track_id not in primary_track_ids or box is None:
                continue
            area = max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1]) / frame_area
            primary.append((item, box, area))
        if not primary:
            return
        item, box, area = max(primary, key=lambda value: value[2])
        clearance = max(
            0.0,
            min(
                box[0] / self._frame_width,
                box[1] / self._frame_height,
                (self._frame_width - box[2]) / self._frame_width,
                (self._frame_height - box[3]) / self._frame_height,
            ),
        )
        source_height, source_width = frame.shape[:2]
        scale_x = source_width / self._frame_width
        scale_y = source_height / self._frame_height
        x1 = max(0, min(source_width, int(np.floor(box[0] * scale_x))))
        y1 = max(0, min(source_height, int(np.floor(box[1] * scale_y))))
        x2 = max(0, min(source_width, int(np.ceil(box[2] * scale_x))))
        y2 = max(0, min(source_height, int(np.ceil(box[3] * scale_y))))
        crop = frame[y1:y2, x1:x2]
        quality = image_quality(crop).score if crop.size else 0.0
        candidate = _TrackingCoverCandidate(
            captured_at=float(captured_at),
            tracked_objects=tuple(dict(value) for value in tracked_objects),
            primary_track_id=int(item["track_id"]),
            subject_area_ratio=float(area),
            edge_clearance_ratio=float(clearance),
            quality_score=float(quality),
            detection_confidence=_confidence(item),
            fully_framed=clearance >= 0.01,
            frame_reference=frame_reference,
        )
        if self._cover_baseline is None:
            self._cover_baseline = candidate
        elif frame_reference is None or not frame_reference.exact:
            return
        if self._cover_candidate is None or candidate.score > self._cover_candidate.score:
            self._cover_candidate = candidate

    def _note_cover_for_evidence(
        self,
        captured_at: float,
        objects: list[dict[str, Any]],
    ) -> None:
        """Remember a cover frame so evidence images do not repeat it."""
        if self._frame_width <= 0 or self._frame_height <= 0:
            return
        self._evidence_known_frames.append({
            "camera_id": self.camera.id,
            "captured_epoch": float(captured_at),
            "objects": [
                {
                    "box": item.get("box"),
                    "track_id": item.get("track_id"),
                    "detection_frame_width": self._frame_width,
                    "detection_frame_height": self._frame_height,
                }
                for item in objects
            ],
        })

    def _save_tracked_evidence(self, event_id: int, stop: threading.Event) -> None:
        """Retain a few distinct full-detail views from the completed session."""
        if (
            self.evidence_capacity is None
            or self.evidence_writer is None
            or self.cover_frame_provider is None
            or self.snapshot_writer is None
        ):
            return
        promoted = self._cover_candidate
        if promoted is not None and (self._cover_promotion or {}).get("cover_promoted"):
            self._note_cover_for_evidence(promoted.captured_at, list(promoted.tracked_objects))
        self._evidence_status = save_tracked_evidence(
            self._evidence.views(),
            event_id=event_id,
            camera_id=self.camera.id,
            capacity=self.evidence_capacity,
            writer=self.evidence_writer,
            frame_provider=self.cover_frame_provider,
            snapshot_writer=self.snapshot_writer,
            known_frames=self._evidence_known_frames,
            stopped=stop.is_set,
        )
        self._evidence.reset()

    def _promote_cover_candidate(self, event_id: int) -> None:
        """Verify and persist one materially better tracked cover."""
        baseline = self._cover_baseline
        candidate = self._cover_candidate
        if (
            baseline is None
            or candidate is None
            or candidate.frame_reference is None
            or not candidate.frame_reference.exact
            or self.cover_frame_provider is None
            or self.snapshot_writer is None
            or self.cover_promoter is None
            or candidate.captured_at < baseline.captured_at + 0.25
            or not _cover_replaces_baseline(
                baseline_fully_framed=baseline.fully_framed,
                baseline_area=baseline.subject_area_ratio,
                baseline_pixels=(
                    baseline.subject_area_ratio * self._frame_width * self._frame_height
                ),
                candidate_area=candidate.subject_area_ratio,
                candidate_pixels=(
                    candidate.subject_area_ratio * self._frame_width * self._frame_height
                ),
                candidate_clearance=candidate.edge_clearance_ratio,
            )
            or candidate.quality_score < max(0.12, baseline.quality_score * 0.55)
        ):
            return
        self._cover_promotion = {
            "cover_promoted": False,
            "cover_promotion_attempted": True,
            "cover_promotion_result": "decode_unavailable",
            "cover_source": "object_tracking",
        }
        expected_revision = (
            self.cover_revision_provider(event_id)
            if self.cover_revision_provider is not None else None
        )
        frame = self.cover_frame_provider(
            candidate.captured_at,
            self._frame_width,
            candidate.frame_reference,
        )
        if frame is None or not frame.size:
            return
        frame_height, frame_width = frame.shape[:2]
        expected_objects = [dict(item) for item in candidate.tracked_objects]
        for item in expected_objects:
            box = item.get("box")
            if isinstance(box, dict):
                item["box"] = dict(box)
        _rescale_detection_boxes(
            expected_objects,
            self._frame_width,
            self._frame_height,
            frame_width,
            frame_height,
        )
        inference_started = time.monotonic()
        try:
            with cancellable_inference_wait(self._stop.is_set):
                detected_objects = _detect_tracking_objects(
                    self.detector,
                    frame,
                    self.config.low_confidence_threshold,
                    enrichment=True,
                )
        except EvidenceWorkPreempted:
            if not self._stop.is_set():
                raise
            self._cover_promotion["cover_promotion_result"] = "cancelled"
            return
        except Exception as error:
            self._cover_promotion.update({
                "cover_promotion_result": "detector_error",
                "cover_verification_error": redact_secret_text(error)[:160],
                "cover_verification_inference_ms": round(
                    (time.monotonic() - inference_started) * 1000.0,
                    3,
                ),
            })
            LOGGER.warning(
                "tracked cover verification failed for %s event %d: %s",
                self.camera.id,
                event_id,
                redact_secret_text(error),
            )
            return
        inference_ms = round((time.monotonic() - inference_started) * 1000.0, 3)
        if _inference_deferred(detected_objects):
            self._cover_promotion.update({
                "cover_promotion_result": "inference_deferred",
                "cover_verification_inference_ms": inference_ms,
            })
            return
        failure = detection_failure(detected_objects)
        if failure:
            self._cover_promotion.update({
                "cover_promotion_result": "detector_unavailable",
                "cover_verification_error": failure[:160],
                "cover_verification_inference_ms": inference_ms,
            })
            return
        tracked_objects = self._associate_cover_detections(
            expected_objects,
            detected_objects,
            candidate.primary_track_id,
            frame_width,
            frame_height,
        )
        primary = next(
            (
                item
                for item in tracked_objects
                if int(item.get("track_id") or 0) == candidate.primary_track_id
            ),
            None,
        )
        primary_box = _box(primary.get("box")) if primary is not None else None
        if primary_box is None:
            self._cover_promotion.update({
                "cover_promotion_result": "primary_subject_not_verified",
                "cover_verification_inference_ms": inference_ms,
                "cover_verification_detection_count": len(detected_objects),
            })
            return
        final_area = (
            (primary_box[2] - primary_box[0])
            * (primary_box[3] - primary_box[1])
            / float(frame_width * frame_height)
        )
        final_clearance = max(
            0.0,
            min(
                primary_box[0] / frame_width,
                primary_box[1] / frame_height,
                (frame_width - primary_box[2]) / frame_width,
                (frame_height - primary_box[3]) / frame_height,
            ),
        )
        crop_x1 = max(0, min(frame_width, int(np.floor(primary_box[0]))))
        crop_y1 = max(0, min(frame_height, int(np.floor(primary_box[1]))))
        crop_x2 = max(0, min(frame_width, int(np.ceil(primary_box[2]))))
        crop_y2 = max(0, min(frame_height, int(np.ceil(primary_box[3]))))
        verified_crop = frame[crop_y1:crop_y2, crop_x1:crop_x2]
        final_quality = image_quality(verified_crop).score if verified_crop.size else 0.0
        final_pixels = (
            (primary_box[2] - primary_box[0]) * (primary_box[3] - primary_box[1])
        )
        if (
            not _cover_replaces_baseline(
                baseline_fully_framed=baseline.fully_framed,
                baseline_area=baseline.subject_area_ratio,
                baseline_pixels=(
                    baseline.subject_area_ratio * frame_width * frame_height
                ),
                candidate_area=final_area,
                candidate_pixels=final_pixels,
                candidate_clearance=final_clearance,
            )
            or final_quality < max(0.12, baseline.quality_score * 0.55)
        ):
            self._cover_promotion.update({
                "cover_promotion_result": "verified_frame_not_better",
                "cover_verification_inference_ms": inference_ms,
                "cover_verified_subject_area_ratio": round(final_area, 6),
                "cover_verified_edge_clearance_ratio": round(final_clearance, 6),
                "cover_verified_quality_score": round(final_quality, 6),
            })
            return
        snapshot_path = self.snapshot_writer(
            frame,
            datetime.fromtimestamp(candidate.captured_at, timezone.utc),
        )
        promoted = self.cover_promoter(
            event_id,
            snapshot_path=snapshot_path,
            captured_at=candidate.captured_at,
            frame_width=frame_width,
            frame_height=frame_height,
            tracked_objects=tracked_objects,
            cover_metrics={
                "snapshot_primary_subject": True,
                "snapshot_subject_area_ratio": round(final_area, 6),
                "snapshot_edge_clearance_ratio": round(final_clearance, 6),
                "snapshot_quality_score": round(final_quality, 6),
                "recorded_cover_requirement_satisfied": bool(
                    candidate.frame_reference.exact
                    and frame_width * frame_height > self._frame_width * self._frame_height
                ),
            },
            **({"expected_revision": expected_revision} if expected_revision is not None else {}),
            **({"scene_analysis_job": self._scene_analysis_job} if self._scene_analysis_job is not None else {}),
        )
        if promoted is None:
            self._cover_promotion.update({
                "cover_promotion_result": "event_unavailable",
                "cover_verification_inference_ms": inference_ms,
            })
            return
        self._cover_promotion = {
            "cover_promoted": True,
            "cover_promotion_attempted": True,
            "cover_promotion_result": "promoted",
            "cover_source": "object_tracking",
            "cover_captured_at": datetime.fromtimestamp(
                candidate.captured_at,
                timezone.utc,
            ).isoformat(),
            "cover_primary_track_id": candidate.primary_track_id,
            "cover_subject_area_ratio": round(final_area, 6),
            "cover_previous_subject_area_ratio": round(
                baseline.subject_area_ratio,
                6,
            ),
            "cover_verification_inference_ms": inference_ms,
            "cover_verification_detection_count": len(detected_objects),
            "cover_verified_quality_score": round(final_quality, 6),
            "cover_frame_timestamp_source": "source_pts",
            "cover_frame_pts": candidate.frame_reference.pts,
            "cover_frame_time_base": (
                f"{candidate.frame_reference.time_base_num}/"
                f"{candidate.frame_reference.time_base_den}"
            ),
        }

    @staticmethod
    def _associate_cover_detections(
        expected_objects: list[dict[str, Any]],
        detected_objects: list[dict[str, Any]],
        primary_track_id: int,
        frame_width: int,
        frame_height: int,
    ) -> list[dict[str, Any]]:
        """Associate detections from the saved pixels with nominated tracks."""
        usable = [
            item
            for item in detected_objects
            if isinstance(item, dict)
            and item.get("label")
            and _box(item.get("box")) is not None
        ]
        used: set[int] = set()
        verified: list[dict[str, Any]] = []
        diagonal = max(1.0, float(np.hypot(frame_width, frame_height)))
        ordered = sorted(
            expected_objects,
            key=lambda item: int(int(item.get("track_id") or 0) == primary_track_id),
            reverse=True,
        )
        for expected in ordered:
            expected_box = _box(expected.get("box"))
            if expected_box is None:
                continue
            expected_center = (
                (expected_box[0] + expected_box[2]) / 2.0,
                (expected_box[1] + expected_box[3]) / 2.0,
            )
            expected_diagonal_ratio = float(np.hypot(
                expected_box[2] - expected_box[0],
                expected_box[3] - expected_box[1],
            )) / diagonal
            distance_limit = max(0.04, min(0.12, expected_diagonal_ratio * 0.75))
            matches: list[tuple[float, float, int, dict[str, Any]]] = []
            for index, detected in enumerate(usable):
                if index in used or str(detected.get("label")) != str(expected.get("label")):
                    continue
                detected_box = _box(detected.get("box"))
                if detected_box is None:
                    continue
                overlap = _iou(expected_box, detected_box)
                detected_center = (
                    (detected_box[0] + detected_box[2]) / 2.0,
                    (detected_box[1] + detected_box[3]) / 2.0,
                )
                distance = float(np.hypot(
                    expected_center[0] - detected_center[0],
                    expected_center[1] - detected_center[1],
                )) / diagonal
                if overlap < 0.05 and distance > distance_limit:
                    continue
                score = (
                    2.0 * overlap
                    + max(0.0, 1.0 - distance / distance_limit)
                    + 0.1 * _confidence(detected)
                )
                matches.append((score, overlap, index, detected))
            matches.sort(key=lambda item: item[0], reverse=True)
            if not matches:
                continue
            if (
                len(matches) > 1
                and matches[0][1] < 0.25
                and matches[0][0] - matches[1][0] < 0.15
            ):
                continue
            _score, _overlap, index, detected = matches[0]
            used.add(index)
            verified.append({
                **expected,
                "box": dict(detected["box"]),
                "confidence": float(detected.get("confidence") or 0.0),
                "cover_verification_confidence": float(
                    detected.get("confidence") or 0.0
                ),
            })
        return verified

    def _run(
        self,
        event_id: int,
        event_at: datetime,
        initial_objects: list[dict[str, Any]],
        initial_frame: np.ndarray | None,
        stop: threading.Event,
        requested_window: tuple[float, float] | None = None,
        resume_after: float | None = None,
        scene_analysis_job: dict[str, Any] | None = None,
        scene_track_resume: dict[str, Any] | None = None,
    ) -> None:
        self._scene_analysis_job = scene_analysis_job
        self._scene_run_key = uuid.uuid4().hex
        wait_started = time.monotonic()
        acquired = self.limiter.acquire(blocking=False)
        if not acquired and self.config.capacity_wait_seconds > 0:
            wait_deadline = wait_started + self.config.capacity_wait_seconds
            while not acquired and not stop.is_set():
                remaining = wait_deadline - time.monotonic()
                if remaining <= 0:
                    break
                acquired = self.limiter.acquire(timeout=min(0.1, remaining))
        capacity_wait_seconds = max(0.0, time.monotonic() - wait_started)
        with self._lock:
            requests = int(self._status.get("capacity_requests") or 0) + 1
            waits = int(self._status.get("capacity_waits") or 0)
            timeouts = int(self._status.get("capacity_timeouts") or 0)
            wait_total = float(self._status.get("capacity_wait_seconds_total") or 0.0)
            wait_max = float(self._status.get("capacity_wait_seconds_max") or 0.0)
            if capacity_wait_seconds >= 0.01:
                waits += 1
                wait_total += capacity_wait_seconds
                wait_max = max(wait_max, capacity_wait_seconds)
            if not acquired and not stop.is_set():
                timeouts += 1
            self._status = {
                **self._status,
                "capacity_requests": requests,
                "capacity_waits": waits,
                "capacity_timeouts": timeouts,
                "capacity_wait_seconds_total": round(wait_total, 3),
                "capacity_wait_seconds_max": round(wait_max, 3),
                "capacity_wait_seconds_last": round(capacity_wait_seconds, 3),
            }
        if stop.is_set() and not acquired:
            # Still drain a queued replacement; capacity-wait exits never reach
            # the acquired-path finally that normally starts _pending_start.
            self._finish_worker_and_start_pending(release_limiter=False)
            return
        if not acquired:
            skipped = {
                "implementation": self.config.implementation,
                "state": "skipped_capacity",
                "sample_fps": self.config.sample_fps,
                "effective_sample_fps": self.config.sample_fps,
                "lost_timeout_seconds": self.config.lost_timeout_seconds,
                "frames_processed": 0,
                "catchup_frames_processed": 0,
                "capacity_wait_seconds": round(capacity_wait_seconds, 3),
                "capacity_wait_limit_seconds": self.config.capacity_wait_seconds,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "tracks": [],
                "coverage_incomplete": True,
                "coverage_interruption": "tracking_capacity",
                "scene_analysis_job": self._scene_analysis_job,
            }
            try:
                self._commit_tracking(event_id, skipped, None)
            except Exception as exc:
                self._set_status(last_error=str(exc))
                LOGGER.exception(
                    "failed to persist capacity status for %s event %d",
                    self.camera.id,
                    event_id,
                )
            self._set_status(enabled=True, active=False, event_id=event_id, last_error="tracking capacity is busy")
            self._publish_safely(event_id, skipped)
            LOGGER.info(
                "object tracking skipped for %s event %d: capacity busy after %.3fs",
                self.camera.id,
                event_id,
                capacity_wait_seconds,
            )
            self._finish_worker_and_start_pending(release_limiter=False)
            return
        tracker: ObjectTrackerBackend | None = None
        frames_processed = 0
        try:
            self._recorded_window = requested_window
            self._pending_scene_observations = []
            self._pending_scene_samples = {}
            self._activity_previous_sample = None
            self._analyzed_from = None
            self._seed_assignments = []
            if requested_window is None and self.window_provider is not None and self.catchup_frame_provider is not None and initial_frame is not None:
                requested_start, requested_end = self.window_provider(event_id, event_at)
                if not (np.isfinite(requested_start) and np.isfinite(requested_end)
                        and requested_start <= event_at.timestamp() <= requested_end
                        and requested_start < requested_end):
                    raise ValueError("invalid recorded tracking window")
                self._recorded_window = (requested_start, requested_end)
            with self._lock:
                # Capacity waiting must not consume the useful tracking window.
                self._deadline = max(
                    self._deadline,
                    time.monotonic() + (self.config.recorded_processing_budget_seconds
                                        if self._recorded_window else self.config.max_session_seconds),
                )
            self._processing_started_at = time.monotonic()
            self._processing_metrics = {
                "decode_batches": 0,
                "frames_buffered": 0,
                "recorded_frame_retries": 0,
                "inference_deferrals": 0,
                "decode_ms": 0.0,
                "detection_ms": 0.0,
                "tracker_update_ms": 0.0,
            }
            self._last_analyzed_epoch = None
            self._frame_width = 0
            self._frame_height = 0
            self._catchup_frames_processed = 0
            self._persist_interval_floor = 0.0
            self._scene_coverage_gaps = []
            self._archived_replay_tracks = []
            self._carried_replay_tracks = []
            self._resumed_scene_run = False
            self._replay_run_index = 0
            self._scene_boundary_epoch = (self._scene_analysis_job or {}).get("association_after_epoch")
            self._coverage_gap_count = 0
            self._maximum_coverage_gap_seconds = 0.0
            self._coverage_interruption = None
            self._completion_reason = ""
            self._effective_sample_fps = self.config.sample_fps
            self._cover_baseline = None
            self._cover_candidate = None
            self._cover_promotion = None
            self._evidence.reset()
            self._evidence_known_frames = []
            self._evidence_status = None
            self._set_status(
                cover_promoted=False,
                cover_promotion_attempted=False,
                cover_promotion_result="",
                cover_verification_inference_ms=0.0,
            )
            tracker = self.tracker_registry.create(
                self.config.implementation,
                self.config,
                self.config.confirmation_confidence_threshold,
            )
            if initial_frame is not None:
                self._frame_height = int(initial_frame.shape[0])
                self._frame_width = int(initial_frame.shape[1])
                self._annotate_appearances(
                    initial_frame,
                    initial_objects,
                    lazy=self.config.implementation in {
                        "survng_hybrid",
                        "survng_sparse_identity",
                    },
                )
            # Preserve the actual selected recording sample time. Consensus may
            # choose a frame up to one second on either side of the event.
            seed_offsets = []
            for detected in initial_objects:
                try:
                    offset = float(detected.get("temporal_sample_offset_seconds"))
                except (TypeError, ValueError):
                    continue
                if np.isfinite(offset):
                    seed_offsets.append(offset)
            seed_epoch = event_at.timestamp() + (
                float(np.median(seed_offsets)) if seed_offsets else 0.0
            )
            if self._recorded_window and requested_window is None:
                self._recorded_window = (
                    min(self._recorded_window[0], seed_epoch),
                    max(self._recorded_window[1], seed_epoch + 1.0 / self.config.sample_fps),
                )
            media_end = self._recorded_window[1] if self._recorded_window else seed_epoch + self.config.max_session_seconds
            # Start empty in the lead-in: future snapshot boxes are never
            # projected backward. Insert the confirmed snapshot at its own time.
            captured_at = self._recorded_window[0] - 1.0 / self.config.sample_fps if self._recorded_window else seed_epoch
            if resume_after is not None:
                captured_at = max(captured_at, float(resume_after))
            self._restore_scene_tracks(tracker, scene_track_resume, captured_at)
            self._adopt_prior_replay(scene_track_resume)
            seed_pending = bool(self._recorded_window is not None and initial_objects and captured_at < seed_epoch)
            self._last_analyzed_epoch = resume_after if requested_window is not None else None if seed_pending else captured_at
            if self._scene_analysis_job and "analyzed_through_epoch" in self._scene_analysis_job:
                self._last_analyzed_epoch=self._scene_analysis_job["analyzed_through_epoch"]
            initial_tracked = []
            primary_track_ids: set[int] = set()

            def apply_seed() -> None:
                nonlocal seed_pending, primary_track_ids
                for detected in initial_objects:
                    detected["_tracking_first_seen_at"] = seed_epoch
                tracking_started = time.monotonic()
                seeded = tracker.update(initial_objects, seed_epoch, confirm_new=True)
                self._processing_metrics["tracker_update_ms"] += (time.monotonic() - tracking_started) * 1000
                self._seed_assignments = [{key: item[key] for key in
                    ("label", "box", "track_id", "track_state", "track_observations") if key in item}
                    for item in seeded]
                primary_track_ids = {int(item["track_id"]) for item in seeded
                                     if item.get("track_id") is not None and item.get("snapshot_primary_subject") is True}
                if not primary_track_ids:
                    primary_track_ids = {int(item["track_id"]) for item in seeded if item.get("track_id") is not None}
                if initial_frame is not None:
                    self._consider_cover_candidate(initial_frame, seed_epoch, seeded, primary_track_ids)
                    self._note_cover_for_evidence(seed_epoch, seeded)
                seed_pending = False

            if not seed_pending and requested_window is None:
                apply_seed()
                initial_tracked = self._seed_assignments
                self._analyzed_from = seed_epoch
            self._set_status(enabled=True, active=True, event_id=event_id, last_error="")
            self._persist(
                event_id,
                tracker,
                captured_at,
                initial_tracked,
                frames_processed,
                "active",
                capacity_wait_seconds=capacity_wait_seconds,
            )
            last_persisted_at = time.monotonic()
            checkpoint = _RecordedCheckpoint()
            stable_frames = 0
            latest_tracked_objects = initial_tracked
            track_states = {
                int(item["track_id"]): str(item.get("track_state") or "confirmed")
                for item in initial_tracked
                if item.get("track_id") is not None
            }
            consecutive_failures = 0
            alert_confirmations: dict[tuple[int, str], int] = {}

            def interval() -> float:
                return 1.0 / max(0.01, self._effective_sample_fps)

            def progress_interval(*, batch_end: bool = False) -> float:
                configured = self.config.persist_interval_seconds
                if not configured:
                    return 0.0
                interval = max(configured, self._persist_interval_floor)
                if self._scene_analysis_job:
                    # Decode batches may be tiny. Use the same cadence at
                    # their ends, renewing the lease even on sparse footage.
                    return min(interval, TRACKING_PERSIST_MAX_INTERVAL_SECONDS)
                return self._persist_interval_floor if batch_end else interval

            def process_frame(
                frame: np.ndarray,
                sample_epoch: float,
                *,
                catchup: bool,
                frame_reference: VideoFrameReference | None = None,
            ) -> bool | None:
                """Return True on progress, False on retry, None on cancellation."""
                nonlocal consecutive_failures, frames_processed
                nonlocal last_persisted_at, latest_tracked_objects
                nonlocal stable_frames, track_states
                source_height = int(frame.shape[0])
                source_width = int(frame.shape[1])
                if self._frame_width <= 0 or self._frame_height <= 0:
                    self._frame_width = source_width
                    self._frame_height = source_height
                detection_started = time.monotonic()
                acquisition_floor = float(getattr(self.detector.config, "event_candidate_confidence_threshold", .25))
                try:
                    with cancellable_inference_wait(
                        stop.is_set, expired=lambda: time.monotonic() >= self._deadline,
                    ):
                        objects = _detect_tracking_objects(
                            self.detector,
                            frame,
                            min(self.config.low_confidence_threshold, acquisition_floor),
                        )
                except EvidenceWorkPreempted:
                    check_evidence_cancellation()
                    # A same-event handoff can extend the session between
                    # preemption and this check. Retry its current sample.
                    return None if stop.is_set() or time.monotonic() >= self._deadline else False
                finally:
                    self._processing_metrics["detection_ms"] += (time.monotonic() - detection_started) * 1000
                if _inference_deferred(objects):
                    self._processing_metrics["inference_deferrals"] += 1
                    return False
                failure = detection_failure(objects)
                if failure:
                    consecutive_failures += 1
                    if consecutive_failures >= 3:
                        raise RuntimeError(f"tracking detector failed repeatedly: {failure}")
                    return False
                consecutive_failures = 0
                frame_observations: dict[str, dict[str, Any]] = {}
                for detected in objects:
                    detected["detection_frame_width"] = source_width
                    detected["detection_frame_height"] = source_height
                    detected["scene_confirmation_threshold"] = self.config.confirmation_confidence_threshold
                    observation = scene_observation(
                        {**detected, "temporal_candidate_threshold": acquisition_floor}, captured_at_epoch=sample_epoch,
                        frame_source="recorded_main" if frame_reference is not None else "tracking",
                        recording_path=str(frame_reference.source_path) if frame_reference is not None else "",
                        frame_timestamp_exact=bool(frame_reference is not None and frame_reference.exact),
                        offset_seconds=sample_epoch - event_at.timestamp(),
                    )
                    if observation is not None:
                        observation["snapshot_visible"] = False
                        if self._scene_boundary_epoch is not None:
                            observation["association_after_epoch"] = self._scene_boundary_epoch
                        observation["alert_eligible"] = False
                        observation["alert_reasons"] = ["temporal_unconfirmed"]
                        detected["observation_key"] = observation["observation_key"]
                        frame_observations[observation["observation_key"]] = observation
                objects = [
                    item
                    for item in objects
                    if self.config.tracks_label(item.get("label"))
                ]
                apply_detection_zones(
                    self.camera,
                    objects,
                    source_width,
                    source_height,
                    float(self.detector.config.confidence_threshold),
                    bool(getattr(self.detector.config, "require_incident_zone", True)),
                    dict(getattr(self.detector.config, "event_class_confidence_thresholds", {}) or {}),
                )
                objects = self._enrich_tracking_depth(
                    frame,
                    objects,
                    frame_offset_s=sample_epoch - event_at.timestamp(),
                )
                for detected in objects:
                    observation = frame_observations.get(str(detected.get("observation_key") or ""))
                    if observation is not None:
                        for key in ("zones", "spatial_zones", "zone_admission_reason", "depth_filtered",
                                    "confidence_threshold", "confidence_eligible", "zone_eligible", "depth_stats"):
                            if key in detected:
                                observation[key] = detected[key]
                self._annotate_appearances(
                    frame,
                    objects,
                    lazy=self.config.implementation in {
                        "survng_hybrid",
                        "survng_sparse_identity",
                    },
                )
                _rescale_detection_boxes(
                    objects,
                    source_width,
                    source_height,
                    self._frame_width,
                    self._frame_height,
                )
                tracking_started = time.monotonic()
                tracked = tracker.update(objects, sample_epoch)
                summaries = tracker.summaries(sample_epoch)
                histories = {
                    int(item["track_id"]): item.get("box_history") or []
                    for item in summaries
                    if item.get("track_id") is not None
                }
                attributor = self.activity_attributor
                if (self._scene_analysis_job or {}).get("admission") == "demand":
                    # Historical review must not teach the live stationary-
                    # subject memory from old footage. Scene evidence still
                    # receives its normal persisted retrospective projection.
                    attributor = None
                stamped_observations = []
                for detected in tracked:
                    observation = frame_observations.get(str(detected.get("observation_key") or ""))
                    if observation is not None:
                        observation["scene_track_key"] = f"tracking:{event_id}:{self._scene_run_key}:{detected['track_id']}"
                        observation["track_id"] = detected["track_id"]
                        observation["track_state"] = detected.get("track_state")
                        relink = detected.get("entity_relink")
                        if relink and getattr(self.config, "entity_relink_joins_objects", False):
                            # ReID recognised this new tracklet as an earlier
                            # track of this pass. Scene grouping decides whether
                            # the incident may follow that and records why.
                            observation["reid_relink"] = {
                                "track_key": f"tracking:{event_id}:{self._scene_run_key}:{int(relink['source_track_id'])}",
                                "gap_seconds": float(relink.get("gap_seconds") or 0.0),
                                "similarity": float(relink.get("similarity") or 0.0),
                            }
                        history = histories.get(int(detected["track_id"]))
                        if history and self._frame_width and self._frame_height:
                            annotate_box_history_motion(
                                observation,
                                history,
                                width=float(self._frame_width),
                                height=float(self._frame_height),
                            )
                        stamped_observations.append(observation)
                        label = str(detected.get("label") or "").lower()
                        key = (int(detected["track_id"]), label)
                        alert_confirmations[key] = alert_confirmations.get(key, 0) + int(
                            detected.get("confidence_eligible") is True
                        )
                        required = int((getattr(self.detector.config, "event_class_confirmation_frames", {}) or {}).get(
                            label, getattr(self.detector.config, "event_confirmation_frames", 2),
                        ))
                        confirmed = detected.get("track_state") == "confirmed" and alert_confirmations[key] >= required
                        policy_allowed = detected.get("incident_eligible") is not False
                        observation["alert_eligible"] = bool(confirmed and policy_allowed and label != "face")
                        observation["alert_reasons"] = (
                            [] if observation["alert_eligible"] else
                            [str(detected.get("zone_admission_reason") or "alert_policy")]
                            if not policy_allowed else ["temporal_unconfirmed"]
                        )
                        observation["alert_confirmation_observations"] = alert_confirmations[key]
                if attributor is not None and stamped_observations:
                    attributor.stamp_recorded(
                        stamped_observations,
                        event_key=event_at.isoformat(),
                        observed_at_epoch=sample_epoch,
                    )
                    presence = effective_stationary_presence(self.camera, self.detector.config)
                    attribution = effective_activity_attribution(self.camera, self.detector.config)
                    person_suppression = effective_stationary_person_suppression(
                        self.camera, self.detector.config,
                    )
                    for observation in stamped_observations:
                        apply_stationary_alert(
                            observation, presence=presence, mode=attribution,
                            person_suppression=person_suppression,
                        )
                # Physical evidence and object/alert associations have separate
                # ownership. Keep only a prepared thumbnail. Persist the measurements
                # and both frame references, never infer activity from a new ID.
                source = "recorded_main" if frame_reference is not None else "tracking"
                current_sample = SimpleNamespace(
                    offset=sample_epoch, frame=prepare_activity_image(frame),
                    objects=list(frame_observations.values()),
                    recording_path=str(frame_reference.source_path) if frame_reference is not None else "",
                    requested_offset=sample_epoch, exact_timestamp=bool(frame_reference and frame_reference.exact),
                    source=source,
                )
                previous_sample = self._activity_previous_sample
                measured = [previous_sample, current_sample] if previous_sample is not None and previous_sample.source == source else [current_sample]
                measured_observations = [o for sample in measured for o in sample.objects]
                measured_samples = scene_sample_records(measured, measured_observations, 0.0, self.camera.id, source=source)
                for sample in measured_samples:
                    # The next comparison emits its baseline again without
                    # the measurement that led to it. Keep that first record
                    # until this checkpoint has committed.
                    self._pending_scene_samples.setdefault(sample["id"], sample)
                # Accumulate slow physical change against the same source
                # image instead of resetting the baseline at every high-rate
                # frame. Bound retained comparison age to the witness policy.
                if (previous_sample is None or previous_sample.source != source
                        or sample_epoch-previous_sample.offset >= 10
                        or any(s["metadata"].get("activity_witnesses") for s in measured_samples)):
                    self._activity_previous_sample = current_sample
                self._pending_scene_observations.extend(frame_observations.values())
                self._processing_metrics["tracker_update_ms"] += (time.monotonic() - tracking_started) * 1000
                latest_tracked_objects = tracked
                next_track_states = {
                    int(item["track_id"]): str(item.get("state") or "")
                    for item in summaries
                    if item.get("track_id") is not None
                }
                next_track_states.update({
                    int(item["track_id"]): str(item.get("track_state") or "")
                    for item in tracked
                    if item.get("track_id") is not None
                })
                important_transition = any(
                    track_id not in track_states
                    or track_states[track_id] != state
                    for track_id, state in next_track_states.items()
                )
                important_transition = important_transition or any(
                    track_id not in next_track_states
                    for track_id in track_states
                )
                self._effective_sample_fps, stable_frames = _adaptive_tracking_fps(
                    self.config,
                    tracked,
                    summaries,
                    important_transition=important_transition,
                    stable_frames=stable_frames,
                )
                track_states = next_track_states
                self._consider_cover_candidate(
                    frame,
                    sample_epoch,
                    tracked,
                    primary_track_ids,
                    frame_reference,
                )
                if self.evidence_writer is not None:
                    self._evidence.consider(
                        frame,
                        sample_epoch,
                        tracked,
                        self._frame_width,
                        self._frame_height,
                        frame_reference,
                    )
                self._last_analyzed_epoch = sample_epoch
                if self._analyzed_from is None:
                    self._analyzed_from = sample_epoch
                frames_processed += 1
                if catchup:
                    self._catchup_frames_processed += 1
                now_monotonic = time.monotonic()
                persist_due = _tracking_persistence_due(
                    progress_interval(),
                    last_persisted_at,
                    now_monotonic,
                    important_transition=important_transition,
                )
                # Keep an unusually busy frame stream from accumulating a
                # large ledger batch behind a long configured persist interval.
                sightings = 0
                if self._scene_analysis_job:
                    # Flush at a frame boundary. Empty frames still have sample
                    # metadata, and a crowded frame must stay with its cursor.
                    samples = len(self._pending_scene_samples)
                    sightings = len(self._pending_scene_observations)
                    full = (samples >= RECORDED_CHECKPOINT_SAMPLES
                            or sightings >= checkpoint.sighting_limit
                            or samples + sightings >= RECORDED_CHECKPOINT_ITEMS)
                    # After a costly save, rest here too, so that one job does
                    # not hold a slow disk. The batch grows meanwhile, up to a
                    # limit. Cheap saves keep their small batches.
                    rest = self._persist_interval_floor
                    rested = (rest < COSTLY_SAVE_MS / 1000 * TRACKING_PERSIST_COST_MULTIPLIER
                              or now_monotonic - last_persisted_at >= rest)
                    persist_due = (persist_due or (full and rested)
                                   or samples + sightings >= RECORDED_CHECKPOINT_MAXIMUM_ITEMS)
                else:
                    persist_due = persist_due or len(self._pending_scene_observations) >= 512
                self._set_status(
                    enabled=True,
                    active=True,
                    event_id=event_id,
                    track_count=len(summaries),
                    confirmed_tracks=sum(
                        item.get("state") == "confirmed" for item in summaries
                    ),
                    frames_processed=frames_processed,
                    effective_sample_fps=self._effective_sample_fps,
                    catchup_frames_processed=self._catchup_frames_processed,
                )
                if persist_due:
                    with checkpoint.measure(sightings):
                        self._persist(
                            event_id,
                            tracker,
                            sample_epoch,
                            tracked,
                            frames_processed,
                            "active",
                            summaries=summaries,
                        )
                    last_persisted_at = time.monotonic()
                    self._persist_interval_floor = min(
                        TRACKING_PERSIST_MAX_INTERVAL_SECONDS,
                        (last_persisted_at - now_monotonic) * TRACKING_PERSIST_COST_MULTIPLIER,
                    )
                return True

            catchup_deferred = False
            waiting_for_recording = False
            catchup_gap = 0.0
            pending_batch: _PendingCatchupBatch | None = None
            # VFR/live history can be irregular (including dropped samples).
            # Refuse gaps that would expire the object without analyzed evidence.
            continuity_interval = self.config.lost_timeout_seconds

            def advance_scene_gap(resume_epoch: float, reason: str, *, gap_end: float | None = None) -> bool:
                """Advance past unavailable media and report whether this cursor was persisted."""
                nonlocal captured_at, tracker, seed_pending, primary_track_ids
                nonlocal stable_frames, track_states, latest_tracked_objects
                sample_interval = 1.0 / max(0.1, self.config.sample_fps)
                # The next 10-second file, or a file that is not readable yet,
                # is a pause when the clock does not skip a sample. Keep the
                # tracker and this run. A real hole still starts a new tracker.
                if resume_epoch - captured_at <= sample_interval + 1e-6:
                    captured_at = max(captured_at, resume_epoch)
                    return False
                start=max(captured_at,self._recorded_window[0])
                end=gap_end if gap_end is not None else resume_epoch
                self._scene_coverage_gaps.append({"start_epoch":start,"end_epoch":end,"reason":reason,
                    "start_at":datetime.fromtimestamp(start,timezone.utc).isoformat(),
                    "end_at":datetime.fromtimestamp(end,timezone.utc).isoformat()})
                self._coverage_gap_count += 1
                self._maximum_coverage_gap_seconds=max(self._maximum_coverage_gap_seconds,max(0,end-start))
                captured_at=resume_epoch
                self._scene_boundary_epoch=resume_epoch
                # The first frame beyond a gap starts a new motion baseline.
                self._activity_previous_sample = None
                self._archive_replay_tracks(tracker, captured_at)
                self._scene_run_key=uuid.uuid4().hex
                tracker=self.tracker_registry.create(self.config.implementation,self.config,self.config.confirmation_confidence_threshold)
                seed_pending=False
                primary_track_ids=set()
                stable_frames=0
                track_states={}
                latest_tracked_objects=[]
                alert_confirmations.clear()
                self._persist(event_id,tracker,captured_at,None,frames_processed,"active")
                return True

            end_tolerance = min(1.5 / self.config.sample_fps, self.config.max_session_seconds / 2)

            def process_catchup_until(target_epoch: float) -> bool:
                """Consume a bounded batch, retaining unprocessed samples on deferral."""
                nonlocal captured_at, last_persisted_at, pending_batch, seed_pending
                nonlocal catchup_deferred, catchup_gap, waiting_for_recording
                waiting_for_recording = False
                catchup_gap = 0.0
                if self.catchup_frame_provider is None or (initial_frame is None and requested_window is None):
                    return False
                catchup_interval = 1.0 / self.config.sample_fps
                if pending_batch is None:
                    catchup_start = min(captured_at + catchup_interval, target_epoch)
                    if target_epoch <= captured_at:
                        return False
                    # Bound both the requested decode window and retained frames.
                    batch_end = min(
                        target_epoch,
                        catchup_start + self.config.max_catchup_frames_per_tick * catchup_interval,
                    )
                    cursor_kwargs = {"after_epoch": captured_at} if self._catchup_accepts_cursor else {}
                    decode_started = time.monotonic()
                    self._processing_metrics["decode_batches"] += 1
                    try:
                        batch = self.catchup_frame_provider(
                            catchup_start, batch_end, self.config.sample_fps,
                            min(1280, int(initial_frame.shape[1])) if initial_frame is not None else 1280,
                            **cursor_kwargs,
                        )
                        samples = iter(batch)
                        typed_batch = isinstance(batch, TrackingFrameBatch)
                        if typed_batch and self._recorded_window:
                            # Even a coincident grid cursor from an earlier
                            # job cannot admit pre-roll before this window.
                            window_start = self._recorded_window[0]
                            samples = (sample for sample in batch if sample[0] >= window_start)
                        try:
                            frames: deque[tuple[float, np.ndarray] | DecodedVideoFrame] = deque()
                            for _ in range(self.config.max_catchup_frames_per_tick):
                                if stop.is_set() or time.monotonic() >= self._deadline:
                                    break
                                try:
                                    frames.append(next(samples))
                                except StopIteration:
                                    break
                        finally:
                            # Legacy providers may yield from a running decoder.
                            # Retain images, never a decoder/iterator across retries.
                            close = getattr(samples, "close", None)
                            if callable(close):
                                close()
                        pending_batch = _PendingCatchupBatch(
                            frames=frames,
                            end_epoch=batch_end,
                            covered_through=batch.covered_through if typed_batch else captured_at,
                            interruption=batch.interruption if typed_batch else None,
                            empty_prefix=typed_batch and not batch.frames,
                            resume_epoch=batch.resume_epoch if typed_batch else None,
                            pending_from=batch.pending_from if typed_batch and self._scene_analysis_job else None,
                        )
                        self._processing_metrics["frames_buffered"] += len(frames)
                    finally:
                        self._processing_metrics["decode_ms"] += (time.monotonic() - decode_started) * 1000
                advanced = False
                persisted_before_batch = last_persisted_at
                while pending_batch.frames:
                    if stop.is_set() or time.monotonic() >= self._deadline:
                        break
                    sample = pending_batch.frames[0]
                    sample_epoch, frame = sample
                    if sample_epoch <= captured_at or sample_epoch > pending_batch.end_epoch:
                        pending_batch.frames.popleft()
                        continue
                    # Main capture can warm after the trigger. Never use
                    # its first frame to skip an unread recording prefix.
                    if pending_batch.unread_sample_before(sample_epoch, captured_at, catchup_interval):
                        waiting_for_recording = True
                        pending_batch = None
                        break
                    if sample_epoch - captured_at > continuity_interval + 1e-6:
                        if self._scene_analysis_job:
                            advance_scene_gap(sample_epoch-1.0/self.config.sample_fps,"missing_recording",gap_end=sample_epoch)
                        else:
                            catchup_gap = sample_epoch - captured_at
                            pending_batch = None
                            break
                    if seed_pending and sample_epoch >= seed_epoch:
                        apply_seed()
                        captured_at = seed_epoch
                        self._last_analyzed_epoch = seed_epoch
                        if self._analyzed_from is None:
                            self._analyzed_from = seed_epoch
                        advanced = True
                        if stop.is_set() or time.monotonic() >= self._deadline:
                            break
                        if sample_epoch <= seed_epoch + 1e-6:
                            pending_batch.frames.popleft()
                            continue
                    if catchup_deferred:
                        self._processing_metrics["recorded_frame_retries"] += 1
                    processed = process_frame(
                        frame, sample_epoch, catchup=True,
                        frame_reference=getattr(sample, "reference", None),
                    )
                    if processed is None:
                        break
                    if not processed:
                        # Keep this exact frame and its remaining decoded batch.
                        # Neither deferral nor a failed inference advances time.
                        catchup_deferred = True
                        break
                    catchup_deferred = False
                    captured_at = sample_epoch
                    pending_batch.frames.popleft()
                    advanced = True
                    if not self._recorded_window and not tracker.has_live_tracks(captured_at):
                        break
                # Only a gap at the end of the batch can replace the final
                # progress write. A mid-batch gap may precede new evidence.
                boundary_saved = False
                # A boundary belongs after its readable prefix. A provider may
                # return more frames than our cap; do not apply its boundary
                # until subsequent reads have consumed that full prefix.
                if pending_batch is not None:
                    if (
                        pending_batch.interruption and not catchup_deferred and not catchup_gap
                        and (pending_batch.empty_prefix or captured_at >= pending_batch.covered_through - 1e-6)
                    ):
                        if (self._scene_analysis_job and pending_batch.resume_epoch is not None
                                and not stop.is_set() and time.monotonic()<self._deadline
                                and captured_at < pending_batch.resume_epoch <= pending_batch.end_epoch):
                            # A restart can be visible before the preceding
                            # recording reaches the index. Retry that prefix.
                            if pending_batch.unread_sample_before(
                                pending_batch.resume_epoch, captured_at, catchup_interval,
                            ):
                                waiting_for_recording = True
                            else:
                                boundary_saved = advance_scene_gap(pending_batch.resume_epoch, pending_batch.interruption)
                                advanced = True
                        else:
                            self._record_coverage_interruption(pending_batch.interruption)
                    if (not advanced and not pending_batch.frames and pending_batch.pending_from is not None
                            and not pending_batch.interruption):
                        waiting_for_recording = True
                    if (self._scene_analysis_job and not advanced and not pending_batch.frames
                            and not waiting_for_recording and not stop.is_set() and time.monotonic()<self._deadline
                            and not pending_batch.interruption and pending_batch.end_epoch < time.time()-15
                            and pending_batch.end_epoch > captured_at):
                        if (pending_batch.empty_prefix and pending_batch.end_epoch >= media_end
                                and pending_batch.covered_through >= media_end
                                and self._last_analyzed_epoch is not None
                                # A resumed analyzed timestamp was rounded to microseconds.
                                and abs(self._last_analyzed_epoch - captured_at) <= 1e-6
                                and catchup_interval + 1e-6 < media_end - captured_at <= end_tolerance):
                            # The next decoded sample fell just outside the window.
                            # Let normal completion run at the actual last sample so
                            # an extension can still process the next one.
                            pending_batch = None
                            return False
                        # Finalized historical media is unavailable. Account for
                        # this bounded interval, then inspect the following one.
                        boundary_saved = advance_scene_gap(pending_batch.end_epoch, "missing_recording")
                        advanced=True
                    if not pending_batch.frames:
                        pending_batch = None
                if (advanced and not boundary_saved and last_persisted_at == persisted_before_batch
                        and time.monotonic() - last_persisted_at >= progress_interval(batch_end=True)):
                    persist_started = time.monotonic()
                    self._persist(event_id, tracker, captured_at, latest_tracked_objects,
                                  frames_processed, "active")
                    last_persisted_at = time.monotonic()
                    self._persist_interval_floor = min(
                        TRACKING_PERSIST_MAX_INTERVAL_SECONDS,
                        (last_persisted_at - persist_started) * TRACKING_PERSIST_COST_MULTIPLIER,
                    )
                return advanced

            def coverage_failed(gap: float) -> None:
                self._coverage_gap_count += 1
                self._maximum_coverage_gap_seconds = max(
                    self._maximum_coverage_gap_seconds, gap,
                )
                self._completion_reason = (
                    self._coverage_interruption or "missing_media_while_object_active"
                )
                log = LOGGER.warning if gap >= COVERAGE_GAP_WARNING_SECONDS else LOGGER.info
                log("object tracking coverage gap for %s event %d: %.3fs (%s)",
                    self.camera.id, event_id, gap,
                    self._completion_reason.replace("_", " "))

            stalled_since: float | None = None
            last_frame_token: float | None = None
            pending_live: FrameSample | None = None
            while not stop.is_set():
                if not self._recorded_window and not tracker.has_live_tracks(captured_at):
                    self._completion_reason = (
                        "object_exited_recorded_window" if self._catchup_frames_processed
                        else "object_exited_live_window"
                    )
                    break
                if captured_at >= media_end - 1e-6:
                    self._completion_reason = "tracking_window_complete"
                    break
                if time.monotonic() >= self._deadline:
                    self._completion_reason = (
                        "inference_unavailable" if catchup_deferred else "processing_budget_exhausted"
                    )
                    break
                target_epoch = min(time.time(), media_end)
                advanced = False
                has_recorded_provider = self.catchup_frame_provider is not None and (initial_frame is not None or requested_window is not None)
                if has_recorded_provider and pending_live is None:
                    advanced = process_catchup_until(target_epoch)
                # Provider/decoder work may outlast the cooperative budget or
                # receive cancellation. Skipped samples are not an empty tail.
                if stop.is_set():
                    break
                if self._coverage_interruption is not None and (self._recorded_window or tracker.has_live_tracks(captured_at)):
                    coverage_failed(max(0.0, target_epoch - captured_at))
                    break
                if time.monotonic() >= self._deadline:
                    if advanced and (
                        captured_at >= media_end - 1e-6 or (not self._recorded_window and not tracker.has_live_tracks(captured_at))
                    ):
                        continue
                    self._completion_reason = (
                        "inference_unavailable" if catchup_deferred else "processing_budget_exhausted"
                    )
                    break
                if advanced:
                    stalled_since = None
                    # Resume the next batch with the same tracker and cursor.
                    # Inference already runs in the lower-priority tracking lane.
                    if stop.wait(0.01):
                        break
                    continue
                if self._coverage_interruption is not None:
                    coverage_failed(max(0.0, target_epoch - captured_at))
                    break

                if catchup_deferred and pending_live is None:
                    # Optional inference may be shed during an incident burst.
                    # That is not a recording stall; use the processing budget.
                    stalled_since = None
                    stop.wait(TRACKING_CATCHUP_RETRY_SECONDS)
                    continue
                sample = (None if self._recorded_window else
                          pending_live if pending_live is not None else self.frame_provider())
                if stop.is_set():
                    break
                if time.monotonic() >= self._deadline:
                    self._completion_reason = (
                        "inference_unavailable" if catchup_deferred else "processing_budget_exhausted"
                    )
                    break
                if sample is not None:
                    frame, sample_epoch, frame_token = sample
                    gap = sample_epoch - captured_at
                    allowed_gap = continuity_interval if has_recorded_provider else max(
                        self.config.lost_timeout_seconds, 1.5 * interval(),
                    )
                    if (
                        captured_at < sample_epoch <= media_end
                        and gap <= allowed_gap + 1e-6
                        and (last_frame_token is None or frame_token > last_frame_token)
                    ):
                        if has_recorded_provider and self._catchup_accepts_cursor:
                            # The live candidate can be ahead of the bounded
                            # decoded batch. Check its whole continuity interval
                            # with a point read, without decoding that backlog.
                            continuity = self.catchup_frame_provider(
                                sample_epoch, sample_epoch, self.config.sample_fps,
                                min(1280, int(initial_frame.shape[1])) if initial_frame is not None else 1280,
                                after_epoch=captured_at,
                            )
                            if isinstance(continuity, TrackingFrameBatch) and continuity.interruption:
                                self._record_coverage_interruption(continuity.interruption)
                                coverage_failed(gap)
                                break
                        if stop.is_set():
                            break
                        if time.monotonic() >= self._deadline:
                            self._completion_reason = "processing_budget_exhausted"
                            break
                        processed = process_frame(frame, sample_epoch, catchup=False)
                        if processed is None:
                            # Let the main loop distinguish stop from budget
                            # expiry or a same-event extension.
                            pending_live = sample
                            continue
                        if processed:
                            captured_at = sample_epoch
                            last_frame_token = frame_token
                            pending_live = None
                            catchup_deferred = False
                            stalled_since = None
                            stop.wait(interval())
                            continue
                        pending_live = sample
                        catchup_deferred = True
                        stalled_since = None
                        stop.wait(TRACKING_CATCHUP_RETRY_SECONDS)
                        continue
                # Only tolerate a sub-sample tail after actually checking it.
                # An available last frame or continuity boundary takes priority.
                if (
                    target_epoch >= media_end and has_recorded_provider
                    and not catchup_gap and not catchup_deferred and not waiting_for_recording
                    and captured_at >= media_end - end_tolerance
                ):
                    self._completion_reason = "tracking_window_complete"
                    break
                # Never pass a newer live frame across unprocessed media. Wait
                # for finalization (or deferred inference) at this same cursor.
                if stalled_since is None:
                    stalled_since = time.monotonic()
                # Live tracking follows the main stream only, so the seconds
                # before its first main frame lie in a segment still being
                # written: wait for that segment as recorded tracking does.
                settle_seconds = TRACKING_CATCHUP_SETTLE_SECONDS
                if time.monotonic() - stalled_since >= settle_seconds:
                    if waiting_for_recording:
                        # Release capacity. A later claim retries the same cursor.
                        self._completion_reason = "waiting_for_recording"
                    else:
                        coverage_failed(catchup_gap or max(target_epoch - captured_at, 0.0))
                    break
                stop.wait(TRACKING_CATCHUP_RETRY_SECONDS)

            final_epoch = captured_at
            if not self._completion_reason:
                self._completion_reason = "session_stopped"
            final_state = (
                "complete" if self._completion_reason in {
                    "object_exited_recorded_window", "object_exited_live_window",
                    "tracking_window_complete",
                } else "interrupted"
            )
            if final_state == "complete" and not stop.is_set():
                try:
                    self._promote_cover_candidate(event_id)
                except Exception:
                    LOGGER.exception(
                        "tracked cover promotion failed for %s event %d",
                        self.camera.id, event_id,
                    )
                try:
                    self._save_tracked_evidence(event_id, stop)
                except Exception:
                    # Optional images must not turn a completed session into a failure.
                    LOGGER.exception(
                        "tracked evidence images failed for %s event %d",
                        self.camera.id, event_id,
                    )
            final_summaries = tracker.summaries(final_epoch)
            self._persist(
                event_id, tracker, final_epoch, None, frames_processed, final_state,
                summaries=final_summaries,
            )
            self._set_status(
                enabled=True,
                active=False,
                event_id=event_id,
                track_count=len(final_summaries),
                confirmed_tracks=len(final_summaries),
                frames_processed=frames_processed,
                catchup_frames_processed=self._catchup_frames_processed,
            )
        except Exception as exc:
            self._persist_failure(event_id, tracker, frames_processed, exc)
            self._set_status(
                enabled=True,
                active=False,
                event_id=event_id,
                last_error=redact_secret_text(exc)[:240],
            )
            LOGGER.exception("object tracking failed for %s event %d", self.camera.id, event_id)
        finally:
            # Release retained images before admitting a queued replacement.
            pending_batch = None
            self._activity_previous_sample = None
            self._finish_worker_and_start_pending(release_limiter=True)

    def _finish_worker_and_start_pending(self, *, release_limiter: bool) -> None:
        """Release this worker's slot ownership and start any queued successor.

        Capacity-wait exits never acquire the limiter, so they must still clear
        ``_thread`` and drain ``_pending_start`` or a replacement queued while
        waiting for capacity is orphaned until a later unrelated start.
        """
        if release_limiter:
            self.limiter.release()
        with self._transition_lock:
            pending_start = None
            with self._lock:
                if self._thread is threading.current_thread():
                    self._thread = None
                    self._event_id = None
                    if self._accepting:
                        pending_start = self._pending_start
                    self._pending_start = None
            if pending_start is not None:
                self._start_session(*pending_start)

    def _window_snapshot(self) -> dict[str, Any]:
        if self._recorded_window is None:
            return {}
        return {
            "window_start_epoch": self._recorded_window[0],
            "window_end_epoch": self._recorded_window[1],
            "analyzed_from": datetime.fromtimestamp(self._analyzed_from, timezone.utc).isoformat()
            if self._analyzed_from is not None else None,
            "snapshot_track_assignments": self._seed_assignments,
        }

    def _processing_snapshot(self) -> dict[str, int | float]:
        return {
            **{key: round(value, 3) if isinstance(value, float) else value
               for key, value in self._processing_metrics.items()},
            "elapsed_ms": round((time.monotonic() - self._processing_started_at) * 1000, 3)
            if self._processing_started_at else 0.0,
        }

    def _tagged_replay_tracks(self, summaries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Keep each analysis run's identities distinct after a tracker reset."""
        run = self._replay_run_index
        if run <= 0:
            return [dict(item) for item in summaries]
        offset = run * 100_000
        tagged: list[dict[str, Any]] = []
        for item in summaries:
            copy = dict(item)
            track_id = copy.get("track_id")
            if track_id is not None:
                copy["track_id"] = int(track_id) + offset
            tagged.append(copy)
        return tagged

    def _archive_replay_tracks(self, tracker: ObjectTrackerBackend | None, captured_at: float) -> None:
        if tracker is not None:
            self._archived_replay_tracks.extend(
                self._tagged_replay_tracks(tracker.summaries(captured_at))
            )
        self._replay_run_index += 1

    def _scene_track_resume(
        self,
        tracker: ObjectTrackerBackend | None,
        captured_at: float,
    ) -> dict[str, Any]:
        snapshot = getattr(tracker, "resume_snapshot", None)
        tracks = snapshot(captured_at) if callable(snapshot) else []
        return {"scene_run_key": self._scene_run_key, "tracks": tracks}

    def _restore_scene_tracks(
        self,
        tracker: ObjectTrackerBackend,
        resume: dict[str, Any] | None,
        captured_at: float,
    ) -> None:
        """Seed a reclaimed job with the last confirmed ids, boxes, and appearance."""
        if not isinstance(resume, dict):
            return
        saved = resume.get("tracks")
        if not isinstance(saved, list) or not saved:
            return
        seeds: list[dict[str, Any]] = []
        for item in saved:
            if not isinstance(item, dict):
                continue
            box = item.get("box")
            if not isinstance(box, dict):
                continue
            try:
                track_id = int(item.get("track_id"))
                last_seen = float(item.get("last_seen"))
            except (TypeError, ValueError):
                continue
            if track_id <= 0 or captured_at - last_seen > self.config.lost_timeout_seconds + 1e-6:
                continue
            seed: dict[str, Any] = {
                "label": item.get("label"),
                "confidence": 0.99,
                "box": dict(box),
                "_tracking_track_id": track_id,
                "_tracking_first_seen_at": last_seen,
            }
            appearance = item.get("appearance")
            if isinstance(appearance, list) and appearance:
                seed["_tracking_embedding"] = np.asarray(appearance, dtype=np.float32)
            seeds.append(seed)
        if not seeds:
            return
        run_key = resume.get("scene_run_key")
        if isinstance(run_key, str) and run_key:
            self._scene_run_key = run_key
        self._resumed_scene_run = True
        tracker.update(seeds, captured_at, confirm_new=True)

    def _adopt_prior_replay(self, resume: dict[str, Any] | None) -> None:
        """Keep the replay saved by earlier claims of this scene job."""
        if not isinstance(resume, dict):
            return
        tracks = resume.get("prior_replay_tracks")
        if isinstance(tracks, list):
            self._carried_replay_tracks = [dict(track) for track in tracks if isinstance(track, dict)]
        gaps = resume.get("prior_coverage_gaps")
        if isinstance(gaps, list) and gaps:
            self._scene_coverage_gaps = [dict(gap) if isinstance(gap, dict) else gap for gap in gaps]
            self._coverage_gap_count = len(self._scene_coverage_gaps)
            self._maximum_coverage_gap_seconds = max(
                (max(0.0, float(gap.get("end_epoch") or 0) - float(gap.get("start_epoch") or 0))
                 for gap in self._scene_coverage_gaps if isinstance(gap, dict)),
                default=0.0,
            )
        if self._carried_replay_tracks and not self._resumed_scene_run:
            self._replay_run_index = max(self._replay_run_index, 1)
        raw = resume.get("prior_analyzed_from")
        if not isinstance(raw, str) or not raw:
            return
        try:
            parsed = datetime.fromisoformat(raw).timestamp()
        except ValueError:
            return
        if parsed > 0:
            self._analyzed_from = parsed

    @staticmethod
    def _union_timed_samples(prior, current) -> list[list[Any]]:
        points: dict[float, list[Any]] = {}
        for sample in [*(prior or []), *(current or [])]:
            if not isinstance(sample, list) or not sample:
                continue
            try:
                epoch = round(float(sample[0]), 3)
            except (TypeError, ValueError):
                continue
            points[epoch] = sample
        return [points[key] for key in sorted(points)]

    def _merge_carried_replay(self, session_tracks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        carried = self._carried_replay_tracks
        if not carried:
            return session_tracks
        if not self._resumed_scene_run:
            return [*carried, *session_tracks]
        grouped: dict[int, dict[str, Any]] = {}
        order: list[int] = []
        loose: list[dict[str, Any]] = []

        def add(track: dict[str, Any], *, later: bool) -> None:
            try:
                track_id = int(track.get("track_id"))
            except (TypeError, ValueError):
                loose.append(track)
                return
            current = grouped.get(track_id)
            if current is None:
                order.append(track_id)
                grouped[track_id] = dict(track)
                return
            base = dict(track if later else current)
            base["box_history"] = self._union_timed_samples(
                current.get("box_history"), track.get("box_history"),
            )
            base["trajectory"] = self._union_timed_samples(
                current.get("trajectory"), track.get("trajectory"),
            )
            grouped[track_id] = base

        for track in carried:
            add(track, later=False)
        for track in session_tracks:
            add(track, later=True)
        return [grouped[track_id] for track_id in order] + loose

    def _replay_tracks(self, current: list[dict[str, Any]]) -> list[dict[str, Any]]:
        session_tracks = [*self._archived_replay_tracks, *self._tagged_replay_tracks(current)]
        return self._merge_carried_replay(session_tracks)

    def _persist(
        self,
        event_id: int,
        tracker: ObjectTrackerBackend,
        captured_at: float,
        tracked_objects: list[dict[str, Any]] | None,
        frames_processed: int,
        state: str,
        capacity_wait_seconds: float | None = None,
        *,
        summaries: list[dict[str, Any]] | None = None,
    ) -> None:
        if summaries is None:
            summaries = tracker.summaries(captured_at)
        tracks = self._replay_tracks(summaries)
        diagnostics_method = getattr(tracker, "diagnostics", None)
        tracker_diagnostics = (
            diagnostics_method() if callable(diagnostics_method) else {}
        )
        avoided = int(tracker_diagnostics.get("reid_avoided_geometry_matches") or 0)
        avoided_by_label = dict(tracker_diagnostics.get("reid_avoided_by_label") or {})
        recoveries_by_label: dict[str, int] = {}
        for track in tracks:
            recoveries = int(track.get("reid_matches") or 0)
            if recoveries:
                label = str(track.get("label") or "unknown")
                recoveries_by_label[label] = recoveries_by_label.get(label, 0) + recoveries
        payload = {
            "scene_observations": list(self._pending_scene_observations),
            "scene_samples": list(self._pending_scene_samples.values()),
            "scene_analysis_job": self._scene_analysis_job,
            "implementation": self.config.implementation,
            "state": state,
            "sample_fps": self.config.sample_fps,
            "effective_sample_fps": self._effective_sample_fps,
            "capacity_wait_seconds": round(
                float(
                    capacity_wait_seconds
                    if capacity_wait_seconds is not None
                    else self._status.get("capacity_wait_seconds_last") or 0.0
                ),
                3,
            ),
            "capacity_wait_limit_seconds": self.config.capacity_wait_seconds,
            "lost_timeout_seconds": self.config.lost_timeout_seconds,
            "frames_processed": frames_processed,
            "catchup_frames_processed": self._catchup_frames_processed,
            "processing": self._processing_snapshot(),
            **self._window_snapshot(),
            "coverage_gap_count": self._coverage_gap_count,
            "coverage_gaps": list(self._scene_coverage_gaps),
            "scene_cursor_epoch": captured_at if self._scene_analysis_job else None,
            "maximum_coverage_gap_seconds": round(
                self._maximum_coverage_gap_seconds,
                3,
            ),
            "coverage_incomplete": self._coverage_gap_count > 0 or state == "interrupted",
            "completion_reason": self._completion_reason,
            "coverage_interruption": self._coverage_interruption,
            "coverage_interruption_counts": dict(
                self._status.get("coverage_interruption_counts") or {}
            ),
            # updated_at has historically served as the incident media end.
            # Keep queue/processing time from extending the replay clip.
            "updated_at": datetime.fromtimestamp(captured_at, timezone.utc).isoformat(),
            "persisted_at": datetime.now(timezone.utc).isoformat(),
            "analyzed_through": datetime.fromtimestamp(self._last_analyzed_epoch, timezone.utc).isoformat()
            if self._last_analyzed_epoch is not None else None,
            "scene_track_resume": self._scene_track_resume(tracker, captured_at),
            "tracks": tracks,
            "reid_diagnostics": {
                **tracker_diagnostics,
                "inference_attempts": max(
                    0,
                    int(self.status().get("reid_attempts") or 0)
                    - self._reid_attempt_base,
                ),
                "inference_attempts_by_reason": {
                    reason: max(
                        0,
                        int(count)
                        - int(self._reid_attempt_base_by_reason.get(reason) or 0),
                    )
                    for reason, count in dict(
                        self.status().get("reid_attempts_by_reason") or {}
                    ).items()
                    if int(count)
                    - int(self._reid_attempt_base_by_reason.get(reason) or 0)
                    > 0
                },
            },
        }
        if self._cover_promotion:
            payload.update(self._cover_promotion)
        if self._evidence_status:
            payload.update(self._evidence_status)
        if self._frame_width > 0 and self._frame_height > 0:
            payload["frame_width"] = self._frame_width
            payload["frame_height"] = self._frame_height
        if self._commit_tracking(event_id, payload, tracked_objects) is None:
            raise RuntimeError(f"tracking event {event_id} no longer exists")
        self._pending_scene_observations.clear()
        self._pending_scene_samples.clear()
        if state in {"complete", "interrupted"}:
            self._index_track_appearances(event_id, tracker)
        self._set_status(
            enabled=True,
            active=state == "active",
            event_id=event_id,
            track_count=len(tracks),
            confirmed_tracks=len(tracks),
            frames_processed=frames_processed,
            effective_sample_fps=self._effective_sample_fps,
            catchup_frames_processed=self._catchup_frames_processed,
            coverage_gap_count=self._coverage_gap_count,
            maximum_coverage_gap_seconds=round(
                self._maximum_coverage_gap_seconds,
                3,
            ),
            coverage_incomplete=self._coverage_gap_count > 0 or state == "interrupted",
            completion_reason=self._completion_reason,
            coverage_interruption=self._coverage_interruption,
            reid_recoveries=(
                self._reid_recovery_base + sum(recoveries_by_label.values())
            ),
            reid_recoveries_by_label={
                label: int(self._reid_recovery_base_by_label.get(label) or 0)
                + int(recoveries_by_label.get(label) or 0)
                for label in (
                    self._reid_recovery_base_by_label.keys()
                    | recoveries_by_label.keys()
                )
            },
            reid_avoided_geometry_matches=self._reid_avoided_base + avoided,
            reid_avoided_by_label={
                label: int(self._reid_avoided_base_by_label.get(label) or 0)
                + int(avoided_by_label.get(label) or 0)
                for label in (
                    self._reid_avoided_base_by_label.keys()
                    | avoided_by_label.keys()
                )
            },
            **(self._cover_promotion or {}),
            **(self._evidence_status or {}),
        )
        if state in {"complete", "interrupted"}:
            self._publish_safely(event_id, payload)
        self._publish_zone_occupancy(summaries, captured_at, state == "active")

    def _index_track_appearances(
        self,
        event_id: int,
        tracker: ObjectTrackerBackend,
    ) -> None:
        if self.appearance_indexer is None or self.appearance_encoder is None:
            return
        records_method = getattr(tracker, "appearance_records", None)
        identity_method = getattr(
            self.appearance_encoder,
            "model_identity_for_label",
            None,
        )
        if not callable(records_method) or not callable(identity_method):
            return
        prepared: list[dict[str, Any]] = []
        for record in records_method():
            identity = identity_method(str(record.get("label") or ""))
            if not isinstance(identity, dict) or not identity.get("model_fingerprint"):
                continue
            prepared.append({
                **record,
                "model_kind": identity.get("model_kind"),
                "model_fingerprint": identity.get("model_fingerprint"),
                "match_threshold": identity.get("match_threshold"),
                "created_at": record.get("last_seen"),
            })
        if not prepared:
            return
        try:
            indexed = self.appearance_indexer(
                event_id,
                self.camera.id,
                prepared,
            )
        except Exception as exc:
            error = redact_secret_text(exc)[:240]
            self._set_status(appearance_index_error=error)
            LOGGER.exception(
                "failed to index object appearances for %s event %d",
                self.camera.id,
                event_id,
            )
            return
        self._set_status(
            appearance_vectors_indexed=int(indexed),
            appearance_index_error="",
        )

    def _persist_failure(
        self,
        event_id: int,
        tracker: ObjectTrackerBackend | None,
        frames_processed: int,
        error: Exception,
    ) -> None:
        captured_at = self._last_analyzed_epoch or time.time()
        summaries = tracker.summaries(captured_at) if tracker is not None else []
        payload = {
            "implementation": self.config.implementation,
            "state": "failed",
            "scene_observations": list(self._pending_scene_observations),
            "scene_samples": list(self._pending_scene_samples.values()),
            "coverage_incomplete": True,
            "coverage_interruption": "tracking_failed",
            "scene_analysis_job": self._scene_analysis_job,
            "sample_fps": self.config.sample_fps,
            "effective_sample_fps": self._effective_sample_fps,
            "capacity_wait_seconds": round(
                float(self._status.get("capacity_wait_seconds_last") or 0.0),
                3,
            ),
            "capacity_wait_limit_seconds": self.config.capacity_wait_seconds,
            "lost_timeout_seconds": self.config.lost_timeout_seconds,
            "frames_processed": frames_processed,
            "catchup_frames_processed": self._catchup_frames_processed,
            "processing": self._processing_snapshot(),
            **self._window_snapshot(),
            "updated_at": datetime.fromtimestamp(captured_at, timezone.utc).isoformat(),
            "error": redact_secret_text(error)[:240],
            "tracks": self._replay_tracks(summaries),
        }
        try:
            self._commit_tracking(event_id, payload, None)
            self._pending_scene_observations.clear()
        except Exception:
            LOGGER.exception(
                "failed to persist tracking failure for %s event %d",
                self.camera.id,
                event_id,
            )
        self._publish_safely(event_id, payload)
        self._publish_zone_occupancy(summaries, captured_at, False)

    def _publish_zone_occupancy(
        self,
        summaries: list[dict[str, Any]],
        captured_at: float,
        active: bool,
    ) -> None:
        """Publish the live occupied set. A recorded review must not drive it."""
        if self.publisher is None or self._recorded_window is not None:
            return
        tracks = [
            {
                "label": item.get("label"),
                "zones": list(item.get("zones") or []),
                "current_zones": list(item.get("current_zones") or []),
            }
            for item in summaries if item.get("state") == "confirmed"
        ]
        try:
            self.publisher("zone_occupancy_source", {
                "camera_id": self.camera.id,
                "timestamp": datetime.fromtimestamp(captured_at, timezone.utc).isoformat(),
                "source": "track",
                "active": active,
                "tracks": tracks,
            })
        except Exception:
            LOGGER.exception(
                "zone occupancy notification failed for %s",
                self.camera.id,
            )

    def _publish_safely(self, event_id: int, payload: dict[str, Any]) -> None:
        if self.publisher is None:
            return
        try:
            self.publisher(
                "object_tracking",
                TrackingCompleted(
                    event_id=event_id,
                    camera_id=self.camera.id,
                    state=str(payload.get("state") or "complete"),
                    details=payload,
                ).to_payload(),
            )
        except Exception:
            LOGGER.exception(
                "object tracking notification failed for %s event %d",
                self.camera.id,
                event_id,
            )

    def _set_status(self, **values: Any) -> None:
        with self._lock:
            self._status = {**self._status, **values}

    def _record_coverage_interruption(self, reason: str) -> None:
        """Count one media-continuity cause for the active tracking event."""
        if self._coverage_interruption is not None:
            return
        self._coverage_interruption = reason
        with self._lock:
            counts = dict(self._status.get("coverage_interruption_counts") or {})
            counts[reason] = int(counts.get(reason) or 0) + 1
            self._status = {
                **self._status,
                "coverage_interruption": reason,
                "coverage_interruption_counts": counts,
            }

    def _annotate_appearances(
        self,
        frame: np.ndarray,
        objects: list[dict[str, Any]],
        *,
        lazy: bool = False,
    ) -> None:
        encoder = self.appearance_encoder
        if encoder is None or not encoder.enabled or not self.config.appearance_reid_enabled:
            return
        height, width = frame.shape[:2]
        candidates = sorted(
            (
                detected
                for detected in objects
                if _encoder_supports_label(
                    encoder,
                    self.config,
                    str(detected.get("label") or "").lower(),
                )
            ),
            key=_confidence,
            reverse=True,
        )[:self.config.reid_max_embeddings_per_frame]
        frame_state = {"failed": False}
        for detected in candidates:
            box = _box(detected.get("box"))
            if box is None:
                continue
            x1 = max(0, min(width - 1, int(box[0])))
            y1 = max(0, min(height - 1, int(box[1])))
            x2 = max(x1 + 1, min(width, int(box[2])))
            y2 = max(y1 + 1, min(height, int(box[3])))
            crop = frame[y1:y2, x1:x2]
            if crop.shape[0] < 16 or crop.shape[1] < 8:
                continue
            label = str(detected.get("label") or "").lower()
            if lazy:
                # The provider is consumed synchronously by tracker.update(), so
                # retaining a view avoids copying large vehicle crops.
                owned_crop = crop
                detected["_tracking_embedding_provider"] = (
                    lambda label=label, crop=owned_crop, detected=detected: self._encode_with_telemetry(
                        encoder,
                        label,
                        crop,
                        frame_state,
                        reason=str(
                            detected.get("_tracking_embedding_reason") or "unspecified"
                        ),
                    )
                )
                continue
            embedding = self._encode_with_telemetry(
                encoder,
                label,
                crop,
                frame_state,
                reason="eager",
            )
            if embedding is not None:
                detected["_tracking_embedding"] = embedding
            if frame_state["failed"]:
                break

    def _encode_with_telemetry(
        self,
        encoder: AppearanceEncoder,
        label: str,
        crop: np.ndarray,
        frame_state: dict[str, bool],
        *,
        reason: str,
    ) -> np.ndarray | None:
        if frame_state["failed"]:
            return None
        started_at = time.perf_counter()
        embedding: np.ndarray | None = None
        error = ""
        try:
            embedding = _encode_appearance(encoder, label, crop)
        except Exception as exc:
            error = redact_secret_text(exc)[:240]
            frame_state["failed"] = True
        elapsed_ms = (time.perf_counter() - started_at) * 1000.0
        with self._lock:
            attempts = int(self._status.get("reid_attempts") or 0) + 1
            successes = int(self._status.get("reid_successes") or 0)
            failures = int(self._status.get("reid_failures") or 0)
            total_ms = float(self._status.get("reid_inference_ms") or 0.0) + elapsed_ms
            by_label = dict(self._status.get("reid_attempts_by_label") or {})
            by_label[label] = int(by_label.get(label) or 0) + 1
            by_reason = dict(self._status.get("reid_attempts_by_reason") or {})
            by_reason[reason] = int(by_reason.get(reason) or 0) + 1
            if embedding is not None:
                successes += 1
            if error:
                failures += 1
            self._status = {
                **self._status,
                "reid_attempts": attempts,
                "reid_successes": successes,
                "reid_failures": failures,
                "reid_inference_ms": round(total_ms, 3),
                "reid_average_ms": round(total_ms / attempts, 3),
                "reid_attempts_by_label": by_label,
                "reid_attempts_by_reason": by_reason,
                "last_reid_error": error or self._status.get("last_reid_error", ""),
            }
        if error:
            LOGGER.debug(
                "appearance ReID unavailable for %s: %s",
                self.camera.id,
                error,
            )
        return embedding

class ObjectTrackingSessionFactory:
    def __init__(
        self,
        config: ObjectTrackingConfig,
        detector: ObjectDetectorBackend,
        update_event: TrackingUpdate,
        publisher: TrackingPublisher | None,
        limiter: threading.BoundedSemaphore,
        tracker_registry: ObjectTrackerRegistry | None = None,
        appearance_encoder: AppearanceEncoder | None = None,
        appearance_indexer: AppearanceIndexWriter | None = None,
        cover_promoter: TrackingCoverPromoter | None = None,
        cover_revision_provider: Callable[[int], int | None] | None = None,
        window_provider: Callable[[int, datetime], tuple[float, float]] | None = None,
        evidence_capacity: TrackingEvidenceCapacity | None = None,
        evidence_writer: TrackingEvidenceWriter | None = None,
    ) -> None:
        self.config = config
        self.detector = detector
        self.update_event = update_event
        self.publisher = publisher
        self.limiter = limiter
        self.tracker_registry = tracker_registry or build_builtin_object_tracker_registry()
        self.appearance_encoder = appearance_encoder
        self.appearance_indexer = appearance_indexer
        self.cover_promoter = cover_promoter
        self.cover_revision_provider = cover_revision_provider
        self.window_provider = window_provider
        self.evidence_capacity = evidence_capacity
        self.evidence_writer = evidence_writer
        # Fail configuration loading before any event tries to start a session.
        self.tracker_registry.require(config.implementation)

    def create(
        self,
        camera: CameraConfig,
        frame_provider: FrameProvider,
        catchup_frame_provider: CatchupFrameProvider | None = None,
        cover_frame_provider: TrackingCoverFrameProvider | None = None,
        snapshot_writer: TrackingSnapshotWriter | None = None,
        activity_attributor: ObjectActivityAttributor | None = None,
    ) -> ObjectTrackingSession:
        return ObjectTrackingSession(
            camera=camera,
            config=self.config,
            detector=self.detector,
            frame_provider=frame_provider,
            update_event=self.update_event,
            publisher=self.publisher,
            limiter=self.limiter,
            tracker_registry=self.tracker_registry,
            appearance_encoder=self.appearance_encoder,
            appearance_indexer=self.appearance_indexer,
            catchup_frame_provider=catchup_frame_provider,
            cover_frame_provider=cover_frame_provider,
            snapshot_writer=snapshot_writer,
            cover_promoter=self.cover_promoter,
            cover_revision_provider=self.cover_revision_provider,
            window_provider=self.window_provider,
            evidence_capacity=self.evidence_capacity,
            evidence_writer=self.evidence_writer,
            activity_attributor=activity_attributor,
        )
