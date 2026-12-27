"""Looks for a past day, taken from the recordings, for ``replay.py``.

The live shadow run looks at the sub-stream as things happen. For a day it
was not running (or to try a rule that would have bought other looks), this
plans the looks it would have taken, in simulated time, with the real
planner, and takes each one from the recordings:

- Triggers: ``shadow_triggers`` (and doorbell presses) where the shadow store
  holds the day; otherwise today's stored motion decisions (``motion_audits``)
  and motion events. Plus the sweep: every ``sweep_interval_s`` on cameras
  without continuous analysis (there ``scene_change_since`` always reports
  change, as live), otherwise every ``sweep_heartbeat_s``.
- Frames: the camera's recorded sub-stream (``live``) when there is one, else
  the main recording, decoded at each look time through the existing
  recording media code and downscaled to the live look width.
- The detector runs in this process at the lowest priority: before each pass
  it asks the running SurvNG (its owner-only status socket, read-only) whether
  live work is waiting, and pauses while it is; ``looks_per_minute`` caps the
  rate. A pause longer than ``max_pause_s`` stops cleanly; ``--resume`` goes on.
- Output: JSONL that ``replay.py`` reads (looks, triggers, doorbells, ticks),
  so ``--set`` overrides, ``--into`` and the comparison with today's incidents
  work unchanged.

It never writes to today's databases or the live shadow store: every
database is opened read-only, recordings are only read.

Today (``--to`` reaching the present): on a camera that records fragmented
(``camera.recording_fragmented``) the open segment is read up to its last
completed fragment, by today's readiness rule (now minus
``RECORDED_OPEN_SEGMENT_READY_SECONDS`` and ``RECORDED_OPEN_SEGMENT_TAIL_SECONDS``
from ``motion_pipeline.object_detection``); it never waits for the segment to
close or be indexed. A camera that does not record fragmented stops at its
last closed segment, and the dry run and the summary say so. This follows
the new design's standing rule for every main-recording read while an
incident can still be going.

Fidelity limits: no motion signal (so no crop pass and no Movement), no
change-driven sweeps on cameras with continuous analysis (heartbeat only),
ring looks are the recorded frames 1-2 s before a trigger (not the live
ring), and where only the main stream is recorded its frames are downscaled.

Run it on the Docker host, inside the SurvNG container as its service user
(container paths from compose.yaml), e.g.::

    docker exec -it -u survng survng nice -n 19 python -m survng.app.shadow_run.from_recordings \\
        --config /config/config.json --database-dir /data/database \\
        --recording-index /data/recording-index/recordings.sqlite3 \\
        --day 2026-12-20 --dry-run
    ... --day 2026-12-20 --out /data/replay/2026-12-20.jsonl
    python -m survng.app.shadow_run.replay /data/replay/2026-12-20.jsonl --set close_quiet_s=45
"""

from __future__ import annotations

import argparse
import heapq
import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np

from . import segment_times
from .engine import ShadowEngine
from .model import LOOK_FAILED, LOOK_OK, Look
from .report import day_bounds
from .runtime import _crop_region, frame_light, zoned_detections
from .schedule import LIVE, RING, LookPlanner, PlannedLook
from .settings import ShadowSettings

DONE = "replay_camera_done"  # a part file's last line once its camera is complete (replay.py ignores it)


@dataclass(frozen=True)
class ReplaySettings:
    looks_per_minute: int = 120  # a cap on detector passes, wall clock
    max_pause_s: float = 3600.0  # live work waiting this long stops the run (resume later)
    pause_poll_s: float = 5.0
    frame_tolerance_s: float = 0.75  # a look's frame must be this close to its time
    default_width: int = 640  # when the live look width is not known
    decode_ahead_s: float = 4.0  # frames decoded past a look, for the looks that follow
    step_s: float = 0.25  # simulated time step while a camera is busy
    tick_every_s: float = 5.0
    decode_seconds_per_look: float = 0.35  # for the dry run's estimate
    detect_seconds_per_look: float = 0.03


class ReplayPaused(RuntimeError):
    """Live work kept the detector busy for longer than max_pause_s."""


# --------------------------------------------------------------- triggers
@dataclass(order=True)
class Input:
    t: float
    kind: str = field(compare=False)  # trigger | doorbell
    source: str = field(compare=False, default="")


