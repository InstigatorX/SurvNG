"""--shift-looks-to-live: each camera's looks moved by how far its recorded time is from live's."""

from __future__ import annotations

import gc
import json
import sqlite3
import subprocess
from contextlib import closing

import numpy as np
import pytest

from survng.app.shadow_run import from_recordings as fr
from survng.app.shadow_run import replay_days as rd
from survng.app.shadow_run.engine import replay as replay_engine
from survng.app.shadow_run.settings import ShadowSettings
from survng.app.shadow_run.store import ShadowStore
from tests import test_shadow_run_replay_days as days
from tests.test_shadow_run_replay_days import T0, _argv, _bright_person, _digests

host = days.host  # the same small installation: two cameras, their recordings and a live store


def test_shifted_looks_read_the_recording_at_its_own_time_and_stay_on_lives_clock():
    from survng.app.shadow_run.motion_replay import MotionSample, MotionTrack

    asked, looks = [], []

    def frame_at(camera, t):
        asked.append(t)
        return t, np.zeros((360, 640, 3), np.uint8)

    # The recording shows at T0 + 30 what live saw 0.8 s later. Only there is motion and a scene change.
    track = MotionTrack("door", True, [MotionSample(T0 + 30, "qualified", True, (0.4, 0.2, 0.6, 0.8), True)])
    settings = ShadowSettings(sweep_enabled=True)
    sim = fr.CameraReplay("door", settings, fr.ReplaySettings(), [fr.Input(T0 + 31, "trigger", "x")],
                          fr.CameraFacts(continuous=True), frame_at, lambda image: [], lambda: True, looks.append,
                          sleep=lambda s: None, clock=lambda: 0.0, motion=track, live_offset_s=-0.8)
    sim.run(T0, T0 + 40)
    looks = [r for r in looks if r["type"] == "look"]
    assert len(looks) == len(asked) >= 8
    assert all(abs(look["t"] - 0.8 - at) < 2e-3 for look, at in zip(looks, asked))
    age = settings.motion_max_age_s
    for look in looks:
        assert look["motion"] == (track.motion_box(look["t"] - 0.8, age) is not None)
    assert any(look["motion"] for look in looks)
    sim.last_sweep = T0 + 30.2  # live saw the change at T0 + 30.8, after this sweep
    due = sim.last_sweep + settings.sweep_interval_s
    assert sim._sweep_due(due + 0.1) and not sim._sweep_due(due - 0.1)
    sim.last_sweep = T0 + 30.9
    assert not sim._sweep_due(sim.last_sweep + settings.sweep_interval_s + 0.1)


def test_shifted_looks_happen_when_they_were_planned():
    def times(offset):
        asked, looks = [], []

        def frame_at(camera, t):
            asked.append(t)
            return t, np.zeros((360, 640, 3), np.uint8)
        fr.CameraReplay("door", ShadowSettings(sweep_enabled=True), fr.ReplaySettings(), [fr.Input(T0 + 31, "trigger", "x")],
                        fr.CameraFacts(), frame_at, lambda image: [], lambda: True, looks.append,
                        sleep=lambda s: None, clock=lambda: 0.0, live_offset_s=offset).run(T0, T0 + 40)
        return asked, [r["t"] for r in looks if r["type"] == "look"]

    asked, looks = times(0.0)
    shifted_asked, shifted_looks = times(-0.8)
    assert len(looks) >= 8 and shifted_looks == pytest.approx(looks, abs=2e-3)
    assert shifted_asked == pytest.approx([t - 0.8 for t in asked], abs=2e-3)


def _walker(offset, still=False):
    """(recorded frames, the live look at t) for someone crossing the view; live is ``offset(t)`` from the recording."""
    def picture(at):
        frame = np.zeros((90, 160, 3), np.uint8)
        x = 60 if still else int((at - T0) * 10 % 130)
        frame[20:70, x:x + 30] = 255
        return frame

    def look(camera, t):
        b = _bright_person(picture(t + offset(t)))[0]["box"]
        return {"type": "look", "camera": camera, "t": t, "status": "ok", "detections": [
            {"label": "person", "confidence": 0.9, "found_by": "full",
             "box": [b["x1"] / 160, b["y1"] / 90, (b["x2"] + 1) / 160, (b["y2"] + 1) / 90]}]}
    return picture, look


