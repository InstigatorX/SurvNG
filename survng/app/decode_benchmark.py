"""Measure recorded-tracking decode options on this machine and suggest settings.

The measurement runs in a child process so that its CPU time is the decoders'
own: ``RUSAGE_CHILDREN`` of that process counts only the FFmpeg and ffprobe it
started, not the service's capture and recording processes.

For each codec (H.264, H.265) a few recent main recordings are decoded the way
recorded tracking reads them, with each option: software, GPU decode with CPU
resizing, and GPU decode and resizing. Every option is checked against
software for the same frames (timestamps and pixels). A suggestion is made per
codec; GPU resizing is reported but never suggested, because its pictures
differ from software and it shares the GPU with object detection.
"""

from __future__ import annotations

import json
import logging
import math
import resource
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import numpy as np

LOGGER = logging.getLogger(__name__)

MODES = ("software", "gpu_decode", "gpu_decode_and_scale")
CODECS = ("h264", "hevc")
CLIP_SECONDS = 10.0
FRAME_WIDTH = 1280
RECORDINGS_PER_CODEC = 2
CHILD_TIMEOUT_SECONDS = 300.0
# A GPU decode is suggested when it is at least as fast, or clearly cheaper
# in CPU without being much slower: tracking runs when asked for, so how soon
# a result arrives matters as much as what it costs.
SUGGEST_IF_WALL_RATIO_AT_MOST = 1.05
SUGGEST_IF_CPU_RATIO_AT_MOST = 0.6
SUGGEST_WITH_CPU_SAVING_IF_WALL_RATIO_AT_MOST = 1.25


def _children_cpu_seconds() -> float:
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime


def _psnr(first: np.ndarray, second: np.ndarray) -> float:
    if first.shape != second.shape:
        return 0.0
    error = np.mean((first.astype(np.float64) - second.astype(np.float64)) ** 2)
    return math.inf if error == 0 else 10.0 * math.log10(255.0 ** 2 / error)


def _decode(path: Path, ffmpeg_path: str, mode: str, sample_fps: float) -> dict[str, Any]:
    from .recorded_video_frames import sampled_video_frames

    extra: dict[str, Any] = {}
    if mode != "software":
        extra = {"codec_decode": {codec: mode for codec in CODECS}, "software_fallback": False}
    started_cpu, started = _children_cpu_seconds(), time.monotonic()
    frames = list(sampled_video_frames(
        path, start_epoch=0.0, sample_fps=sample_fps, duration_seconds=CLIP_SECONDS,
        ffmpeg_path=ffmpeg_path, maximum_width=FRAME_WIDTH, probe_path=path, **extra,
    ))
    return {
        "wall_seconds": time.monotonic() - started,
        "cpu_seconds": _children_cpu_seconds() - started_cpu,
        "frames": frames,
    }


def _measure_recording(path: Path, ffmpeg_path: str, sample_fps: float, gpu: bool,
                       pixel_format: str = "yuv420p") -> dict[str, Any]:
    from .recorded_decoder import GPU_DECODE_SOFTWARE_FORMATS

    results: dict[str, Any] = {}
    software_frames = None
    for mode in MODES:
        if mode != "software" and not gpu:
            results[mode] = {"supported": False, "error": "No GPU render device was found."}
            continue
        if mode == "gpu_decode" and pixel_format not in GPU_DECODE_SOFTWARE_FORMATS:
            # Tracking decodes these in software under this setting.
            results[mode] = {"supported": False, "error": (
                f"{pixel_format or 'This'} video cannot be decoded on the GPU with the same frames as "
                "software; with this setting it decodes in software.")}
            continue
        try:
            _decode(path, ffmpeg_path, mode, sample_fps)  # Warm the file cache and the driver.
            run = _decode(path, ffmpeg_path, mode, sample_fps)
        except (OSError, RuntimeError, ValueError) as error:
            results[mode] = {"supported": False, "error": str(error)[:300]}
            continue
        frames = run.pop("frames")
        entry: dict[str, Any] = {"supported": True, "frames": len(frames), **{
            key: round(value, 3) for key, value in run.items()}}
        if mode == "software":
            software_frames = frames
        elif software_frames is not None:
            same_times = [frame.reference.pts for frame in frames] == [
                frame.reference.pts for frame in software_frames]
            psnr = [_psnr(a.frame, b.frame) for a, b in zip(frames, software_frames)]
            entry["same_timestamps"] = same_times
            # No frames prove nothing either way.
            entry["identical"] = bool(frames) and same_times and all(value == math.inf for value in psnr)
            finite = [value for value in psnr if value != math.inf]
            entry["lowest_psnr_db"] = round(min(finite), 1) if finite else None
        results[mode] = entry
    return results


