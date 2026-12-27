"""Live motion analysis over a recorded day: the motion box and the change signal.

The live shadow run takes two things from a camera's continuous motion
analysis: the newest motion box (for the zoomed, crop pass) and whether the
scene changed since the last sweep (sweep every sweep_interval_s while it
changes, else every sweep_heartbeat_s). This module builds the camera's own
motion qualification service, the way the camera worker does, and feeds it
the recorded sub-stream at the live sample rate and analysis cadence, so a
replay gets both the way live computes them from the same frames.

Only the analysis core is reproduced (frame preparation, the continuous
pipeline with its anchor and ring, the change reasons); today's motion
decisions and events built on top of it are not needed and not run. A
camera without continuous analysis has neither signal live either: no motion
box (so no crop pass) and change always reported.

One pass per camera-day, decoded once (the frame rate and size reduced inside
ffmpeg) and cached under the run's folder, keyed on the camera, the day, the
recording files and the motion settings, so a settings change never reuses
stale results. At a recording gap the analysis is reset, as live resets it
when the camera worker restarts after a stall; the gaps are listed.
"""

from __future__ import annotations

import bisect
import gzip
import hashlib
import json
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

import cv2
import numpy as np

from .model import clamp_box
from . import segment_times

MOTION_CACHE_VERSION = 2  # 2: frames on the segment grid (GRID_S)
# A recording gap at least this long resets the analysis (live restarts the
# camera worker's motion state after a stall).
GAP_RESET_S = 3.0


@dataclass(frozen=True)
class MotionSample:
    t: float
    reason: str
    accepted: bool
    region: tuple[float, float, float, float] | None
    change: bool  # a scene-change reason (sweep cadence)


class _Counters:
    """The qualification service only counts into its state; nothing reads it here."""

    def __getattr__(self, name: str) -> Callable[..., None]:
        return lambda *args, **kwargs: None


def build_qualification(camera: Any, motion_config: Any, registry: Any | None = None) -> Any:
    """The camera's motion qualification service, assembled as the manager assembles it."""
    from ..motion_pipeline import (
        EVIDENCE_REPOSITORY_SERVICE,
        LoggingMotionPipelineObserver,
        MotionEvidenceRepository,
        MotionPipelineFactory,
        MotionStageDependencies,
        build_builtin_motion_registry,
        resolve_motion_pipeline_graphs,
    )
    from ..motion_pipeline.debug import MotionDebugSnapshotStore
    from ..motion_qualification_service import MotionQualificationService

    graphs = resolve_motion_pipeline_graphs(motion_config, camera.motion_qualification)
    evidence = MotionEvidenceRepository(camera.id, max_samples_per_source=motion_config.motion_ring_size())
    factory = MotionPipelineFactory(
        registry=registry or build_builtin_motion_registry(),
        dependencies=MotionStageDependencies(services={EVIDENCE_REPOSITORY_SERVICE: evidence}),
        observer=LoggingMotionPipelineObserver(),
    )
    return MotionQualificationService(
        camera=camera, config=motion_config,
        qualification_pipeline=factory.create(camera.id, graphs.qualification, required_artifacts={"scoring"}),
        observation_pipeline=factory.create(camera.id, graphs.observation, required_artifacts={"source_evidence"}),
        fusion_pipeline=factory.create(camera.id, graphs.fusion, initial_artifacts={"scoring"},
                                       required_artifacts={"scoring"}),
        pipeline_origins=graphs.origins, debug_store=MotionDebugSnapshotStore(), stop_event=threading.Event(),
        state=_Counters(),
    )


