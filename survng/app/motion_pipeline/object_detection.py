from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import threading
import time
import uuid
from collections import OrderedDict, deque
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Protocol

import cv2
import numpy as np

from ..detector import detection_failure
from ..evidence_work import (
    EvidenceWorkPreempted, check_evidence_cancellation, evidence_cancelled,
    report_evidence_stage,
)
from ..config import (
    CameraConfig, DetectorConfig, RECORDED_EVENT_FRAME_STAGES,
    RECORDED_ROUTE_DENSE_EVENT_FRAME_STAGES,
)
from ..scene_activity_evidence import scene_sample_records as _scene_sample_records
from .. import scene_verification
from ..evidence_gallery import GalleryBatch, encode_gallery
from ..object_activity import ObjectActivityAttributor
from ..recording_names import GENERATED_SUFFIX, untrusted_recording_path
from ..recorded_decoder import (
    FAILURE_TIMEOUT,
    build_decode_command,
    decoder_error_codecs,
    decoder_reported_damage,
    read_bmp_frames,
    recorded_decode_plans,
    run_decoder,
)
from ..recording_media import first_cut_epoch, mp4_video_dimensions, recording_decode_seek, recording_video_lead
from ..zones import apply_depth_zone_filters, apply_detection_zones, zone_geometry_required
from .context import Frame
from .recorded_decode_budget import RecordedDecodeBudget, refinement_frame_count
from .recorded_evidence import (
    RecordedRefinement,
    SamplingFailure,
    _RecordedDetectionSample,
    _RecordedEvidenceCache,
    _TemporalAnalysis,
    _box,
    _confidence,
    _image_quality,
    _is_confirming_detection,
    _refinement_early_exit_ready,
    _representative_needs_refinement,
    _temporal_consensus,
)
from .scene_evidence import scene_observation


LOGGER = logging.getLogger(__name__)
RECORDED_EVENT_SETTLE_SECONDS = 0.75
RECORDED_EVENT_RETRY_SECONDS = 24.0
RECORDED_EVENT_RETRY_INTERVAL_SECONDS = 1.0
RECORDED_EVENT_REFINEMENT_TIMEOUT_SECONDS = 6.0
# Finalization and edge indexing after a segment boundary.
RECORDED_SEGMENT_INDEX_MARGIN_SECONDS = 1.0
# A fragmented segment is readable up to its last completed fragment: one
# keyframe interval (1 s on typical cameras) plus the write reaching storage.
RECORDED_OPEN_SEGMENT_READY_SECONDS = 1.5
# The next fragment is at most a keyframe interval away; look again soon.
RECORDED_OPEN_SEGMENT_RETRY_SECONDS = 0.25
# The completed fragments end one frame interval after their last frame, and
# a sample needs a frame at or after its time. Leave that last interval (and
# the same again for slow streams) to the next fragment.
RECORDED_OPEN_SEGMENT_TAIL_SECONDS = 0.25
# Offsets of one pass share a single read of the open segment's extent.
RECORDED_OPEN_SEGMENT_MEMO_SECONDS = 0.2
RECORDED_OPEN_SEGMENT_QUICK_RETRIES = 3
# How long "no segment bridges this instant" is believed before asking again.
# The following segment of a near-live sample appears within a segment length.
RECORDED_INDEX_HOLE_RECHECK_SECONDS = 3.0
# FFmpeg's accurate seek discards frames before the seek point, so keep the
# seek strictly ahead of the first requested sample.
RECORDED_BATCH_SEEK_MARGIN_SECONDS = 0.25
# Shorter waits are cheaper to sleep through than to reschedule.
RECORDED_SPLIT_MINIMUM_WAIT_SECONDS = 1.0
FAST_LIVE_FRAME_MAX_AGE_SECONDS = 1.0
# The video itself is older than its receipt: 0.3 to 1 s in steady state, and
# several seconds for the frames FFmpeg releases right after it connects.
FAST_LIVE_FRAME_MAX_CAPTURE_AGE_SECONDS = 3.0
FAST_LIVE_FRAME_FUTURE_TOLERANCE_SECONDS = 0.5
RECORDED_LIVE_FALLBACK_EVENT_TOLERANCE_SECONDS = 1.5
# Samples no further apart than this count as one unbroken look. Later, isolated
# samples of a plan confirm a subject; they do not cover the gap before them.
RECORDED_LOOK_MAXIMUM_GAP_SECONDS = 1.0
# Motion this close to the last sample is hardly followed: a subject needs more
# than one frame to be confirmed.
RECORDED_LOOK_FOLLOW_SECONDS = 2.0
# One decoder process may not outlive this, whatever the stage deadline allows.
RECORDED_DECODE_TIMEOUT_SECONDS = 8.0


def _flatten_refinement_stages(
    stages: tuple[tuple[float, ...], ...],
) -> tuple[float, ...]:
    return tuple(offset for stage in stages for offset in stage)


def _recorded_window(epoch: float, samples: tuple[float, ...]) -> tuple[float, float]:
    """Only the contiguous group nearest the trigger can answer nearby motion."""
    offsets = sorted(set(samples))
    first = last = min(range(len(offsets)), key=lambda index: abs(offsets[index]))
    while first and offsets[first] - offsets[first - 1] <= RECORDED_LOOK_MAXIMUM_GAP_SECONDS:
        first -= 1
    while last + 1 < len(offsets) and offsets[last + 1] - offsets[last] <= RECORDED_LOOK_MAXIMUM_GAP_SECONDS:
        last += 1
    # A short plan still evaluates its trigger, but cannot reserve later motion.
    through = max(0.0, offsets[last] - RECORDED_LOOK_FOLLOW_SECONDS)
    return epoch + offsets[first], epoch + min(offsets[last], max(offsets[first], through))


def _coerce_refinement_stages(raw: object) -> tuple[tuple[float, ...], ...] | None:
    if raw in (None, ""):
        return None
    if not isinstance(raw, (list, tuple)) or not raw:
        return None
    stages: list[tuple[float, ...]] = []
    for stage in raw:
        if not isinstance(stage, (list, tuple)) or not stage:
            return None
        try:
            stages.append(tuple(float(offset) for offset in stage))
        except (TypeError, ValueError):
            return None
    return tuple(stages)


def _refinement_budget(config: Any, name: str, default: float) -> float:
    """Prefer detector config when present; else module defaults (patchable in tests)."""
    if config is None or not hasattr(config, name):
        return float(default)
    value = getattr(config, name)
    if value is None:
        return float(default)
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def resolve_recorded_refinement_plan(
    config: Any = None,
    *,
    qualification: dict[str, Any] | None = None,
    event_at: datetime | None = None,
    camera_id: str | None = None,
) -> tuple[tuple[tuple[float, ...], ...], float, float, float, float]:
    """Resolve recorded refinement stages and occupancy budgets."""
    if isinstance(qualification, dict) and qualification.get("scene_confirmation"):
        epoch = event_at.timestamp() if event_at is not None else 0.0
        window = qualification.get("scene_confirmation_window") or {}
        start = float(window.get("start_epoch", epoch-1.0))
        end = float(window.get("end_epoch", epoch+1.0))
        if not (math.isfinite(start) and math.isfinite(end) and start < end):
            raise ValueError("invalid scene confirmation window")
        # Endpoints preserve context; near-trigger samples recover brief acts.
        # Work remains bounded even when a caller requests a wider interval.
        absolute = {start+(end-start)*i/4 for i in range(5)}
        absolute.update(t for t in (epoch-.5,epoch,epoch+.5) if start <= t <= end)
        return (tuple(round(t-epoch,6) for t in sorted(absolute)),), scene_verification.VERIFICATION_DECODE_SECONDS, .25, .25, 0.0
    if isinstance(qualification, dict) and qualification.get("scene_discovery"):
        # Periodic discovery shares the normal decode/inference budgets, but
        # samples one complete frame rather than doing a cover-selection pass.
        return ((0.0,),), 2.0, 0.0, 0.25, 0.0
    stages = _coerce_refinement_stages(
        getattr(config, "event_refinement_stages", None)
    ) or RECORDED_EVENT_FRAME_STAGES
    watch = (
        qualification.get("features", {}).get("route_detection_watch")
        if isinstance(qualification, dict)
        and isinstance(qualification.get("features"), dict)
        else None
    )
    valid_route_watch = False
    if isinstance(watch, dict) and event_at is not None:
        try:
            verification_reason = str(
                (qualification or {}).get("features", {}).get(
                    "security_verification_reason", ""
                )
            ).strip().lower()
            target = str(watch.get("target_camera_id") or "").strip()
            source_event_id = int(watch.get("source_event_id") or 0)
            eligible_at = float(watch.get("eligible_at"))
            expires_at = float(watch.get("expires_at"))
            # A shared batch may begin before the watch did.
            event_epoch = float(
                (qualification or {}).get("route_trigger_at_epoch") or event_at.timestamp()
            )
            path = tuple(str(item).strip() for item in (watch.get("route_path") or ()))
            valid_route_watch = bool(
                target
                and verification_reason == "route_watch"
                and (camera_id is None or target == str(camera_id).strip())
                and source_event_id > 0
                and math.isfinite(eligible_at)
                and math.isfinite(expires_at)
                and eligible_at <= event_epoch <= expires_at
                and path
                and path[-1] == target
                and len(path) == len(set(path))
            )
        except (TypeError, ValueError, OverflowError):
            valid_route_watch = False
    # Camera id is not part of DetectorConfig; callers may validate target
    # separately by supplying it as a private compatibility attribute.
    if valid_route_watch:
        stages = (
            _coerce_refinement_stages(
                getattr(config, "event_route_refinement_stages", None)
            )
            or RECORDED_ROUTE_DENSE_EVENT_FRAME_STAGES
        )
    return (
        stages,
        _refinement_budget(
            config,
            "event_refinement_retry_seconds",
            RECORDED_EVENT_RETRY_SECONDS,
        ),
        _refinement_budget(
            config,
            "event_refinement_settle_seconds",
            RECORDED_EVENT_SETTLE_SECONDS,
        ),
        _refinement_budget(
            config,
            "event_refinement_retry_interval_seconds",
            RECORDED_EVENT_RETRY_INTERVAL_SECONDS,
        ),
        _refinement_budget(
            config,
            "event_representative_refinement_timeout_seconds",
            RECORDED_EVENT_REFINEMENT_TIMEOUT_SECONDS,
        ),
    )


@dataclass(frozen=True)
class RecordedDetectionResult:
    """Recorded evidence plus truthful phase timings for one sampling pass."""

    frame: Frame | None
    objects: list[dict[str, Any]]
    recording_path: str
    timings_ms: dict[str, float]
    refinement_pending: bool = False
    frame_captured_at_epoch: float | None = None
    frame_source: str = ""
    frame_timestamp_exact: bool = False
    review_image: dict[str, Any] | None = None
    gallery: GalleryBatch | None = None
    # Set when sampling stopped before a stage whose recording is not yet
    # indexed; the caller re-runs from ``resume_stage`` at ``resume_at``.
    resume_stage: int | None = None
    resume_at: float | None = None
    # Resolve the index lookup only when admission actually needs another pass.
    next_look: Callable[[], tuple[float, float]] | None = None
    sampling_failure: SamplingFailure | None = None
    sampled_window: tuple[float, float] | None = None
    sampled_offsets: tuple[float, ...] = ()
    sampled_clocks: dict[str, float] | None = None
    sampled_look: dict[str, Any] | None = None
    # Before qualification, consensus and presentation can hide observations.
    had_raw_observations: bool = False
    # An intentional stop on positive consensus can refine an existing
    # incident. It proves no absence in the unvisited slots.
    confirmed_early: bool = False
    # The pass reached the end of the plan with missing media slots.
    recording_gap: bool = False

    def __iter__(self):
        # Preserve the historical three-value provider contract for callers
        # that do not need refinement or timing metadata.
        yield self.frame
        yield self.objects
        yield self.recording_path


@dataclass(frozen=True, slots=True)
class TimestampedLiveFrame:
    """Provenance required before live evidence can become provisional truth."""

    frame: Frame
    captured_at_epoch: float
    received_at_monotonic: float
    sequence: int
    camera_generation: int
    capture_generation: int
    source: str = "live"
    geometry_trusted: bool = True
    width: int = 0
    height: int = 0


@dataclass(frozen=True)
class _DecodedRecordedFrame:
    frame: Frame
    actual_offset: float
    exact_timestamp: bool
    damaged: bool = False
    source_row: dict[str, Any] | None = None


@dataclass
class _BatchTail:
    """Display interval of the last picture seen before a clean EOF."""

    start: float = 0.0
    end: float = 0.0

    def observe(self, stderr: bytes) -> None:
        clocks = re.findall(rb"showinfo@event_tail[^\r\n]*config in time_base: (\d+)/(\d+)", stderr)
        pictures = re.findall(rb"showinfo@event_tail[^\r\n]*\bpts:\s*(\d+)[^\r\n]*\bduration:\s*(\d+)", stderr)
        if len(clocks) != 1 or not pictures:
            return
        numerator, denominator = map(int, clocks[0])
        pts, duration = map(int, pictures[-1])
        if numerator and denominator and 0 < duration * numerator / denominator <= RECORDED_OPEN_SEGMENT_TAIL_SECONDS:
            self.start = pts * numerator / denominator
            self.end = (pts + duration) * numerator / denominator


class _RouteAnalysis:
    """Successful raw predictions for overlapping recorded checks on one camera."""

    # Cover overlapping dense lookbacks across a burst without retaining
    # images. Cap both the number of frames and the cost of crowded scenes.
    MAX_FRAMES = 256
    MAX_OBJECTS = 512

    def __init__(self, policy: str, config: DetectorConfig, *, metric: str = "route") -> None:
        self.metric = metric
        self.policy = policy
        self.config = config
        self._predictions: OrderedDict[tuple, list[dict[str, Any]]] = OrderedDict()
        self._object_count = 0
        self._lock = threading.Lock()

    def infer(
        self,
        source: tuple,
        frame: Frame,
        infer: Callable[[], list[dict[str, Any]]],
        timing: dict[str, float] | None,
    ) -> list[dict[str, Any]]:
        # Even an exact presentation time can decode differently on retry.
        # Retain no pixels and never reuse a decision, zone or temporal vote.
        started = time.monotonic()
        key = (source, frame.shape, hashlib.sha256(frame).digest())
        if timing is not None:
            timing[f"{self.metric}_fingerprint_ms"] = (
                timing.get(f"{self.metric}_fingerprint_ms", 0.0) + (time.monotonic() - started) * 1000
            )
        with self._lock:
            prior = self._predictions.get(key)
            if prior is not None:
                self._predictions.move_to_end(key)
        if prior is not None:
            if timing is not None:
                timing[f"{self.metric}_inference_reused"] = timing.get(f"{self.metric}_inference_reused", 0.0) + 1
            return deepcopy(prior)
        objects = infer()
        check_evidence_cancellation()
        if all(isinstance(obj, dict) and obj.get("label") and not obj.get("status") for obj in objects):
            with self._lock:
                if key not in self._predictions and len(objects) <= self.MAX_OBJECTS:
                    self._predictions[key] = deepcopy(objects)
                    self._object_count += len(objects)
                    while len(self._predictions) > self.MAX_FRAMES or self._object_count > self.MAX_OBJECTS:
                        self._object_count -= len(self._predictions.popitem(last=False)[1])
        return objects


class _FirstScenePass:
    """Defer expensive pixel hashes until we know a retry may need them."""

    def __init__(self, cache: _RouteAnalysis) -> None:
        self.config = cache.config
        self.cache = cache
        self.pending: list[tuple[tuple, Frame, list[dict]]] = []

    def infer(self, source, frame, infer, timing):
        objects = infer()
        check_evidence_cancellation()
        if len(objects) <= self.cache.MAX_OBJECTS:
            self.pending.append((source, frame, deepcopy(objects)))
        return objects

    def remember(self, timing):
        for source, frame, objects in self.pending:
            check_evidence_cancellation()
            self.cache.infer(source, frame, lambda objects=objects: objects, timing)