def _probe(path: Path, ffmpeg_path: str) -> dict[str, Any] | None:
    from .recorded_video_frames import _ffprobe_video_stream

    try:
        width, height, _num, _den, _start, codec, pixel_format = _ffprobe_video_stream(path, ffmpeg_path)
    except RuntimeError:
        return None
    return {"codec": codec, "width": width, "height": height, "pixel_format": pixel_format}


def _ratio(value: float, base: float) -> float:
    return value / base if base > 0 else math.inf


def suggest(tested: list[dict[str, Any]]) -> tuple[str, list[str]]:
    """The suggested mode for one codec's measurements, with the reasons."""
    if not tested:
        return "software", ["No recent recording in this format was found, so it was not tested."]
    if not all(item["modes"].get("software", {}).get("frames") for item in tested):
        return "software", ["A recording could not be decoded in software, so nothing could be compared."]
    notes: list[str] = []
    exact = [item["modes"].get("gpu_decode", {}) for item in tested]
    if not all(entry.get("supported") for entry in exact):
        reason = next((entry.get("error") for entry in exact if not entry.get("supported")), "")
        return "software", [f"GPU decode is not available here: {reason}".strip()]
    if not all(entry.get("identical") for entry in exact):
        return "software", ["GPU decode did not give the same frames as software here, so it is not suggested."]
    wall = max(_ratio(e["wall_seconds"], item["modes"]["software"]["wall_seconds"]) for e, item in zip(exact, tested))
    cpu = max(_ratio(e["cpu_seconds"], item["modes"]["software"]["cpu_seconds"]) for e, item in zip(exact, tested))
    notes.append(f"GPU decode gave the same frames as software, using {cpu:.0%} of the CPU time "
                 f"and {wall:.0%} of the time per decode.")
    scaled = [item["modes"].get("gpu_decode_and_scale", {}) for item in tested]
    if all(entry.get("supported") for entry in scaled):
        lows = [entry.get("lowest_psnr_db") for entry in scaled]
        low = min((value for value in lows if value is not None), default=math.inf)
        scaled_wall = max(_ratio(e["wall_seconds"], item["modes"]["software"]["wall_seconds"])
                          for e, item in zip(scaled, tested))
        notes.append(
            f"GPU decode and resizing took {scaled_wall:.0%} of the software time, but its pictures differ "
            f"from software ({'lowest ' + format(low, '.1f') + ' dB' if low != math.inf else 'identical'}) and it shares "
            "the GPU with object detection, which this test does not measure. Not suggested; choose it only "
            "if this machine's detector has GPU headroom to spare.")
    if wall <= SUGGEST_IF_WALL_RATIO_AT_MOST or (
            cpu <= SUGGEST_IF_CPU_RATIO_AT_MOST and wall <= SUGGEST_WITH_CPU_SAVING_IF_WALL_RATIO_AT_MOST):
        return "gpu_decode", notes
    notes.append("It is slower than software here, so software stays suggested: tracking runs when asked "
                 "for, and a slower decode makes the result arrive later.")
    return "software", notes


def run_measurements(request: dict[str, Any]) -> dict[str, Any]:
    """Measure the recordings in ``request`` (child-process entry point)."""
    ffmpeg_path = str(request["ffmpeg_path"])
    sample_fps = float(request.get("sample_fps") or 2.0)
    gpu = bool(request.get("render_device"))
    candidates: dict[str, list[dict[str, Any]]] = {codec: [] for codec in CODECS}
    for item in request.get("recordings", []):
        path = Path(str(item["path"]))
        probe = _probe(path, ffmpeg_path) if path.is_file() else None
        if probe and probe["codec"] in candidates:
            candidates[probe["codec"]].append({**item, **probe})
    codecs: dict[str, Any] = {}
    for codec, items in candidates.items():
        # The most expensive recordings show the most: largest first, one per camera.
        chosen = sorted(items, key=lambda entry: entry["width"] * entry["height"], reverse=True)
        tested = []
        for item in chosen[:RECORDINGS_PER_CODEC]:
            modes = _measure_recording(Path(item["path"]), ffmpeg_path, sample_fps, gpu, item["pixel_format"])
            tested.append({"camera_id": item["camera_id"], "width": item["width"], "height": item["height"],
                           "pixel_format": item["pixel_format"], "modes": modes})
        mode, notes = suggest(tested)
        codecs[codec] = {"tested": tested, "suggested": mode, "notes": notes,
                         "supported": [m for m in MODES if tested and all(
                             entry["modes"].get(m, {}).get("supported") for entry in tested)]}
    return {"codecs": codecs, "sample_fps": sample_fps, "frame_width": FRAME_WIDTH,
            "clip_seconds": CLIP_SECONDS, "render_device": request.get("render_device") or ""}


