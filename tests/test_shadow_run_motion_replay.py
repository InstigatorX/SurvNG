"""Live motion analysis over recorded frames: the motion box and the change signal, cached per camera-day."""

from __future__ import annotations

import subprocess
from datetime import datetime

import cv2
import numpy as np

from survng.app.config import AppConfig
from survng.app.shadow_run import motion_replay as mr

T0 = datetime(2026, 12, 20, 12, 0).timestamp()


def _camera_and_config(**motion):
    config = AppConfig.model_validate({"motion_qualification": motion, "cameras": [
        {"id": "door", "name": "Door", "stream_url": "rtsp://example.invalid/a"}]})
    return config.cameras[0], config.motion_qualification


def _square(i, start=20, stop=45):
    image = np.full((360, 640, 3), 60, np.uint8)
    if start <= i < stop:
        x = 50 + (i - start) * 20
        cv2.rectangle(image, (x, 100), (x + 60, 300), (220, 220, 220), -1)
    return image


def test_the_live_analysis_core_follows_a_moving_subject_at_the_live_cadence():
    camera, motion = _camera_and_config()
    live = mr.LiveMotion(mr.build_qualification(camera, motion), motion.sample_fps)
    assert live.continuous  # the default camera mode analyses continuously
    samples = [s for i in range(60) if (s := live.feed(T0 + i * 0.2, _square(i))) is not None]
    # Frames arrive at the sample rate (5/s); the pipeline runs at the background rate (2/s).
    assert 20 <= len(samples) <= 32
    moving = [s for s in samples if s.region is not None and s.t >= T0 + 21 * 0.2]
    assert len(moving) >= 6 and all(s.change for s in moving)
    lefts = [s.region[0] for s in moving]
    assert lefts == sorted(lefts) and lefts[-1] - lefts[0] > 0.3  # the box follows the square
    still = [s for s in samples if s.t > T0 + 50 * 0.2]
    assert still and not any(s.region for s in still[-3:])


def test_a_backward_step_resets_the_analysis():
    camera, motion = _camera_and_config()
    live = mr.LiveMotion(mr.build_qualification(camera, motion), motion.sample_fps)
    for i in range(10):
        live.feed(T0 + i * 0.2, _square(i))
    live.feed(T0, _square(0))
    assert len(live.color) == 1 and live.anchor_t == 0.0


def test_the_track_answers_like_the_live_runtime():
    track = mr.MotionTrack("door", True, [
        mr.MotionSample(T0, "qualified", True, (0.1, 0.2, 0.3, 0.6), True),
        mr.MotionSample(T0 + 1, "no_motion_blobs", False, None, False),
        mr.MotionSample(T0 + 5, "stationary_region", False, (0.5, 0.5, 0.6, 0.7), True),
    ])
    assert track.motion_box(T0 + 1.2, 1.5) == (0.1, 0.2, 0.3, 0.6)  # the newest with a region
    assert track.motion_box(T0 + 3, 1.5) is None  # too old
    assert track.motion_box(T0 + 4.6, 1.5) == (0.5, 0.5, 0.6, 0.7)  # up to 0.5 s ahead, as live
    assert track.change_since(T0 - 1, T0 + 0.5) and not track.change_since(T0, T0 + 4)
    assert track.change_since(T0, T0 + 5)
    assert mr.MotionTrack("door", False, []).change_since(T0, T0 + 1)  # no continuous analysis: always
    again = mr.MotionTrack.from_lines(list(track.to_lines()))
    assert again.samples == track.samples and again.continuous


def _moving_recording(tmp_path, start=T0, seconds=10, name="door-1.mp4", enter=4.0):
    """A still scene, then a bright box crossing it from ``enter`` s (the background settles first)."""
    path = tmp_path / name
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=c=0x3c3c3c:s=640x360:r=10:d={seconds}",
                    "-f", "lavfi", "-i", f"color=c=0xdcdcdc:s=60x200:r=10:d={seconds}", "-filter_complex",
                    f"[0][1]overlay=x='if(between(t,{enter},{enter + 5}),50+(t-{enter})*100,-200)':y=100",
                    "-c:v", "libx264", "-g", "20", "-pix_fmt", "yuv420p", str(path)], check=True)
    return {"path": str(path), "source": "live", "start_epoch": start, "duration_seconds": float(seconds),
            "end_epoch": start + seconds}