class LiveMotion:
    """One camera's continuous motion analysis, fed frames in time order (as MotionAnalysisService does)."""

    def __init__(self, qualification: Any, sample_fps: float) -> None:
        from ..motion_analysis_service import SCENE_CHANGE_REASONS

        self.q = qualification
        self.change_reasons = SCENE_CHANGE_REASONS
        self.sample_interval = 1.0 / max(1.0, float(sample_fps))
        _mode, self.sensitivity, self.width = qualification.settings()
        self.continuous = bool(qualification.continuous_primary_required())
        self.reset()

    def reset(self) -> None:
        self.color: deque[tuple[float, np.ndarray]] = deque(maxlen=4)
        self.last_t = 0.0
        self.last_sample_t = -1e18
        self.anchor_t = 0.0
        self.primary_last = 0.0
        try:
            self.q.reset_runtime()
        except Exception:
            pass

    def feed(self, t: float, frame: np.ndarray) -> MotionSample | None:
        """One recorded frame; the analysis result when the live cadence runs the pipeline on it."""
        if t < self.last_t:
            self.reset()  # a backward step is a discontinuity, as live
        if t == self.last_t or t - self.last_sample_t < self.sample_interval * 0.85:
            return None
        self.last_t = self.last_sample_t = t
        if frame.shape[1] != self.width:
            height = max(2, int(round(frame.shape[0] * self.width / frame.shape[1])))
            frame = cv2.resize(frame, (self.width, height), interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        self.color.append((t, frame))
        self.q.observe_frame(gray, t)
        if not self.continuous or not self.q.continuous_primary_due(t, self.primary_last):
            return None
        ring = list(self.color)
        if len(ring) < 2:
            return None
        anchor = next((i for i in range(len(ring) - 1, -1, -1) if ring[i][0] == self.anchor_t), None) \
            if self.anchor_t > 0 else None
        samples = ring if anchor is None else ring[min(anchor, len(ring) - 2):]
        try:
            result = self.q.run_pipeline(
                [f for _ts, f in samples], self.sensitivity, t, [ts for ts, _f in samples], isolated=False,
                capture_debug=False, include_telemetry=False, history_started_at=ring[0][0],
                history_frame_count=len(ring))
        except Exception as error:
            return MotionSample(round(t, 3), f"failed:{type(error).__name__}", False, None, False)
        self.anchor_t = samples[-1][0]
        self.primary_last = t
        regions = (getattr(result, "features", None) or {}).get("motion_regions") or []
        box = clamp_box(regions[-1]) if regions else None
        # Rounded as the cache stores it, so a cached day equals a fresh one.
        region = (round(box[0], 4), round(box[1], 4), round(box[2], 4), round(box[3], 4)) if box else None
        reason = str(result.reason)
        return MotionSample(round(t, 3), reason, bool(result.accepted), region, reason in self.change_reasons)


@dataclass
class MotionTrack:
    """A camera-day of motion samples, answering what the live shadow run asks of motion."""

    camera: str
    continuous: bool
    samples: list[MotionSample] = field(default_factory=list)
    gaps: list[tuple[float, float]] = field(default_factory=list)
    covered: list[tuple[float, float]] = field(default_factory=list)
    # How long the analysis took when it was made (from the cache's completion line when loaded),
    # so a timing that finds the hour cached still reports its real cost. Not compared or written here.
    seconds: float | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        self.samples.sort(key=lambda s: s.t)
        self._times = [s.t for s in self.samples]
        self._change_times = [s.t for s in self.samples if s.change]

    def motion_box(self, t: float, max_age_s: float) -> tuple[float, float, float, float] | None:
        """The newest region at most max_age_s old and no later than t + 0.5 s (runtime._motion)."""
        hi = bisect.bisect_right(self._times, t + 0.5)
        for index in range(hi - 1, -1, -1):
            sample = self.samples[index]
            if sample.t < t - max_age_s:
                break
            if sample.region is not None:
                return sample.region
        return None

    def change_since(self, t: float, now: float) -> bool:
        """Was a localized scene change analysed after t (and by now)? Always True without continuous analysis."""
        if not self.continuous:
            return True
        index = bisect.bisect_right(self._change_times, t)
        return index < len(self._change_times) and self._change_times[index] <= now

    def next_change_after(self, t: float) -> float | None:
        """When the first localized change after t was analysed (t itself without continuous analysis)."""
        if not self.continuous:
            return t
        index = bisect.bisect_right(self._change_times, t)
        return self._change_times[index] if index < len(self._change_times) else None

    def to_lines(self) -> Iterator[str]:
        yield json.dumps({"camera": self.camera, "continuous": self.continuous, "gaps": self.gaps,
                          "covered": self.covered})
        for s in self.samples:
            yield json.dumps([round(s.t, 3), s.reason, int(s.accepted),
                              [round(v, 4) for v in s.region] if s.region else None, int(s.change)])

    @classmethod
    def from_lines(cls, lines: Iterable[str]) -> "MotionTrack":
        it = iter(lines)
        head = json.loads(next(it))
        samples = []
        seconds = None
        for line in it:
            item = json.loads(line)
            if isinstance(item, dict):
                seconds = item.get("seconds")  # the completion marker
                continue
            t, reason, accepted, region, change = item
            samples.append(MotionSample(float(t), str(reason), bool(accepted),
                                        tuple(region) if region else None, bool(change)))
        return cls(head["camera"], bool(head["continuous"]), samples, [tuple(g) for g in head.get("gaps", [])],
                   [tuple(c) for c in head.get("covered", [])], float(seconds) if seconds is not None else None)


def cache_key(camera: Any, motion_config: Any, day: str, rows: list[dict[str, Any]]) -> str:
    files = []
    for row in rows:
        path = Path(row["path"])
        try:
            stat = path.stat()
            files.append([str(path), stat.st_size, int(stat.st_mtime)])
        except OSError:
            files.append([str(path), None, None])
    payload = {
        "version": MOTION_CACHE_VERSION, "camera": camera.id, "day": day, "files": files,
        "motion": motion_config.model_dump(mode="json"),
        "camera_motion": camera.motion_qualification.model_dump(mode="json"),
        "zones": [zone.model_dump(mode="json") for zone in getattr(camera, "zones", [])],
    }
    # Only segments whose labels were corrected change the key: other days keep their cache.
    corrected = [[Path(row["path"]).name, row["label_correction_s"]] for row in rows if row.get("label_correction_s")]
    if corrected:
        payload["label_corrections"] = corrected
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:16]