def _offset_runner(pictures):
    from types import SimpleNamespace

    return SimpleNamespace(settings=ShadowSettings(), cameras=list(pictures), detect=_bright_person,
                           frame_at=lambda camera, t: (t, pictures[camera](t)),
                           each_camera=lambda work: {camera: work(camera) for camera in pictures})


def test_the_live_offset_is_measured_on_hours_the_pass_mark_does_not_use():
    judged = [(T0 + 3600, T0 + 7200)]
    # In the judged hour (and the minute beside it) live is 2 s off the other way: those looks must not count.
    gate, look = _walker(lambda t: 1.2 if T0 + 3540 <= t < T0 + 7260 else -0.8)
    still, still_look = _walker(lambda t: -0.8, still=True)
    live = [look("gate", T0 + 47.3 * i) for i in range(225)] + [still_look("porch", T0 + 60 * i) for i in range(60)]
    result = rd.measure_live_offsets(_offset_runner({"gate": gate, "porch": still}), live, judged)
    item = result["per_camera"]["gate"]
    assert item["steady"] and item["applied_s"] == item["median_s"] == pytest.approx(-0.8, abs=0.1)
    assert 30 < item["tried"] <= rd.LIVE_OFFSET_LOOKS and item["matched"] >= rd.LIVE_OFFSET_MIN_MATCHES
    assert set(item["by_hour"]) == {"12:00", "14:00"} and all(m["offset_s"] < 0 for m in item["matches"])
    assert abs(item["by_hour"]["12:00"]["n"] - item["by_hour"]["14:00"]["n"]) <= 10  # both hours have their say
    porch = result["per_camera"]["porch"]
    assert porch["matched"] == 0 and not porch["steady"] and porch["applied_s"] == 0.0 and "too few" in porch["why"]
    assert rd.applied_offsets({"live_offset": result}) == {"gate": item["applied_s"]} and rd.applied_offsets({}) == {}
    assert "looks shifted by -0.8" in rd.live_offset_line("gate", item)
    assert "NOT shifted: too few" in rd.live_offset_line("porch", porch)


@pytest.mark.parametrize("offsets, hours, why", [
    ([-0.8] * 19, 2, "too few"),
    ([-0.8] * 40, 1, "too few"),
    ([-0.7, -0.4, -0.15, -0.1] * 10, 2, "spread too wide"),
    ([-2.7] * 40, 2, "at the edge"),
    ([-0.8, -0.8, -0.8, -0.8, -0.3] * 10, 5, "not steady over the day"),  # one hour in five is elsewhere
])
def test_an_unsteady_live_offset_is_not_applied(offsets, hours, why):
    matches = [(T0 + 3600 * (i % hours) + i, offset) for i, offset in enumerate(offsets)]
    result = rd.judge_live_offset(matches)
    assert why in result["why"] and not result["steady"] and result["applied_s"] == 0.0