def _render_device() -> str:
    devices = sorted(Path("/dev/dri").glob("renderD*")) if Path("/dev/dri").exists() else []
    return str(devices[0]) if devices else ""


class DecodeBenchmark:
    """One measurement at a time, run in the background; its last result is kept."""

    def __init__(self, *, python: str = sys.executable, timeout: float = CHILD_TIMEOUT_SECONDS) -> None:
        self._python = python
        self._timeout = timeout
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {"state": "idle"}

    def status(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._state))

    def start(self, *, ffmpeg_path: str, sample_fps: float,
              recordings: Callable[[], Iterable[dict[str, Any]]]) -> dict[str, Any]:
        with self._lock:
            if self._state.get("state") == "running":
                raise RuntimeError("A decode test is already running.")
            self._state = {"state": "running", "started_at": time.time()}
        request = {"ffmpeg_path": ffmpeg_path, "sample_fps": sample_fps,
                   "render_device": _render_device(), "recordings": []}
        try:
            threading.Thread(target=self._run, args=(request, recordings), name="decode-benchmark",
                             daemon=True).start()
        except RuntimeError:
            with self._lock:
                self._state = {"state": "idle"}
            raise
        return self.status()

    def _run(self, request: dict[str, Any], recordings: Callable[[], Iterable[dict[str, Any]]]) -> None:
        result: dict[str, Any] = {"state": "failed", "error": "The test stopped."}
        try:
            request["recordings"] = list(recordings())
            completed = subprocess.run(
                [self._python, "-m", "survng.app.decode_benchmark"], input=json.dumps(request),
                capture_output=True, text=True, timeout=self._timeout, check=False,
                cwd=str(Path(__file__).resolve().parents[2]),
            )
            if completed.returncode != 0:
                raise RuntimeError(completed.stderr.strip().splitlines()[-1] if completed.stderr.strip()
                                   else f"the test exited with status {completed.returncode}")
            result = {"state": "complete", **json.loads(completed.stdout)}
        except subprocess.TimeoutExpired:
            result = {"state": "failed", "error": f"The test did not finish within {self._timeout:.0f} seconds."}
        except Exception as error:  # noqa: BLE001 - any failure must end the run, never leave it running
            LOGGER.warning("decode test failed: %s", error)
            result = {"state": "failed", "error": str(error)[:300] or type(error).__name__}
        finally:
            with self._lock:
                started = self._state.get("started_at")
                self._state = {**result, "started_at": started, "finished_at": time.time()}


def recent_main_recordings(workers: dict[str, Any], *, now: float | None = None,
                           window_seconds: float = 6 * 3600.0) -> list[dict[str, Any]]:
    """The newest finalized main recording of each camera, as measurement input."""
    now = time.time() if now is None else now
    found = []
    for camera_id, worker in workers.items():
        timeline = getattr(worker, "tracking_frames", None)
        recorder = getattr(timeline, "recorder", None)
        if recorder is None:
            continue
        try:
            rows = recorder.recording_rows_between(camera_id, now - window_seconds, now - 30.0, source="main",
                                                   discover_missing=False)
        except Exception:  # noqa: BLE001 - one camera's index must not stop the test
            LOGGER.debug("recording index unavailable for camera %s", camera_id, exc_info=True)
            continue
        for row in sorted(rows, key=lambda item: float(item.get("start_epoch") or 0.0), reverse=True):
            path = Path(str(row.get("path") or ""))
            if path.is_file():
                found.append({"camera_id": camera_id, "path": str(path)})
                break
    return found


def main() -> int:
    request = json.loads(sys.stdin.read() or "{}")
    print(json.dumps(run_measurements(request)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