class MotionObjectDetectorBackend(Protocol):
    config: DetectorConfig

    def detect(
        self,
        frame: Frame,
        confidence_threshold: float | None = None,
    ) -> list[dict[str, Any]]:
        ...

    def estimate_depth_for_objects(
        self,
        frame: Frame,
        objects: list[dict[str, Any]],
        *,
        frame_offset_s: float | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        ...


class MotionRecordingProvider(Protocol):
    ffmpeg_path: str
    hardware_acceleration: str

    def recording_at(self, camera_id: str, epoch: float) -> dict[str, Any] | None:
        ...


LiveFrameProvider = Callable[[], Frame | None]
TimestampedLiveFrameProvider = Callable[[], TimestampedLiveFrame | None]
TimestampedEvidenceFrameProvider = Callable[[dict[str, Any]], TimestampedLiveFrame | None]
StopRequested = Callable[[], bool]


def _recording_file_offset(row: dict[str, Any], target_epoch: float) -> float:
    """Clamp index holes to the first video frame and seek on the MP4 clock."""
    return recording_video_lead(row) + max(0.0, target_epoch - float(row["start_epoch"]))


def _consecutive_cuts(left: re.Match | None, right: re.Match | None) -> bool:
    return bool(left and right and left[1] == right[1] and int(right[2]) == int(left[2]) + 1)


def _recording_coverage(rows: list[dict]) -> tuple:
    return tuple(
        (r["path"], r["start_epoch"], r.get("end_epoch"), r.get("modified_at"),
         r.get("size_bytes"), r.get("playback_duration_seconds"), r.get("open"), r.get("timing_uncertain"))
        for r in rows
    )


def _closed_recording_gap(rows: list[dict], missing: tuple[float, ...]) -> SamplingFailure | None:
    """Distinguish a closed recording gap from an unavailable read or live tail."""
    if not rows or not missing or any(r.get("open") or r.get("timing_uncertain") for r in rows):
        return None
    first = min(rows, key=lambda r: r["start_epoch"])
    if max(missing) < first["start_epoch"] and first_cut_epoch(Path(first["path"])) is not None:
        return SamplingFailure.BEFORE_START
    for epoch in missing:
        previous = [r for r in rows if r["start_epoch"] <= epoch]
        if not previous or len(previous) == len(rows):
            return None
        for row in previous:
            duration = row.get("playback_duration_seconds")
            if not isinstance(duration, (int, float)) or not 0 < duration <= epoch - row["start_epoch"]:
                return None
    return SamplingFailure.GAP


def _adjacent_gap_cuts(rows: list[dict], missing: tuple[float, ...]) -> tuple[dict, ...]:
    """A dropped file, a recorder restart or a legacy name can still hide a late arrival."""
    if _closed_recording_gap(rows, missing) != SamplingFailure.GAP:
        return ()
    cuts = {}
    for epoch in missing:
        before = max((r for r in rows if r["start_epoch"] <= epoch), key=lambda r: r["start_epoch"])
        after = min((r for r in rows if r["start_epoch"] > epoch), key=lambda r: r["start_epoch"])
        duration = after.get("playback_duration_seconds")
        if not isinstance(duration, (int, float)) or not math.isfinite(duration) or duration <= 0:
            return ()
        left, right = GENERATED_SUFFIX.search(str(before["path"])), GENERATED_SUFFIX.search(str(after["path"]))
        if not _consecutive_cuts(left, right):
            return ()
        cuts[before["path"]] = before
        cuts[after["path"]] = after
    return tuple(cuts.values())


class _EventRecordedSampler:
    """Reuse recording discovery and decoded samples within one event workflow."""

    def __init__(
        self,
        *,
        camera_id: str,
        recorder: MotionRecordingProvider,
        frame_reader: Callable[..., Frame | None],
        batch_frame_reader: Callable[
            ..., tuple[dict[float, _DecodedRecordedFrame], int]
        ] | None = None,
        rows: list[dict[str, Any]] | None = None,
        may_follow_cut: Callable[[], bool] | None = None,
    ) -> None:
        self.camera_id = camera_id
        self.recorder = recorder
        self.may_follow_cut = may_follow_cut
        self.frame_reader = frame_reader
        self.batch_frame_reader = batch_frame_reader
        self._rows: list[dict[str, Any]] = sorted(
            (dict(row) for row in (rows or [])),
            key=lambda row: float(row.get("start_epoch", 0.0)),
        )
        self._frames: dict[tuple[str, float], _DecodedRecordedFrame | None] = {}
        # Cleared for the one re-read that follows a discovery the caller
        # waited for, so that re-read does not request another.
        self.request_index_refresh = True
        # Set by a lookup that fell in the segment being written, beyond the
        # fragments completed so far; and counted when one was served from it.
        self.open_segment_pending = False
        self.open_segment_lookups = 0
        self._open_row: tuple[float, dict[str, Any]] | None = None
        # The recorder can report a closed successor before it is indexed.
        # It informs the wait decision without authorizing speculative reads.
        self._recently_closed: dict[str, Any] | None = None
        # Reads of the open segment that came back short. The quick retry is
        # for a fragment about to land; a frame that still is not there after
        # a few tries (a very low frame rate, a damaged frame) is not helped
        # by starting FFmpeg four times a second. Counted over the whole job.
        self.open_read_misses = 0
        self.open_read_failed = False
        self._open_paths_read: set[str] = set()
        # Instants in an index hole and the row found for each.
        self._hole_rows: dict[float, tuple[float, dict[str, Any] | None]] = {}
        self.index_hole_lookups = 0
        self.time_rejected = False

    def recording_at(self, epoch: float, *, indexed_only: bool = False) -> dict[str, Any] | None:
        row = self._lookup(epoch, indexed_only=indexed_only)
        self.time_rejected = bool(row and (row.get("timing_uncertain") or self.time_uncertain(row.get("path", ""))))
        if self.time_rejected:
            return None
        return row

    def time_uncertain(self, path: Path | str) -> bool:
        # The live recorder revokes cached rows before its asynchronous
        # media work. Offline providers can offer frozen pre-fault rows.
        check = getattr(self.recorder, "recording_time_uncertain", None)
        if callable(check):
            verdict = check(path)
            if isinstance(verdict, bool):
                return verdict
        return untrusted_recording_path(path)

    def has_closed_successor(self, missing: float, through: float) -> bool:
        """Use the same wait rule for prefetched and newly discovered cuts."""
        return any(
            row is not None and not row.get("open") and not row.get("timing_uncertain")
            and missing < float(row.get("start_epoch") or 0) <= through
            and not self.time_uncertain(row.get("path", ""))
            for row in (*self._rows, self._recently_closed)
        )

    def _lookup(self, epoch: float, *, indexed_only: bool) -> dict[str, Any] | None:
        # Match Recorder.recording_at(): at a shared segment boundary the
        # newest segment is preferred, avoiding an EOF decode from its predecessor.
        ends_here = None
        for row in reversed(self._rows):
            start = float(row.get("start_epoch", 0.0))
            end = row.get("end_epoch")
            if end is None:
                duration = row.get("duration_seconds")
                end = start + float(duration) if duration is not None else start
            if start <= epoch < float(end):
                return row
            if ends_here is None and start <= epoch == float(end):
                # A read at a row's very end is past its last frame. Used only
                # when nothing else holds this instant (see the end).
                ends_here = row
        if indexed_only:
            # Speculative reads must not poll open files or trigger discovery.
            return None
        open_row = self._open_recording(epoch)
        if open_row is not None and not open_row.get("open", True):
            # The segment the recorder just closed: complete, readable, and
            # not indexed for a few more seconds. Past its end is a matter
            # for the index (the next segment, or a hole before it).
            if epoch < float(open_row["end_epoch"]):
                self.open_segment_lookups += 1
                self._recently_closed = open_row
                return open_row
        elif open_row is not None:
            # The segment being written is read directly and never indexed
            # while open, so asking the indexer for it would only list the
            # directory. Its row grows, so it is kept only for one pass.
            # A sample handed to this file from the hole before its name
            # reads its first frame, which exists once a fragment does.
            needed = max(epoch, float(open_row["start_epoch"]))
            if needed + RECORDED_OPEN_SEGMENT_TAIL_SECONDS <= float(open_row["end_epoch"]):
                self.open_segment_lookups += 1
                return open_row
            self.open_segment_pending = True
            return None
        row = (
            self.recorder.recording_at(self.camera_id, epoch)
            if self.request_index_refresh
            else self.recorder.recording_at(self.camera_id, epoch, request_refresh=False)
        )
        if row is None:
            # No row covers this instant. If that is only how rows are cut
            # (a file longer than its row, or a file name that landed late),
            # the video exists and waiting would never produce a row.
            hole_key = round(epoch, 3)
            known = self._hole_rows.get(hole_key)
            if known is not None and (
                known[1] is not None
                or (
                    self.request_index_refresh
                    and time.monotonic() - known[0] < RECORDED_INDEX_HOLE_RECHECK_SECONDS
                )
            ):
                # A row found stays found. "Nothing there" is asked again only
                # now and then: a real gap would otherwise cost three queries
                # and a file check for every missing sample on every pass.
                # The re-read after a waited discovery always asks: the
                # segment that closes the hole may be what was just indexed.
                return known[1] if known[1] is not None else ends_here
            row = self._read_index_hole(epoch)
            return row if row is not None else ends_here
        if row is not None and row.get("start_epoch") is not None:
            normalized = dict(row)
            if normalized.get("end_epoch") is None:
                duration = normalized.get("duration_seconds")
                if duration is not None:
                    normalized["end_epoch"] = float(normalized["start_epoch"]) + float(duration)
            self._rows.append(normalized)
            self._rows.sort(
                key=lambda item: float(item.get("start_epoch", 0.0))
            )
            return normalized
        return row

    def _read_index_hole(self, epoch: float) -> dict[str, Any] | None:
        for_hole = getattr(self.recorder, "recording_for_index_hole", None)
        row = for_hole(self.camera_id, epoch) if callable(for_hole) else None
        found = dict(row) if row is not None else None
        # Kept by instant, not by range: the row may start after it.
        self._hole_rows[round(epoch, 3)] = (time.monotonic(), found)
        if found is not None:
            self.index_hole_lookups += 1
        return found

    def first_read_of_open(self, path: Path) -> bool:
        """True the first time this job reads ``path`` while it is open."""
        if str(path) in self._open_paths_read:
            return False
        self._open_paths_read.add(str(path))
        return True

    def _open_recording(self, epoch: float) -> dict[str, Any] | None:
        """The recorder's open segment for ``epoch``, read once per pass."""
        open_recording = getattr(self.recorder, "open_recording", None)
        if not callable(open_recording):
            return None
        memo = self._open_row
        if (
            memo is not None
            and time.monotonic() - memo[0] < RECORDED_OPEN_SEGMENT_MEMO_SECONDS
        ):
            kept = memo[1]
            start = float(kept["start_epoch"])
            # The open segment answers for everything from its start on; the
            # one just closed only for its own extent. Anything else is asked
            # again: it may belong to the other of the two.
            if kept.get("open", True) and epoch >= float(kept.get("covers_from", start)):
                return kept
            if not kept.get("open", True) and start <= epoch < float(kept["end_epoch"]):
                return kept
        row = open_recording(self.camera_id, epoch)
        self._open_row = (time.monotonic(), row) if row is not None else None
        return row

    def frame_at(
        self,
        path: Path,
        offset_seconds: float,
        *,
        deadline: float | None,
    ) -> _DecodedRecordedFrame | None:
        key = (str(path), round(max(0.0, offset_seconds), 3))
        if key not in self._frames:
            frame = self.frame_reader(
                path,
                offset_seconds,
                deadline=deadline,
            )
            if frame is not None:
                self._frames[key] = _DecodedRecordedFrame(
                    frame=frame,
                    actual_offset=max(0.0, offset_seconds),
                    exact_timestamp=False,
                )
            return self._frames.get(key)
        return self._frames[key]

    def _measured_end(
        self, row: dict[str, Any], target: float, next_start: float, *, indexed_successor: bool,
    ) -> float | None:
        duration = row.get("playback_duration_seconds")
        if isinstance(duration, (int, float)) and math.isfinite(duration) and duration > 0:
            return float(row["start_epoch"]) + duration

        if indexed_successor:
            # A clean EOF may be just inside a capped row. Probe the
            # index hole at its cutoff at most once, even for several seeks.
            cutoff = float(row["end_epoch"])
            known = self._hole_rows.get(round(max(target, cutoff), 3))
            if known is None and target < cutoff and next_start - cutoff > 1e-6:
                measured = self._read_index_hole(cutoff)
            else:
                measured = known[1] if known else None
        else:
            # Before indexing, the recorder measures the last closed file
            # directly. Its nominal length alone cannot prove continuity.
            measured = row if row is self._recently_closed else self._open_recording(target)
            if not measured or measured.get("open") is not False:
                return None
        if (measured and measured.get("path") == row["path"] and measured.get("start_epoch") == row["start_epoch"]
                and not measured.get("open") and not measured.get("timing_uncertain")):
            end = measured.get("end_epoch")
            if isinstance(end, (int, float)) and math.isfinite(end) and target < end:
                return end
        return None

    def _readable_successor(self, target: float) -> dict[str, Any] | None:
        """Consult the recorder for one exact seek without extending indexed prefetch."""
        row = self._open_recording(target + RECORDED_OPEN_SEGMENT_TAIL_SECONDS)
        if not row or not isinstance(row.get("open"), bool):
            return None
        if row["open"] and not row.get("unindexed"):
            return None
        end = row.get("end_epoch")
        if (isinstance(end, (int, float)) and math.isfinite(end)
                and float(row["start_epoch"]) + RECORDED_OPEN_SEGMENT_TAIL_SECONDS <= end):
            return row
        return None

    def _exact_at_cut(
        self, path: Path, seek: float, deadline: float | None,
    ) -> tuple[_DecodedRecordedFrame | None, int]:
        if self.may_follow_cut is None or not self.may_follow_cut():
            return None, 0
        if deadline is not None and time.monotonic() >= deadline:
            return None, 0
        frames, processes, _ = self.frames_at(
            path, [seek], deadline=deadline, single_frame_fallback=False,
        )
        frame = frames.get(seek)
        if (frame is None or not frame.exact_timestamp or frame.damaged or frame.source_row is not None
                or not self.may_follow_cut() or self.time_uncertain(path)):
            return None, processes
        return frame, processes

    def _next_at_eof(
        self, path: Path, offset: float, deadline: float | None, tail: _BatchTail | None,
    ) -> tuple[_DecodedRecordedFrame | None, int]:
        """Read an exact picture at a verified cut.

        A row can extend one frame period beyond its last presentation
        timestamp. Prefer the first PTS at or after the request to nudging
        the seek backwards. Never bridge a changed clock or a decoder error.
        """
        if self.may_follow_cut is None or not self.may_follow_cut():
            return None, 0
        if deadline is not None and time.monotonic() >= deadline:
            return None, 0
        for index, before in enumerate((*self._rows, self._recently_closed)):
            if not before or str(before.get("path")) != str(path) or before.get("end_epoch") is None:
                continue
            origin = float(before["start_epoch"])
            end = float(before["end_epoch"])
            target = origin + offset - recording_video_lead(before)
            indexed = index + 1 < len(self._rows)
            if indexed:
                after = self._rows[index + 1]
                if after.get("open"):
                    return None, 0
            else:
                if not GENERATED_SUFFIX.search(path.name):
                    return None, 0
                after = self._readable_successor(target)
                if after is None:
                    return None, 0
            start = float(after["start_epoch"])
            if not target <= start <= target + RECORDED_OPEN_SEGMENT_TAIL_SECONDS:
                return None, 0
            following = Path(str(after["path"]))
            if (before.get("open") or before.get("timing_uncertain")
                    or after.get("timing_uncertain") or following == path
                    or self.time_uncertain(path) or self.time_uncertain(following)):
                return None, 0
            left, right = GENERATED_SUFFIX.search(path.name), GENERATED_SUFFIX.search(following.name)
            if left or right:
                if not _consecutive_cuts(left, right):
                    return None, 0
                # Use the same continuity rule before and after validation
                # replaces the nominal index end with the measured video end.
                measured = self._measured_end(before, target, start, indexed_successor=indexed)
                if measured is not None:
                    if measured < start:
                        # A real gap precludes handing off. The requested instant
                        # can still be inside the final picture of this file.
                        if (tail is None or target >= measured or not tail.start <= offset < tail.end
                                or abs(origin - recording_video_lead(before) + tail.end - measured) > 1e-6):
                            return None, 0
                        # Batch seeks use milliseconds. Round down, then require
                        # the actual decoded timestamp to match the last PTS.
                        seek = math.floor(tail.start * 1000) / 1000
                        frame, processes = self._exact_at_cut(path, seek, deadline)
                        if frame and abs(frame.actual_offset - tail.start) <= 1e-6:
                            return frame, processes
                        return None, processes
                    if max(end, measured) >= start + .001:
                        return None, 0
                    end = start
                elif not indexed or start - end > 1e-6:
                    return None, 0
            if not target <= end <= start:
                return None, 0
            lead = recording_video_lead(after)
            frame, processes = self._exact_at_cut(following, lead, deadline)
            if frame and target <= start + frame.actual_offset - lead <= target + RECORDED_OPEN_SEGMENT_TAIL_SECONDS:
                return replace(frame, source_row=after), processes
            return None, processes
        return None, 0

    def frames_at(
        self,
        path: Path,
        offsets_seconds: list[float],
        *,
        deadline: float | None,
        single_frame_fallback: bool = True,
        prefetch: tuple[float, ...] = (),
    ) -> tuple[dict[float, _DecodedRecordedFrame], int, int]:
        """Return cached/batched frames and bounded fallback counts.

        The tuple contains frames keyed by the caller's original offsets,
        batch process count, and single-frame fallback count. Without
        ``single_frame_fallback`` a sample the batch did not return is left
        missing: for a segment still being written, the nudged retries would
        only re-read a file caught mid-write.
        """
        requested = list(dict.fromkeys(max(0.0, value) for value in offsets_seconds))
        frames: dict[float, _DecodedRecordedFrame] = {}
        missing: list[float] = []
        for offset in requested:
            key = (str(path), round(offset, 3))
            cached = self._frames.get(key)
            if cached is not None:
                frames[offset] = cached
            else:
                missing.append(offset)

        batch_processes = 0
        tail = None
        if missing and self.batch_frame_reader is not None:
            # Decode settled neighbours together. Only the explicitly requested
            # offsets enter inference or single-frame fallback on this pass.
            batch = list(dict.fromkeys(missing + [
                t for t in prefetch if (str(path), round(t, 3)) not in self._frames
            ]))
            # Only trace pre-selection timestamps close to a closed cut.
            if single_frame_fallback and GENERATED_SUFFIX.search(path.name) and any(
                row and str(row.get("path")) == str(path) and not row.get("open")
                and row.get("end_epoch") is not None
                and abs(_recording_file_offset(row, float(row["end_epoch"])) - max(missing))
                <= RECORDED_OPEN_SEGMENT_TAIL_SECONDS
                for row in (*self._rows, self._recently_closed)
            ):
                tail = _BatchTail()
            decoded, batch_processes = self.batch_frame_reader(
                path, batch, deadline=deadline, tail=tail,
            )
            decoded_by_key = {
                round(max(0.0, offset), 3): frame
                for offset, frame in decoded.items()
            }
            for offset in batch:
                normalized_offset = round(offset, 3)
                frame = decoded_by_key.get(normalized_offset)
                if frame is None:
                    continue
                key = (str(path), normalized_offset)
                self._frames[key] = frame
                if offset in missing:
                    frames[offset] = frame

        fallback_count = 0
        for offset in missing if single_frame_fallback else ():
            if offset in frames:
                continue
            recovered, processes = self._next_at_eof(path, offset, deadline, tail)
            batch_processes += processes
            if recovered is not None:
                frames[offset] = recovered
                self._frames[(str(path), round(offset, 3))] = recovered
                continue
            fallback_count += 1
            frame = self.frame_at(path, offset, deadline=deadline)
            if frame is not None:
                frames[offset] = frame
        return frames, batch_processes, fallback_count


class RecordedMotionObjectDetector:
    """Combines recorded event-time detections into repeatable object evidence."""

    def __init__(
        self,
        camera: CameraConfig,
        detector: MotionObjectDetectorBackend,
        recorder: MotionRecordingProvider,
        live_frame_provider: LiveFrameProvider | None = None,
        timestamped_live_frame_provider: TimestampedLiveFrameProvider | None = None,
        timestamped_evidence_frame_provider: TimestampedEvidenceFrameProvider | None = None,
        stop_requested: StopRequested = lambda: False,
        decode_budget: RecordedDecodeBudget | None = None,
        activity_attributor: ObjectActivityAttributor | None = None,
    ) -> None:
        self.camera = camera
        self.activity_attributor = activity_attributor
        self.detector = detector
        self.recorder = recorder
        # Deprecated positional argument. Untimestamped frames cannot prove
        # event timing and must never enter the recorded fallback.
        self.timestamped_live_frame_provider = timestamped_live_frame_provider
        self.timestamped_evidence_frame_provider = timestamped_evidence_frame_provider
        # Camera and capture generations can start over on worker replacement.
        self._live_session = uuid.uuid4().hex
        self._camera_stop_requested = stop_requested
        self.decode_budget = decode_budget
        self._scene_frames: deque[TimestampedLiveFrame] = deque(maxlen=4)
        self._scene_frames_lock = threading.Lock()
        self._unexpected_frame_types: set[str] = set()
        self._unexpected_frame_types_lock = threading.Lock()
        # Bytes of the last frame decoded for this camera (width x height x 3).
        self._last_frame_bytes = 0
        # A failed route lookup can share its discovery wait, never a
        # detection result. The hint is local to this camera and worker.
        self._route_gaps: dict[tuple[str, int], float] = {}
        self._route_analysis: _RouteAnalysis | None = None
        self._route_analysis_lock = threading.Lock()
        self._scene_analysis: _RouteAnalysis | None = None
        self._scene_gaps: OrderedDict[str, tuple] = OrderedDict()

    def stop_requested(self) -> bool:
        return self._camera_stop_requested() or evidence_cancelled()

    def _route_predictions(self, policy: str, pending: bool) -> _RouteAnalysis | None:
        # The last queued check can still consume the cache. Keep neither
        # pixels nor watch-specific admission decisions across checks.
        with self._route_analysis_lock:
            analysis = self._route_analysis
            if analysis and (analysis.policy != policy or analysis.config is not self.detector.config):
                analysis = None
            if pending and analysis is None:
                analysis = _RouteAnalysis(policy, self.detector.config)
            self._route_analysis = analysis if pending else None
            return analysis

    def _scene_predictions(self) -> _RouteAnalysis:
        # Keep the route watch's lifetime independent of confirmation work.
        # Raw predictions alone are reusable. Attribution, geometry and zone
        # decisions are recomputed for every discovery and merged window.
        policy = self._look_policy((), False)
        with self._route_analysis_lock:
            cache = self._scene_analysis
            if cache is None or cache.config is not self.detector.config or cache.policy != policy:
                cache = self._scene_analysis = _RouteAnalysis(policy, self.detector.config, metric="scene")
                self._scene_gaps.clear()
            return cache

    def remember_scene_frame(self, sample: TimestampedLiveFrame) -> None:
        """Keep only scheduled discovery frames while their durable jobs wait.

        Capture owns the image; take a copy before another capture callback can
        reuse it. Evicted frames and jobs replayed after restart use recordings.
        """
        retained = replace(sample, frame=sample.frame.copy())
        with self._scene_frames_lock:
            self._scene_frames.append(retained)

    def scene_evidence_ready(self, captured: float, start: float, end: float) -> bool:
        """Check coverage of the actual confirmation plan without decoding or discovery."""
        stages, *_ = resolve_recorded_refinement_plan(
            self.detector.config, camera_id=self.camera.id,
            event_at=datetime.fromtimestamp(captured, timezone.utc),
            qualification={"scene_confirmation": True,
                           "scene_confirmation_window": {"start_epoch": start, "end_epoch": end}},
        )
        offsets = _flatten_refinement_stages(stages)
        sampler = _EventRecordedSampler(
            camera_id=self.camera.id, recorder=self.recorder, frame_reader=self._read_recorded_frame,
            rows=self._prefetch_recording_rows(event_epoch=captured, planned_offsets=offsets),
        )
        for offset in offsets:
            target = captured + offset
            row = sampler.recording_at(target, indexed_only=True)
            if row is not None:
                if not row.get("path") or row.get("open"):
                    return False
                continue
            if sampler.time_rejected:
                return False
            row = sampler._open_recording(target)
            if not row or not row.get("path") or row.get("timing_uncertain") or sampler.time_uncertain(row["path"]):
                return False
            if not float(row["start_epoch"]) <= target < float(row["end_epoch"]):
                return False
            if row.get("open", True) and target + RECORDED_OPEN_SEGMENT_TAIL_SECONDS > float(row["end_epoch"]):
                return False
        return True

    def recorded_evidence_ready_at(
        self,
        event_at: datetime,
        qualification: dict[str, Any] | None = None,
    ) -> float | None:
        """Predict when the first refinement stage's newest frame is indexed.

        Segments are indexed only once closed. The newest indexed main segment
        fixes the boundary phase; the prediction never exceeds one segment
        past the needed frame, so a stalled recorder delays work only boundedly.
        """
        qualification = qualification or {}
        if qualification.get("scene_discovery") or qualification.get("scene_confirmation"):
            return None
        config = self.detector.config
        stages, retry, settle_seconds, *_ = resolve_recorded_refinement_plan(
            config, qualification=qualification, event_at=event_at, camera_id=self.camera.id,
        )
        if retry == 0 or not stages or not stages[0]:
            return None
        initial = stages[0]
        adaptive = tuple(offset for offset in (0.0, 0.5, -0.5) if offset in initial)
        newest = (
            max(adaptive)
            if adaptive and config.recorded_adaptive_sampling
            else max(initial)
        )
        return self._predicted_index_epoch(event_at.timestamp() + newest, settle_seconds)

    def _look_policy(self, stages: tuple[tuple[float, ...], ...], single_pass: bool) -> str:
        """Identify what the executing detector could have observed, before admission."""
        config = self.detector.config
        inputs = {key: getattr(config, key, None) for key in (
            "enabled", "backend", "model_path", "model_xml", "coreml_model_path",
            "model_output_format", "model_input_layout", "labels_path", "labels", "device",
            "nms_threshold", "event_candidate_confidence_threshold", "recorded_adaptive_sampling",
            "event_confirmation_frames", "event_class_confirmation_frames", "confidence_threshold",
            "event_class_confidence_thresholds", "scene_confirmation_confidence_threshold",
        )}
        encoded = json.dumps(
            [self.camera.id, stages, single_pass, inputs], sort_keys=True, allow_nan=False,
        ).encode()
        return hashlib.sha256(encoded).hexdigest()

    def sampled_look_current(
        self, event_at: datetime, qualification: dict[str, Any], look: object, *, resume_stage: int = 0,
    ) -> bool:
        """Validate a previous negative outside the jobs writer, including after restart."""
        if not isinstance(look, dict) or look.get("version") != 2 or look.get("resume_stage") != resume_stage:
            return False
        epoch = look.get("event_epoch")
        if type(epoch) not in (int, float) or not math.isfinite(epoch) or (resume_stage and epoch != event_at.timestamp()):
            return False
        stages, retry, *_ = resolve_recorded_refinement_plan(
            self.detector.config, qualification=qualification, event_at=event_at, camera_id=self.camera.id,
        )
        if look.get("policy") != self._look_policy(stages, retry == 0):
            return False
        clocks, offsets = look.get("clocks"), look.get("offsets")
        plan = _flatten_refinement_stages(stages[:resume_stage] if resume_stage else stages)
        if not (
            isinstance(clocks, dict) and isinstance(offsets, (list, tuple))
            and 0 < len(clocks) <= len(offsets) <= len(plan)
            and all(type(t) in (float, int) and math.isfinite(t) for t in clocks.values())
            and all(type(t) in (float, int) and math.isfinite(t) for t in offsets)
        ):
            return False
        if not resume_stage:
            start, end = _recorded_window(epoch, offsets)
            low, high = qualification.get("route_requested_window") or (event_at.timestamp(),) * 2
            if start > low or end < high:
                return False
        return self._clocks_current(clocks, epoch, plan)

    def _clocks_current(
        self, clocks: dict[str, float], epoch: float, plan: tuple[float, ...],
        prefetched: list[dict[str, Any]] | None = None,
    ) -> bool:
        # The index can correct a closed cut in place. A filename alone
        # no longer proves when the previously decoded pictures occurred.
        fresh = prefetched is not None
        verify = getattr(self.recorder, "recording_clocks_current", None)
        if callable(verify):
            verdict = verify(self.camera.id, clocks, fresh=fresh)
            if isinstance(verdict, bool):
                return verdict
        # Offline and legacy providers may only implement range discovery.
        rows = self._prefetch_recording_rows(event_epoch=epoch, planned_offsets=plan)
        check = getattr(self.recorder, "recording_time_uncertain", None)
        found = set()
        for row in rows:
            path = str(row.get("path") or "")
            if path not in clocks:
                continue
            if (not path or path in found or row.get("timing_uncertain") or (not fresh and row.get("open"))
                    or (callable(check) and check(path) is True) or untrusted_recording_path(path)
                    or not math.isclose(float(row["start_epoch"]) - recording_video_lead(row),
                                        clocks[path], rel_tol=0, abs_tol=1e-6)):
                return False
            found.add(path)
        # A point lookup or open fragment may never have been indexed.
        # Losing an indexed row is different from reading such a fragment.
        required = clocks.keys() if prefetched is None else clocks.keys() & {r.get("path") for r in prefetched}
        return found >= required

    def _gap_current(
        self, cuts: tuple[dict, ...], origins: dict[str, float], prefetched: list[dict],
        epoch: float, plan: tuple[float, ...],
    ) -> bool:
        # At a plan edge, one of the cuts may have no requested sample.
        # Verify storage and its clock without adding an observation.
        extra = {}
        for row in cuts:
            if row["path"] in origins:
                continue
            found = self.recorder.recording_at(self.camera.id, row["start_epoch"])
            if not found or _recording_coverage([found]) != _recording_coverage([row]):
                return False
            extra[row["path"]] = row["start_epoch"] - recording_video_lead(row)
        if extra and not self._clocks_current(extra, epoch, plan, prefetched):
            return False
        # Validation can extend the playable end without moving the source
        # clock. Recheck the index only for a potentially terminal gap.
        current = self._prefetch_recording_rows(event_epoch=epoch, planned_offsets=plan)
        return _recording_coverage(current) == _recording_coverage(prefetched)

    def recorded_look_covers(
        self,
        event_at: datetime,
        qualification: dict[str, Any],
    ) -> tuple[float, float]:
        """The requested interval, before the sampler reports actual coverage.

        They run from the start of its unbroken samples to shortly before the
        end, so that what happens after each of them is sampled as well.
        """
        stages, retry_seconds, *_ = resolve_recorded_refinement_plan(
            self.detector.config, qualification=qualification, event_at=event_at,
            camera_id=self.camera.id,
        )
        if retry_seconds == 0:
            # Without retries only the first stage is read.
            stages = stages[:1]
        return _recorded_window(event_at.timestamp(), _flatten_refinement_stages(stages))

    def _index_refresh_ticket(self) -> int | None:
        """Newest discovery request for this camera, where the recorder issues them."""
        ticket = getattr(self.recorder, "recording_edge_refresh_ticket", None)
        if not callable(ticket) or not callable(
            getattr(self.recorder, "wait_for_recording_edge_refresh", None)
        ):
            return None
        return int(ticket(self.camera.id))

    def _reads_open_segments(self) -> bool:
        reads_open = getattr(self.recorder, "reads_open_segments", None)
        return bool(callable(reads_open) and reads_open(self.camera.id))

    def _predicted_index_epoch(self, target: float, settle_seconds: float) -> float:
        ready = target + settle_seconds
        if self._reads_open_segments():
            # Readable as soon as its fragment is written; no wait for the
            # segment to close and be indexed.
            return max(ready, target + RECORDED_OPEN_SEGMENT_READY_SECONDS)
        segment = float(getattr(self.recorder, "segment_seconds", 0.0) or 0.0)
        rows_between = getattr(self.recorder, "recording_rows_between", None)
        if segment <= 0 or not callable(rows_between):
            return ready
        try:
            rows = rows_between(
                self.camera.id, target - 4.0 * segment, target + segment, "main",
                discover_missing=False,
            )
        except Exception:
            LOGGER.debug("recording readiness lookup unavailable for %s", self.camera.id, exc_info=True)
            return ready
        ends = [float(row["end_epoch"]) for row in rows if row.get("end_epoch") is not None]
        if not ends:
            return ready
        latest = max(ends)
        if target <= latest:
            return ready
        closes = latest + math.ceil((target - latest) / segment) * segment
        return max(ready, min(closes, target + segment) + RECORDED_SEGMENT_INDEX_MARGIN_SECONDS)

    def _route_media_missing(self, epoch: float, offsets: tuple[float, ...]) -> bool:
        """Check the current plan without a decoder, inference or discovery wait."""
        check_evidence_cancellation()
        missing = getattr(self.recorder, "recording_plan_missing", None)
        if not callable(missing):
            return False
        try:
            return missing(self.camera.id, tuple(epoch + offset for offset in offsets)) is True
        except EvidenceWorkPreempted:
            raise
        except Exception:
            # This is an optimization. An uncertain index must not disable
            # normal point lookups, discovery or open-segment recovery.
            LOGGER.debug("recording availability unknown for %s", self.camera.id, exc_info=True)
            return False

    def detect(
        self,
        event_at: datetime,
        qualification: dict[str, Any] | None = None,
    ) -> RecordedDetectionResult:
        confirming_scene = bool(qualification and qualification.get("scene_confirmation"))
        if qualification and qualification.get("scene_discovery") and not confirming_scene:
            live = self._live_discovery_result(event_at)
            if live is not None:
                return live
        (
            stages,
            retry_seconds,
            settle_seconds,
            retry_interval_seconds,
            representative_timeout_seconds,
        ) = resolve_recorded_refinement_plan(
            self.detector.config,
            qualification=qualification,
            event_at=event_at,
            camera_id=self.camera.id,
        )
        # Zero disables retries. Keep one bounded read of the available
        # stage, still respecting a caller's shorter (or expired) deadline.
        single_pass = retry_seconds == 0
        if single_pass:
            retry_seconds = RECORDED_DECODE_TIMEOUT_SECONDS
        sampling = qualification.get("evidence_sampling", {}) if isinstance(qualification, dict) else {}
        minimum_last_offset = None
        if isinstance(sampling, dict):
            try:
                requested = float(sampling.get("minimum_last_offset_seconds"))
                if math.isfinite(requested):
                    minimum_last_offset = min(max(_flatten_refinement_stages(stages)), max(0.0, requested))
            except (TypeError, ValueError):
                pass
            try:
                timeout = float(sampling.get("timeout_seconds"))
                if math.isfinite(timeout) and timeout >= 0:
                    retry_seconds = min(retry_seconds, timeout)
            except (TypeError, ValueError):
                pass
        route_dense = bool(
            qualification
            and isinstance(qualification.get("features"), dict)
            and isinstance(
                qualification["features"].get("route_detection_watch"), dict
            )
            and len(_flatten_refinement_stages(stages))
            > refinement_frame_count(
                _coerce_refinement_stages(self.detector.config.event_refinement_stages)
                or RECORDED_EVENT_FRAME_STAGES
            )
        )
        resumable = bool(
            qualification
            and qualification.get("refinement_split_allowed")
            and not confirming_scene
            and not qualification.get("scene_discovery")
            and minimum_last_offset is None
        )
        start_stage = 0
        previous = (qualification or {}).get("sampled_look")
        route_window = (qualification or {}).get("route_requested_window")
        policy = self._look_policy(stages, single_pass) if resumable or route_window else None
        if resumable:
            try:
                start_stage = min(max(0, int(qualification.get("refinement_resume_stage") or 0)), len(stages) - 1)
            except (TypeError, ValueError):
                start_stage = 0
            if start_stage and not self.sampled_look_current(
                event_at, qualification, previous, resume_stage=start_stage,
            ):
                # Older checkpoints omitted suppressed boxes or source clocks.
                start_stage = 0
        # Under a sustained outage, let one request pay for discovery
        # during each retry round. Every occurrence still inspects its own
        # current sources. Never shortcut an open tail or a partial read.
        attempt = (qualification or {}).get("route_refinement_attempt")
        watch = (qualification or {}).get("detection_intent_id")
        route_probe = bool(
            route_window and attempt and watch and not single_pass
            and not confirming_scene and not qualification.get("scene_discovery")
        )
        if route_probe:
            # A retry can overtake a new request. Keep one hint for each
            # round so interleaving cannot repeatedly restart discovery.
            gap_key = (watch, min(2, attempt))
            plan = _flatten_refinement_stages(stages[start_stage:])
            epoch = event_at.timestamp()
            tail = epoch + max(plan)
            recent_until = self._route_gaps.get(gap_key, 0.0)
            started = time.monotonic()
            # A late index entry is indistinguishable from an outage until
            # the retry budget expires. Poll only availability, backing off
            # between claims, and keep the final discovery round intact.
            # A second look already sampled a prefix. Check the far end
            # independently so an indexed prefix cannot hide a missing tail.
            second = isinstance(sampling, dict) and sampling.get("second_look")
            since = qualification.get("route_gap_since")
            now = time.time()
            if (
                qualification.get("refinement_split_allowed") and (second or not sampling)
                and isinstance(since, (int, float)) and 0 <= now - since < retry_seconds
                and self._route_media_missing(epoch, (max(plan),) if second else plan)
            ):
                wake = min(since + retry_seconds, now + max(2.0, now - since))
                return replace(
                    self._result(None, [], "", {}, started, refinement_pending=False),
                    resume_stage=start_stage, resume_at=wake,
                    sampled_look=previous if start_stage else None,
                )
            if (
                not start_stage and not sampling and started < recent_until
                and (resumable or tail + settle_seconds <= time.time())
                and self._route_media_missing(epoch, plan)
            ):
                timing = {"recording_wait_ms": (time.monotonic() - started) * 1000,
                          "detector_request_ms": 0.0, "detection_enrichment_ms": 0.0}
                if tail + settle_seconds > time.time():
                    # The prefix is absent and the tail is not due yet.
                    # Return the worker immediately, preserving the attempt.
                    return replace(
                        self._result(None, [], "", timing, started, refinement_pending=False),
                        resume_stage=0, resume_at=self._predicted_index_epoch(tail, settle_seconds),
                    )
                return replace(
                    self._live_fallback_result(epoch, timing, started, False),
                    sampling_failure=SamplingFailure.NOT_READY,
                    recording_gap=True,
                )
        analysis = None
        if confirming_scene and watch:
            analysis = self._scene_predictions()
        if route_probe and policy and qualification:
            analysis = self._route_predictions(policy, bool(qualification.get("route_siblings_pending")))
        result = self._detect(
            event_at,
            stages=stages,
            retry_seconds=retry_seconds,
            single_pass=single_pass,
            settle_seconds=settle_seconds,
            retry_interval_seconds=retry_interval_seconds,
            representative_timeout_seconds=representative_timeout_seconds,
            allow_representative_refinement=not confirming_scene,
            refinement_pending=False,
            route_dense=route_dense,
            minimum_last_offset_seconds=minimum_last_offset,
            preserve_confirmation_counts=bool(qualification and qualification.get("scene_discovery")),
            scene_confirmation=confirming_scene,
            scene_request=qualification if confirming_scene and watch else None,
            start_stage=start_stage,
            split_allowed=resumable,
            skip_missing_samples=bool(isinstance(sampling, dict) and sampling.get("second_look")),
            on_first=qualification.on_first if isinstance(qualification, RecordedRefinement) else None,
            gallery_request=(qualification or {}).get("evidence_gallery"),
            route_probe=route_probe,
            route_analysis=analysis,
        )
        if route_probe and result.frame is None and (
            result.sampling_failure == SamplingFailure.NOT_READY
            or (result.resume_stage == 0 and result.resume_at is not None)
        ) and self._route_media_missing(epoch, plan):
            # Bound sharing to one discovery budget, measured from a real
            # probe. A follower can never extend the hint by itself.
            # Alternating watches must not evict one another on every turn.
            # Bound the cache to 64 watch and retry round pairs.
            if gap_key not in self._route_gaps and len(self._route_gaps) >= 64:
                del self._route_gaps[min(self._route_gaps, key=self._route_gaps.get)]
            self._route_gaps[gap_key] = time.monotonic() + RECORDED_EVENT_RETRY_SECONDS
            if result.resume_at is None and tail + settle_seconds <= time.time():
                result = replace(result, recording_gap=True)
        # A closed gap supplies no offsets. Ending its retries still relies
        # on the policy and on the empty prefix of a resumed pass.
        if policy and (result.sampled_offsets or result.sampling_failure == SamplingFailure.GAP) and (
            policy != self._look_policy(stages, single_pass)
            or (start_stage and not self.sampled_look_current(
                event_at, qualification, previous, resume_stage=start_stage,
            ))
        ):
            result = replace(result, sampled_offsets=(), sampled_clocks=None, recording_gap=False,
                             sampling_failure=SamplingFailure.INCOMPLETE)
        if result.sampled_offsets and not confirming_scene and not (qualification or {}).get("scene_discovery"):
            prior = previous if start_stage else {}
            offsets = tuple(prior.get("offsets", ())) + result.sampled_offsets
            clocks = {**prior.get("clocks", {}), **(result.sampled_clocks or {})}
            epoch = event_at.timestamp()
            window = _recorded_window(epoch, offsets)
            # Slot count alone is insufficient. Many requested positions can
            # all decode the very same late picture, even on ordinary probes.
            low, high = route_window or (epoch, epoch)
            valid = result.resume_at is not None or (window[0] <= low and window[1] >= high)
            look = None
            if valid and policy and clocks and not result.had_raw_observations:
                look = {
                    "version": 2, "policy": policy, "event_epoch": epoch,
                    "resume_stage": result.resume_stage or 0, "offsets": offsets, "clocks": clocks,
                }
            result = replace(
                result, sampled_offsets=offsets if valid else (), sampled_look=look,
                sampled_window=window if route_window and valid and result.resume_at is None else None,
                sampling_failure=result.sampling_failure if valid else SamplingFailure.INCOMPLETE,
            )
        if confirming_scene and result.resume_at is None:
            batches = [o for o in result.objects if o.get("status") == "scene_observations"]
            missing_batch = not any(batch.get("samples") for batch in batches)
            if missing_batch:
                batch = {"status": "scene_observations", "observations": [],
                         "samples": _scene_sample_records([], [], event_at.timestamp(), self.camera.id,
                                                          _flatten_refinement_stages(stages)),
                         "coverage": {"state": "incomplete", "sampled_frames": 0}}
                result = replace(result, objects=[*result.objects, batch])
                batches = [batch]
            if result.sampling_failure:
                for batch in batches:
                    for sample in batch.get("samples", ()):
                        if sample["status"] == "failed":
                            metadata = sample["metadata"]
                            metadata["sampling_failure"] = str(result.sampling_failure)
                            # A rejected pass without retained samples has one
                            # cause. A partial pass can have distinct failures
                            # in each slot, including frames never inferred.
                            if not metadata.get("reason") or (
                                missing_batch and result.sampling_failure != SamplingFailure.INCOMPLETE
                            ):
                                metadata["reason"] = str(result.sampling_failure)
        return result

    def _annotate_live_objects(
        self,
        objects: list[dict[str, Any]],
        sample: TimestampedLiveFrame,
        *,
        frame_source: str,
        frame_age: float | None = None,
    ) -> None:
        """Apply the same provenance and zone guard to every live-frame path."""
        trusted = bool(sample.geometry_trusted)
        unaligned_zones = not trusted and any(
            zone.enabled and zone.behavior in {"incident", "ignore"} and len(zone.points) >= 3
            for zone in self.camera.zones
        )
        for detected in objects:
            if not isinstance(detected, dict):
                continue
            if frame_source == "live_discovery" and not detected.get("label"):
                continue
            detected.update({
                "frame_source": frame_source,
                "frame_captured_at_epoch": round(float(sample.captured_at_epoch), 6),
                "frame_sequence": sample.sequence,
                "camera_generation": sample.camera_generation,
                "capture_generation": sample.capture_generation,
                "frame_geometry_trusted": trusted,
            })
            if frame_age is not None:
                detected["provisional_detection"] = True
                detected["frame_age_ms"] = round(max(0.0, frame_age) * 1000.0, 3)
            if unaligned_zones and detected.get("label"):
                # Preserve full-frame eligibility only if it does not depend
                # on a polygon or its lower confidence threshold.
                required = zone_geometry_required(
                    self.camera, str(detected["label"]), self.detector.config.require_incident_zone,
                )
                provisional = bool(detected.get("incident_eligible"))
                threshold = detected.get("confidence_threshold", self.detector.config.confidence_threshold)
                confident = _confidence(detected) >= threshold
                eligible = provisional and confident and not required
                detected.update({
                    "provisional_zone_eligible": provisional,
                    "fast_geometry_untrusted": True,
                    "incident_eligible": eligible,
                    "confidence_eligible": confident,
                    "spatial_zone_eligible": not required,
                    "zone_eligible": eligible,
                    "zone_admission_reason": (
                        "untrusted_geometry" if required else "full_frame" if confident else "below_confidence"
                    ),
                    "zones": [], "zone_matches": [], "spatial_zones": [], "spatial_zone_matches": [],
                })
                for key in ("zone_point", "depth_zone_matched", "depth_zone_filtered"):
                    detected.pop(key, None)

    @staticmethod
    def _live_frame_is_fresh(sample: TimestampedLiveFrame, capture_age: float) -> bool:
        return (
            time.monotonic() - sample.received_at_monotonic <= FAST_LIVE_FRAME_MAX_AGE_SECONDS
            and capture_age <= FAST_LIVE_FRAME_MAX_CAPTURE_AGE_SECONDS
        )

    def _live_discovery_result(self, event_at: datetime) -> RecordedDetectionResult | None:
        """Sample fresh capture through shared inference without waiting for segment closure.

        Delayed/replayed jobs must still read their original recorded interval;
        a current image is not evidence of an old scene.
        """
        started = time.monotonic()
        with self._scene_frames_lock:
            sample = next((frame for frame in reversed(self._scene_frames)
                           if abs(frame.captured_at_epoch - event_at.timestamp()) <= 1e-6), None)
        retained = sample is not None
        if sample is None:
            sample = self.timestamped_live_frame_provider() if self.timestamped_live_frame_provider else None
        sample = self._timestamped_sample(sample)
        if sample is None:
            return None
        captured = float(sample.captured_at_epoch)
        age = time.time() - captured
        if not (
            sample.source == "live" and sample.sequence > 0
            and sample.camera_generation > 0 and sample.capture_generation > 0
            and math.isfinite(captured) and math.isfinite(sample.received_at_monotonic)
            and age >= -FAST_LIVE_FRAME_FUTURE_TOLERANCE_SECONDS
            and (retained or self._live_frame_is_fresh(sample, age))
            and abs(captured - event_at.timestamp()) <= RECORDED_LIVE_FALLBACK_EVENT_TOLERANCE_SECONDS
        ):
            return None
        timing = {"detector_request_ms": 0.0, "detection_enrichment_ms": 0.0}
        objects = self._detect_objects(sample.frame, timing=timing, workload="refinement")
        self._annotate_live_objects(objects, sample, frame_source="live_discovery")
        observations = [observation for detected in objects
                        if (observation := scene_observation(
                            detected, captured_at_epoch=captured, frame_source="live_discovery",
                        )) is not None]
        # Use the same confirmation policy as recorded discovery. One acquired
        # observation belongs to the scene even when it cannot justify an alert.
        _, presented = _temporal_consensus(
            [_RecordedDetectionSample(captured - event_at.timestamp(), sample.frame, objects, "")],
            self.detector.config.event_confirmation_frames,
            dict(self.detector.config.event_class_confirmation_frames),
        )
        return self._result(
            sample.frame, presented, "", timing, started, refinement_pending=False,
            frame_captured_at_epoch=captured, frame_source="live_discovery",
            scene_observations=observations,
        )

    def detect_initial(
        self,
        event_at: datetime,
        evidence: dict[str, Any] | None = None,
    ) -> RecordedDetectionResult:
        """Run one strictly fresh live-frame check and always refine later.

        Finalized recordings intentionally lag the live edge by a segment. The
        initial security path must not wait for that boundary. A stale or
        unavailable live frame therefore produces a provisional no-frame result
        rather than cancelling the authoritative recorded refinement.
        """
        workflow_started = time.monotonic()
        timing = {
            "recording_wait_ms": 0.0,
            "frame_decode_ms": 0.0,
            "detector_request_ms": 0.0,
            "detection_enrichment_ms": 0.0,
            "temporal_confirmation_wait_ms": 0.0,
            "recording_batch_processes": 0.0,
            "recording_fallback_samples": 0.0,
            "recording_samples_requested": 0.0,
            "recording_samples_decoded": 0.0,
        }
        evidence_provider = self.timestamped_evidence_frame_provider
        provider = self.timestamped_live_frame_provider
        evidence_token = evidence or {}
        has_evidence_token = bool(
            evidence_token.get("evidence_frame_at_epoch") is not None
            and int(evidence_token.get("evidence_frame_sequence") or 0) > 0
            and int(evidence_token.get("evidence_capture_generation") or 0) > 0
            and int(evidence_token.get("evidence_lifecycle_generation") or 0) > 0
        )
        evidence_required = bool(evidence_token.get("evidence_frame_required"))
        if has_evidence_token:
            sample = (
                evidence_provider(evidence_token)
                if evidence_provider is not None
                else None
            )
        elif evidence_required:
            sample = None
        else:
            sample = provider() if provider is not None else None
        sample = self._timestamped_sample(sample)
        if sample is None:
            return self._result(
                None,
                [{"status": "fast_frame_unavailable", "frame_source": "live_fast_path"}],
                "",
                timing,
                workflow_started,
                refinement_pending=True,
            )
        frame = sample.frame
        captured_at = float(sample.captured_at_epoch)
        sequence = int(sample.sequence)
        generation = int(sample.camera_generation)
        capture_generation = int(sample.capture_generation)
        source = str(sample.source or "live")
        provenance_valid = bool(
            source == "live"
            and sequence > 0
            and generation > 0
            and capture_generation > 0
            and math.isfinite(float(sample.received_at_monotonic))
        )
        if not math.isfinite(float(captured_at)) or not provenance_valid:
            return self._result(
                None,
                [{
                    "status": "fast_frame_invalid_provenance",
                    "frame_source": "live_fast_path",
                    "frame_sequence": sequence,
                    "camera_generation": generation,
                    "capture_generation": capture_generation,
                }],
                "",
                timing,
                workflow_started,
                refinement_pending=True,
            )
        frame_age = time.time() - float(captured_at)
        if (
            not self._live_frame_is_fresh(sample, frame_age)
            or frame_age < -FAST_LIVE_FRAME_FUTURE_TOLERANCE_SECONDS
        ):
            return self._result(
                None,
                [{
                    "status": "fast_frame_stale",
                    "frame_source": "live_fast_path",
                    "frame_age_ms": round(frame_age * 1000.0, 3),
                }],
                "",
                timing,
                workflow_started,
                refinement_pending=True,
            )
        objects = self._detect_objects(
            frame,
            timing=timing,
            workload="initial",
        )
        self._annotate_live_objects(objects, sample, frame_source="live_fast_path", frame_age=frame_age)
        return self._result(
            frame,
            objects,
            "",
            timing,
            workflow_started,
            refinement_pending=True,
            frame_captured_at_epoch=float(captured_at),
            frame_source="live_fast_path",
            # An empty but successful look has no boxes to carry its provenance.
            live_capture_session=(
                f"{self._live_session}:{generation}:{capture_generation}"
                if sample.geometry_trusted and not detection_failure(objects) else ""
            ),
            # When the video arrived here, not a time from the camera.
            frame_timestamp_exact=False,
        )

    def _detect(
        self,
        event_at: datetime,
        *,
        stages: tuple[tuple[float, ...], ...],
        retry_seconds: float,
        single_pass: bool = False,
        allow_representative_refinement: bool,
        refinement_pending: bool,
        route_dense: bool = False,
        settle_seconds: float = RECORDED_EVENT_SETTLE_SECONDS,
        retry_interval_seconds: float = RECORDED_EVENT_RETRY_INTERVAL_SECONDS,
        representative_timeout_seconds: float = RECORDED_EVENT_REFINEMENT_TIMEOUT_SECONDS,
        minimum_last_offset_seconds: float | None = None,
        preserve_confirmation_counts: bool = False,
        scene_confirmation: bool = False,
        scene_request: dict | None = None,
        start_stage: int = 0,
        split_allowed: bool = False,
        skip_missing_samples: bool = False,
        route_probe: bool = False,
        route_analysis: _RouteAnalysis | None = None,
        gallery_request: dict | None = None,
        on_first: Callable[[RecordedDetectionResult], bool] | None = None,
    ) -> RecordedDetectionResult:
        workflow_started = time.monotonic()
        timing = {
            "recording_wait_ms": 0.0,
            "frame_decode_ms": 0.0,
            "detector_request_ms": 0.0,
            "detection_enrichment_ms": 0.0,
            "temporal_confirmation_wait_ms": 0.0,
            "recording_batch_processes": 0.0,
            "recording_fallback_samples": 0.0,
            "recording_samples_requested": 0.0,
            "recording_samples_decoded": 0.0,
            "decode_budget_wait_ms": 0.0,
            "refinement_early_exit_skipped": 0.0,
            "refinement_route_dense_plan": float(route_dense),
            "recording_open_segment_lookups": 0.0,
            "recording_index_hole_lookups": 0.0,
        }
        event_epoch = event_at.timestamp()
        planned_offsets = _flatten_refinement_stages(stages)
        timing["refinement_plan_samples"] = float(len(planned_offsets))
        initial_offsets = stages[0]
        adaptive_initial_offsets = tuple(
            offset for offset in (0.0, 0.5, -0.5) if offset in initial_offsets
        )
        newest_initial_offset = (
            max(adaptive_initial_offsets)
            if adaptive_initial_offsets
            and self.detector.config.recorded_adaptive_sampling
            else max(initial_offsets)
        )
        newest_needed = (
            event_epoch
            + newest_initial_offset
            + settle_seconds
        )
        wait_seconds = max(0.0, newest_needed - time.time()) if start_stage == 0 else 0.0
        if wait_seconds > 0 and not single_pass:
            slept = min(wait_seconds, 3.0)
            remaining_wait = slept
            while remaining_wait > 0:
                check_evidence_cancellation()
                pause = min(remaining_wait, 0.05)
                time.sleep(pause)
                remaining_wait -= pause
            timing["temporal_confirmation_wait_ms"] += slept * 1000.0

        deadline = time.monotonic() + max(0.0, retry_seconds)
        report_evidence_stage("recording_lookup")
        prefetched_rows = self._prefetch_recording_rows(
            event_epoch=event_epoch,
            planned_offsets=planned_offsets,
            timing=timing,
        )
        # A previous pass already evaluated every available slot after
        # recording began. Poll the index without reserving decode memory
        # until coverage changes. Reserve a full read before the deadline.
        gap_key = (scene_request or {}).get("detection_intent_id")
        if gap_key:
            coverage = (event_epoch, planned_offsets, _recording_coverage(prefetched_rows))
            reason = scene_request.get("scene_retry_reason")
            resume_at = scene_verification.next_verification_at(
                time.time(), deadline=scene_request.get("scene_deadline_epoch", 0), decode_seconds=retry_seconds,
            )
            if reason in (SamplingFailure.BEFORE_START, SamplingFailure.GAP) and resume_at is not None:
                with self._route_analysis_lock:
                    unchanged = self._scene_gaps.get(gap_key) == coverage
                if unchanged:
                    return RecordedDetectionResult(None, [], "", timing, resume_at=resume_at,
                                                   sampling_failure=SamplingFailure(reason))
        memory_lease = None
        budget = self.decode_budget
        if budget is not None:
            maximum_frames = refinement_frame_count(stages)
            # A job reading a segment that is not indexed yet has no rows; without
            # the camera's last decoded size it would reserve the 36 MiB
            # fallback per frame, every time, and shut every other job out of
            # the budget. Only the camera's first such job does (another
            # camera's frame size would be a guess), and cameras that do not
            # read open segments keep the fallback as before.
            frame_bytes = self._frame_bytes_for_rows(prefetched_rows) or (
                self._last_frame_bytes if self._reads_open_segments() else 0
            )
            if frame_bytes:
                budget.observe_frame_bytes(frame_bytes)
            budget_wait_started = time.monotonic()
            report_evidence_stage("decode_memory_wait")
            memory_lease = budget.reserve_workflow(
                maximum_frames=maximum_frames,
                frame_bytes=frame_bytes or None,
                camera_id=self.camera.id,
                incident_epoch=event_epoch,
                deadline=deadline,
                cancelled=self.stop_requested,
            )
            timing["decode_budget_wait_ms"] += (
                time.monotonic() - budget_wait_started
            ) * 1000.0
            if memory_lease is None:
                if self.stop_requested():
                    return self._result(
                        None,
                        [{"status": "cancelled"}],
                        "",
                        timing,
                        workflow_started,
                        refinement_pending=False,
                    )
                return self._result(
                    None,
                    [{"status": "no_recorded_frame", "reason": "decode_budget_timeout"}],
                    "",
                    timing,
                    workflow_started,
                    refinement_pending=refinement_pending,
                    sampling_failure=SamplingFailure.BUDGET,
                )

        first_pass = None
        if scene_request and not scene_request.get("scene_retry_reason") and route_analysis is not None:
            first_pass = _FirstScenePass(route_analysis)
        try:
            result = self._detect_with_budget(
                stages=stages,
                route_dense=route_dense,
                single_pass=single_pass,
                settle_seconds=settle_seconds,
                retry_interval_seconds=retry_interval_seconds,
                representative_timeout_seconds=representative_timeout_seconds,
                allow_representative_refinement=allow_representative_refinement,
                refinement_pending=refinement_pending,
                workflow_started=workflow_started,
                timing=timing,
                event_epoch=event_epoch,
                deadline=deadline,
                planned_offsets=planned_offsets,
                prefetched_rows=prefetched_rows,
                minimum_last_offset_seconds=minimum_last_offset_seconds,
                preserve_confirmation_counts=preserve_confirmation_counts,
                scene_confirmation=scene_confirmation,
                start_stage=start_stage,
                split_allowed=split_allowed,
                skip_missing_samples=skip_missing_samples,
                route_probe=route_probe,
                on_first=on_first,
                route_analysis=first_pass or route_analysis,
                gallery_request=gallery_request,
            )
            if first_pass and result.sampling_failure:
                first_pass.remember(result.timings_ms)
            if (gap_key and not scene_request.get("early_scene_confirmation")
                    and result.sampling_failure in (SamplingFailure.BEFORE_START, SamplingFailure.GAP)):
                with self._route_analysis_lock:
                    if self._scene_analysis is route_analysis:
                        self._scene_gaps[gap_key] = coverage
                        while len(self._scene_gaps) > 32:
                            self._scene_gaps.popitem(last=False)
            return result
        finally:
            if first_pass:
                first_pass.pending.clear()
            if memory_lease is not None:
                memory_lease.release()

    def _prefetch_recording_rows(
        self,
        *,
        event_epoch: float,
        planned_offsets: tuple[float, ...],
        timing: dict[str, float] | None = None,
    ) -> list[dict[str, Any]]:
        rows_between = getattr(self.recorder, "recording_rows_between", None)
        if not callable(rows_between):
            return []
        lookup_started = time.monotonic()
        try:
            return list(rows_between(
                self.camera.id,
                event_epoch + min(planned_offsets) - 1.0,
                event_epoch + max(planned_offsets) + 1.0,
                "main",
                discover_missing=False,
            ))
        except Exception:
            LOGGER.debug(
                "recording range prefetch unavailable for %s",
                self.camera.id,
                exc_info=True,
            )
            return []
        finally:
            if timing is not None:
                timing["recording_wait_ms"] += (time.monotonic() - lookup_started) * 1000.0

    @staticmethod
    def _frame_bytes_for_rows(rows: list[dict[str, Any]]) -> int:
        frame_bytes = 0
        for row in rows:
            path_value = str(row.get("path") or "")
            if not path_value:
                continue
            dimensions = mp4_video_dimensions(Path(path_value))
            if dimensions is None:
                continue
            width, height = dimensions
            frame_bytes = max(frame_bytes, width * height * 3)
        return frame_bytes

    def _detect_with_budget(
        self,
        *,
        stages: tuple[tuple[float, ...], ...],
        single_pass: bool = False,
        route_dense: bool = False,
        allow_representative_refinement: bool,
        refinement_pending: bool,
        workflow_started: float,
        timing: dict[str, float],
        event_epoch: float,
        deadline: float,
        planned_offsets: tuple[float, ...],
        prefetched_rows: list[dict[str, Any]],
        settle_seconds: float = RECORDED_EVENT_SETTLE_SECONDS,
        retry_interval_seconds: float = RECORDED_EVENT_RETRY_INTERVAL_SECONDS,
        representative_timeout_seconds: float = RECORDED_EVENT_REFINEMENT_TIMEOUT_SECONDS,
        minimum_last_offset_seconds: float | None = None,
        preserve_confirmation_counts: bool = False,
        scene_confirmation: bool = False,
        start_stage: int = 0,
        split_allowed: bool = False,
        skip_missing_samples: bool = False,
        route_probe: bool = False,
        route_analysis: _RouteAnalysis | _FirstScenePass | None = None,
        gallery_request: dict | None = None,
        on_first: Callable[[RecordedDetectionResult], bool] | None = None,
    ) -> RecordedDetectionResult:
        refinement_deadline: float | None = None
        samples_by_offset: dict[float, _RecordedDetectionSample] = {}
        samples_by_source_frame: dict[tuple, _RecordedDetectionSample] = {}
        required_by_stage: dict[int, tuple[float, ...]] = {}
        origins: dict[str, float] = {}
        had_raw_observations = False
        damaged_pictures = False
        gap_rechecked = False
        missing_media = False

        def missing_confirmation_offsets() -> tuple[float, ...] | None:
            # Several satisfied slots can share a source frame. Deduplicating
            # that evidence must not turn the other slots into failed reads.
            if not scene_confirmation:
                return None
            return tuple(offset for offset in planned_offsets if offset not in samples_by_offset)

        def ordered_samples() -> list[_RecordedDetectionSample]:
            # Different requested slots can resolve to one source frame. Keep
            # those slots satisfied, but count their shared evidence only once.
            unique: dict[int, _RecordedDetectionSample] = {}
            for offset in planned_offsets:
                sample = samples_by_offset.get(offset)
                if sample is not None:
                    unique.setdefault(id(sample), sample)
            return list(unique.values())

        failure: SamplingFailure | None = None

        def failed(reason: SamplingFailure) -> None:
            nonlocal failure
            if reason != SamplingFailure.FILE_MISSING or failure is None:
                failure = reason

        def next_look() -> tuple[float, float]:
            last = max(planned_offsets)
            return last, self._predicted_index_epoch(event_epoch + last, settle_seconds)

        def invalid_clock(discarded: RecordedDetectionResult | None = None) -> RecordedDetectionResult:
            if discarded is not None and discarded.gallery is not None:
                discarded.gallery.close()
            if scene_confirmation:
                # A live fallback cannot repair the requested recording clock.
                return self._result(None, [], "", timing, workflow_started,
                                    refinement_pending=False, sampling_failure=SamplingFailure.CLOCK)
            # A correction during refinement invalidates the consensus and
            # any partial checkpoint built from the earlier timestamps.
            return replace(
                self._live_fallback_result(event_epoch, timing, workflow_started, refinement_pending),
                sampling_failure=SamplingFailure.INCOMPLETE, next_look=next_look,
            )

        def sampled(
            result: RecordedDetectionResult, *, confirmed_prefix: bool = False,
        ) -> RecordedDetectionResult:
            if (any(sampler.time_uncertain(p) for p in origins)
                    or not self._clocks_current(origins, event_epoch, planned_offsets, prefetched_rows)):
                return invalid_clock(result)
            requested = stages[:1] if single_pass else stages[start_stage:]
            complete = all(offset in samples_by_offset for stage in requested for offset in stage)
            # A fallback seek can return the same frame for many slots. The
            # requested times are not observations without decoder timestamps.
            successful = tuple(sample.offset for sample in samples if sample.exact_timestamp)
            issue = None
            closed_gap = False
            visited_all_stages = len(required_by_stage) == len(requested) and time.monotonic() < deadline
            if any(detection_failure(sample.objects) for sample in samples):
                issue = SamplingFailure.INFERENCE
            elif damaged_pictures:
                # Exact timestamps do not prove that a decoder recovered
                # all picture data. Preserve sightings, withhold coverage.
                issue = SamplingFailure.DECODE
            elif not complete or len(successful) != len(samples):
                issue = failure or SamplingFailure.INCOMPLETE
                if (not failure and not complete and len(successful) == len(samples)
                        and origins.keys() <= {r["path"] for r in prefetched_rows}):
                    # A resumed pass already verified its prefix. Only the
                    # remaining stages can have missing samples in this pass.
                    missing = tuple(
                        event_epoch + t for stage in requested for t in stage if t not in samples_by_offset
                    )
                    if scene_confirmation:
                        issue = _closed_recording_gap(prefetched_rows, missing) or issue
                    elif visited_all_stages and not had_raw_observations:
                        cuts = _adjacent_gap_cuts(prefetched_rows, missing)
                        if cuts:
                            if not self._gap_current(cuts, origins, prefetched_rows, event_epoch, planned_offsets):
                                return invalid_clock(result)
                            issue = SamplingFailure.GAP
                            closed_gap = True
            return replace(
                result, sampling_failure=issue,
                recording_gap=closed_gap or (
                    missing_media and failure is None and issue == SamplingFailure.INCOMPLETE
                    and not complete and len(successful) == len(samples) and visited_all_stages
                ),
                sampled_offsets=successful if issue is None else (),
                sampled_clocks=origins if issue is None else None,
                had_raw_observations=had_raw_observations,
                confirmed_early=(
                    confirmed_prefix and not complete and failure is None
                    and issue == SamplingFailure.INCOMPLETE and len(successful) == len(samples)
                ),
                next_look=next_look if not complete and not single_pass and not closed_gap else None,
            )

        samples: list[_RecordedDetectionSample] = []
        confirmation_limit = 5 if preserve_confirmation_counts else len(planned_offsets)
        default_required = max(
            1,
            min(
                confirmation_limit,
                self.detector.config.event_confirmation_frames,
            ),
        )
        class_confirmations = {
            str(label).strip().lower(): max(
                1,
                min(confirmation_limit, int(confirmations)),
            )
            for label, confirmations in dict(
                self.detector.config.event_class_confirmation_frames
            ).items()
        }
        evidence_cache = _RecordedEvidenceCache(default_required, class_confirmations)
        # Cover-image recovery needs a later, settled view.  The early bridge
        # improves temporal confirmation but must not replace that recovery
        # pass when its subject is still clipped or obscured.
        representative_stage_index = next(
            (
                stage_index
                for stage_index, stage_offsets in enumerate(stages[1:], start=1)
                if any(math.isclose(offset, 4.0, abs_tol=0.001) for offset in stage_offsets)
            ),
            None,
        )
        if representative_stage_index is None and len(stages) > 1:
            representative_stage_index = 1
        representative_refinement_requested = False
        def frame_reader(
            path: Path,
            offset_seconds: float,
            *,
            deadline: float | None = None,
        ) -> Frame | None:
            return self._read_recorded_frame(
                path,
                offset_seconds,
                deadline=deadline,
                incident_epoch=event_epoch,
                budget_wait_sink=timing,
                failed=failed,
            )

        def batch_frame_reader(
            path: Path,
            offsets_seconds: list[float],
            *,
            deadline: float | None = None,
            tail: _BatchTail | None = None,
        ) -> tuple[dict[float, _DecodedRecordedFrame], int]:
            return self._read_recorded_frames(
                path,
                offsets_seconds,
                tail=tail,
                deadline=deadline,
                incident_epoch=event_epoch,
                budget_wait_sink=timing,
                failed=failed,
            )

        sampler = _EventRecordedSampler(
            camera_id=self.camera.id,
            recorder=self.recorder,
            frame_reader=frame_reader,
            batch_frame_reader=batch_frame_reader,
            rows=prefetched_rows,
            may_follow_cut=lambda: failure is None and not self.stop_requested(),
        )

        progressive_route = (
            route_dense and not single_pass and self.detector.config.recorded_adaptive_sampling
        )
        requires_pair = default_required >= 2 and 1 not in class_confirmations.values()
        first_reported = False
        accepted_prefix = None
        checking_peer = False
        for stage_index, stage_offsets in enumerate(stages):
            if stage_index < start_stage:
                continue
            if (
                representative_refinement_requested
                and representative_stage_index is not None
                and 0 < stage_index < representative_stage_index
            ):
                continue
            if (
                split_allowed
                and stage_index > start_stage
                and not representative_refinement_requested
                and all(offset in samples_by_offset and samples_by_offset[offset].exact_timestamp
                        and not detection_failure(samples_by_offset[offset].objects)
                        for stage in stages[start_stage:stage_index] for offset in stage)
                # Never checkpoint a suppressed box as an empty prefix.
                and not had_raw_observations
                and not damaged_pictures
                and not any(sampler.time_uncertain(p) for p in {item.recording_path for item in samples})
            ):
                resume_at = self._predicted_index_epoch(event_epoch + max(stage_offsets), settle_seconds)
                if resume_at - time.time() > RECORDED_SPLIT_MINIMUM_WAIT_SECONDS:
                    if not self._clocks_current(origins, event_epoch, planned_offsets, prefetched_rows):
                        return invalid_clock()
                    timing["refinement_resume_stage"] = float(stage_index)
                    return replace(
                        self._result(
                            None, [{"status": "refinement_resumes_later"}], "",
                            timing, workflow_started, refinement_pending=False,
                        ),
                        resume_stage=stage_index,
                        resume_at=resume_at,
                        sampled_offsets=tuple(sample.offset for sample in samples),
                        sampled_clocks=origins,
                    )
            adaptive_stage = bool(
                stage_index == 0
                and not scene_confirmation
                and self.detector.config.recorded_adaptive_sampling
            )
            if adaptive_stage:
                preferred_order = (0.0, 0.5, -0.5, -1.0, 1.0)
                ordered_stage_offsets = tuple(
                    offset for offset in preferred_order if offset in stage_offsets
                ) + tuple(
                    offset for offset in stage_offsets if offset not in preferred_order
                )
                adaptive_limit = 1
            else:
                ordered_stage_offsets = stage_offsets
                adaptive_limit = len(stage_offsets)
            # A just-closed segment is usually not indexed yet: the first miss
            # asks the indexer for it. Wait for that discovery rather than a
            # full retry interval, then re-read without asking again. If the
            # row is still absent (segment still open, discovery failed), the
            # plain interval resumes, so discovery is requested no more often.
            attempted: set[float] = set()
            index_refresh_wait_available = True
            reread_after_discovery = False
            missing_retried = False
            while True:
                if self.stop_requested():
                    return self._result(
                        None,
                        [{"status": "cancelled"}],
                        "",
                        timing,
                        workflow_started,
                        refinement_pending=False,
                    )
                index_ticket_before = self._index_refresh_ticket()
                sampler.request_index_refresh = not reread_after_discovery
                sampler.open_segment_pending = False
                sampler.open_read_failed = False
                reread_after_discovery = False
                stage_deadline = min(
                    deadline,
                    refinement_deadline
                    if refinement_deadline is not None
                    else deadline,
                )
                recording_missing = False
                index_missing = False
                last_missing: float | None = None
                future_sample = False
                earliest_due = math.inf
                stage_consensus = False
                pending_by_path: dict[Path, list[tuple[float, float, dict[str, Any]]]] = {}
                requested_stage_offsets = ordered_stage_offsets[:adaptive_limit]
                required_count = len(requested_stage_offsets)
                for sample_offset in requested_stage_offsets:
                    if sample_offset in samples_by_offset or sample_offset in attempted:
                        continue
                    if single_pass:
                        attempted.add(sample_offset)
                    if time.monotonic() >= stage_deadline:
                        break
                    target_epoch = event_epoch + sample_offset
                    if target_epoch + settle_seconds > time.time():
                        future_sample = True
                        earliest_due = min(earliest_due, target_epoch + settle_seconds)
                        continue
                    lookup_started = time.monotonic()
                    open_pending_before = sampler.open_segment_pending
                    sampler.open_segment_pending = False
                    row = sampler.recording_at(target_epoch)
                    waits_on_open_segment = sampler.open_segment_pending
                    sampler.open_segment_pending = open_pending_before or waits_on_open_segment
                    timing["recording_wait_ms"] += (
                        time.monotonic() - lookup_started
                    ) * 1000.0
                    if row is None:
                        if sampler.time_rejected:
                            # This immutable generation has lost its clock.
                            # A fresh index cannot repair the same cut.
                            failed(SamplingFailure.CLOCK if scene_confirmation else SamplingFailure.INCOMPLETE)
                            attempted.add(sample_offset)
                            continue
                        recording_missing = True
                        last_missing = target_epoch if last_missing is None else max(last_missing, target_epoch)
                        # A miss in the index asked for a discovery. Looking
                        # again every 0.25 s would ask for four a second.
                        index_missing = index_missing or not waits_on_open_segment
                        continue
                    if row.get("start_epoch") is None:
                        continue
                    frame_offset = _recording_file_offset(row, target_epoch)
                    pending_by_path.setdefault(Path(str(row["path"])), []).append(
                        (sample_offset, frame_offset, row)
                    )

                sampler.request_index_refresh = True
                timing["recording_open_segment_lookups"] = float(sampler.open_segment_lookups)
                batches = list(pending_by_path.items())
                if (
                    progressive_route and stage_index > start_stage
                    and not representative_refinement_requested
                    and minimum_last_offset_seconds is None and len(batches) == 1
                ):
                    # A subject first seen at the previous stage's edge can
                    # confirm on the very next frame. Keep the rest queued in
                    # order until the normal consensus check decides otherwise.
                    path, pending = batches[0]
                    previous = samples_by_offset.get(stages[stage_index - 1][-1])
                    if (
                        len(pending) >= 3 and not pending[0][2].get("open")
                        and pending[0][0] == stage_offsets[0]
                        and previous is not None
                        and any(
                            _is_confirming_detection(obj)
                            and class_confirmations.get(str(obj["label"]).strip().lower(), default_required) == 2
                            for obj in previous.objects
                        )
                        # A lingering unconfirmed subject must not split every batch.
                        and not any(sample.objects for sample in samples if sample is not previous)
                    ):
                        batches = [(path, pending[:1]), (path, pending[1:])]
                for path, pending in batches:
                    if stage_consensus:
                        timing["refinement_early_exit_skipped"] += float(len(pending))
                        continue
                    open_segment = bool(pending[0][2].get("open"))
                    # Dimensions are cached per file size, so a growing file is
                    # asked once per job, not once per pass.
                    if self.decode_budget is not None and (
                        not open_segment or sampler.first_read_of_open(path)
                    ):
                        dimensions = mp4_video_dimensions(path)
                        if dimensions is not None:
                            width, height = dimensions
                            self.decode_budget.observe_frame_bytes(width * height * 3)
                    decode_started = time.monotonic()
                    prefetch: tuple[float, ...] = ()
                    if adaptive_stage and not single_pass and not open_segment and adaptive_limit < len(ordered_stage_offsets):
                        # Keep the initial read to the core. Once it is empty,
                        # both outer samples need a look for a two-frame track.
                        # Decode them together only on the same settled cut.
                        need_edges = (
                            (abs(pending[0][0]) == 1.0 and not had_raw_observations and requires_pair)
                            or (minimum_last_offset_seconds is not None and minimum_last_offset_seconds >= 1.0)
                        )
                        radius = 1.0 if progressive_route and need_edges else 0.5
                        row = pending[0][2]
                        ready_through = time.time() - settle_seconds
                        prefetch = tuple(
                            _recording_file_offset(row, event_epoch + offset)
                            for offset in ordered_stage_offsets[adaptive_limit:]
                            if abs(offset) <= radius and event_epoch + offset <= ready_through
                            and sampler.recording_at(event_epoch + offset, indexed_only=True) is row
                        )
                    frames, batch_processes, fallback_count = sampler.frames_at(
                        path,
                        [frame_offset for _, frame_offset, _ in pending],
                        deadline=stage_deadline,
                        prefetch=prefetch,
                        **({"single_frame_fallback": False} if open_segment else {}),
                    )
                    if open_segment and len(frames) < len(
                        {round(frame_offset, 3) for _, frame_offset, _ in pending}
                    ):
                        # A frame inside the completed fragments did not come
                        # back (a stream slower than 4 fps, or a failed
                        # decode): look again shortly rather than nudging, a
                        # few times, then at the ordinary interval.
                        sampler.open_segment_pending = True
                        sampler.open_read_failed = True
                        recording_missing = True
                    for decoded_frame in frames.values():
                        # Jobs on a segment that is not indexed yet have no
                        # row to size their memory reservation from.
                        self._last_frame_bytes = int(decoded_frame.frame.nbytes)
                        break
                    timing["frame_decode_ms"] += (
                        time.monotonic() - decode_started
                    ) * 1000.0
                    timing["recording_batch_processes"] += batch_processes
                    timing["recording_fallback_samples"] += fallback_count
                    timing["recording_samples_requested"] += len(pending)
                    timing["recording_samples_decoded"] += len(frames)
                    for sample_index, (sample_offset, frame_offset, row) in enumerate(
                        pending
                    ):
                        if stage_consensus:
                            timing["refinement_early_exit_skipped"] += float(
                                len(pending) - sample_index
                            )
                            break
                        decoded = frames.get(frame_offset)
                        if decoded is None:
                            continue
                        if decoded.source_row is not None:
                            row = decoded.source_row
                        source_path = str(row["path"])
                        # One path can close and acquire a corrected start
                        # between stages. Check even a repeated source frame.
                        file_epoch = float(row["start_epoch"]) - recording_video_lead(row)
                        if not math.isclose(origins.setdefault(source_path, file_epoch), file_epoch,
                                            rel_tol=0, abs_tol=1e-6):
                            return invalid_clock()
                        damaged_pictures |= decoded.damaged
                        # Samples in an index hole all read the start of the next
                        # segment: one frame is one observation. A frame without
                        # an exact timestamp is keyed by the offset asked for.
                        source_key = (
                            (source_path, decoded.actual_offset)
                            if decoded.exact_timestamp
                            else (source_path, "requested", round(frame_offset, 3))
                        )
                        sample = samples_by_source_frame.get(source_key)
                        if sample is None:
                            if sampler.time_uncertain(source_path):
                                failed(SamplingFailure.CLOCK if scene_confirmation else SamplingFailure.INCOMPLETE)
                                break
                            objects = self._detect_objects(
                                decoded.frame,
                                timing=timing,
                                workload="refinement",
                                route_analysis=route_analysis if (
                                    decoded.exact_timestamp and not decoded.damaged and not row.get("open")
                                ) else None,
                                source=(source_path, file_epoch, decoded.actual_offset),
                            )
                            had_raw_observations |= bool(objects)
                            if sampler.time_uncertain(source_path):
                                failed(SamplingFailure.CLOCK if scene_confirmation else SamplingFailure.INCOMPLETE)
                                break
                            sample = _RecordedDetectionSample(
                                offset=file_epoch + decoded.actual_offset - event_epoch,
                                requested_offset=sample_offset,
                                exact_timestamp=decoded.exact_timestamp,
                                decoder_damage=decoded.damaged,
                                frame=decoded.frame,
                                objects=objects,
                                recording_path=source_path,
                            )
                            samples_by_source_frame[source_key] = sample
                        elif decoded.damaged:
                            sample.decoder_damage = True
                        samples_by_offset[sample_offset] = sample
                        samples = ordered_samples()
                        if not scene_confirmation and (minimum_last_offset_seconds is None or any(
                            item.requested_offset is not None
                            and item.requested_offset >= minimum_last_offset_seconds
                            for item in samples
                        )) and _refinement_early_exit_ready(
                            stage_index=stage_index,
                            stage_offsets=stage_offsets,
                            samples_by_offset=samples_by_offset,
                            analysis=evidence_cache.analyze(samples),
                        ):
                            if checking_peer and evidence_cache.analyze(samples).pending_subject:
                                continue
                            if not (
                                representative_refinement_requested
                                and stage_index == representative_stage_index
                            ):
                                # Stop spending GPU on remaining offsets once every
                                # observed track is confirmed and the core window
                                # has already been sampled. The designated cover
                                # pass intentionally reads its whole stage so a
                                # better framed subject is not skipped.
                                stage_consensus = True
                                required_count = requested_stage_offsets.index(sample_offset) + 1

                timing["recording_index_hole_lookups"] = float(sampler.index_hole_lookups)
                # On retry, the stage can confirm before its originally
                # planned end. Keep the prefix it used and any earlier
                # stages, including holes, but not a deliberately skipped tail.
                required_by_stage[stage_index] = requested_stage_offsets[:required_count]
                samples = ordered_samples()
                # A confirmed label does not establish activity in a partially
                # observed scene. Retry just the missing slots until deadline.
                stage_complete = all(offset in samples_by_offset for offset in stage_offsets)
                if samples and (not scene_confirmation or stage_complete):
                    analysis = evidence_cache.analyze(samples)
                    selected, objects = analysis.consensus
                    # Presentation consensus alone cannot cancel the next
                    # stage. An ordinary confirmation need not wait for a
                    # weak peer. A disappeared candidate may finish the look
                    # but earns neither confirmation nor complete coverage.
                    exhausted = (
                        stage_index > start_stage and stage_complete and analysis.rescue_expired
                        and not damaged_pictures and failure is None
                        and all(s.exact_timestamp and not detection_failure(s.objects) for s in samples)
                    )
                    if (checking_peer and analysis.pending_subject and not stage_complete
                            and not recording_missing and future_sample):
                        stage_consensus = False
                    elif (analysis.normal or exhausted) and (
                        minimum_last_offset_seconds is None or any(
                            item.requested_offset is not None
                            and item.requested_offset >= minimum_last_offset_seconds
                            for item in samples
                        )
                    ):
                        # Detection is already proven. If its cover image clips,
                        # obscures, or barely shows the active/new subject, spend
                        # one existing +4 second stage looking for a better frame.
                        # This is bounded and does not wait for the whole
                        # incident or add a second inference pipeline.
                        representative_needs_refinement = bool(
                            stage_index == 0
                            and _representative_needs_refinement(objects)
                        )
                        causal_context_ready = bool(
                            stage_index != 0
                            or any(
                                sample.requested_offset is not None
                                and sample.requested_offset < 0.0
                                for sample in samples
                            )
                        )
                        unresolved_candidate = not analysis.stage_complete
                        if (
                            adaptive_stage
                            and not stage_consensus
                            and (
                                not causal_context_ready
                                or representative_needs_refinement
                                or unresolved_candidate
                            )
                            and adaptive_limit < len(ordered_stage_offsets)
                        ):
                            adaptive_limit += 1
                            continue
                        if (
                            allow_representative_refinement
                            and representative_needs_refinement
                            and representative_stage_index is not None
                        ):
                            representative_refinement_requested = True
                            refinement_deadline = min(
                                deadline,
                                time.monotonic()
                                + representative_timeout_seconds,
                            )
                            LOGGER.info(
                                "recorded object representative refinement requested for %s",
                                self.camera.id,
                            )
                            break
                        if (
                            representative_refinement_requested
                            and stage_index < representative_stage_index
                        ):
                            # Preserve the later cover-quality pass even
                            # though the bridge has already confirmed the
                            # subject.
                            break
                        # An ordinary subject can be delivered before checking
                        # another. Stay inside this plan, clock and memory lease.
                        # One already-due post-trigger frame can reveal an
                        # entrant absent throughout the central half-second.
                        if (stage_index == 0 and len(stages) > 1 and not single_pass
                                and not scene_confirmation and not route_dense and not route_probe
                                and not representative_refinement_requested and analysis.normal):
                            later = next((t for t in stage_offsets if .5 < t <= 1), None)
                            look_ahead = (
                                later is not None and later not in samples_by_offset
                                and later not in requested_stage_offsets[:required_count]
                                and event_epoch + later + settle_seconds <= time.time()
                                and all(s.exact_timestamp for s in samples)
                            )
                            if look_ahead or analysis.pending_subject:
                                if (on_first is not None and not first_reported and not damaged_pictures
                                        and not failure and all(s.exact_timestamp for s in samples)):
                                    # _recorded_result enriches its selected sample
                                    # and releases the other frames. Keep original
                                    # sample objects for the bounded continuation.
                                    copies = [replace(s) for s in samples]
                                    chosen = next(c for s, c in zip(samples, copies) if s is selected)
                                    prefix = sampled(self._recorded_result(
                                        chosen, deepcopy(objects), copies, dict(timing), workflow_started,
                                        refinement_pending=False, event_epoch=event_epoch, analysis=analysis,
                                        gallery_request=gallery_request,
                                    ), confirmed_prefix=all(
                                        t in samples_by_offset for t in required_by_stage[stage_index]
                                    ))
                                    if prefix.confirmed_early:
                                        if on_first(prefix):
                                            accepted_prefix = prefix
                                        first_reported = True
                                        gallery_request = None
                                    elif prefix.gallery is not None:
                                        prefix.gallery.close()
                                if look_ahead:
                                    ordered_stage_offsets = (*requested_stage_offsets[:required_count], later)
                                    adaptive_limit = len(ordered_stage_offsets)
                                    continue
                                checking_peer = True
                                break
                        if accepted_prefix is not None and len(analysis.tracks) == 1:
                            # A probe with no peer needs neither another depth
                            # inference nor a second application of admission policy.
                            accepted_prefix.timings_ms.update(timing)
                            accepted_prefix.timings_ms["workflow_ms"] = (time.monotonic() - workflow_started) * 1000
                            return accepted_prefix
                        if stage_index:
                            LOGGER.info(
                                "recorded object selection completed for %s at stage +%.1fs",
                                self.camera.id,
                                max(stage_offsets),
                            )
                        return sampled(
                            self._recorded_result(
                                selected,
                                objects,
                                samples,
                                timing,
                                workflow_started,
                                refinement_pending=bool(
                                    refinement_pending and representative_needs_refinement
                                ),
                                event_epoch=event_epoch,
                                analysis=analysis,
                                confirmation_offsets=missing_confirmation_offsets(),
                                gallery_request=gallery_request,
                            ),
                            confirmed_prefix=(
                                not exhausted and (stage_complete or stage_consensus)
                                and all(offset in samples_by_offset
                                        for prefix in required_by_stage.values() for offset in prefix)
                            ),
                        )
                if (
                    adaptive_stage
                    and not stage_consensus
                    and adaptive_limit < len(ordered_stage_offsets)
                ):
                    adaptive_limit += 1
                    continue
                if single_pass or stage_consensus or stage_complete:
                    break
                if attempted and all(t in attempted or t in samples_by_offset for t in stage_offsets):
                    break
                # The index may omit a withdrawn segment entirely. Let
                # discovery retry the gap, then sample later settled cuts.
                # An open fragment keeps its normal retry budget.
                if (
                    route_probe and (index_missing or missing_media) and failure is None
                    and not sampler.open_segment_pending and not sampler.open_read_failed
                ):
                    # Allow one discovery wait across missing stages. Visit
                    # later available cuts, but never sleep through an entire
                    # future tail when no frame has been acquired.
                    if gap_rechecked and future_sample and not samples and split_allowed and not start_stage:
                        _, ready = next_look()
                        if ready - time.time() > RECORDED_SPLIT_MINIMUM_WAIT_SECONDS:
                            return replace(
                                self._result(None, [], "", timing, workflow_started, refinement_pending=False),
                                resume_stage=0, resume_at=ready,
                            )
                    if index_missing:
                        if gap_rechecked and not future_sample:
                            missing_media = True
                            break
                        gap_rechecked = True
                settled_gap = (
                    last_missing is not None
                    and not sampler.open_segment_pending and not sampler.open_read_failed
                    and (
                        sampler.has_closed_successor(last_missing, event_epoch + max(planned_offsets))
                        # For the final slot the next cut starts outside the
                        # plan. Two consecutive measured cuts still bound it.
                        or (not scene_confirmation and samples and not had_raw_observations
                            and failure is None and last_missing == event_epoch + max(planned_offsets)
                            and _adjacent_gap_cuts(prefetched_rows, (last_missing,)))
                    )
                )
                if (skip_missing_samples or settled_gap) and not future_sample:
                    # The whole plan was due before this look began. One more
                    # try, then the later stages matter more than a gap.
                    if missing_retried:
                        break
                    missing_retried = True
                remaining = deadline - time.monotonic()
                if refinement_deadline is not None:
                    remaining = min(
                        remaining,
                        refinement_deadline - time.monotonic(),
                    )
                if remaining <= 0:
                    break
                slept = min(retry_interval_seconds, remaining)
                if future_sample and not recording_missing:
                    # A known sample deadline is independent of the retry
                    # interval for missing cuts. Inference can span it.
                    until_due = earliest_due - time.time()
                    if until_due <= 0:
                        continue
                    slept = min(slept, until_due)
                index_ticket = (
                    self._index_refresh_ticket()
                    if recording_missing
                    and not future_sample
                    and index_refresh_wait_available
                    and index_ticket_before is not None
                    else None
                )
                if index_ticket is not None and index_ticket != index_ticket_before:
                    # This pass's miss requested a discovery: wait for it.
                    index_refresh_wait_available = False
                    wait_started = time.monotonic()
                    reread_after_discovery = bool(
                        self.recorder.wait_for_recording_edge_refresh(
                            self.camera.id, index_ticket, slept,
                        )
                    )
                    slept = time.monotonic() - wait_started
                else:
                    if (
                        recording_missing and not future_sample
                        and sampler.open_segment_pending and not index_missing
                    ):
                        # A fragment not written yet is at most a keyframe
                        # interval away. A read that came back short gets a
                        # few quick tries, counted where the wait happens.
                        if not sampler.open_read_failed:
                            slept = min(slept, RECORDED_OPEN_SEGMENT_RETRY_SECONDS)
                        elif sampler.open_read_misses < RECORDED_OPEN_SEGMENT_QUICK_RETRIES:
                            sampler.open_read_misses += 1
                            slept = min(slept, RECORDED_OPEN_SEGMENT_RETRY_SECONDS)
                    time.sleep(slept)
                wait_key = (
                    "recording_wait_ms"
                    if recording_missing and not future_sample
                    else "temporal_confirmation_wait_ms"
                )
                timing[wait_key] += slept * 1000.0
            if single_pass or (checking_peer and stage_index > 0):
                break
            if (
                refinement_deadline is not None
                and time.monotonic() >= refinement_deadline
            ):
                break
            if time.monotonic() >= deadline:
                break

        if samples:
            analysis = evidence_cache.analyze(samples)
            selected, objects = analysis.consensus
            return sampled(
                self._recorded_result(
                    selected,
                    objects,
                    samples,
                    timing,
                    workflow_started,
                    refinement_pending=refinement_pending,
                    event_epoch=event_epoch,
                    analysis=analysis,
                    confirmation_offsets=missing_confirmation_offsets(),
                    gallery_request=gallery_request,
                ),
            )

        if scene_confirmation:
            return self._result(None,[{"status":"no_recorded_frame"}],"",timing,workflow_started,
                                refinement_pending=False, sampling_failure=failure or SamplingFailure.NOT_READY,
                                scene_samples=_scene_sample_records(
                                    [], [], event_epoch, self.camera.id, planned_offsets))
        return replace(
            self._live_fallback_result(event_epoch, timing, workflow_started, refinement_pending),
            sampling_failure=failure or SamplingFailure.NOT_READY,
        )

    def _timestamped_sample(self, sample: object) -> TimestampedLiveFrame | None:
        """Accept only provenance-carrying frames; say once per type when not."""
        if sample is None or isinstance(sample, TimestampedLiveFrame):
            return sample
        kind = type(sample).__name__
        with self._unexpected_frame_types_lock:
            first = kind not in self._unexpected_frame_types
            self._unexpected_frame_types.add(kind)
        if first:
            LOGGER.warning(
                "Frame provider for %s returned %s instead of TimestampedLiveFrame; "
                "treating it as no frame",
                self.camera.id,
                kind,
            )
        return None

    def _live_fallback_result(
        self, event_epoch: float, timing: dict[str, float],
        workflow_started: float, refinement_pending: bool,
    ) -> RecordedDetectionResult:
        fallback_sample = self._timestamped_sample(
            self.timestamped_live_frame_provider()
            if self.timestamped_live_frame_provider is not None
            else None
        )
        if not (
            fallback_sample is not None
            and fallback_sample.frame is not None
            and fallback_sample.source == "live"
            and fallback_sample.sequence > 0
            and fallback_sample.camera_generation > 0
            and fallback_sample.capture_generation > 0
            and math.isfinite(float(fallback_sample.received_at_monotonic))
            and math.isfinite(float(fallback_sample.captured_at_epoch))
            and abs(float(fallback_sample.captured_at_epoch) - event_epoch)
            <= RECORDED_LIVE_FALLBACK_EVENT_TOLERANCE_SECONDS
        ):
            return self._result(
                None,
                [{"status": "no_recorded_frame"}],
                "",
                timing,
                workflow_started,
                refinement_pending=refinement_pending,
            )
        objects = self._detect_objects(fallback_sample.frame, timing=timing, workload="refinement")
        self._annotate_live_objects(objects, fallback_sample, frame_source="live_fallback")
        for detected in objects:
            detected["recording_status"] = "no_recorded_frame"
        return self._result(
            fallback_sample.frame,
            objects or [{"status": "no_recorded_frame", "frame_source": "live_fallback"}],
            "",
            timing,
            workflow_started,
            refinement_pending=refinement_pending,
            frame_captured_at_epoch=float(fallback_sample.captured_at_epoch),
            frame_source="live_fallback",
        )

    def _recorded_result(
        self,
        selected: _RecordedDetectionSample,
        objects: list[dict[str, Any]],
        samples: list[_RecordedDetectionSample],
        timing: dict[str, float],
        workflow_started: float,
        *,
        refinement_pending: bool,
        event_epoch: float,
        analysis: _TemporalAnalysis | None = None,
        confirmation_offsets: tuple[float, ...] | None = None,
        gallery_request: dict | None = None,
    ) -> RecordedDetectionResult:
        frame = selected.frame
        if frame is None:
            raise ValueError("selected recorded frame was released too early")
        # Acquire the whole sampled scene before presentation enrichment can
        # replace the selected sample with a cover-oriented object projection.
        observations: list[dict[str, Any]] = []
        if analysis is None:
            analysis = _RecordedEvidenceCache(1, None).analyze(samples)
        acquired_sources: set[tuple[int, int]] = set()
        for track in analysis.tracks:
            motion = analysis.motion(track)
            trigger_evidence = analysis.trigger(track)
            first_index = min(track.observations)
            first = scene_observation(
                track.observations[first_index],
                captured_at_epoch=event_epoch + samples[first_index].offset,
                frame_source="recorded_main",
                recording_path=samples[first_index].recording_path,
            )
            track_key = f"recorded:{first['observation_key']}" if first else None
            for index, detected in track.observations.items():
                sample = samples[index]
                observation = scene_observation(
                    detected, captured_at_epoch=event_epoch + sample.offset,
                    frame_source="recorded_main", recording_path=sample.recording_path,
                    offset_seconds=sample.offset,
                    frame_timestamp_exact=sample.exact_timestamp,
                    scene_track_key=track_key,
                )
                if observation is not None:
                    acquired_sources.add((index, id(detected)))
                    observation["temporal_motion"] = motion.as_dict()
                    observation["temporal_center_displacement_ratio"] = round(motion.raw_displacement_ratio, 5)
                    observation["temporal_center_path_ratio"] = round(motion.raw_path_ratio, 5)
                    observation["temporal_track_observations"] = motion.samples
                    observation["temporal_consensus"] = motion.samples >= 2
                    observation.update(trigger_evidence)
                    observation["snapshot_visible"] = sample is selected
                    observations.append(observation)
        # Depth enrichment runs only after consensus.
        if any(item.get("temporal_consensus") is True for item in objects):
            objects = self._auxiliary_faces_last(objects)
            objects = self._enrich_depth(
                frame,
                objects,
                selected.offset,
                timing=timing,
            )
            selected.objects = list(objects)
        # Objects depth enrichment adds join the same ledger. Off-cover
        # objects in the selected presentation projection already have their
        # own source observations above and must not be attributed to this frame.
        acquired_keys = {item["observation_key"] for item in observations}
        for index, sample in enumerate(samples):
            for detected in sample.objects:
                if (index, id(detected)) in acquired_sources or detected.get("snapshot_visible") is False:
                    continue
                observation = scene_observation(
                    detected, captured_at_epoch=event_epoch + sample.offset,
                    frame_source="recorded_main", recording_path=sample.recording_path,
                    offset_seconds=sample.offset, frame_timestamp_exact=sample.exact_timestamp,
                )
                if observation is not None and observation["observation_key"] not in acquired_keys:
                    observation["snapshot_visible"] = sample is selected
                    observations.append(observation)
                    acquired_keys.add(observation["observation_key"])
        for detected in objects:
            if detected.get("label"):
                detected["frame_captured_at_epoch"] = event_epoch + float(
                    detected.get("temporal_sample_offset_seconds", selected.offset)
                )
                detected["frame_source"] = "recorded_main"
        attributor = self.activity_attributor
        if attributor is not None and observations:
            attributor.stamp_recorded(
                observations,
                event_key=datetime.fromtimestamp(event_epoch, timezone.utc).isoformat(),
                observed_at_epoch=event_epoch,
                # Coverage and source clocks are checked after this result is
                # assembled. Only the decision owner can accept the evidence.
                learn=False,
            )
        scene_samples = _scene_sample_records(samples,observations,event_epoch,
            self.camera.id, confirmation_offsets)
        gallery = encode_gallery(samples, selected, observations,
            camera_id=self.camera.id, event_epoch=event_epoch, request=gallery_request, timing=timing)
        self._release_nonselected_frames(samples, selected)
        review_image = ({"role":"additional_review","source":"recorded_main",
                         "captured_at_epoch":event_epoch+selected.offset,
                         "width":int(frame.shape[1]),"height":int(frame.shape[0]),
                         "analyzed_frame":True,"frame_timestamp_exact":selected.exact_timestamp,
                         "recording_path":selected.recording_path}
                        if confirmation_offsets is not None else None)
        return self._result(
            frame,
            objects,
            selected.recording_path,
            timing,
            workflow_started,
            refinement_pending=refinement_pending,
            frame_captured_at_epoch=event_epoch + selected.offset,
            frame_source="recorded_main",
            frame_timestamp_exact=selected.exact_timestamp,
            scene_observations=observations,
            scene_samples=scene_samples,
            review_image=review_image,
            gallery=gallery,
        )

    @staticmethod
    def _release_nonselected_frames(
        samples: list[_RecordedDetectionSample],
        selected: _RecordedDetectionSample,
    ) -> None:
        for sample in samples:
            if sample is not selected:
                sample.frame = None

    @staticmethod
    def _result(
        frame: Frame | None,
        objects: list[dict[str, Any]],
        recording_path: str,
        timing: dict[str, float],
        workflow_started: float,
        *,
        refinement_pending: bool,
        frame_captured_at_epoch: float | None = None,
        frame_source: str = "",
        frame_timestamp_exact: bool = False,
        live_capture_session: str = "",
        scene_observations: list[dict[str, Any]] | None = None,
        scene_samples: list[dict[str, Any]] | None = None,
        review_image: dict[str, Any] | None = None,
        gallery: GalleryBatch | None = None,
        sampling_failure: SamplingFailure | None = None,
    ) -> RecordedDetectionResult:
        normalized = {key: round(max(0.0, value), 3) for key, value in timing.items()}
        normalized["workflow_ms"] = round(
            max(0.0, (time.monotonic() - workflow_started) * 1000.0),
            3,
        )
        if scene_observations is None:
            scene_observations = [
                observation for detected in objects
                if (observation := scene_observation(
                    detected, captured_at_epoch=frame_captured_at_epoch,
                    frame_source=frame_source, recording_path=recording_path,
                    frame_timestamp_exact=frame_timestamp_exact,
                )) is not None
            ]
        # This batch is a ledger input, not an additional displayed object.
        if frame is not None or scene_observations or scene_samples:
            objects = [*objects, {
                "status": "scene_observations", "observations": scene_observations,
                **({"live_capture_session": live_capture_session} if live_capture_session else {}),
                **({"samples":scene_samples} if scene_samples is not None else {}),
                **({"review_image":review_image} if review_image is not None else {}),
                "coverage": {"sampled_frames": int(timing.get("recording_samples_decoded", 0))
                             or int(frame is not None),
                             "state": "pending" if refinement_pending else "sampled"},
            }]
        return RecordedDetectionResult(
            frame=frame,
            objects=objects,
            recording_path=recording_path,
            timings_ms=normalized,
            refinement_pending=refinement_pending,
            frame_captured_at_epoch=frame_captured_at_epoch,
            frame_source=frame_source,
            frame_timestamp_exact=frame_timestamp_exact,
            review_image=review_image,
            gallery=gallery,
            sampling_failure=sampling_failure,
        )

    def _detect_objects(
        self,
        frame: Frame,
        *,
        timing: dict[str, float] | None = None,
        workload: str = "refinement",
        route_analysis: _RouteAnalysis | _FirstScenePass | None = None,
        source: tuple = (),
    ) -> list[dict[str, Any]]:
        check_evidence_cancellation()
        report_evidence_stage("inference")
        enrichment_started = time.monotonic()
        configured_threshold = float(self.detector.config.confidence_threshold)
        class_thresholds = dict(self.detector.config.event_class_confidence_thresholds)
        # Alert confidence and zones may change without changing what the
        # scene acquisition model observes.
        candidate_threshold = float(self.detector.config.event_candidate_confidence_threshold)
        detector_ms = 0.0
        detector_method = getattr(
            self.detector,
            "detect_initial" if workload == "initial" else "detect_refinement",
            self.detector.detect,
        )

        def infer() -> list[dict[str, Any]]:
            nonlocal detector_ms
            started = time.monotonic()
            result = detector_method(frame, confidence_threshold=candidate_threshold)
            detector_ms = (time.monotonic() - started) * 1000.0
            return result

        if (
            route_analysis is not None and route_analysis.config is self.detector.config
            and frame.dtype == np.uint8 and frame.flags.c_contiguous
        ):
            objects = route_analysis.infer(source, frame, infer, timing)
        else:
            objects = infer()
        check_evidence_cancellation()
        if timing is not None:
            timing["detector_request_ms"] += detector_ms
        frame_height, frame_width = frame.shape[:2]
        for detected in objects:
            if isinstance(detected, dict) and detected.get("label"):
                detected["detection_frame_width"] = int(frame_width)
                detected["detection_frame_height"] = int(frame_height)
                detected["scene_confirmation_threshold"] = float(
                    self.detector.config.scene_confirmation_confidence_threshold
                )
                if str(detected.get("label") or "").strip().lower() == "face":
                    box = _box(detected)
                    if box is not None:
                        x1, y1, x2, y2 = box
                        left = max(0, min(frame_width, int(math.floor(x1))))
                        top = max(0, min(frame_height, int(math.floor(y1))))
                        right = max(left, min(frame_width, int(math.ceil(x2))))
                        bottom = max(top, min(frame_height, int(math.ceil(y2))))
                        quality = _image_quality(frame[top:bottom, left:right])
                        detected["face_quality_score"] = round(quality.score, 4)
                        detected["face_sharpness_score"] = round(quality.sharpness, 4)
                        detected["face_exposure_score"] = round(quality.exposure, 4)
        apply_detection_zones(
            self.camera,
            objects,
            int(frame_width),
            int(frame_height),
            configured_threshold,
            self.detector.config.require_incident_zone,
            class_thresholds,
        )
        apply_depth_zone_filters(self.camera, objects)
        for detected in objects:
            if isinstance(detected, dict):
                detected["temporal_candidate_threshold"] = candidate_threshold
                detected["temporal_candidate_eligible"] = bool(
                    detected.get("label")
                    and _confidence(detected) >= candidate_threshold
                )
            if isinstance(detected, dict) and str(
                detected.get("label") or ""
            ).strip().lower() == "face":
                detected["incident_eligible"] = False
                detected["auxiliary_detection"] = True
        if timing is not None:
            timing["detection_enrichment_ms"] += max(
                0.0,
                (time.monotonic() - enrichment_started) * 1000.0 - detector_ms,
            )
        return objects

    @staticmethod
    def _auxiliary_faces_last(objects: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Faces the object model found stay supporting evidence after
        consensus: never confirmed, zone- or temporally-eligible, and listed
        after the subjects they belong to."""
        subjects: list[dict[str, Any]] = []
        faces: list[dict[str, Any]] = []
        for item in objects:
            if not isinstance(item, dict) or str(item.get("label") or "").strip().lower() != "face":
                subjects.append(item)
                continue
            faces.append({
                **item,
                "detection_source": item.get("detection_source") or "object_detector",
                "confidence_eligible": True,
                "incident_eligible": False,
                "zone_eligible": False,
                "temporal_eligible": False,
                "temporal_consensus": False,
                "auxiliary_detection": True,
            })
        return [*subjects, *faces]

    def _enrich_depth(
        self,
        frame: Frame,
        objects: list[dict[str, Any]],
        frame_offset_s: float,
        *,
        timing: dict[str, float] | None = None,
    ) -> list[dict[str, Any]]:
        depth_config = self.detector.config.depth
        if not depth_config.enabled:
            return objects
        estimate_depth = getattr(self.detector, "estimate_depth_for_objects", None)
        if not callable(estimate_depth):
            return objects
        check_evidence_cancellation()
        report_evidence_stage("inference")
        enrichment_started = time.monotonic()
        visible_objects = [
            item
            for item in objects
            if item.get("snapshot_visible") is not False
        ]
        eligible = [
            item
            for item in visible_objects
            if isinstance(item, dict)
            and item.get("label")
            and item.get("incident_eligible") is not False
        ]
        if not eligible:
            return objects
        enriched, metadata = estimate_depth(
            frame,
            visible_objects,
            frame_offset_s=frame_offset_s,
        )
        enriched_iter = iter(enriched)
        merged = [
            item if item.get("snapshot_visible") is False else next(enriched_iter, item)
            for item in objects
        ]
        merged.extend(enriched_iter)
        apply_depth_zone_filters(self.camera, merged)
        if timing is not None:
            timing["depth_enrichment_ms"] = round(
                (time.monotonic() - enrichment_started) * 1000.0,
                3,
            )
            if metadata.get("inference_ms") is not None:
                timing["depth_inference_ms"] = float(metadata["inference_ms"])
        return merged

    @contextmanager
    def _decode_process_timeout(
        self,
        *,
        incident_epoch: float | None,
        deadline: float | None,
        budget_wait_sink: dict[str, float] | None,
    ) -> Iterator[float | None]:
        """Charge the process permit wait against the same stage deadline."""
        lease = None
        budget = self.decode_budget
        try:
            if budget is not None:
                wait_started = time.monotonic()
                report_evidence_stage("decode_process_wait")
                lease = budget.acquire_process(
                    incident_epoch=float(incident_epoch) if incident_epoch is not None else time.time(),
                    deadline=deadline,
                    cancelled=self.stop_requested,
                )
                if budget_wait_sink is not None:
                    budget_wait_sink["decode_budget_wait_ms"] = (
                        float(budget_wait_sink.get("decode_budget_wait_ms") or 0.0)
                        + (time.monotonic() - wait_started) * 1000.0
                    )
                if lease is None:
                    yield None
                    return
            # A permit can become available at the deadline. Never launch
            # FFmpeg with the time that was left before waiting for it.
            timeout = RECORDED_DECODE_TIMEOUT_SECONDS
            if deadline is not None:
                timeout = min(timeout, deadline - time.monotonic())
            yield timeout if timeout > 0 else None
        finally:
            if lease is not None:
                lease.release()

    def _read_recorded_frame(
        self,
        path: Path,
        offset_seconds: float,
        *,
        deadline: float | None = None,
        incident_epoch: float | None = None,
        budget_wait_sink: dict[str, float] | None = None,
        failed: Callable[[SamplingFailure], None] | None = None,
    ) -> Frame | None:
        if untrusted_recording_path(path):
            if failed:
                failed(SamplingFailure.INCOMPLETE)
            return None
        if not path.exists():
            if failed:
                failed(SamplingFailure.FILE_MISSING)
            return None
        attempts = [0.0, -0.25, 0.25, -0.75, 0.75]
        last_error = ""
        decode_plans = recorded_decode_plans(self.recorder.hardware_acceleration)
        for nudge in attempts:
            sample_at = max(0.0, offset_seconds + nudge)
            seek = recording_decode_seek(path, sample_at, sample_at)
            for plan in decode_plans:
                backend = plan.backend
                if deadline is not None and time.monotonic() >= deadline:
                    last_error = "recorded-frame deadline expired"
                    break
                command = build_decode_command(
                    self.recorder.ffmpeg_path,
                    path,
                    plan=plan,
                    tolerate_corruption=True,
                    seek=f"{seek:.3f}",
                    copyts=True,
                    start_at_zero=True,
                    first_video_stream=True,
                    video_filter=",".join(part for part in (
                        f"trim=start={sample_at:.3f}" if seek < sample_at else "", plan.download_filter,
                    ) if part),
                    frames=1,
                )
                with self._decode_process_timeout(
                    incident_epoch=incident_epoch,
                    deadline=deadline,
                    budget_wait_sink=budget_wait_sink,
                ) as timeout:
                    if timeout is None:
                        if failed:
                            failed(SamplingFailure.BUDGET)
                        return None
                    result = run_decoder(command, backend=backend, timeout=timeout)
                self._record_decoder_errors(
                    stderr=result.stderr,
                    path=path,
                    backend=backend,
                )
                if not result.ok or not result.output:
                    if self.decode_budget is not None:
                        self.decode_budget.record_ffmpeg(backend, success=False)
                    last_error = result.describe()
                    if failed:
                        failed(SamplingFailure.TIMEOUT if result.failure == FAILURE_TIMEOUT else SamplingFailure.DECODE)
                    continue
                array = np.frombuffer(result.output, dtype=np.uint8)
                frame = cv2.imdecode(array, cv2.IMREAD_COLOR)
                if frame is not None:
                    if untrusted_recording_path(path):
                        if failed:
                            failed(SamplingFailure.INCOMPLETE)
                        return None
                    if self.decode_budget is not None:
                        self.decode_budget.record_ffmpeg(backend, success=True)
                    return frame
                if self.decode_budget is not None:
                    self.decode_budget.record_ffmpeg(backend, success=False)
                last_error = f"{backend}: lossless frame decode returned no frame"
            if deadline is not None and time.monotonic() >= deadline:
                break
        LOGGER.debug(
            "skipped unreadable recording sample for %s at %.2fs: %s%s",
            self.camera.id,
            offset_seconds,
            path,
            f" ({last_error})" if last_error else "",
        )
        return None

    def _read_recorded_frames(
        self,
        path: Path,
        offsets_seconds: list[float],
        *,
        deadline: float | None = None,
        incident_epoch: float | None = None,
        budget_wait_sink: dict[str, float] | None = None,
        failed: Callable[[SamplingFailure], None] | None = None,
        tail: _BatchTail | None = None,
    ) -> tuple[dict[float, _DecodedRecordedFrame], int]:
        """Decode several ordered samples from one segment in one process.

        The select expression emits exactly the first decoded frame at or
        after each requested segment-relative timestamp. At a segment
        boundary also retain the last display interval for an exact retry.
        """
        if untrusted_recording_path(path):
            if failed:
                failed(SamplingFailure.INCOMPLETE)
            return {}, 0
        if not path.exists():
            if failed:
                failed(SamplingFailure.FILE_MISSING)
            return {}, 0
        offsets = sorted(dict.fromkeys(round(max(0.0, value), 3) for value in offsets_seconds))
        if not offsets:
            return {}, 0

        # Skip the segment prefix while preserving the timestamp/image pairing
        # through QSV's B-frame decoder. -start_at_zero removes the container's
        # initial offset, keeping select and showinfo on the segment timeline.
        seek_seconds = recording_decode_seek(
            path, offsets[0], math.floor(offsets[0] - RECORDED_BATCH_SEEK_MARGIN_SECONDS),
        )
        expression = "0"
        for index, offset in reversed(list(enumerate(offsets))):
            expression = (
                f"if(eq(selected_n\\,{index})\\,gte(t\\,{offset:.3f})\\,{expression})"
            )
        last_error = ""
        process_count = 0
        for plan in recorded_decode_plans(self.recorder.hardware_acceleration):
            backend = plan.backend
            if deadline is not None and time.monotonic() >= deadline:
                break
            # Download only the selected surfaces from the hardware decoder.
            download_filter = f"{plan.download_filter}," if plan.download_filter else ""
            trace = "showinfo@event_tail=checksum=0," if tail is not None else ""
            command = build_decode_command(
                self.recorder.ffmpeg_path,
                path,
                plan=plan,
                loglevel="info",
                tolerate_corruption=True,
                seek=str(seek_seconds) if seek_seconds else None,
                copyts=True,
                start_at_zero=True,
                first_video_stream=True,
                video_filter=f"{trace}select={expression},{download_filter}showinfo@event_sample",
                passthrough_timestamps=True,
                frames=len(offsets),
            )
            with self._decode_process_timeout(
                incident_epoch=incident_epoch,
                deadline=deadline,
                budget_wait_sink=budget_wait_sink,
            ) as timeout:
                if timeout is None:
                    if failed:
                        failed(SamplingFailure.BUDGET)
                    return {}, process_count
                process_count += 1
                result = run_decoder(
                    command,
                    backend=backend,
                    timeout=timeout,
                    stdout_reader=read_bmp_frames,
                )
            stderr = result.stderr
            decoded_frames: list[Frame] = result.output or []
            self._record_decoder_errors(stderr=stderr, path=path, backend=backend)
            actual_offsets = [
                round(float(match.group(1)), 6)
                for match in re.finditer(
                    rb"showinfo@event_sample[^\r\n]*\bpts_time:([-+0-9.eE]+)",
                    stderr,
                )
            ]
            damaged = decoder_reported_damage(stderr)
            unpaired = len(actual_offsets) != len(decoded_frames)
            if tail is not None and result.ok and not damaged and not unpaired and len(decoded_frames) < len(offsets):
                tail.observe(stderr)
            if not result.ok or not decoded_frames or unpaired:
                # Only a clean EOF with no selected pictures can try an
                # exact boundary read. A missing image or timestamp breaks
                # positional pairing for the entire batch.
                if self.decode_budget is not None:
                    self.decode_budget.record_ffmpeg(backend, success=False)
                last_error = (
                    f"{backend}: {len(decoded_frames)} frames and {len(actual_offsets)} timestamps"
                    if result.ok and unpaired else result.describe()
                )
                if failed and (not result.ok or damaged or unpaired):
                    failed(SamplingFailure.TIMEOUT if result.failure == FAILURE_TIMEOUT else SamplingFailure.DECODE)
                continue
            decoded: dict[float, _DecodedRecordedFrame] = {}
            if damaged and failed:
                failed(SamplingFailure.DECODE)
            # Low frame rates or timestamp gaps can put multiple targets
            # on one frame. Match independent seeks and preserve source IDs.
            index = 0
            for offset in offsets:
                while index < len(decoded_frames) and actual_offsets[index] < offset - 1e-6:
                    index += 1
                if index == len(decoded_frames):
                    break
                decoded[offset] = _DecodedRecordedFrame(
                    frame=decoded_frames[index],
                    actual_offset=actual_offsets[index],
                    exact_timestamp=True,
                    damaged=damaged,
                )
            if decoded:
                if untrusted_recording_path(path):
                    if failed:
                        failed(SamplingFailure.INCOMPLETE)
                    return {}, process_count
                if self.decode_budget is not None:
                    self.decode_budget.record_ffmpeg(backend, success=True)
                return decoded, process_count
            if self.decode_budget is not None:
                self.decode_budget.record_ffmpeg(backend, success=False)
            if failed:
                failed(SamplingFailure.DECODE)
            last_error = f"{backend}: batch frame decode returned no frames"
        LOGGER.debug(
            "recorded batch decode failed for %s camera=%s samples=%d%s",
            path,
            self.camera.id,
            len(offsets),
            f" ({last_error})" if last_error else "",
        )
        return {}, process_count

    def _record_decoder_errors(self, *, stderr: bytes, path: Path, backend: str) -> None:
        """Summarize controlled recorded-decoder stderr with camera context."""
        codec_lines = decoder_error_codecs(stderr)
        if not codec_lines:
            return
        source = next((part for part in path.parts if part in {"main", "live"}), "")
        counts = " ".join(
            f"{codec}={lines}" for codec, lines in sorted(codec_lines.items())
        )
        LOGGER.warning(
            "recorded decoder errors camera=%s source=%s recording=%s backend=%s %s",
            self.camera.id,
            source or "unknown",
            path.name,
            backend,
            counts,
        )
        if self.decode_budget is not None:
            self.decode_budget.record_decoder_errors(
                camera_id=self.camera.id,
                source=source,
                recording_name=path.name,
                backend=backend,
                codec_lines=dict(codec_lines),
            )



class RecordedMotionObjectDetectorFactory:
    def __init__(
        self,
        detector: MotionObjectDetectorBackend,
        recorder: MotionRecordingProvider,
        decode_budget: RecordedDecodeBudget | None = None,
    ) -> None:
        self.detector = detector
        self.recorder = recorder
        self.decode_budget = decode_budget or RecordedDecodeBudget()

    def reconfigure_decode_budget(self, config: Any) -> None:
        self.decode_budget.reconfigure_from_detector_config(config)

    def create(
        self,
        camera: CameraConfig,
        live_frame_provider: LiveFrameProvider | None = None,
        timestamped_live_frame_provider: TimestampedLiveFrameProvider | None = None,
        timestamped_evidence_frame_provider: TimestampedEvidenceFrameProvider | None = None,
        stop_requested: StopRequested = lambda: False,
        activity_attributor: ObjectActivityAttributor | None = None,
    ) -> RecordedMotionObjectDetector:
        return RecordedMotionObjectDetector(
            camera=camera,
            detector=self.detector,
            recorder=self.recorder,
            live_frame_provider=live_frame_provider,
            timestamped_live_frame_provider=timestamped_live_frame_provider,
            timestamped_evidence_frame_provider=timestamped_evidence_frame_provider,
            stop_requested=stop_requested,
            decode_budget=self.decode_budget,
            activity_attributor=activity_attributor,
        )