def decode_scaled(ffmpeg: str, path: Path, start_s: float, end_s: float, fps: float, width: int,
                  size: tuple[int, int], *, threads: int = 2) -> Iterator[tuple[float, np.ndarray]]:
    """Frames of one file from start_s to end_s (file seconds), reduced to fps and width inside ffmpeg."""
    height = max(2, int(round(size[1] * width / size[0] / 2)) * 2)
    command = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-threads", str(threads),
               "-ss", f"{max(0.0, start_s):.3f}", "-i", str(path), "-t", f"{max(0.0, end_s - start_s):.3f}",
               "-vf", f"fps={fps:g},scale={width}:{height}:flags=area", "-an", "-f", "rawvideo",
               "-pix_fmt", "bgr24", "-"]
    frame_bytes = width * height * 3
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        index = 0
        assert process.stdout is not None
        while True:
            raw = process.stdout.read(frame_bytes)
            if len(raw) < frame_bytes:
                break
            yield start_s + index / fps, np.frombuffer(raw, np.uint8).reshape(height, width, 3)
            index += 1
    finally:
        process.kill()
        process.wait()


# Decoding starts on this grid from each segment's start, so a chunk that starts part-way
# sees the same frames and analysis times as one pass through the day (every sample
# interval and analysis period in use divides it).
GRID_S = 6.0


