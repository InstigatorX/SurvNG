"""Two-pass face capture for one recorded person event.

Pass one finds each person's closest moments on the sub-stream (or, without
one, from the event's stored person boxes, then the refinement plan offsets).
Pass two searches the main stream only around those moments: person boxes,
the upper-body crop of each, and the capture engine's faces in it. Each person
keeps the few best faces by AdaFace norm that pass the size and norm cuts.

Decoding and inference are passed in, so the same core runs in the service
(isolated workers, recording index) and offline (in-process models).
"""
from __future__ import annotations

import hashlib
import heapq
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from ..face_detection_geometry import padded_crop, upper_body_window
from .moments import Box, Track, choose_moments, iou, link_tracks, merge_windows

# The old face-evidence step reached 0.8 s past the outermost plan offsets.
PLAN_REACH_SECONDS = 0.9
# A frame this close to a moment shows its window was read there.
DECODED_MOMENT_SECONDS = 0.25
MAX_WINDOW_SECONDS = 30.0
SUB_SAMPLE_FPS = 5.0
# Kept faces of one person are at least this far apart in time.
MIN_FACE_SPACING_SECONDS = 0.25
# A second-pass person belongs to a first-pass track when their boxes overlap
# this much at the nearest first-pass sample within this time.
TRACK_MATCH_IOU = 0.1
TRACK_MATCH_SECONDS = 1.0
# Second-pass tracks matched to no first-pass track are numbered from here.
UNMATCHED_TRACK_BASE = 1000
# Candidates are held as JPEG crops (tens of kilobytes each) within this
# budget per event; past it the lowest norms go first. A count limit was far
# stricter than memory needs and could crowd a quieter person out of a busy
# event before the per-person limit applied.
MAX_CANDIDATE_BYTES = 64 * 1024 * 1024
CANDIDATE_JPEG_QUALITY = 95

FrameSource = Callable[[float, float], Iterable[tuple[float, np.ndarray]]]
"""(start, end) seconds relative to the event -> (offset, BGR frame), in order."""


class CaptureCancelled(Exception):
    """The caller asked the capture to stop."""


def _transient(error: BaseException) -> bool:
    """Inference shed for incident work: the whole capture is retried later."""
    from ..inference_runtime.types import InferenceUnavailable

    return isinstance(error, InferenceUnavailable)


@dataclass(frozen=True)
class CaptureSettings:
    min_norm: float = 13.0
    min_size: float = 48.0
    moments_per_track: int = 4
    faces_per_track: int = 3
    margin_seconds: float = 3.0
    moment_radius_seconds: float = 0.5

    @classmethod
    def from_config(cls, config: Any) -> CaptureSettings:
        return cls(
            min_norm=float(config.face_capture_min_norm),
            min_size=float(config.face_capture_min_size),
            moments_per_track=int(config.face_capture_moments_per_track),
            faces_per_track=int(config.face_capture_faces_per_track),
            margin_seconds=float(config.face_capture_margin_seconds),
            moment_radius_seconds=float(config.face_capture_moment_radius_seconds),
        )


@dataclass
class CapturedFace:
    track: int
    offset: float
    box: tuple[float, float, float, float]
    landmarks: list[list[float]]
    confidence: float
    norm: float
    embedding: np.ndarray
    crop: np.ndarray
    # (width, height) of the main-stream frame the box is in; binds the face
    # to a scene object whose boxes are in the detector's frame.
    frame_size: tuple[int, int] | None = None


@dataclass
class CaptureResult:
    faces: list[CapturedFace] = field(default_factory=list)
    moment_source: str = ""
    moments: list[float] = field(default_factory=list)
    window: tuple[float, float] = (0.0, 0.0)
    sub_frames: int = 0
    main_frames: int = 0
    candidates: int = 0
    # Moments another event of the same visit already captured (skipped).
    covered_moments: int = 0
    # Moments whose main-stream window was read (frames, no error): what
    # another event of the visit may skip.
    decoded_moments: list[float] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


# Event offsets alone collide when two segments overlap. Native sources
# supply a path and source PTS. Offline frame iterators use position.
_FrameKey = tuple[Path | None, float, float]


def _identified_frames(source: FrameSource, start: float, end: float) -> Iterator[tuple[_FrameKey, np.ndarray]]:
    if isinstance(source, _StreamSource):
        yield from source.identified_frames(start, end)
    else:
        for index, (offset, frame) in enumerate(source(start, end)):
            yield (None, index, offset), frame