def _ro(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def _epoch(value: Any) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()


def inputs_from_shadow(path: Path, start: float, end: float, cameras: Iterable[str]) -> dict[str, list[Input]] | None:
    """The live shadow run's own triggers and doorbell presses, or None if it does not hold the day."""
    if not path.is_file():
        return None
    wanted = set(cameras)
    out: dict[str, list[Input]] = {camera: [] for camera in wanted}
    with closing(_ro(path)) as conn:
        rows = conn.execute(
            "select camera, t, source from shadow_triggers where t >= ? and t < ? and source != 'sweep' order by t",
            (start, end)).fetchall()
        bells = conn.execute(
            "select camera, t from shadow_doorbells where t >= ? and t < ? and verdict='sound' order by t",
            (start, end)).fetchall()
    if not rows and not bells:
        return None
    for row in rows:
        if row["camera"] in wanted:
            out[row["camera"]].append(Input(float(row["t"]), "trigger", str(row["source"])))
    for row in bells:
        if row["camera"] in wanted:
            out[row["camera"]].append(Input(float(row["t"]), "doorbell"))
    return {camera: sorted(items) for camera, items in out.items()}


def sweeps_from_shadow(path: Path, start: float, end: float, cameras: Iterable[str]) -> dict[str, list[float]]:
    """When the live shadow run swept each camera (its store's sweep windows), read-only."""
    wanted = set(cameras)
    out: dict[str, list[float]] = {camera: [] for camera in wanted}
    if not path.is_file():
        return out
    with closing(_ro(path)) as conn:
        for row in conn.execute("select camera, t from shadow_windows where outcome='sweep' and t >= ? and t < ? "
                                "order by t", (start, end)):
            if row["camera"] in wanted:
                out[row["camera"]].append(float(row["t"]))
    return out


def inputs_from_events(path: Path, start: float, end: float, cameras: Iterable[str]) -> dict[str, list[Input]]:
    """Today's stored motion decisions and motion events as triggers (within 1 s of another: one)."""
    wanted = set(cameras)
    found: dict[str, list[Input]] = {camera: [] for camera in wanted}
    if not path.is_file():
        return found
    lo, hi = datetime.fromtimestamp(start).astimezone().isoformat(), datetime.fromtimestamp(end).astimezone().isoformat()
    with closing(_ro(path)) as conn:
        tables = {row[0] for row in conn.execute("select name from sqlite_master where type='table'")}
        rows: list[tuple[str, Any, str]] = []
        if "motion_audits" in tables:
            rows += [(r[0], r[1], "motion:audit") for r in conn.execute(
                "select camera_id, created_at from motion_audits where created_at >= ? and created_at < ?", (lo, hi))]
        if "events" in tables:
            rows += [(r[0], r[1], "motion:event") for r in conn.execute(
                "select camera_id, created_at from events where kind='motion' and created_at >= ? and created_at < ?",
                (lo, hi))]
    for camera, created, source in rows:
        if camera not in wanted:
            continue
        try:
            t = _epoch(created)
        except ValueError:
            continue
        if start <= t < end:
            found[camera].append(Input(t, "trigger", source))
    out = {}
    for camera, items in found.items():
        merged: list[Input] = []
        for item in sorted(items):
            if merged and item.t - merged[-1].t < 1.0:
                continue
            merged.append(item)
        out[camera] = merged
    return out


def continuous_from_shadow(path: Path, cameras: Iterable[str]) -> set[str]:
    """Cameras whose live idle sweeps ran at the heartbeat (continuous analysis), from the shadow store."""
    result: set[str] = set()
    if not path.is_file():
        return result
    s = ShadowSettings()
    with closing(_ro(path)) as conn:
        for camera in cameras:
            times = [float(r[0]) for r in conn.execute(
                "select t from shadow_windows where camera=? and outcome='sweep' order by t desc limit 200", (camera,))]
            gaps = [a - b for a, b in zip(times, times[1:]) if a - b < s.sweep_heartbeat_s * 1.5]
            if len(gaps) >= 10 and sorted(gaps)[len(gaps) // 2] > (s.sweep_interval_s + s.sweep_heartbeat_s) / 2:
                result.add(camera)
    return result


def open_segment(newest_indexed: Path, newest_start: float, now: float) -> tuple[Path, float] | None:
    """The file being written after the newest indexed one, by name, as the recorder names them:
    ``<camera>/<source>/<YYYY-MM-DD>/<HH>/<start>.mp4`` (this hour and the last)."""
    from ..recording_process.index import RecordingIndexMixin

    # The recorder's own name rule (recording_start_epoch uses no instance state).
    names = RecordingIndexMixin.__new__(RecordingIndexMixin)
    base = newest_indexed.parent.parent.parent
    candidates: list[tuple[float, Path]] = []
    for hours_back in (1, 0):
        when = datetime.fromtimestamp(now - hours_back * 3600)
        folder = base / when.strftime("%Y-%m-%d") / when.strftime("%H")
        for path in (folder.glob("*.mp4") if folder.is_dir() else ()):
            begin = names.recording_start_epoch(path)
            if begin is not None and begin > newest_start and begin < now:
                candidates.append((begin, path))
    if not candidates:
        return None
    begin, path = max(candidates)
    return path, begin


def readable_until(now: float) -> float:
    """Today's readiness rule for an open fragmented segment: its last completed fragment."""
    from ..motion_pipeline.object_detection import (
        RECORDED_OPEN_SEGMENT_READY_SECONDS,
        RECORDED_OPEN_SEGMENT_TAIL_SECONDS,
    )

    return now - RECORDED_OPEN_SEGMENT_READY_SECONDS - RECORDED_OPEN_SEGMENT_TAIL_SECONDS


def last_closed_end(index_path: Path, camera: str) -> float | None:
    """Where a camera's closed, indexed recordings end (sub-stream first, as frames are read)."""
    if not index_path.is_file():
        return None
    with closing(_ro(index_path)) as conn:
        for source in ("live", "main"):
            row = conn.execute("select max(end_epoch) from recordings where camera_id=? and source=?",
                               (camera, source)).fetchone()
            if row and row[0] is not None:
                return float(row[0])
    return None


def camera_ends(cameras: list[str], fragmented: set[str], end: float, now: float,
                index_path: Path) -> tuple[dict[str, float], dict[str, str]]:
    """Per camera, where the day can be read to when it reaches the present, and why."""
    ends: dict[str, float] = {}
    notes: dict[str, str] = {}
    ready = readable_until(now)
    for camera in cameras:
        if end <= ready - 3600.0:
            ends[camera] = end  # a past day: all recordings are closed
        elif camera in fragmented:
            ends[camera] = min(end, ready)
            notes[camera] = "reads the open fragmented segment up to its last completed fragment"
        else:
            closed = last_closed_end(index_path, camera)
            ends[camera] = min(end, closed) if closed is not None else min(end, ready)
            notes[camera] = "not recorded fragmented: stops at the last closed segment"
    return ends, notes


def widths_from_shadow(path: Path) -> dict[str, int]:
    """Each camera's live look width (its sub-stream), from the shadow run's latest daily report."""
    if not path.is_file():
        return {}
    with closing(_ro(path)) as conn:
        row = conn.execute("select report_json from shadow_reports order by day desc limit 1").fetchone()
    widths = {}
    for camera, size in ((json.loads(row[0]).get("cameras") or {}).get("sub_stream") or {}).items() if row else ():
        try:
            widths[str(camera)] = int(str(size).split("x")[0])
        except ValueError:
            continue
    return widths


# ----------------------------------------------------------------- frames
class RecordingFrames:
    """Frames at a time from a camera's recordings (sub-stream first, else main), read-only.

    Each decode runs from the keyframe before the look through
    ``decode_ahead_s`` past it, so the looks that follow (a window, a watched
    part) reuse its frames; frames are downscaled to the look width.
    """

    def __init__(self, index_path: Path, ffmpeg: str, widths: dict[str, int], settings: ReplaySettings,
                 hardware: str | None = None, open_until: dict[str, float] | None = None,
                 sources: tuple[str, ...] = ("live", "main"), correct_labels: bool = True) -> None:
        self.index_path = index_path
        # Recorder labels that crept during delayed delivery are moved back (segment_times);
        # the index and the files are never written.
        self.correct_labels = correct_labels
        self._label_corrections: dict[tuple[str, str], tuple[dict[str, float], list[Any], float]] = {}
        # Recording sources in order of preference: the sub-stream ("live")
        # first, else the main one; ("main",) for main-stream close-ups.
        self.sources = sources
        # Fragmented cameras only: read the open segment up to this time (its
        # last completed fragment, by today's readiness rule).
        self.open_until = open_until or {}
        self.ffmpeg = ffmpeg
        self.widths = widths
        self.settings = settings
        self.hardware = hardware
        self._cache: dict[str, tuple[float, float, list[tuple[float, np.ndarray]]]] = {}
        self.decoded_runs = 0
        self.errors: list[str] = []

    def _rows(self, camera: str, start: float, end: float, corrected: bool = True) -> list[dict[str, Any]]:
        conn = _ro(self.index_path)
        try:
            for source in self.sources:
                shifts, _episodes, widen = self._corrections(conn, camera, source) if corrected else ({}, [], 0.0)
                rows = [dict(r) for r in conn.execute(
                    "select path, source, start_epoch, duration_seconds, end_epoch from recordings where camera_id=? "
                    "and source=? and start_epoch < ? and start_epoch > ? and end_epoch > ? order by start_epoch",
                    (camera, source, end + widen, start - 3600.0, start))]
                if shifts:
                    rows = [r for r in segment_times.apply(rows, shifts)
                            if float(r["start_epoch"]) < end and float(r["end_epoch"]) > start]
                    rows.sort(key=lambda r: float(r["start_epoch"]))
                opened = self._open_row(conn, camera, source, start, end)
                if opened is not None:
                    rows.append(opened)
                if rows:
                    return rows
            return []
        finally:
            conn.close()

    def _corrections(self, conn: sqlite3.Connection, camera: str,
                     source: str) -> tuple[dict[str, float], list[segment_times.Episode], float]:
        """One stream's label corrections by path, the episodes, and the largest (read once from the whole index)."""
        key = (camera, source)
        if key not in self._label_corrections:
            shifts: dict[str, float] = {}
            episodes: list[segment_times.Episode] = []
            columns = {row[1] for row in conn.execute("pragma table_info(recordings)")}
            if self.correct_labels and "modified_at" in columns:
                shifts, episodes = segment_times.corrections(
                    (dict(r) for r in conn.execute(
                        "select path, start_epoch, end_epoch, modified_at from recordings "
                        "where camera_id=? and source=?", (camera, source))), camera, source)
            self._label_corrections[key] = (shifts, episodes, max(shifts.values(), default=0.0))
        return self._label_corrections[key]

    def corrected_episodes(self, camera: str, source: str) -> list[segment_times.Episode]:
        """The episodes of one stream whose labels are moved back."""
        with closing(_ro(self.index_path)) as conn:
            return self._corrections(conn, camera, source)[1]

    def correction_at(self, camera: str, t: float) -> float:
        """How far back the label of the recording at (corrected) time t was moved."""
        return max((float(row.get("label_correction_s") or 0.0) for row in self._rows(camera, t, t + 0.001)), default=0.0)

    def _open_row(self, conn: sqlite3.Connection, camera: str, source: str, start: float,
                  end: float) -> dict[str, Any] | None:
        """The segment still being written (never indexed while open), on a fragmented camera:
        the newest file beside the newest indexed one, readable up to ``open_until``."""
        until = self.open_until.get(camera)
        if until is None or end <= start:
            return None
        newest = conn.execute(
            "select path, start_epoch from recordings where camera_id=? and source=? order by start_epoch desc limit 1",
            (camera, source)).fetchone()
        if newest is None:
            return None
        found = open_segment(Path(newest["path"]), float(newest["start_epoch"]), until)
        if found is None:
            return None
        path, begin = found
        if begin >= end or until <= start:
            return None
        return {"path": str(path), "source": source, "start_epoch": begin, "duration_seconds": until - begin,
                "end_epoch": until, "open": True}

    def _decode(self, camera: str, start: float, end: float) -> list[tuple[float, np.ndarray]]:
        from ..recording_frame_runs import FrameRunError, stream_frames
        from ..recording_media import mp4_video_dimensions, recording_video_lead

        frames: list[tuple[float, np.ndarray]] = []
        width = self.widths.get(camera) or self.settings.default_width
        for row in self._rows(camera, start, end):
            path = Path(row["path"])
            size = mp4_video_dimensions(path)
            if size is None:
                self.errors.append(f"{camera}: {path.name} has no video size")
                continue
            scale = min(1.0, width / size[0])
            target = (max(2, int(round(size[0] * scale / 2)) * 2), max(2, int(round(size[1] * scale / 2)) * 2))
            segment_start = float(row["start_epoch"])
            lead = recording_video_lead(row)
            local_start = max(0.0, start - segment_start)
            local_end = end - segment_start
            if local_end - local_start <= 0.02:
                continue
            try:
                for pts, frame in stream_frames(self.ffmpeg, path, lead + local_start, lead + local_end, size=target,
                                                hardware_acceleration=self.hardware, consumer="shadow_replay"):
                    if pts is None:
                        continue
                    t = segment_start + (pts - lead)
                    if frames and t - frames[-1][0] < 0.2:
                        continue  # a look never needs two frames 0.2 s apart
                    frames.append((t, np.array(frame)))
            except (FrameRunError, OSError) as error:
                self.errors.append(f"{camera}: {path.name}: {type(error).__name__}")
        self.decoded_runs += 1
        return frames

    def frame_at(self, camera: str, t: float) -> tuple[float, np.ndarray] | None:
        tolerance = self.settings.frame_tolerance_s
        cached = self._cache.get(camera)
        if cached is None or not (cached[0] <= t - tolerance and t + tolerance <= cached[1]):
            start, end = t - tolerance, t + max(tolerance, self.settings.decode_ahead_s)
            cached = (start, end, self._decode(camera, start, end))
            self._cache[camera] = cached
        best = min(cached[2], key=lambda item: abs(item[0] - t), default=None)
        if best is None or abs(best[0] - t) > tolerance:
            return None
        return best


class SequentialFrames(RecordingFrames):
    """RecordingFrames for a replay that moves forward through a day: one decoder per camera
    streams on through the segment (a few seconds kept behind it for ring looks), instead of a
    new decode from the keyframe for every look window. It restarts only when the next look is
    further ahead than seek_gap_s (seeking is then cheaper than decoding through), moves to
    another file, or goes back beyond what is kept. Same frames as RecordingFrames."""

    # A jump to the next look of more than seek_gap_s seeks (decoding from the keyframe before it)
    # rather than decoding through: sweeps 10 s apart would otherwise decode every frame of the day.
    def __init__(self, *args: Any, keep_s: float = 3.0, seek_gap_s: float = 3.0, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.keep_s = keep_s
        self.seek_gap_s = seek_gap_s
        self._streams: dict[str, dict[str, Any]] = {}
        self.decoder_starts = 0

    def _open(self, camera: str, t: float) -> dict[str, Any] | None:
        from ..recording_frame_runs import stream_frames
        from ..recording_media import mp4_video_dimensions, recording_video_lead

        old = self._streams.pop(camera, None)
        if old is not None:
            old["frames"].close()
        tolerance = self.settings.frame_tolerance_s
        for row in self._rows(camera, t - tolerance, t + tolerance):
            segment_start = float(row["start_epoch"])
            segment_end = float(row.get("end_epoch") or segment_start + float(row.get("duration_seconds") or 0))
            if not (segment_start - tolerance <= t <= segment_end + tolerance):
                continue
            path = Path(row["path"])
            size = mp4_video_dimensions(path)
            if size is None:
                self.errors.append(f"{camera}: {path.name} has no video size")
                continue
            width = self.widths.get(camera) or self.settings.default_width
            scale = min(1.0, width / size[0])
            target = (max(2, int(round(size[0] * scale / 2)) * 2), max(2, int(round(size[1] * scale / 2)) * 2))
            lead = recording_video_lead(row)
            local_start = max(0.0, t - tolerance - segment_start)
            frames = stream_frames(self.ffmpeg, path, lead + local_start, lead + (segment_end - segment_start),
                                   size=target, hardware_acceleration=self.hardware, consumer="shadow_replay")
            self.decoder_starts += 1
            self.decoded_runs += 1
            stream = {"frames": frames, "start": segment_start, "lead": lead, "end": segment_end, "buffer": [],
                      "done": False, "path": path}
            self._streams[camera] = stream
            return stream
        return None

    def frame_at(self, camera: str, t: float) -> tuple[float, np.ndarray] | None:
        from ..recording_frame_runs import FrameRunError

        tolerance = self.settings.frame_tolerance_s
        stream = self._streams.get(camera)
        buffer = stream["buffer"] if stream else []
        newest = buffer[-1][0] if buffer else None
        if (stream is None or t > stream["end"] + tolerance or (buffer and t < buffer[0][0] - tolerance)
                or (newest is not None and t - newest > self.seek_gap_s)
                or (stream["done"] and (newest is None or t > newest + tolerance))):
            stream = self._open(camera, t)
            if stream is None:
                return None
            buffer = stream["buffer"]
        try:
            while not stream["done"] and (not buffer or buffer[-1][0] < t + tolerance):
                item = next(stream["frames"], None)
                if item is None:
                    stream["done"] = True
                    break
                pts, frame = item
                if pts is None:
                    continue
                buffer.append((stream["start"] + (pts - stream["lead"]), np.array(frame)))
                while buffer and buffer[0][0] < buffer[-1][0] - self.keep_s:
                    buffer.pop(0)
        except (FrameRunError, OSError) as error:
            self.errors.append(f"{camera}: {stream['path'].name}: {type(error).__name__}")
            stream["done"] = True
        best = min(buffer, key=lambda item: abs(item[0] - t), default=None)
        if best is None or abs(best[0] - t) > tolerance:
            return None
        return best

    def close(self) -> None:
        for stream in self._streams.values():
            stream["frames"].close()
        self._streams.clear()


# ------------------------------------------------------------- simulation
# How late a live sweep time may still be run by the replay (its step is 0.25 s).
SWEEP_TIME_TOLERANCE_S = 1.0


@dataclass
class CameraFacts:
    policy: dict[str, Any] | None = None
    trusted: bool = True
    continuous: bool = False


class CameraReplay:
    """One camera's day in simulated time, as the live runtime would have looked.

    The planner, the sweep rule and the engine (for its open stretches and
    windows) are the live ones; only frames, detections and the clock differ.
    """

    def __init__(self, camera: str, settings: ShadowSettings, replay: ReplaySettings, inputs: list[Input],
                 facts: CameraFacts, frames: Callable[[str, float], tuple[float, np.ndarray] | None],
                 detect: Callable[[np.ndarray], list[dict[str, Any]]], admission: Callable[[], bool],
                 emit: Callable[[dict[str, Any]], None], *, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic, sweep_times: list[float] | None = None,
                 motion: Any | None = None, crop_source: str = "zoom",
                 main_frames: Callable[[str, float], tuple[float, np.ndarray] | None] | None = None,
                 lookback_on_hit: tuple[float, ...] = (),
                 detections_cache: dict[tuple, Any] | None = None, look_shift_s: float = 0.0,
                 live_offset_s: float = 0.0, checkpoint: Callable[[], None] | None = None) -> None:
        self.camera = camera
        self.settings = settings
        self.replay = replay
        self.inputs = sorted(inputs)
        self.facts = facts
        self.frames = frames
        self.detect = detect
        self.admission = admission
        self.emit = emit
        self.sleep = sleep
        self.clock = clock
        self.engine = ShadowEngine(settings)
        self.planner = LookPlanner(settings)
        self.queued: list[PlannedLook] = []
        self.last_sweep: float | None = None
        self.last_pass = -1e9
        self.looks = 0
        self.paused_s = 0.0
        self.now = 0.0  # the simulated time (the order records were produced in)
        # With sweep_times, sweeps happen exactly when the live run swept
        # (from its store) instead of by the replay's own sweep rule.
        self.sweep_times = sorted(sweep_times) if sweep_times is not None else None
        self.sweep_index = 0
        # The replayed live motion (motion_replay.MotionTrack): the motion box
        # for the second pass, the motion flag, and the change signal for sweeps.
        self.motion = motion
        # The second pass on a look that found no kind: "zoom" (live: a crop of
        # the sub-stream frame), "main" (the same region from the main stream)
        # or "none".
        self.crop_source = crop_source
        self.main_frames = main_frames
        # Frames before a sweep, looked at only when the sweep finds something.
        self.lookback_on_hit = tuple(sorted(o for o in lookback_on_hit if o < 0))
        # Detections per picture, shared by every variant of the same day.
        self.detections_cache = detections_cache
        # Calibration's luck measure: every look a little later or earlier than planned.
        self.look_shift_s = look_shift_s
        # Recorded minus live time of the same picture. Triggers, sweeps and looks stay on live's
        # clock; frames and motion are read at the recorded time that shows what live saw then.
        self.live_offset_s = live_offset_s
        self.checkpoint = checkpoint  # called after each look (a replay may save its progress)
        self.crop_left = 0
        self.passes = 0  # detector passes actually run (cache hits excluded)
        self.decodes = 0  # frames fetched from the recording (cache hits excluded)
        # Calibration evidence: how far each look's frame was from the time it looked for,
        # and looks with no recorded frame within frame_tolerance_s.
        self.frame_offsets: list[float] = []
        self.missing_frames = 0
        self.missing_ring_frames = 0
        self.crop_passes = 0

    # The live sweep rule, with the change signal replaced by facts.continuous.
    def _sweep_due(self, now: float) -> bool:
        s = self.settings
        if self.sweep_times is not None:
            # A live sweep time passed while this replay was busy watching is
            # dropped, not run late.
            due = False
            while self.sweep_index < len(self.sweep_times) and self.sweep_times[self.sweep_index] <= now:
                due = self.sweep_times[self.sweep_index] > now - SWEEP_TIME_TOLERANCE_S
                self.sweep_index += 1
            return due
        if not s.sweep_enabled or self.last_sweep is None:
            return s.sweep_enabled
        since = now - self.last_sweep
        if self.motion is not None:
            # The live rule (runtime._sweep_due) on the replayed change signal.
            if since >= max(s.sweep_interval_s, s.sweep_heartbeat_s):
                return True
            if since < s.sweep_interval_s:
                return False
            return self.motion.change_since(self.last_sweep + self.live_offset_s, now + self.live_offset_s)
        return since >= (s.sweep_heartbeat_s if self.facts.continuous else s.sweep_interval_s)

    def _admit(self) -> None:
        waited = 0.0
        while not self.admission():
            if waited >= self.replay.max_pause_s:
                raise ReplayPaused(f"{self.camera}: live work waiting for {waited:.0f} s")
            self.sleep(self.replay.pause_poll_s)
            waited += self.replay.pause_poll_s
        self.paused_s += waited
        gap = 60.0 / max(1, self.replay.looks_per_minute)
        wait = self.last_pass + gap - self.clock()
        if wait > 0:
            self.sleep(wait)
        self.last_pass = self.clock()

    def _trigger(self, t: float, source: str, *, ring: bool = True) -> None:
        self.planner.on_trigger(self.camera, t, window_active=self.engine.window_active(self.camera),
                                stretch_open=self.engine.stretch_open(self.camera) is not None, cpu=False, ring=ring)
        self.engine.trigger(self.camera, t, source)
        self.emit({"type": "trigger", "camera": self.camera, "t": round(t, 3), "source": source})

    def _detect_cached(self, key: tuple, image: Callable[[], np.ndarray | None]) -> Any:
        """One detector pass per picture and region, shared across variants through detections_cache."""
        cache = self.detections_cache
        if cache is not None and key in cache:
            return cache[key]
        picture = image()
        objects = None
        if picture is not None and picture.size:
            self._admit()
            self.passes += 1
            objects = self.detect(np.ascontiguousarray(picture))
        if cache is not None:
            cache[key] = objects
        return objects

    def _motion(self, t: float) -> tuple[bool, tuple[float, float, float, float] | None]:
        """As runtime._motion, from the replayed motion: (motion in a reporting zone, the motion box)."""
        if self.motion is None:
            return False, None
        box = self.motion.motion_box(t, self.settings.motion_max_age_s)
        if box is None:
            return False, None
        if self.facts.policy:
            from ..scene_zone_admission import interpret_motion_region

            return bool(interpret_motion_region(box, self.facts.policy).get("establishment_eligible")), box
        return True, box

    def _build_look(self, plan: PlannedLook, frame_t: float, width: int, height: int, light: str,
                    image: Callable[[], np.ndarray | None]) -> Look:
        """A look as the live runtime makes it (_run_look): the normal pass, then the second pass if due.

        ``image`` decodes the frame only when a detection it needs is not cached yet.
        """
        s = self.settings
        key = (self.camera, round(frame_t, 3))
        objects = self._detect_cached(key + ("full",), image) or []
        detections = zoned_detections(objects, s, width, height, self.facts.policy, self.facts.trusted,
                                      0, 0, width, height)
        motion, box = self._motion(frame_t)
        crop = False
        crop_hit = False
        kinds_found = any(s.kind_of(d.label) for d in detections)
        crop_allowed = plan.reason not in ("sweep", "sweep_followup") or s.sweep_crop_pass
        force = self.crop_left > 0 and self.engine.stretch_open(self.camera) is None
        if self.crop_source != "none" and crop_allowed and box is not None and (not kinds_found or force):
            size, source = self._crop_source(frame_t, width, height, image)
            if size is not None:
                full_w, full_h = size
                region = _crop_region(box, full_w, full_h, s.crop_margin)
                if region is not None:
                    x1, y1, x2, y2 = region

                    def crop_picture() -> np.ndarray | None:
                        picture = source()
                        return None if picture is None else picture[y1:y2, x1:x2]
                    crop_objects = self._detect_cached(key + (self.crop_source, region), crop_picture)
                    crop = True
                    self.crop_passes += 1
                    if crop_objects is not None:
                        extra = zoned_detections(crop_objects, s, x2 - x1, y2 - y1, self.facts.policy,
                                                 self.facts.trusted, x1, y1, full_w, full_h, found_by="crop")
                        extra = [d for d in extra if s.kind_of(d.label)]
                        crop_hit = bool(extra)
                        detections.extend(extra)
        if crop_hit:
            self.crop_left = s.crop_repeat_max
        elif force:
            self.crop_left = max(0, self.crop_left - 1)
        look_t = frame_t - self.live_offset_s
        return Look(camera=self.camera, t=round(look_t, 3), seq=int(round(look_t * 100)), stream="recording",
                    status=LOOK_OK, source=plan.kind, width=width, height=height, light=light,
                    detections=tuple(detections), motion=motion, crop=crop)

    def _crop_source(self, frame_t: float, width: int, height: int, image: Callable[[], np.ndarray | None]
                     ) -> tuple[tuple[int, int] | None, Callable[[], np.ndarray | None]]:
        """The second pass's picture: its size, and how to get its pixels (only if the crop is not cached)."""
        if self.crop_source != "main":
            return (width, height), image
        cache = self.detections_cache
        key = (self.camera, round(frame_t, 3), "frame:main")
        found_holder: dict[str, Any] = {}

        def fetch() -> np.ndarray | None:
            if "found" not in found_holder:
                found_holder["found"] = self.main_frames(self.camera, frame_t) if self.main_frames else None
            found = found_holder["found"]
            return None if found is None else found[1]

        if cache is not None and key in cache:
            size = cache[key]
        else:
            picture = fetch()
            size = None if picture is None else [picture.shape[1], picture.shape[0]]
            if cache is not None:
                cache[key] = size
        return (tuple(size) if size else None), fetch

    def _sweep_hit(self, look: Look) -> bool:
        s = self.settings
        return any(s.kind_of(d.label) and d.reporting and d.confidence >= s.floor_confidence for d in look.detections)

    def _look(self, plan: PlannedLook, now: float) -> None:
        target = (plan.target_t if plan.kind == RING else now) + self.look_shift_s + self.live_offset_s
        # The frame's facts (its time, size and light) are cached with the detections, so a
        # variant that finds everything cached decodes nothing.
        cache = self.detections_cache
        meta_key = (self.camera, round(target, 3), f"frame:{plan.kind}")
        holder: dict[str, Any] = {}

        def fetch() -> tuple[float, np.ndarray] | None:
            if "found" not in holder:
                holder["found"] = self.frames(self.camera, target)
                self.decodes += 1
            return holder["found"]

        if cache is not None and meta_key in cache:
            meta = cache[meta_key]
        else:
            found = fetch()
            meta = None if found is None else [found[0], found[1].shape[1], found[1].shape[0], frame_light(found[1])]
            if cache is not None:
                cache[meta_key] = meta
        if meta is None:
            if plan.kind == RING:
                self.missing_ring_frames += 1
                return  # as live: a missing ring frame is skipped
            self.missing_frames += 1
            look = Look(camera=self.camera, t=now, seq=int(round(now * 100)), stream="recording", status=LOOK_FAILED)
        else:
            self.frame_offsets.append(float(meta[0]) - target)
            frame_t, width, height, light = meta

            def image() -> np.ndarray | None:
                found = fetch()
                return None if found is None else found[1]
            look = self._build_look(plan, float(frame_t), int(width), int(height), str(light), image)
            self.looks += 1
            if plan.reason == "sweep" and self.lookback_on_hit and self._sweep_hit(look) \
                    and self.engine.stretch_open(self.camera) is None and not self.engine.window_active(self.camera):
                # Look-back only when the sweep found something: the earlier
                # frames go in first, as they would have been seen first.
                for offset in self.lookback_on_hit:
                    self._look(PlannedLook(now, now + offset, self.camera, RING, "sweep_followup"), now)
        if self.engine.stretch_open(self.camera) is None and not self.engine.window_active(self.camera):
            self.crop_left = 0
        if self.checkpoint is not None:
            self.checkpoint()
        record = look.to_record()
        record["type"] = "look"
        if look.crop:
            record["crop_source"] = self.crop_source
        self.emit(record)
        self.engine.look(look)
        if plan.reason in ("sweep", "sweep_followup"):
            if plan.reason == "sweep":
                self.engine.record_sweep(self.camera, look.t)
            if look.status == LOOK_OK and self.engine.stretch_open(self.camera) is None \
                    and not self.engine.window_active(self.camera):
                s = self.settings
                if any(s.kind_of(d.label) and d.reporting and d.confidence >= s.floor_confidence for d in look.detections):
                    # As live: a kind at or above the floor starts a look window.
                    self._trigger(look.t, "sweep", ring=False)
                elif plan.reason == "sweep":
                    self.planner.on_empty_sweep(self.camera, look.t)

    def run(self, start: float, end: float) -> None:
        camera = self.camera
        now = start
        index = 0
        last_tick = start
        while now < end:
            self.now = now
            while index < len(self.inputs) and self.inputs[index].t <= now:
                item = self.inputs[index]
                index += 1
                if item.kind == "doorbell":
                    self.engine.doorbell(camera, item.t)
                    self.emit({"type": "doorbell", "camera": camera, "t": round(item.t, 3)})
                else:
                    self._trigger(item.t, item.source)
            stretch = self.engine.stretch_open(camera)
            busy = stretch is not None or self.engine.window_active(camera)
            if not busy and not self.queued and not self.planner.has_pending(camera) and self._sweep_due(now):
                self.last_sweep = now
                self.queued.extend(self.planner.sweep_lookback(camera, now))  # earlier frames first
                self.queued.append(PlannedLook(now, now, camera, LIVE, "sweep"))
            due = self.planner.due(camera, now, stretch_opened_t=stretch.opened_t if stretch else None, cpu=False)
            if due:
                self.queued.extend(due)
                if stretch is not None and len(self.queued) > 2:
                    del self.queued[:-2]
            if self.queued:
                self._look(self.queued.pop(0), now)
            self.engine.tick(now)
            if now - last_tick >= self.replay.tick_every_s:
                self.emit({"type": "tick", "t": round(now, 3)})
                last_tick = now
            # Jump ahead while nothing is going on: to the next input, sweep or planned look.
            if self.queued or self.engine.stretch_open(camera) is not None or self.engine.window_active(camera) \
                    or self.planner.has_pending(camera):
                now += self.replay.step_s
            else:
                upcoming = [end]
                if index < len(self.inputs):
                    upcoming.append(self.inputs[index].t)
                if self.sweep_times is not None:
                    if self.sweep_index < len(self.sweep_times):
                        upcoming.append(self.sweep_times[self.sweep_index])
                elif self.settings.sweep_enabled and self.last_sweep is not None and self.motion is not None:
                    # The live rule on the replayed change signal: due from sweep_interval_s on
                    # as soon as a change has been analysed since the last sweep, else at the heartbeat.
                    s = self.settings
                    change = self.motion.next_change_after(self.last_sweep + self.live_offset_s)
                    if change is not None:
                        change -= self.live_offset_s
                    heartbeat = self.last_sweep + max(s.sweep_interval_s, s.sweep_heartbeat_s)
                    sweep_at = heartbeat if change is None else min(
                        heartbeat, max(self.last_sweep + s.sweep_interval_s, change))
                    upcoming.append(sweep_at)
                elif self.settings.sweep_enabled and self.last_sweep is not None:
                    upcoming.append(self.last_sweep + (self.settings.sweep_heartbeat_s if self.facts.continuous
                                                       else self.settings.sweep_interval_s))
                now = max(now + self.replay.step_s, min(upcoming))
        self.now = end
        self.engine.tick(end)
        self.emit({"type": "tick", "t": round(end, 3)})


def plan_estimate(inputs: dict[str, list[Input]], facts: dict[str, CameraFacts], start: float, end: float,
                  settings: ShadowSettings, replay: ReplaySettings) -> dict[str, Any]:
    """The dry run: looks the windows and sweeps would take, before any watched part (which depends on detections)."""
    cameras = {}
    for camera, items in inputs.items():
        windows = 0
        busy_until = -1e18
        window_looks = 0
        for item in items:
            if item.kind != "trigger":
                continue
            if item.t > busy_until:
                windows += 1
                window_looks += len(settings.ring_offsets_s) + len(settings.live_offsets_s)
            else:
                window_looks += len(settings.extend_offsets_s)
            busy_until = item.t + max(settings.live_offsets_s) + settings.window_grace_s
        interval = settings.sweep_heartbeat_s if facts[camera].continuous else settings.sweep_interval_s
        sweeps = int((end - start) / interval) if settings.sweep_enabled else 0
        looks = window_looks + sweeps
        cameras[camera] = {
            "triggers": sum(1 for i in items if i.kind == "trigger"), "doorbells": sum(1 for i in items if i.kind == "doorbell"),
            "windows": windows, "window_looks": window_looks, "sweep_looks": sweeps,
            "continuous_analysis": facts[camera].continuous,
            "estimated_seconds": round(looks * (replay.decode_seconds_per_look + replay.detect_seconds_per_look)),
        }
    total = sum(c["window_looks"] + c["sweep_looks"] for c in cameras.values())
    return {
        "cameras": cameras, "looks": total,
        "estimated_hours": round(total * (replay.decode_seconds_per_look + replay.detect_seconds_per_look) / 3600, 2),
        "note": "watched parts add a look every 1-2 s while open; they depend on what the looks find",
    }


def merge_parts(parts: Iterable[Path], out: Path) -> int:
    """Merge per-camera part files into one JSONL in processing order.

    Each part line is ``<simulated time>\t<record>``: records are merged by the
    simulated time they were produced at, keeping each camera's own order (a
    trigger before its earlier ring looks, as live), since replay.py feeds the
    engine in file order.
    """
    streams = []
    for path in parts:
        def lines(p=path) -> Iterator[tuple[float, int, str]]:
            with p.open() as handle:
                for n, line in enumerate(handle):
                    at, _, record = line.partition("\t")
                    if json.loads(record).get("type") == DONE:
                        continue
                    yield (float(at), n, record)
        streams.append(lines())
    count = 0
    with out.open("w") as handle:
        for _at, _n, record in heapq.merge(*streams):
            handle.write(record)
            count += 1
    return count


def _done(part: Path) -> bool:
    try:
        last = part.read_text().rstrip().rsplit("\n", 1)[-1]
        return json.loads(last.partition("\t")[2]).get("type") == DONE
    except (OSError, ValueError):
        return False


def run_day(cameras: list[str], inputs: dict[str, list[Input]], facts: dict[str, CameraFacts], start: float,
            end: float, settings: ShadowSettings, replay: ReplaySettings, frames, detect, admission, out: Path,
            *, resume: bool = False, sleep=time.sleep, clock=time.monotonic, log=print,
            ends: dict[str, float] | None = None,
            sweep_times: dict[str, list[float]] | None = None) -> dict[str, Any]:
    """Every camera's day into ``out`` (via per-camera part files, so a stop loses no finished camera)."""
    parts_dir = out.with_name(out.name + ".parts")
    parts_dir.mkdir(parents=True, exist_ok=True)
    summary: dict[str, Any] = {}
    for camera in cameras:
        part = parts_dir / f"{camera}.jsonl"
        if resume and _done(part):
            log(f"{camera}: already done")
            continue
        with part.open("w") as handle:
            holder: list[CameraReplay] = []

            def emit(record: dict[str, Any], h=handle) -> None:
                h.write(f"{holder[0].now:.3f}\t" + json.dumps(record, separators=(",", ":")) + "\n")

            sim = CameraReplay(camera, settings, replay, inputs.get(camera, []), facts[camera], frames, detect,
                               admission, emit, sleep=sleep, clock=clock,
                               sweep_times=None if sweep_times is None else sweep_times.get(camera, []))
            holder.append(sim)
            sim.run(start, (ends or {}).get(camera, end))
            handle.write(f"{end:.3f}\t" + json.dumps({"type": DONE, "camera": camera, "looks": sim.looks},
                                                     separators=(",", ":")) + "\n")
        summary[camera] = {"looks": sim.looks, "paused_s": round(sim.paused_s, 1)}
        log(f"{camera}: {sim.looks} looks")
    written = merge_parts(sorted(parts_dir.glob("*.jsonl")), out)
    return {"cameras": summary, "records": written, "out": str(out)}


# -------------------------------------------------------------------- CLI
def live_admission(socket_path: Path | None) -> Callable[[], bool]:
    """Below every live workload: refuse while the running SurvNG has detector work waiting."""
    from ...ctl import default_socket_path, request_runtime_status

    path = socket_path or default_socket_path()

    def admit() -> bool:
        try:
            status = request_runtime_status(path, timeout=2.0)
        except Exception:
            return False  # cannot tell: do not compete
        gate = ((status.get("detector") or {}).get("device_gate") or {})
        queue = gate.get("optional_object_queue") or {}
        return not (gate.get("security_waiting") or gate.get("security_active") or gate.get("initial_waiting")
                    or int(queue.get("waiting") or 0) > 0)

    return admit


def _clock_time(day: date, value: str | None, default: float) -> float:
    if not value:
        return default
    hours, _, minutes = value.partition(":")
    return datetime(day.year, day.month, day.day, int(hours), int(minutes or 0)).timestamp()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, default=Path("config.json"))
    parser.add_argument("--database-dir", type=Path, default=Path("runtime/database"),
                        help="holds survng.sqlite3 and shadow-run.sqlite3 (opened read-only)")
    parser.add_argument("--recording-index", type=Path, default=Path("runtime/recording-index/recordings.sqlite3"))
    parser.add_argument("--day", type=date.fromisoformat, required=True)
    parser.add_argument("--from", dest="from_", help="HH:MM on --day (default 00:00)")
    parser.add_argument("--to", help="HH:MM on --day (default the end of the day)")
    parser.add_argument("--cameras", default="all", help="comma-separated camera ids, or all")
    parser.add_argument("--out", type=Path, help="the JSONL to write (replay.py reads it)")
    parser.add_argument("--dry-run", action="store_true", help="print the planned looks and estimated time; decode nothing")
    parser.add_argument("--resume", action="store_true", help="keep cameras an earlier stopped run finished")
    parser.add_argument("--sweeps-from-store", action="store_true",
                        help="sweep exactly when the live shadow run swept (its store), not by the sweep rule")
    parser.add_argument("--continuous", default="", help="cameras with continuous analysis (heartbeat sweeps only)")
    parser.add_argument("--not-continuous", default="", help="cameras without it (sweep every sweep_interval_s)")
    parser.add_argument("--set", action="append", default=[], metavar="NAME=VALUE", help="a shadow run threshold")
    parser.add_argument("--looks-per-minute", type=int, default=ReplaySettings.looks_per_minute)
    parser.add_argument("--device", default="CPU", help="OpenVINO device for the detector")
    parser.add_argument("--hw-decode", action="store_true", help="decode with the configured hardware_acceleration")
    parser.add_argument("--socket", type=Path, help="SurvNG's observability socket (default: the service socket)")
    parser.add_argument("--no-live-check", action="store_true",
                        help="SurvNG is not running on this machine: do not ask it before each pass")
    args = parser.parse_args(argv)

    from ..config import AppConfig
    from ..scene_zone_admission import establishment_zone_policy
    from .replay import parse_overrides

    config = AppConfig.model_validate(json.loads(args.config.read_text()))
    settings = ShadowSettings.from_record({**dict(config.shadow_run.thresholds), **parse_overrides(args.set)})
    replay = ReplaySettings(looks_per_minute=args.looks_per_minute)
    start, end = day_bounds(args.day)
    start, end = _clock_time(args.day, args.from_, start), _clock_time(args.day, args.to, end)
    cameras = [c.id for c in config.cameras] if args.cameras.strip() == "all" else \
        [c.strip() for c in args.cameras.split(",") if c.strip()]
    shadow_path = args.database_dir / "shadow-run.sqlite3"
    inputs = inputs_from_shadow(shadow_path, start, end, cameras)
    source = "shadow store"
    if inputs is None:
        inputs = inputs_from_events(args.database_dir / "survng.sqlite3", start, end, cameras)
        source = "today's motion decisions and events"
    continuous = continuous_from_shadow(shadow_path, cameras)
    continuous |= {c.strip() for c in args.continuous.split(",") if c.strip()}
    continuous -= {c.strip() for c in args.not_continuous.split(",") if c.strip()}
    by_id = {c.id: c for c in config.cameras}
    facts = {}
    for camera in cameras:
        try:
            policy = establishment_zone_policy(by_id[camera]) if camera in by_id else None
        except Exception:
            policy = None
        facts[camera] = CameraFacts(policy=policy, trusted=True, continuous=camera in continuous)
    fragmented = {c for c in cameras if c in by_id and by_id[c].recording_fragmented}
    ends, notes = camera_ends(cameras, fragmented, end, time.time(), args.recording_index)
    if args.dry_run:
        plan = plan_estimate(inputs, facts, start, end, settings, replay)
        for camera, note in notes.items():
            plan["cameras"][camera]["reads_to"] = datetime.fromtimestamp(ends[camera]).isoformat(timespec="seconds")
            plan["cameras"][camera]["recording"] = note
        print(json.dumps({"day": args.day.isoformat(), "triggers_from": source, **plan}, indent=1))
        return 0
    if args.out is None:
        parser.error("--out is required unless --dry-run")
    os.nice(19)
    from ..detector import OpenVinoDetector

    detector = OpenVinoDetector(config.detector.model_copy(update={"device": args.device, "cache_enabled": False}))

    def detect(image: np.ndarray) -> list[dict[str, Any]]:
        objects = detector.detect(image, confidence_threshold=settings.floor_confidence)
        return [item for item in objects if isinstance(item, dict) and "box" in item]

    frames = RecordingFrames(args.recording_index, config.ffmpeg_path or "ffmpeg", widths_from_shadow(shadow_path),
                             replay, hardware=config.hardware_acceleration if args.hw_decode else None,
                             open_until={c: ends[c] for c in notes if c in fragmented})
    admission = (lambda: True) if args.no_live_check else live_admission(args.socket)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    try:
        result = run_day(cameras, inputs, facts, start, end, settings, replay, frames.frame_at, detect, admission,
                         args.out, resume=args.resume, ends=ends,
                         sweep_times=sweeps_from_shadow(shadow_path, start, end, cameras) if args.sweeps_from_store
                         else None)
    except ReplayPaused as stopped:
        print(f"stopped: {stopped}; finished cameras are kept, run again with --resume", file=sys.stderr)
        return 3
    print(json.dumps({"triggers_from": source, **result, "recording": notes, "decode_errors": frames.errors[:20]},
                     indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
