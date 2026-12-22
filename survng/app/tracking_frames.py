"""Live and recorded frame acquisition for object tracking sessions."""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from heapq import merge
from pathlib import Path
from typing import Any, Callable, Iterator, Protocol

import cv2
import numpy as np

from .camera_capture import CameraCaptureService, CapturedFrame
from .recording_process.index import OPEN_SEGMENT_PREVIOUS_SECONDS
from .recording_media import mp4_video_dimensions, recording_video_lead
from .config import CameraConfig
from .object_track.types import TrackingFrameBatch
from .security import redact_secret_text
from .recorded_video_frames import sampled_video_frames, video_frame_at_reference
from .video_frames import DecodedVideoFrame, VideoFrameReference

LOGGER = logging.getLogger(__name__)
TRACKING_CATCHUP_SECONDS = 10.0
TRACKING_CATCHUP_FRAME_WIDTH = 640
# Bound for bridging an unfinalized main-segment tail from live history.
TRACKING_OPEN_SEGMENT_BRIDGE_SECONDS = 12.0
# Waits before reading a recording file again after a failed read.
TRACKING_READ_RETRY_SECONDS = (0.25, 1.0)
# Once failed reads of a file took this long in all, it is not read again. That
# would hold the tracking slot, and stopping the session, for even longer.
TRACKING_READ_RETRY_FAILED_WITHIN_SECONDS = 2.0
# A recorded read decodes from the file's preceding keyframe, so reading one
# file in several short windows decodes its beginning again each time. Decode
# up to this much past the requested window once and keep the surplus samples
# for the next read of the same file.
TRACKING_READ_AHEAD_SECONDS = 12.0
# Unconsumed read-ahead samples are released after this long without a read.
TRACKING_READ_AHEAD_IDLE_SECONDS = 30.0


@dataclass(frozen=True, slots=True)
class _TimelineBoundary:
    captured_at: float
    reason: str
    source: str


@dataclass(slots=True)
class _ReadAhead:
    """Samples one decode produced from a recording file, kept for later reads."""

    # Path, the index row's start, file size and modification time, rate and
    # width: any change means the samples no longer describe the request.
    identity: tuple[object, ...]
    # Samples are held for the file between these epochs.
    decoded_from: float
    decoded_through: float
    frames: list[tuple[float, np.ndarray] | DecodedVideoFrame]
    used_at: float
    # The reader can stop anywhere in a batch, including on the old side
    # of a decode boundary. Keep its possible cursors without its images.
    returned_epochs: tuple[float, ...] = ()


class TrackingRecorder(Protocol):
    ffmpeg_path: str
    segment_seconds: float

    def recording_rows_between(
        self,
        camera_id: str,
        start_epoch: float,
        end_epoch: float,
        *,
        source: str,
        discover_missing: bool = True,
    ) -> list[dict[str, Any]]: ...