@dataclass
class _FrameSearch:
    main: bool
    key: _FrameKey
    shape: tuple[int, ...]
    people: list[Box]
    pixels: bytes = b""
    # Crop origin and faces, in person order. No reference to the image.
    answers: list[tuple[int, int, list[dict[str, Any]]]] = field(default_factory=list)


@dataclass
class CaptureProgress:
    """Completed frames of an interrupted pass. Never retain decoders or raw frames."""

    pending: _FrameSearch | None = None
    samples: dict[_FrameKey, list[Box]] = field(default_factory=dict)
    face_sizes: dict[tuple[float, Box], float] = field(default_factory=dict)
    sampled: bool = False
    people: dict[_FrameKey, list[Box]] = field(default_factory=dict)
    found: list[tuple[float, int, float, Box, dict[str, Any], bytes]] = field(default_factory=list)
    candidates: int = 0
    completed_windows: set[tuple[float, float]] = field(default_factory=set)
    decoded_moments: list[float] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def event_window(plan_offsets: Iterable[float], margin: float) -> tuple[float, float]:
    """The plan's reach plus ``margin`` either side, at most 30 s long."""
    offsets = list(plan_offsets) or [0.0]
    start = min(offsets) - PLAN_REACH_SECONDS - margin
    end = max(offsets) + PLAN_REACH_SECONDS + margin
    return round(start, 3), round(min(end, start + MAX_WINDOW_SECONDS), 3)


def _scaled(boxes: list[Box], frame: np.ndarray, size: tuple[int, int] | None) -> list[Box]:
    if not size:
        return boxes
    height, width = frame.shape[:2]
    sx, sy = size[0] / width, size[1] / height
    return [(b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy) for b in boxes]


def person_keys(first: list[Track], second: list[Track]) -> list[int]:
    """For each second-pass track, the first-pass track it continues (by majority of
    its samples), so one person searched in separate windows keeps one id."""
    matched: list[tuple[int | None, int]] = []
    for track in second:
        votes: dict[int, int] = {}
        for offset, box in track.samples:
            best, best_overlap = None, TRACK_MATCH_IOU
            for number, candidate in enumerate(first):
                near = [s for s in candidate.samples if abs(s[0] - offset) <= TRACK_MATCH_SECONDS]
                if not near:
                    continue
                _, nearest = min(near, key=lambda s: abs(s[0] - offset))
                overlap = iou(box, nearest)
                if overlap >= best_overlap:
                    best, best_overlap = number, overlap
            if best is not None:
                votes[best] = votes.get(best, 0) + 1
        best_key = max(votes, key=votes.get) if votes else None
        matched.append((best_key, votes[best_key] if best_key is not None else 0))
    # One person per key at a time: of second-pass tracks that share a key at
    # overlapping times (two people the first pass saw as one), the best
    # matched keeps it and the others get keys of their own.
    base = max(UNMATCHED_TRACK_BASE, len(first))
    keys = [base + index for index in range(len(second))]
    spans: dict[int, list[tuple[float, float]]] = {}
    for index in sorted(range(len(second)), key=lambda i: -matched[i][1]):
        key = matched[index][0]
        samples = second[index].samples
        if key is None or not samples:
            continue
        start, end = samples[0][0], samples[-1][0]
        if all(end < low or start > high for low, high in spans.get(key, ())):
            spans.setdefault(key, []).append((start, end))
            keys[index] = key
    return keys


def keep_best(candidates: list[CapturedFace], per_track: int) -> list[CapturedFace]:
    """Each track's highest-norm faces, at least 0.25 s apart."""
    kept: list[CapturedFace] = []
    for track in sorted({face.track for face in candidates}):
        chosen: list[CapturedFace] = []
        for face in sorted((f for f in candidates if f.track == track), key=lambda f: (-f.norm, f.offset)):
            if len(chosen) >= per_track:
                break
            if all(abs(face.offset - other.offset) >= MIN_FACE_SPACING_SECONDS for other in chosen):
                chosen.append(face)
        kept.extend(sorted(chosen, key=lambda f: f.offset))
    return kept