def _live_behind(host, tmp_path, late):
    """The door's recording with a visit at 20 s and one at 140 s, and a live store that stamped each picture ``late`` s late."""
    path = tmp_path / "recordings" / "door.mp4"
    x = "if(between(t,20,26),40+(t-20)*90,if(between(t,140,146),40+(t-140)*90,-200))"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=0x3c3c3c:s=640x360:r=10:d=180",
                    "-f", "lavfi", "-i", "color=c=0xdcdcdc:s=70x220:r=10:d=180", "-filter_complex",
                    f"[0][1]overlay=x='{x}':y=80", "-c:v", "libx264", "-g", "20", "-pix_fmt", "yuv420p", str(path)], check=True)
    with closing(sqlite3.connect(host["index"])) as conn:
        conn.execute("update recordings set duration_seconds=180, end_epoch=? where camera_id='door'", (T0 + 180,))
        conn.commit()
    frames = fr.SequentialFrames(host["index"], "ffmpeg", {}, fr.ReplaySettings())

    def live_frame(camera, t):
        found = frames.frame_at(camera, t - late)
        return None if found is None else (found[0] + late, found[1])
    records = []
    sim = fr.CameraReplay("door", ShadowSettings(), fr.ReplaySettings(looks_per_minute=10**6),
                          [fr.Input(T0 + 21, "trigger", "x"), fr.Input(T0 + 141, "trigger", "x")], fr.CameraFacts(),
                          live_frame, _bright_person, lambda: True, records.append, sleep=lambda s: None)
    sim.run(T0, T0 + 180)
    frames.close()
    for old in (host["data"] / "database").glob("shadow-run.sqlite3*"):
        old.unlink()
    store = ShadowStore(host["data"] / "database")
    store.write(replay_engine([r for r in records if r["type"] in ("look", "trigger")], ShadowSettings()).records)
    del store
    gc.collect()


def test_a_camera_live_saw_late_calibrates_once_its_looks_are_shifted(host, tmp_path, monkeypatch):
    _live_behind(host, tmp_path, late=1.5)
    monkeypatch.setattr(rd, "LIVE_OFFSET_MIN_MATCHES", 4)
    monkeypatch.setattr(rd, "LIVE_OFFSET_MIN_HOURS", 1)
    argv = _argv(host, "--calibrate-only", "--min-calibration-pairs", "3")

    def calibration():
        newest = max((host["out"] / "results").glob("*/calibration.json"), key=lambda p: p.stat().st_mtime_ns)
        return json.loads(newest.read_text())

    before = _digests(host["data"])
    assert rd.main(argv) == 3  # off by default: nothing measured, nothing shifted, not calibrated
    plain = calibration()
    assert not plain["calibrated"] and "live_offset" not in plain
    log = (host["out"] / "progress.log").read_text()
    assert "live offset" not in log and "looks shifted" not in log
    motion = {p: p.stat().st_mtime_ns for p in (host["out"] / "motion-cache").rglob("*") if p.is_file()}
    detections = {p.name for p in (host["out"] / "detections-cache").iterdir()}
    assert motion and detections

    assert rd.main([*argv, "--shift-looks-to-live"]) == 0
    shifted = calibration()
    assert shifted["calibrated"], shifted["why"]
    item = shifted["live_offset"]["per_camera"]["door"]
    assert item["steady"] and item["applied_s"] == pytest.approx(-1.5, abs=0.1)
    assert all(m["live"] > "12:02" for m in item["matches"])  # measured on the visit outside the judged minute
    assert shifted["live_offset"]["per_camera"]["gate"]["applied_s"] == 0.0  # saw nobody
    log = (host["out"] / "progress.log").read_text()
    assert "live offset, door: recorded minus live -1." in log and "live offset, gate:" in log
    assert "looks shifted to live time: door -1." in log
    # The motion analysis is not repeated, and the detections stay in the same files.
    assert {p: p.stat().st_mtime_ns for p in (host["out"] / "motion-cache").rglob("*") if p.is_file()} == motion
    assert {p.name for p in (host["out"] / "detections-cache").iterdir()} == detections
    assert _digests(host["data"]) == before

    # The days that follow, in a run resumed after its calibration, use the shift too and say so.
    monkeypatch.setattr(rd, "calibrate", lambda *a: pytest.fail("calibrated again"))
    assert rd.main(_argv(host, "--skip-closeups", "--min-calibration-pairs", "3", "--shift-looks-to-live")) == 0
    done = [json.loads(p.read_text()) for p in (host["out"] / "results").glob("*/*/tables.json")]
    assert len(done) == 1 and "looks shifted to live time as measured on 2026-12-20: door -1." in done[0]["note"]