def _analyse(camera: Any, motion_config: Any, rows: list[dict[str, Any]], start: float, end: float,
             keep_from: float, ffmpeg: str, registry: Any | None = None,
             decode: Callable[..., Iterator[tuple[float, np.ndarray]]] = decode_scaled,
             ) -> tuple[list[MotionSample], list[tuple[float, float]], list[tuple[float, float]], bool]:
    """Motion samples for [keep_from, end), analysed from ``start`` (earlier for a warm-up)."""
    from ..recording_media import mp4_video_dimensions, recording_video_lead

    live = LiveMotion(build_qualification(camera, motion_config, registry), motion_config.sample_fps)
    samples: list[MotionSample] = []
    gaps: list[tuple[float, float]] = []
    covered: list[tuple[float, float]] = []
    previous_end: float | None = None
    for row in rows:
        seg_start = float(row["start_epoch"])
        seg_end = float(row.get("end_epoch") or seg_start + float(row.get("duration_seconds") or 0))
        a, b = max(start, seg_start), min(end, seg_end)
        if b - a <= 0.2:
            continue
        a = seg_start + int((a - seg_start) // GRID_S) * GRID_S
        if previous_end is not None and a - previous_end >= GAP_RESET_S:
            if a > keep_from:
                gaps.append((round(max(previous_end, keep_from), 3), round(a, 3)))
            live.reset()
        path = Path(row["path"])
        size = mp4_video_dimensions(path)
        if size is None:
            if b > keep_from:
                gaps.append((round(max(a, keep_from), 3), round(b, 3)))
            continue
        lead = recording_video_lead(row)
        for local_t, frame in decode(ffmpeg, path, lead + a - seg_start, lead + b - seg_start,
                                     motion_config.sample_fps, live.width, size):
            sample = live.feed(seg_start + local_t - lead, frame)
            if sample is not None and keep_from <= sample.t < end:
                samples.append(sample)
        if b > keep_from:
            covered.append((round(max(a, keep_from), 3), round(b, 3)))
        previous_end = b
    return samples, gaps, covered, live.continuous


def _analyse_chunk(job: dict[str, Any]) -> tuple[list[MotionSample], list, list, bool]:
    """A worker process's chunk (settings passed as plain data)."""
    from ..config import CameraConfig, MotionQualificationConfig

    return _analyse(CameraConfig.model_validate(job["camera"]),
                    MotionQualificationConfig.model_validate(job["motion"]), job["rows"], job["start"], job["end"],
                    job["keep_from"], job["ffmpeg"])


def run_chunks(jobs: list[dict[str, Any]], work_dir: Path) -> list[tuple[list[MotionSample], list, list, bool]]:
    """Each chunk in its own plain Python subprocess: a JSON job file in, a JSON result file out.

    No multiprocessing pool, so nothing is created in /dev/shm (a semaphore there fails beside live,
    whose inference worker can fill Docker's 64 MB /dev/shm). The child runs this package from the
    same folder, so it is the same code.
    """
    import os
    import shutil
    import subprocess
    import sys

    work_dir.mkdir(parents=True, exist_ok=True)
    package_root = Path(__file__).resolve().parents[3]
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(package_root), env.get("PYTHONPATH", "")]).rstrip(os.pathsep)
    processes = []
    try:
        for index, job in enumerate(jobs):
            job_path, result_path = work_dir / f"job-{index}.json", work_dir / f"result-{index}.json"
            job_path.write_text(json.dumps(job))
            result_path.unlink(missing_ok=True)
            processes.append((subprocess.Popen(
                [sys.executable, "-m", "survng.app.shadow_run.motion_replay", str(job_path), str(result_path)],
                cwd=str(package_root), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE), result_path))
        parts = []
        for process, result_path in processes:
            _out, err = process.communicate()
            if process.returncode != 0 or not result_path.is_file():
                tail = (err or b"").decode(errors="replace").strip().splitlines()[-5:]
                raise RuntimeError(f"motion chunk failed (exit {process.returncode}): " + " | ".join(tail))
            body = json.loads(result_path.read_text())
            samples = [MotionSample(float(t), str(reason), bool(accepted), tuple(region) if region else None,
                                    bool(change)) for t, reason, accepted, region, change in body["samples"]]
            parts.append((samples, [tuple(g) for g in body["gaps"]], [tuple(c) for c in body["covered"]],
                          bool(body["continuous"])))
        return parts
    finally:
        for process, _result in processes:
            if process.poll() is None:
                process.kill()
        shutil.rmtree(work_dir, ignore_errors=True)


def _chunk_main(job_path: str, result_path: str) -> int:
    samples, gaps, covered, continuous = _analyse_chunk(json.loads(Path(job_path).read_text()))
    tmp = Path(result_path + ".tmp")
    tmp.write_text(json.dumps({"samples": [[s.t, s.reason, s.accepted, list(s.region) if s.region else None, s.change]
                                           for s in samples], "gaps": gaps, "covered": covered,
                               "continuous": continuous}))
    tmp.replace(result_path)
    return 0


def _cached_track(path: Path) -> MotionTrack | None:
    if not path.is_file():
        return None
    with gzip.open(path, "rt") as handle:
        lines = handle.read().splitlines()
    if lines and lines[-1].startswith("{") and json.loads(lines[-1]).get("done"):
        return MotionTrack.from_lines(lines)
    return None