def capture_event(
    *,
    plan_offsets: Iterable[float],
    main_frames: FrameSource,
    detect_people: Callable[[np.ndarray], list[Box]],
    capture_faces: Callable[[np.ndarray], list[dict[str, Any]]],
    settings: CaptureSettings,
    sub_frames: FrameSource | None = None,
    find_faces: Callable[[np.ndarray], list[dict[str, Any]]] | None = None,
    main_size: tuple[int, int] | None = None,
    stored_people: Iterable[tuple[float, list[Box]]] = (),
    cancelled: Callable[[], bool] = lambda: False,
    covered: Callable[[float], bool] = lambda _offset: False,
    progress: CaptureProgress | None = None,
) -> CaptureResult:
    plan = list(plan_offsets)
    progress = progress or CaptureProgress()
    result = CaptureResult(window=event_window(plan, settings.margin_seconds), errors=progress.errors)
    start, end = result.window

    def check() -> None:
        if cancelled():
            raise CaptureCancelled()

    def search_frame(key: _FrameKey, frame: np.ndarray, *, main: bool) -> _FrameSearch:
        # Admission can yield between any two model calls, including between
        # people on the same frame. Resume with the next unanswered crop.
        current = progress.pending
        if (current is None or (current.main, current.key, current.shape) != (main, key, frame.shape)
                or current.pixels != hashlib.sha256(np.ascontiguousarray(frame)).digest()):
            current = _FrameSearch(main, key, frame.shape, detect_people(frame))
        model = capture_faces if main else find_faces
        if model is not None:
            height, width = frame.shape[:2]
            for person in current.people[len(current.answers):]:
                window = upper_body_window(person, width, height)
                if window is None:
                    current.answers.append((0, 0, []))
                    continue
                left, top, right, bottom = window
                try:
                    faces = model(frame[top:bottom, left:right])
                except Exception:
                    # Only interrupted work needs a pixel comparison. A
                    # different decode must never inherit another face's data.
                    current.pixels = hashlib.sha256(np.ascontiguousarray(frame)).digest()
                    progress.pending = current
                    raise
                current.answers.append((left, top, faces))
        progress.pending = None
        return current

    # Pass one: where is each person closest?
    first_tracks: list[Track] = []
    if sub_frames is not None:
        try:
            for key, frame in (() if progress.sampled else _identified_frames(sub_frames, start, end)):
                check()
                if key in progress.samples:
                    continue
                offset = key[2]
                sample = search_frame(key, frame, main=False)
                scaled = _scaled(sample.people, frame, main_size)
                scale = (main_size[0] / frame.shape[1]) if main_size else 1.0
                for (_, _, faces), main_box in zip(sample.answers, scaled):
                    sides = [min(f["box"][2] - f["box"][0], f["box"][3] - f["box"][1]) for f in faces]
                    if sides:
                        progress.face_sizes[(offset, main_box)] = max(sides) * scale
                progress.samples[key] = scaled
        except (OSError, RuntimeError) as error:
            if _transient(error):
                raise
            result.errors.append(f"sub-stream: {error}")
        result.errors.extend(f"sub-stream {error}" for error in getattr(sub_frames, "errors", ()))
        progress.sampled = True
        result.sub_frames = len(progress.samples)
        first_tracks = link_tracks([(key[2], boxes) for key, boxes in progress.samples.items()])
        result.moments = choose_moments(
            first_tracks, per_track=settings.moments_per_track, face_sizes=progress.face_sizes,
        )
        result.moment_source = "sub-stream" if result.moments else ""
    if not result.moments:
        stored = [(o, b) for o, b in stored_people if start <= o <= end and b]
        first_tracks = link_tracks(stored)
        result.moments = choose_moments(first_tracks, per_track=settings.moments_per_track)
        result.moment_source = "stored observations" if result.moments else ""
    if not result.moments:
        result.moments = sorted(round(o, 3) for o in plan)
        result.moment_source = "plan offsets"
    # Overlapping events of one visit share frames: a moment another of them
    # already captured would only store the same faces again.
    uncovered = [moment for moment in result.moments if not covered(moment)]
    result.covered_moments = len(result.moments) - len(uncovered)
    result.moments = uncovered

    # Pass two: the main stream around those moments.
    # Only the padded face crop is kept, never the whole frame.
    found = progress.found
    held = sum(len(item[5]) for item in found)
    prior_errors = 0
    for low, high in merge_windows(result.moments, settings.moment_radius_seconds):
        if (low, high) in progress.completed_windows:
            continue
        try:
            for key, frame in _identified_frames(main_frames, low, high):
                check()
                if key in progress.people:
                    continue
                height, width = frame.shape[:2]
                offset = key[2]
                sample = search_frame(key, frame, main=True)
                for person, (left, top, faces) in zip(sample.people, sample.answers):
                    for face in faces:
                        x1, y1, x2, y2 = face["box"]
                        box = (x1 + left, y1 + top, x2 + left, y2 + top)
                        progress.candidates += 1
                        if face["norm"] < settings.min_norm or min(box[2] - box[0], box[3] - box[1]) < settings.min_size:
                            continue
                        cropped = padded_crop(frame, box)
                        if cropped is None:
                            continue
                        landmarks = [[x + left, y + top] for x, y in face["landmarks"]]
                        ok, encoded = cv2.imencode(".jpg", cropped[0], [cv2.IMWRITE_JPEG_QUALITY, CANDIDATE_JPEG_QUALITY])
                        if not ok:
                            continue
                        entry = {**face, "box": box, "landmarks": landmarks,
                                 "embedding": np.asarray(face["embedding"], dtype=np.float32),
                                 "frame_size": (int(width), int(height))}
                        jpeg = encoded.tobytes()
                        heapq.heappush(found, (float(face["norm"]), progress.candidates, offset,
                                               person, entry, jpeg))
                        held += len(jpeg)
                        while held > MAX_CANDIDATE_BYTES and len(found) > 1:
                            held -= len(heapq.heappop(found)[5])
                # Only a frame searched to the end counts as read.
                progress.people[key] = sample.people
        except (OSError, RuntimeError) as error:
            if _transient(error):
                raise
            result.errors.append(f"main stream {low:+.1f}..{high:+.1f}: {error}")
        finally:
            # The decoder belongs to this attempt. Keep errors alongside
            # completed frames even if a later admission yields the pass.
            for message in getattr(main_frames, "errors", ())[prior_errors:]:
                error_text = f"main stream {message}"
                if error_text not in result.errors:
                    result.errors.append(error_text)
            prior_errors = len(getattr(main_frames, "errors", ()))
        progress.completed_windows.add((low, high))
        progress.decoded_moments.extend(
            moment for moment in result.moments
            if low <= moment <= high and any(low <= at <= high and abs(at - moment) <= DECODED_MOMENT_SECONDS
                                             for _, _, at in progress.people)
        )
    result.main_frames = len(progress.people)
    result.candidates = progress.candidates
    result.decoded_moments = progress.decoded_moments

    second_tracks = link_tracks([(key[2], boxes) for key, boxes in progress.people.items()])
    track_of: dict[tuple[float, Box], int] = {}
    for key, track in zip(person_keys(first_tracks, second_tracks), second_tracks):
        for offset, box in track.samples:
            track_of[(offset, box)] = key
    candidates = []
    jpegs: dict[int, bytes] = {}
    for _, _, offset, person, face, jpeg in found:
        candidates.append(CapturedFace(
            track=track_of.get((offset, person), -1),
            offset=round(offset, 3),
            box=tuple(round(v, 1) for v in face["box"]),
            landmarks=face["landmarks"],
            confidence=float(face["confidence"]),
            norm=float(face["norm"]),
            embedding=np.asarray(face["embedding"], dtype=np.float32),
            crop=np.empty((0, 0, 3), np.uint8),
            frame_size=face.get("frame_size"),
        ))
        jpegs[id(candidates[-1])] = jpeg
    result.faces = keep_best(candidates, settings.faces_per_track)
    for face in result.faces:
        face.crop = cv2.imdecode(np.frombuffer(jpegs[id(face)], np.uint8), cv2.IMREAD_COLOR)
    return result