class CameraFrameTimeline:
    """Timestamped live/main history merged with finalized recordings.

    Prefer finalized main recordings for catch-up. When the next segment is
    still open (absent from the index), timestamp-ordered in-memory history
    bridges the unavailable tail: main samples when warm, otherwise continuous
    live samples (bounded by TRACKING_OPEN_SEGMENT_BRIDGE_SECONDS).
    """

    def __init__(
        self,
        *,
        camera: CameraConfig,
        capture: CameraCaptureService,
        recorder: TrackingRecorder,
        stop_event: threading.Event,
        sample_fps: Callable[[], float],
        recorded_decode: Callable[[], dict[str, str]] = dict,
    ) -> None:
        self.camera = camera
        self.capture = capture
        self.recorder = recorder
        self.stop_event = stop_event
        self.sample_fps = sample_fps
        self.recorded_decode = recorded_decode
        self._lock = threading.Lock()
        self._main_generation = 0
        self._live_generation = 0
        size = self.buffer_size(sample_fps())
        # Main-stream history (existing callers/tests use ``frames``).
        self.frames: deque[tuple[float, np.ndarray]] = deque(maxlen=size)
        self.live_frames: deque[tuple[float, np.ndarray]] = deque(maxlen=size)
        self._last_main_sample_epoch = 0.0
        self._last_live_sample_epoch = 0.0
        self._boundaries: deque[_TimelineBoundary] = deque(maxlen=16)
        self._last_main_rollover_at: float | None = None
        # Owned by the single recorded reader; ``_lock`` guards replacement.
        self._read_ahead: _ReadAhead | None = None
        self._read_ahead_timer: threading.Timer | None = None

    @staticmethod
    def buffer_size(sample_fps: float) -> int:
        return max(
            4,
            round(
                sample_fps
                * max(
                    TRACKING_CATCHUP_SECONDS,
                    TRACKING_OPEN_SEGMENT_BRIDGE_SECONDS,
                )
            )
            + 2,
        )

    def clear(
        self,
        source: str | None = None,
        *,
        reason: str = "capture_generation_changed",
        captured_at: float | None = None,
    ) -> None:
        """Clear retained history for ``main``, ``live``, or both when omitted."""
        boundary_at = time.time() if captured_at is None else captured_at
        with self._lock:
            self._read_ahead = None
            if source in (None, "main"):
                self._main_generation += 1
                self.frames.clear()
                self._last_main_sample_epoch = 0.0
                self._boundaries.append(
                    _TimelineBoundary(boundary_at, reason, "main")
                )
            if source in (None, "live"):
                self._live_generation += 1
                # A live restart is a boundary, not retroactive loss of the
                # samples immediately before it. Retain that bounded prefix so
                # an already-running session can finish truthfully at it.
                if source is None:
                    self.live_frames.clear()
                self._last_live_sample_epoch = 0.0
                self._boundaries.append(
                    _TimelineBoundary(boundary_at, reason, "live")
                )

    def resize(self, sample_fps: float) -> None:
        size = self.buffer_size(sample_fps)
        with self._lock:
            self._main_generation += 1
            self._live_generation += 1
            self.frames = deque(self.frames, maxlen=size)
            self.live_frames = deque(self.live_frames, maxlen=size)
            self._last_main_sample_epoch = 0.0
            self._last_live_sample_epoch = 0.0

    def latest(
        self,
        source: str = "main",
    ) -> tuple[np.ndarray, float, float] | None:
        frame = self.captured(source)
        if frame is None:
            return None
        return frame.image, frame.captured_at_epoch, frame.captured_at_monotonic

    def captured(self, source: str = "main") -> CapturedFrame | None:
        """Return the latest frame with complete capture-generation identity."""
        normalized = self.camera.normalized_source(source)
        if self.stop_event.is_set():
            return None
        return self.capture.request_frame(normalized)

    def remember(
        self,
        frame: np.ndarray,
        captured_at: float,
        *,
        source: str = "main",
    ) -> None:
        """Retain a timestamped sample for open-segment catch-up bridging.

        ``source="main"`` stores detail frames when main capture is warm.
        ``source="live"`` stores the continuous live stream so an unfinalized
        main-segment tail can still be walked in timestamp order without waiting
        for segment finalization.
        """
        normalized = "live" if source == "live" else "main"
        interval = 1.0 / max(0.1, float(self.sample_fps()))
        with self._lock:
            if normalized == "live":
                if captured_at - self._last_live_sample_epoch < interval * 0.9:
                    return
                self._last_live_sample_epoch = captured_at
                generation = self._live_generation
            else:
                if captured_at - self._last_main_sample_epoch < interval * 0.9:
                    return
                self._last_main_sample_epoch = captured_at
                generation = self._main_generation
        height, width = frame.shape[:2]
        if width > TRACKING_CATCHUP_FRAME_WIDTH:
            scale = TRACKING_CATCHUP_FRAME_WIDTH / width
            stored = cv2.resize(
                frame,
                (TRACKING_CATCHUP_FRAME_WIDTH, max(1, round(height * scale))),
                interpolation=cv2.INTER_AREA,
            )
        else:
            stored = frame.copy()
        with self._lock:
            if normalized == "live":
                if (
                    generation != self._live_generation
                    or captured_at != self._last_live_sample_epoch
                ):
                    return
                self.live_frames.append((captured_at, stored))
            else:
                if (
                    generation != self._main_generation
                    or captured_at != self._last_main_sample_epoch
                ):
                    return
                self.frames.append((captured_at, stored))

    def _main_spans(self, epoch: float, interval: float) -> list[tuple[float, float]]:
        """Indexed main files within one interval of this moment."""
        try:
            rows = self.recorder.recording_rows_between(
                self.camera.id,
                epoch - interval,
                epoch + interval,
                source="main",
                discover_missing=False,
            )
        except (TypeError, ValueError, AttributeError):
            return []
        spans: list[tuple[float, float]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                start = float(row.get("start_epoch") or 0.0)
                end = float(row.get("end_epoch") or 0.0)
            except (TypeError, ValueError):
                continue
            if end > start:
                spans.append((start, end))
        return spans

    def _segments_abut(self, epoch: float, sample_fps: float) -> bool:
        """True when the next indexed main file starts where the previous one ended."""
        interval = 1.0 / max(0.1, float(sample_fps))
        spans = self._main_spans(epoch, interval)
        for left_start, left_end in spans:
            if abs(left_end - epoch) > interval:
                continue
            for right_start, right_end in spans:
                if right_end <= left_end:
                    continue
                gap = right_start - left_end
                if -interval <= gap <= interval:
                    return True
        return False

    def _recorded_through(self, epoch: float, sample_fps: float) -> bool:
        """True when the main recording runs through this moment."""
        spans = self._main_spans(epoch, 1.0 / max(0.1, float(sample_fps)))
        return any(start <= epoch <= end for start, end in spans) or self._segments_abut(epoch, sample_fps)

    def _continuity_boundary(
        self,
        continuity_start: float,
        end_epoch: float,
        sample_fps: float,
    ) -> _TimelineBoundary | None:
        """The next break in media time. An abutting 10-second file is not one."""
        with self._lock:
            candidates = [
                item
                for item in sorted(self._boundaries, key=lambda candidate: candidate.captured_at)
                if continuity_start < item.captured_at <= end_epoch
                and (item.source == "live" or item.reason == "recorder_epoch_changed")
            ]
        for item in candidates:
            if (
                item.reason == "recorder_epoch_changed"
                and self._segments_abut(item.captured_at, sample_fps)
            ):
                continue
            # Live frames only bridge a file that is still open. Their stream
            # reconnecting breaks nothing in footage that was recorded.
            if item.source == "live" and self._recorded_through(item.captured_at, sample_fps):
                continue
            return item
        return None

    def _refresh_recorder_boundary(self) -> None:
        """Reflect a recorder timestamp epoch change in this camera's timeline."""
        timestamp_health = getattr(self.recorder, "timestamp_health", None)
        if not callable(timestamp_health):
            return
        try:
            health = timestamp_health().get((self.camera.id, "main"), {})
            raw_at = health.get("last_rollover_at")
            if not raw_at:
                return
            rollover_at = datetime.fromisoformat(str(raw_at)).timestamp()
        except (TypeError, ValueError, AttributeError):
            return
        with self._lock:
            if self._last_main_rollover_at == rollover_at:
                return
            self._last_main_rollover_at = rollover_at
            self._boundaries.append(
                _TimelineBoundary(rollover_at, "recorder_epoch_changed", "main")
            )

    def _release_idle_read_ahead(self) -> None:
        """Drop a read-ahead no read has used lately; otherwise check again."""
        with self._lock:
            self._read_ahead_timer = None
            ahead = self._read_ahead
            if ahead is None:
                return
            remaining = ahead.used_at + TRACKING_READ_AHEAD_IDLE_SECONDS - time.monotonic()
            if remaining <= 0.0 or self.stop_event.is_set():
                self._read_ahead = None
                return
            self._arm_read_ahead_release(remaining)

    def _arm_read_ahead_release(self, delay: float) -> None:
        """Requires ``_lock``. Works without capture frames or further reads."""
        if self._read_ahead_timer is not None:
            return
        timer = threading.Timer(max(0.05, delay), self._release_idle_read_ahead)
        timer.daemon = True
        self._read_ahead_timer = timer
        timer.start()

    def _decode_options(self) -> dict[str, Any]:
        """The configured recorded decode, per codec, as sampled-frame arguments."""
        modes = {codec: mode for codec, mode in (self.recorded_decode() or {}).items() if mode != "software"}
        # Software everywhere probes and decodes exactly as before.
        return {"codec_decode": modes} if modes else {}

    def _decode_segment(
        self, path: Path, **options: Any,
    ) -> Iterator[tuple[float, np.ndarray] | DecodedVideoFrame]:
        """Decode one recording file, reading it again after a failure.

        Storage can refuse one read of an intact file. Giving up at once
        recorded that footage as missing and it was never analyzed.
        """
        last_epoch = float("-inf")
        failing_seconds = 0.0
        for delay in (*TRACKING_READ_RETRY_SECONDS, None):
            waiting_since = time.monotonic()
            try:
                for sample in sampled_video_frames(path, **options):
                    if sample[0] > last_epoch:
                        last_epoch = sample[0]
                        yield sample
                    waiting_since = time.monotonic()
                return
            except RuntimeError:
                failing_seconds += time.monotonic() - waiting_since
                if (delay is None or failing_seconds >= TRACKING_READ_RETRY_FAILED_WITHIN_SECONDS
                        or self.stop_event.wait(delay)):
                    raise

    def _row_samples(
        self,
        row: dict[str, Any],
        path: Path,
        row_start: float,
        row_end: float,
        sample_start: float,
        sample_end: float,
        sample_fps: float,
        frame_width: int,
        after_epoch: float | None,
    ) -> Iterator[tuple[float, np.ndarray] | DecodedVideoFrame]:
        """Samples of one recording file for ``[sample_start, sample_end)``.

        Served from an earlier decode of the same file as far as that decode
        reaches, then decoded, reading ahead within the file. Served samples
        are the decoder's own, with exact frame references. Consecutive windows
        therefore continue one sampling grid, as a single longer read would,
        instead of starting a new grid at each window.
        """
        interval = 1.0 / max(0.1, float(sample_fps))
        decode = self._decode_options()
        try:
            stat = path.stat()
            identity: tuple[object, ...] = (
                path, row_start, stat.st_size, stat.st_mtime_ns, sample_fps, frame_width,
                tuple(sorted(decode.get("codec_decode", {}).items())),
            )
        except OSError:
            return
        cursor = sample_start
        with self._lock:
            ahead = self._read_ahead
        if (
            ahead is not None
            and ahead.identity == identity
            and ahead.decoded_from <= sample_start + 1e-6
            and ahead.decoded_through > sample_start + 1e-6
        ):
            ahead.used_at = time.monotonic()
            # A sampling grid can drift a fraction of an interval behind
            # the nominal start. Allow that only when continuing from an
            # actual sample on this grid, never for an unrelated window.
            continuing = after_epoch in ahead.returned_epochs
            ahead.frames = [
                sample for sample in ahead.frames
                if sample[0] >= sample_start or (continuing and sample[0] > sample_start - interval)
            ]
            ahead.decoded_from = max(ahead.decoded_from, sample_start)
            served = [
                sample for sample in ahead.frames
                if sample[0] < sample_end - 1e-6
            ]
            cursor = ahead.decoded_through
            if len(served) == len(ahead.frames):
                # Nothing is left past this window.
                with self._lock:
                    if self._read_ahead is ahead:
                        self._read_ahead = None
            yield from served
            if cursor >= sample_end - 1e-6:
                return
        with self._lock:
            self._read_ahead = None
        decode_end = min(row_end, max(sample_end, cursor + TRACKING_READ_AHEAD_SECONDS))
        # One probe, then one decoder for this file.
        decoded: list[tuple[float, np.ndarray] | DecodedVideoFrame] = []
        for sample in self._decode_segment(
            path,
            start_epoch=cursor,
            sample_fps=sample_fps,
            duration_seconds=decode_end - cursor,
            ffmpeg_path=self.recorder.ffmpeg_path,
            maximum_width=frame_width,
            start_offset_seconds=recording_video_lead(row) + max(0.0, cursor - row_start),
            probe_path=path,
            **decode,
        ):
            if self.stop_event.is_set():
                return
            decoded.append(sample)
            if sample[0] < sample_end - 1e-6:
                yield sample
        # Reached only when the decode ran to its end: a failed or abandoned
        # one says nothing reliable about the rest of the file.
        if decoded and decoded[-1][0] >= sample_end - 1e-6:
            with self._lock:
                self._read_ahead = _ReadAhead(
                    identity=identity,
                    decoded_from=cursor,
                    decoded_through=decode_end,
                    frames=decoded,
                    used_at=time.monotonic(),
                )
                self._arm_read_ahead_release(TRACKING_READ_AHEAD_IDLE_SECONDS)

    def read_recorded_frames(
        self,
        start_epoch: float,
        end_epoch: float,
        sample_fps: float,
        frame_width: int,
        *,
        after_epoch: float | None = None,
    ) -> TrackingFrameBatch:
        # Sampling starts after the last analyzed frame, but continuity must
        # include the interval between that cursor and the first new sample.
        continuity_start = start_epoch if after_epoch is None else min(start_epoch, after_epoch)
        if end_epoch <= continuity_start or frame_width <= 0:
            return TrackingFrameBatch((), continuity_start)
        self._refresh_recorder_boundary()
        boundary = self._continuity_boundary(continuity_start, end_epoch, sample_fps)
        readable_end = boundary.captured_at if boundary is not None else end_epoch
        if readable_end < start_epoch or (boundary is not None and readable_end == start_epoch):
            return TrackingFrameBatch(
                (), continuity_start, boundary.reason if boundary is not None else None,
                boundary.captured_at if boundary is not None else None,
            )
        rows = sorted(
            self.recorder.recording_rows_between(
                self.camera.id,
                start_epoch,
                readable_end,
                source="main",
                # The recorder maintains this index. Synchronous discovery
                # scans whole days and can exhaust a tracking session budget.
                discover_missing=False,
            ),
            key=lambda row: (
                float(row.get("start_epoch") or 0.0),
                float(row.get("end_epoch") or 0.0),
                str(row.get("path") or ""),
            ),
        )
        interval = 1.0 / max(0.1, float(sample_fps))
        live_bridge_start = max(
            start_epoch,
            readable_end - TRACKING_OPEN_SEGMENT_BRIDGE_SECONDS,
        )
        with self._lock:
            main_buffered = tuple(
                sorted(
                    (
                        (captured_at, frame)
                        for captured_at, frame in self.frames
                        if start_epoch <= captured_at <= end_epoch
                    ),
                    key=lambda sample: sample[0],
                )
            )
            live_buffered = tuple(
                sorted(
                    (
                        (captured_at, frame)
                        for captured_at, frame in self.live_frames
                        if live_bridge_start <= captured_at <= end_epoch
                    ),
                    key=lambda sample: sample[0],
                )
            )

        checked_tail = False

        def recorded_samples() -> Iterator[tuple[float, np.ndarray] | DecodedVideoFrame]:
            nonlocal checked_tail
            last_recorded_epoch = start_epoch - interval
            for row in rows:
                if self.stop_event.is_set():
                    return
                row_start = float(row.get("start_epoch") or 0.0)
                row_end = float(row.get("end_epoch") or row_start)
                sample_start = max(start_epoch, row_start)
                sample_end = min(readable_end, row_end)
                duration = sample_end - sample_start
                if duration <= 0.0:
                    continue
                path = Path(str(row.get("path") or ""))
                if not path.is_file():
                    continue
                # A real frame can land just beyond the nominal sampling grid.
                # Check within the same file, never across a recording boundary.
                # Keep the extra sample private and require a successful decode.
                probe_end = sample_end
                if (boundary is None and after_epoch is not None and row_start <= after_epoch
                        and row_end >= end_epoch and interval < end_epoch - after_epoch <= 1.5 * interval):
                    probe_end = min(row_end, after_epoch + 1.5 * interval + 2e-6)
                saw_next = False
                try:
                    for sample in self._row_samples(
                        row, path, row_start, row_end, sample_start, probe_end,
                        sample_fps, frame_width, after_epoch,
                    ):
                        captured_at, _frame = sample
                        if self.stop_event.is_set():
                            return
                        if captured_at >= sample_end - 1e-6:
                            saw_next = True
                            continue
                        if captured_at <= last_recorded_epoch + interval * 0.5:
                            continue
                        last_recorded_epoch = captured_at
                        yield sample
                    if saw_next and not self.stop_event.is_set():
                        checked_tail = True
                except RuntimeError as error:
                    LOGGER.warning(
                        "recorded tracking catch-up skipped %s/%s: %s",
                        self.camera.id,
                        path.name,
                        redact_secret_text(error),
                    )

        frames: list[tuple[float, np.ndarray] | DecodedVideoFrame] = []
        last_epoch = start_epoch - interval
        # Preference on near-ties: finalized recordings, then main history,
        # then live history for the open-segment tail only.
        for sample in merge(
            recorded_samples(),
            main_buffered,
            live_buffered,
            key=lambda sample: sample[0],
        ):
            captured_at, _frame = sample
            if self.stop_event.is_set():
                return TrackingFrameBatch(tuple(frames), last_epoch)
            if captured_at <= last_epoch + interval * 0.5:
                continue
            if captured_at > readable_end + 1e-6:
                break
            last_epoch = captured_at
            frames.append(sample)
        with self._lock:
            if self._read_ahead is not None:
                self._read_ahead.returned_epochs = tuple(sample[0] for sample in frames)
        covered_through = frames[-1][0] if frames else (end_epoch if checked_tail else start_epoch)
        # Only the unindexed tail can still be written. Allow one cut plus
        # the recorder's grace for indexing its just-closed predecessor.
        pending_from = None
        segment_seconds = getattr(self.recorder, "segment_seconds", None)
        if isinstance(segment_seconds, (int, float)):
            latest_end = max((float(row.get("end_epoch") or 0.0) for row in rows), default=start_epoch)
            earliest = max(latest_end, time.time() - segment_seconds - OPEN_SEGMENT_PREVIOUS_SECONDS)
            if earliest < readable_end:
                pending_from = earliest
        return TrackingFrameBatch(
            tuple(frames),
            covered_through,
            boundary.reason if boundary is not None else None,
            boundary.captured_at if boundary is not None else None,
            pending_from=pending_from,
        )

    def recorded_frames(
        self,
        start_epoch: float,
        end_epoch: float,
        sample_fps: float,
        frame_width: int,
    ) -> Iterator[tuple[float, np.ndarray] | DecodedVideoFrame]:
        """Stream samples for direct consumers without eager media decoding."""
        if end_epoch <= start_epoch or frame_width <= 0:
            return
        rows = sorted(
            self.recorder.recording_rows_between(
                self.camera.id, start_epoch, end_epoch, source="main"
            ),
            key=lambda row: (
                float(row.get("start_epoch") or 0.0),
                float(row.get("end_epoch") or 0.0),
                str(row.get("path") or ""),
            ),
        )
        interval = 1.0 / max(0.1, float(sample_fps))
        live_bridge_start = max(
            start_epoch, end_epoch - TRACKING_OPEN_SEGMENT_BRIDGE_SECONDS
        )
        with self._lock:
            main_buffered = tuple(
                sorted(
                    (
                        (captured_at, frame)
                        for captured_at, frame in self.frames
                        if start_epoch <= captured_at <= end_epoch
                    ),
                    key=lambda sample: sample[0],
                )
            )
            live_buffered = tuple(
                sorted(
                    (
                        (captured_at, frame)
                        for captured_at, frame in self.live_frames
                        if live_bridge_start <= captured_at <= end_epoch
                    ),
                    key=lambda sample: sample[0],
                )
            )

        def recorded_samples() -> Iterator[tuple[float, np.ndarray] | DecodedVideoFrame]:
            last_recorded_epoch = start_epoch - interval
            for row in rows:
                if self.stop_event.is_set():
                    return
                row_start = float(row.get("start_epoch") or 0.0)
                row_end = float(row.get("end_epoch") or row_start)
                sample_start = max(start_epoch, row_start)
                sample_end = min(end_epoch, row_end)
                if sample_end <= sample_start:
                    continue
                path = Path(str(row.get("path") or ""))
                if not path.is_file():
                    continue
                try:
                    for sample in self._decode_segment(
                        path,
                        start_epoch=sample_start,
                        sample_fps=sample_fps,
                        duration_seconds=sample_end - sample_start,
                        ffmpeg_path=self.recorder.ffmpeg_path,
                        maximum_width=frame_width,
                        start_offset_seconds=recording_video_lead(row) + max(0.0, sample_start - row_start),
                        probe_path=path,
                        **self._decode_options(),
                    ):
                        captured_at, _frame = sample
                        if self.stop_event.is_set():
                            return
                        if captured_at <= last_recorded_epoch + interval * 0.5:
                            continue
                        if captured_at > end_epoch + 1e-6:
                            break
                        last_recorded_epoch = captured_at
                        yield sample
                except RuntimeError as error:
                    LOGGER.warning(
                        "recorded tracking catch-up skipped %s/%s: %s",
                        self.camera.id,
                        path.name,
                        redact_secret_text(error),
                    )

        last_epoch = start_epoch - interval
        for sample in merge(
            recorded_samples(), main_buffered, live_buffered, key=lambda sample: sample[0]
        ):
            captured_at, _frame = sample
            if self.stop_event.is_set():
                return
            if captured_at <= last_epoch + interval * 0.5:
                continue
            if captured_at > end_epoch + 1e-6:
                break
            last_epoch = captured_at
            yield sample

    def recorded_frame_at(
        self,
        captured_at: float,
        frame_width: int,
        reference: VideoFrameReference | None = None,
    ) -> np.ndarray | None:
        """Decode one full-detail frame nearest a nominated tracking timestamp.

        This deliberately bypasses the low-resolution in-memory history. Cover
        promotion happens after tracking completes, when the finalized main
        recording can provide a durable image at the camera's native aspect.
        """
        if self.stop_event.is_set() or captured_at <= 0.0 or frame_width <= 0:
            return None
        rows = sorted(
            self.recorder.recording_rows_between(
                self.camera.id,
                captured_at - 0.05,
                captured_at + 0.05,
                source="main",
            ),
            key=lambda row: (
                abs(float(row.get("start_epoch") or 0.0) - captured_at),
                str(row.get("path") or ""),
            ),
        )
        if reference is not None and reference.exact:
            for row in rows:
                path = Path(str(row.get("path") or ""))
                if (
                    path.is_file()
                    and reference.source_path.resolve() == path.resolve()
                ):
                    exact = video_frame_at_reference(
                        reference,
                        ffmpeg_path=self.recorder.ffmpeg_path,
                        maximum_width=(mp4_video_dimensions(path) or (frame_width, 0))[0],
                    )
                    return exact.frame if exact is not None else None
            return None
        for row in rows:
            row_start = float(row.get("start_epoch") or 0.0)
            row_end = float(row.get("end_epoch") or row_start)
            if not (row_start <= captured_at <= row_end + 1e-6):
                continue
            path = Path(str(row.get("path") or ""))
            if not path.is_file():
                continue
            try:
                samples = iter(sampled_video_frames(
                    path,
                    start_epoch=captured_at,
                    sample_fps=1.0,
                    duration_seconds=0.1,
                    ffmpeg_path=self.recorder.ffmpeg_path,
                    maximum_width=(mp4_video_dimensions(path) or (frame_width, 0))[0],
                    start_offset_seconds=recording_video_lead(row) + max(0.0, captured_at - row_start),
                    probe_path=path,
                ))
                try:
                    return next(samples, (None, None))[1]
                finally:
                    close_samples = getattr(samples, "close", None)
                    if callable(close_samples):
                        close_samples()
            except (OSError, RuntimeError) as error:
                LOGGER.warning(
                    "tracking cover frame decode skipped %s/%s: %s",
                    self.camera.id,
                    path.name,
                    redact_secret_text(error),
                )
        return None