def test_a_recorded_day_is_analysed_once_and_cached(tmp_path):
    camera, motion = _camera_and_config()
    rows = [_moving_recording(tmp_path)]
    logs = []
    track = mr.motion_pass(camera, motion, rows, T0, T0 + 10, tmp_path / "motion", "2026-12-20", log=logs.append)
    boxes = [s for s in track.samples if s.region]
    assert len(boxes) >= 5 and any(s.change for s in boxes)
    assert track.covered == [(round(T0, 3), round(T0 + 10, 3))]
    lefts = [s.region[0] for s in boxes]
    assert lefts == sorted(lefts) and min(s.t for s in boxes) >= T0 + 4  # it follows the box, from when it enters
    again = mr.motion_pass(camera, motion, rows, T0, T0 + 10, tmp_path / "motion", "2026-12-20", log=logs.append)
    assert again.samples == track.samples and "from cache" in logs[-1]
    assert track.seconds is not None and again.seconds == track.seconds  # the cost it took, not the cache read
    # A motion setting change is a different cache entry, analysed afresh.
    camera2, motion2 = _camera_and_config(sample_fps=4.0)
    mr.motion_pass(camera2, motion2, rows, T0, T0 + 10, tmp_path / "motion", "2026-12-20", log=logs.append)
    assert "from cache" not in logs[-1] and len(list((tmp_path / "motion").glob("*.jsonl.gz"))) == 2


def test_a_recording_gap_resets_the_analysis_and_is_listed(tmp_path):
    camera, motion = _camera_and_config()
    rows = [_moving_recording(tmp_path, T0, 4, "a.mp4"), _moving_recording(tmp_path, T0 + 10, 4, "b.mp4")]  # 6 s apart
    track = mr.motion_pass(camera, motion, rows, T0, T0 + 14, tmp_path / "motion", "2026-12-20")
    assert track.gaps == [(round(T0 + 4, 3), round(T0 + 10, 3))]
    assert not any(T0 + 4.5 < s.t < T0 + 10 for s in track.samples)


def test_chunks_with_a_warm_up_give_the_same_boxes_and_change_times_as_one_pass(tmp_path, monkeypatch):
    # Beside live, Docker's 64 MB /dev/shm can be full: creating a semaphore there fails (OSError 28).
    import multiprocessing.synchronize

    def no_semaphores(*args, **kwargs):
        raise OSError(28, "No space left on device (a semaphore was created)")

    monkeypatch.setattr(multiprocessing.synchronize.SemLock, "__init__", no_semaphores)
    path = tmp_path / "long.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=0x3c3c3c:s=640x360:r=10:d=180",
                    "-f", "lavfi", "-i", "color=c=0xdcdcdc:s=60x200:r=10:d=180", "-filter_complex",
                    "[0][1]overlay=x='if(between(mod(t,60),40,46),50+(mod(t,60)-40)*90,-200)':y=100",
                    "-c:v", "libx264", "-g", "20", "-pix_fmt", "yuv420p", str(path)], check=True)
    rows = [{"path": str(path), "source": "live", "start_epoch": T0, "duration_seconds": 180.0, "end_epoch": T0 + 180}]
    camera, motion = _camera_and_config()
    one = mr.motion_pass(camera, motion, rows, T0, T0 + 180, tmp_path / "one", "d")
    split = mr.motion_pass(camera, motion, rows, T0, T0 + 180, tmp_path / "split", "d", chunks=3, warmup_s=30.0)
    assert len(one.samples) > 200 and sum(1 for s in one.samples if s.region) >= 15
    assert split.samples == one.samples  # boxes, reasons and change times, including across chunk boundaries


def test_corrected_labels_redo_only_the_motion_they_touch(tmp_path, monkeypatch):
    camera, motion = _camera_and_config()
    raw = [_moving_recording(tmp_path, T0 + 20 * i, 20, f"{i}.mp4", enter=8.0) for i in range(12)]
    # The recorder labelled segments 4 to 6 three seconds late.
    moved = [dict(r, start_epoch=r["start_epoch"] - 3, end_epoch=r["end_epoch"] - 3, label_correction_s=3.0)
             if 4 <= i <= 6 else r for i, r in enumerate(raw)]
    before = mr.motion_pass(camera, motion, raw, T0, T0 + 240, tmp_path / "reuse", "d")
    analysed = []
    real = mr._analyse
    monkeypatch.setattr(mr, "_analyse", lambda c, m, rows, a, b, keep, *rest: analysed.append((keep - T0, b - T0))
                        or real(c, m, rows, a, b, keep, *rest))
    logs = []
    spliced = mr.motion_pass(camera, motion, moved, T0, T0 + 240, tmp_path / "reuse", "d", log=logs.append,
                             warmup_s=30.0, uncorrected_rows=raw)
    assert analysed == [(47.0, 170.0)] and "the rest reused" in logs[0]
    whole = mr.motion_pass(camera, motion, moved, T0, T0 + 240, tmp_path / "whole", "d")
    # Up to the end of what is redone it is the full pass exactly. After it the earlier analysis stands,
    # whose twice-a-second samples can fall on another 0.2 s tick than a full pass's.
    assert [s for s in spliced.samples if s.t < T0 + 170] == [s for s in whole.samples if s.t < T0 + 170]
    assert [s for s in spliced.samples if s.t >= T0 + 170] == [s for s in before.samples if s.t >= T0 + 170]
    assert sum(1 for s in spliced.samples if s.region and 60 < s.t - T0 < 140) > 5
    assert spliced.gaps == whole.gaps