class _StreamSource:
    """Frames of one recording source over event-relative windows.

    Each segment covering a window is decoded once from its keyframe through
    the window (``recording_frame_runs.stream_frames``), holding only its
    short, byte-bounded queue of frames. ``fps`` thins the frames by time
    (the sub-stream's moment pass); without it every frame comes through. A segment that cannot be decoded is
    skipped and noted in ``errors``; the window's other segments still run. A
    GPU that fails for other than the file is not used again for this event.
    """

    def __init__(self, source, rows, event_epoch, ffmpeg_path, hardware_acceleration, fps=None):
        self.source = source
        self.rows = rows
        self.event_epoch = event_epoch
        self.ffmpeg_path = ffmpeg_path
        self.hardware = hardware_acceleration
        self.interval = 1.0 / fps if fps else 0.0
        self.errors: list[str] = []
        self._sizes: dict[str, tuple[int, int] | None] = {}

    def _size(self, path: Path) -> tuple[int, int] | None:
        from ..recorded_video_frames import _ffprobe_video_metadata
        from ..recording_media import mp4_video_dimensions

        key = str(path)
        if key not in self._sizes:
            size = mp4_video_dimensions(path)
            if size is None:
                try:
                    width, height, *_ = _ffprobe_video_metadata(path, self.ffmpeg_path)
                except RuntimeError:
                    # Unprobeable (gone, unfinished): this segment is skipped
                    # and noted, the window's other segments still run.
                    width = height = 0
                size = (width, height) if width > 0 and height > 0 else None
            self._sizes[key] = size
        return self._sizes[key]

    def _gpu_failed(self) -> None:
        self.hardware = None

    def __call__(self, start: float, end: float) -> Iterator[tuple[float, np.ndarray]]:
        for (_, _, offset), frame in self.identified_frames(start, end):
            yield offset, frame

    def identified_frames(self, start: float, end: float) -> Iterator[tuple[_FrameKey, np.ndarray]]:
        from ..recorded_decoder import FAILURE_UNREADABLE_INPUT
        from ..recording_frame_runs import FrameRunError, stream_frames
        from ..recording_media import recording_video_lead

        epoch = self.event_epoch
        next_due = start
        for row in self.rows(self.source, epoch + start, epoch + end):
            path = Path(row["path"])
            segment_start = float(row["start_epoch"])
            local_start = max(0.0, epoch + start - segment_start)
            local_end = epoch + end - segment_start
            if local_end - local_start <= 0.02:
                continue
            # The decoder takes and returns times from the start of the file.
            lead = recording_video_lead(row)
            try:
                size = self._size(path)
                if size is None:
                    raise FrameRunError(FAILURE_UNREADABLE_INPUT, f"{path.name} has no video size")
                for pts, frame in stream_frames(
                    self.ffmpeg_path, path, lead + local_start, lead + local_end, size=size,
                    hardware_acceleration=self.hardware, consumer="face_capture",
                    on_hardware_failure=self._gpu_failed,
                ):
                    if pts is None:
                        continue
                    offset = segment_start + (pts - lead) - epoch
                    if self.interval:
                        if offset < next_due:
                            continue
                        next_due = offset + self.interval
                    yield (path, pts, offset), frame
            except (FrameRunError, OSError) as error:
                self.errors.append(f"{path.name}: {error}")