def _outside(spans: list[tuple[float, float]], a: float, b: float) -> list[tuple[float, float]]:
    """The parts of the spans before a and from b on."""
    return [part for x, y in spans for part in ((x, min(y, a)), (max(x, b), y)) if part[1] > part[0]]


def motion_pass(camera: Any, motion_config: Any, rows: list[dict[str, Any]], start: float, end: float,
                cache_dir: Path, day: str, ffmpeg: str = "ffmpeg", *, log: Callable[[str], None] = lambda s: None,
                registry: Any | None = None, decode: Callable[..., Iterator[tuple[float, np.ndarray]]] = decode_scaled,
                chunks: int = 1, warmup_s: float = 120.0,
                uncorrected_rows: list[dict[str, Any]] | None = None) -> MotionTrack:
    """The camera's motion for [start, end) from these recording rows, cached once per camera-day.

    With chunks > 1 the span is split across that many processes; each chunk starts warmup_s
    early (on the same frame grid) and keeps only its own range.

    When segment labels were corrected (segment_times) and the day was analysed before under its
    uncorrected labels (``uncorrected_rows``), only the times the corrections touch are redone.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    key = cache_key(camera, motion_config, day, rows)
    cached = cache_dir / f"{camera.id}-{day}-{key}.jsonl.gz"
    track = _cached_track(cached)
    if track is not None:
        log(f"{camera.id} {day}: motion from cache")
        return track
    started = time.monotonic()

    def analyse(a: float, b: float) -> tuple[list[MotionSample], list, list, bool]:
        if chunks <= 1:
            return _analyse(camera, motion_config, rows, max(start, a - warmup_s), b, a, ffmpeg, registry, decode)
        bounds = [a + (b - a) * i / chunks for i in range(chunks + 1)]
        jobs = [{"camera": camera.model_dump(mode="json"), "motion": motion_config.model_dump(mode="json"),
                 "rows": rows, "start": max(start, bounds[i] - warmup_s), "end": bounds[i + 1],
                 "keep_from": bounds[i], "ffmpeg": ffmpeg} for i in range(chunks)]
        parts = run_chunks(jobs, cache_dir / f".chunks-{camera.id}-{day}-{key}")
        return ([s for part in parts for s in part[0]], [g for part in parts for g in part[1]],
                [c for part in parts for c in part[2]], parts[0][3] if parts else True)

    old = None
    if uncorrected_rows is not None and any(row.get("label_correction_s") for row in rows):
        old = _cached_track(cache_dir / f"{camera.id}-{day}-{cache_key(camera, motion_config, day, uncorrected_rows)}"
                                        ".jsonl.gz")
    if old is None:
        samples, gaps, covered, continuous = analyse(start, end)
    else:
        samples, gaps, covered, continuous = old.samples, old.gaps, old.covered, old.continuous
        redone = 0.0
        for a, b in segment_times.corrected_spans(rows, warmup_s):  # the margin settles the background again
            a, b = max(start, a), min(end, b)
            if b <= a:
                continue
            new = analyse(a, b)
            samples = sorted([s for s in samples if not a <= s.t < b] + new[0], key=lambda s: s.t)
            gaps = sorted(_outside(gaps, a, b) + new[1])
            covered = sorted(_outside(covered, a, b) + new[2])
            redone += b - a
        log(f"{camera.id} {day}: {redone / 3600:.1f} h of motion redone under corrected labels, the rest reused")
    track = MotionTrack(camera.id, continuous, samples, gaps, covered, round(time.monotonic() - started, 1))
    tmp = cached.with_suffix(".tmp")
    with gzip.open(tmp, "wt") as handle:
        for line in track.to_lines():
            handle.write(line + "\n")
        handle.write(json.dumps({"done": True, "seconds": round(time.monotonic() - started, 1),
                                 "chunks": chunks}) + "\n")
    tmp.replace(cached)
    log(f"{camera.id} {day}: motion analysed in {time.monotonic() - started:.0f} s "
        f"({len(samples)} analyses, {len(gaps)} gaps, {chunks} chunk(s))")
    return track


if __name__ == "__main__":
    import sys

    raise SystemExit(_chunk_main(sys.argv[1], sys.argv[2]))