def rows_for_window(
    rows: Callable[[str, float, float], list[dict[str, Any]]], start_epoch: float, end_epoch: float,
) -> Callable[[str, float, float], list[dict[str, Any]]]:
    """``rows`` with one index lookup per source for the whole event window,
    filtered in memory for each moment window after that."""
    fetched: dict[str, list[dict[str, Any]]] = {}

    def cached(source: str, start: float, end: float) -> list[dict[str, Any]]:
        if source not in fetched:
            fetched[source] = list(rows(source, start_epoch, end_epoch))
        return [
            row for row in fetched[source]
            if float(row["start_epoch"]) < end and float(row["start_epoch"]) + float(row["duration_seconds"]) > start
        ]

    return cached


def sub_stream_source(
    rows: Callable[[str, float, float], list[dict[str, Any]]],
    event_epoch: float,
    ffmpeg_path: str,
    fps: float = SUB_SAMPLE_FPS,
    hardware_acceleration: str | None = None,
) -> FrameSource:
    """Sub-stream (``live`` recording) frames, about ``fps`` a second."""
    return _StreamSource("live", rows, event_epoch, ffmpeg_path, hardware_acceleration, fps)


def main_stream_source(
    rows: Callable[[str, float, float], list[dict[str, Any]]],
    event_epoch: float,
    ffmpeg_path: str,
    ffprobe_path: str = "",
    hardware_acceleration: str | None = None,
) -> FrameSource:
    """Every main-stream frame in a window, streamed a segment at a time."""
    return _StreamSource("main", rows, event_epoch, ffmpeg_path, hardware_acceleration)
