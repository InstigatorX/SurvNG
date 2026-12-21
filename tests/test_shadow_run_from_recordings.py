"""Looks for a past day from the recordings: planned like live, replayable, never starving live work."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime

import numpy as np
import pytest

from survng.app.shadow_run import from_recordings as fr
from survng.app.shadow_run.engine import replay
from survng.app.shadow_run.schedule import LookPlanner
from survng.app.shadow_run.settings import ShadowSettings

T0 = datetime(2026, 12, 20, 12, 0).timestamp()
BLANK = np.zeros((360, 640, 3), dtype=np.uint8)


class Frames:
    """Every time has a frame (the recording is continuous); remembers the last one asked for."""

    def __init__(self):
        self.last = None

    def __call__(self, camera, t):
        self.last = t
        return t, BLANK


def _run(camera_inputs, settings, *, detect=lambda image: [], admission=lambda: True, facts=None, start=None,
         end=None, sleep=None, frames=None):
    frames = frames or Frames()
    out = []
    sim = fr.CameraReplay("door", settings, fr.ReplaySettings(), camera_inputs, facts or fr.CameraFacts(),
                          frames, detect, admission, out.append, sleep=sleep or (lambda s: None), clock=lambda: 0.0)
    sim.run(start if start is not None else T0 - 10, end if end is not None else T0 + 60)
    return sim, out


def test_a_trigger_buys_the_looks_the_live_planner_plans():
    settings = ShadowSettings(sweep_enabled=False)
    _sim, out = _run([fr.Input(T0, "trigger", "onvif:motion")], settings)
    looks = [r for r in out if r["type"] == "look"]
    planner = LookPlanner(settings)
    planner.on_trigger("door", T0, window_active=False, stretch_open=False, cpu=False)
    planned = sorted(item.target_t for item in planner.pending["door"])
    assert [r["t"] for r in looks] == pytest.approx(planned)
    assert [r["source"] for r in looks] == ["ring", "ring"] + ["live"] * 6
    assert [r for r in out if r["type"] == "trigger"] == [
        {"type": "trigger", "camera": "door", "t": round(T0, 3), "source": "onvif:motion"}]


def test_sweeps_follow_the_live_cadence_for_each_kind_of_camera():
    settings = ShadowSettings()
    _sim, plain = _run([], settings, facts=fr.CameraFacts(continuous=False), start=T0, end=T0 + 600)
    _sim, continuous = _run([], settings, facts=fr.CameraFacts(continuous=True), start=T0, end=T0 + 600)
    plain_t = [r["t"] for r in plain if r["type"] == "look"]
    assert len(plain_t) == 60 and all(b - a == pytest.approx(10.0) for a, b in zip(plain_t, plain_t[1:]))
    assert len([r for r in continuous if r["type"] == "look"]) == 5  # every 120 s


def _walker(frames):
    """A person walking across the frame between T0 and T0+40 (from the frame's time)."""
    def detect(image):
        t = frames.last
        if not (T0 <= t <= T0 + 40):
            return []
        x = 50 + (t - T0) * 12
        return [{"label": "person", "confidence": 0.9, "box": {"x1": x, "y1": 60, "x2": x + 60, "y2": 300}}]
    return detect


def test_the_jsonl_replays_to_the_same_stretches_as_the_run_that_made_it(tmp_path):
    settings = ShadowSettings(sweep_enabled=False)
    frames = Frames()
    out = tmp_path / "day.jsonl"
    facts = {"door": fr.CameraFacts()}
    fr.run_day(["door"], {"door": [fr.Input(T0, "trigger", "onvif:motion")]}, facts, T0 - 10, T0 + 120, settings,
               fr.ReplaySettings(), frames, _walker(frames), lambda: True, out, sleep=lambda s: None,
               clock=lambda: 0.0, log=lambda *a: None)
    records = [json.loads(line) for line in out.read_text().splitlines()]
    # Live order: the trigger, then its ring looks (earlier frames), then the rest.
    events = [r for r in records if r["type"] in ("trigger", "look")]
    assert events[0]["type"] == "trigger" and [r["source"] for r in events[1:3]] == ["ring", "ring"]
    assert events[1]["t"] < events[0]["t"]
    replayed = replay(records, settings)
    stretches = {r["id"]: r for r in replayed.records if r["type"] == "stretch"}
    assert len(stretches) == 1
    stretch = next(iter(stretches.values()))
    assert set(stretch["kinds"]) == {"person"} and stretch["end_reason"] == "quiet"
    # The run that made the file planned with its own engine: the same stretch.
    sim = fr.CameraReplay("door", settings, fr.ReplaySettings(), [fr.Input(T0, "trigger", "onvif:motion")],
                          fr.CameraFacts(), (f2 := Frames()), _walker(f2), lambda: True, lambda r: None,
                          sleep=lambda s: None, clock=lambda: 0.0)
    sim.run(T0 - 10, T0 + 120)
    own = {r["id"]: r for r in sim.engine.records if r["type"] == "stretch"}
    assert {k: (v["opened_t"], v["closed_t"], sorted(v["kinds"])) for k, v in own.items()} == \
        {k: (v["opened_t"], v["closed_t"], sorted(v["kinds"])) for k, v in stretches.items()}


def test_live_work_pauses_the_replay_and_loses_nothing():
    settings = ShadowSettings(sweep_enabled=False)
    answers = iter([False, False, False] + [True] * 100)
    slept = []
    sim, paused = _run([fr.Input(T0, "trigger", "onvif:motion")], settings,
                       admission=lambda: next(answers), sleep=slept.append)
    _sim, free = _run([fr.Input(T0, "trigger", "onvif:motion")], settings)
    assert [r for r in paused if r["type"] == "look"] == [r for r in free if r["type"] == "look"]
    assert sim.paused_s == 3 * fr.ReplaySettings().pause_poll_s and len(slept) >= 3


def test_a_long_pause_stops_cleanly_and_resume_finishes_the_day(tmp_path):
    settings = ShadowSettings(sweep_enabled=False)
    out = tmp_path / "day.jsonl"
    inputs = {"drive": [], "door": [fr.Input(T0, "trigger", "onvif:motion")]}
    facts = {"drive": fr.CameraFacts(), "door": fr.CameraFacts()}
    quick = fr.ReplaySettings(max_pause_s=20.0)
    with pytest.raises(fr.ReplayPaused):
        fr.run_day(["drive", "door"], inputs, facts, T0 - 10, T0 + 60, settings, quick, Frames(), lambda i: [],
                   lambda: False, out, sleep=lambda s: None, clock=lambda: 0.0, log=lambda *a: None)
    parts = out.with_name(out.name + ".parts")
    assert fr._done(parts / "drive.jsonl") and not fr._done(parts / "door.jsonl")  # the finished camera is kept
    logged = []
    result = fr.run_day(["drive", "door"], inputs, facts, T0 - 10, T0 + 60, settings, quick, Frames(), lambda i: [],
                        lambda: True, out, resume=True, sleep=lambda s: None, clock=lambda: 0.0, log=logged.append)
    assert "drive: already done" in logged and result["cameras"]["door"]["looks"] == 8
    records = [json.loads(line) for line in out.read_text().splitlines()]
    assert sum(1 for r in records if r["type"] == "look" and r["camera"] == "door") == 8


def test_the_look_rate_is_capped():
    settings = ShadowSettings(sweep_enabled=False)
    clock = {"t": 0.0}
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        clock["t"] += seconds

    sim = fr.CameraReplay("door", settings, fr.ReplaySettings(looks_per_minute=60), [fr.Input(T0, "trigger", "x")],
                          fr.CameraFacts(), Frames(), lambda i: [], lambda: True, lambda r: None,
                          sleep=sleep, clock=lambda: clock["t"])
    sim.run(T0 - 10, T0 + 30)
    assert sim.looks == 8 and sum(slept) == pytest.approx(7.0)  # one pass a second


# ------------------------------------------------------------ recordings
def _recording(tmp_path, camera="door", start=T0):
    """Ten seconds of a synthetic 1280x720 recording at 10 fps, and a read-only-able index for it."""
    path = tmp_path / f"{camera}-1.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=10", "-t", "10",
                    "-c:v", "libx264", "-g", "20", "-pix_fmt", "yuv420p", str(path)], check=True)
    index = tmp_path / "recordings.sqlite3"
    with closing(sqlite3.connect(index)) as conn:
        conn.execute("create table recordings (path text, camera_id text, source text, start_epoch real, "
                     "duration_seconds real, end_epoch real)")
        conn.execute("insert into recordings values (?,?,?,?,?,?)", (str(path), camera, "main", start, 10.0, start + 10))
        conn.commit()
    return index


def test_frames_come_from_the_recording_at_the_look_time_and_the_live_width(tmp_path):
    index = _recording(tmp_path)
    frames = fr.RecordingFrames(index, "ffmpeg", {"door": 640}, fr.ReplaySettings())
    found = frames.frame_at("door", T0 + 3.0)
    assert found is not None
    t, image = found
    assert abs(t - (T0 + 3.0)) <= 0.11 and image.shape[1] == 640 and image.shape[0] == 360
    again = frames.frame_at("door", T0 + 5.0)  # within the decoded run: no second decode
    assert again is not None and frames.decoded_runs == 1
    assert frames.frame_at("door", T0 + 30.0) is None  # nothing recorded then
    assert frames.frame_at("garage", T0 + 3.0) is None


def test_a_day_from_a_synthetic_recording_end_to_end(tmp_path):
    index = _recording(tmp_path)
    frames = fr.RecordingFrames(index, "ffmpeg", {}, fr.ReplaySettings())
    out = tmp_path / "day.jsonl"
    settings = ShadowSettings(sweep_enabled=False)
    result = fr.run_day(["door"], {"door": [fr.Input(T0 + 1.5, "trigger", "onvif:motion")]}, {"door": fr.CameraFacts()},
                        T0, T0 + 10, settings, fr.ReplaySettings(), frames.frame_at, lambda image: [], lambda: True,
                        out, sleep=lambda s: None, clock=lambda: 0.0, log=lambda *a: None)
    looks = [json.loads(line) for line in out.read_text().splitlines() if '"look"' in line]
    assert result["cameras"]["door"]["looks"] == 8 and all(look["status"] == "ok" for look in looks)
    assert {look["width"] for look in looks} == {640}  # the default live width when unknown
    # replay.py reads it unchanged, with overrides.
    from survng.app.shadow_run import replay as replay_cli

    assert replay_cli.main([str(out), "--set", "close_quiet_s=45"]) == 0


def test_nothing_is_written_to_the_databases_it_reads(tmp_path):
    index = _recording(tmp_path)
    before = index.stat().st_mtime_ns
    fr.RecordingFrames(index, "ffmpeg", {}, fr.ReplaySettings()).frame_at("door", T0 + 1)
    assert index.stat().st_mtime_ns == before
    with pytest.raises(sqlite3.OperationalError):
        with closing(fr._ro(index)) as conn:
            conn.execute("insert into recordings values ('x','x','x',0,0,0)")


# --------------------------------------------------------- triggers, CLI
def test_triggers_from_the_shadow_store_or_from_todays_motion_decisions(tmp_path):
    from survng.app.shadow_run.store import ShadowStore

    shadow = ShadowStore(tmp_path)
    shadow.write([{"type": "trigger", "camera": "door", "t": T0, "source": "onvif:motion", "absorbed": False},
                  {"type": "trigger", "camera": "door", "t": T0 + 5, "source": "sweep", "absorbed": False}])
    held = fr.inputs_from_shadow(shadow.path, T0 - 60, T0 + 60, ["door"])
    assert [(i.t, i.source) for i in held["door"]] == [(T0, "onvif:motion")]  # sweeps are re-planned, not replayed
    assert fr.inputs_from_shadow(shadow.path, T0 + 3600, T0 + 7200, ["door"]) is None
    events = tmp_path / "survng.sqlite3"
    with closing(sqlite3.connect(events)) as conn:
        conn.execute("create table motion_audits (camera_id text, created_at text)")
        conn.execute("create table events (camera_id text, kind text, created_at text)")
        iso = datetime.fromtimestamp(T0).astimezone().isoformat()
        iso_later = datetime.fromtimestamp(T0 + 0.5).astimezone().isoformat()
        conn.execute("insert into motion_audits values ('door', ?)", (iso,))
        conn.execute("insert into events values ('door', 'motion', ?)", (iso_later,))  # the same trigger
        conn.commit()
    found = fr.inputs_from_events(events, T0 - 60, T0 + 60, ["door"])
    assert [(i.t, i.source) for i in found["door"]] == [(pytest.approx(T0), "motion:audit")]


def test_the_dry_run_plans_and_estimates_without_decoding(tmp_path, capsys):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"cameras": [{"id": "door", "name": "Door", "stream_url": "rtsp://example.invalid/a"}]}))
    database = tmp_path / "db"
    database.mkdir()
    with closing(sqlite3.connect(database / "survng.sqlite3")) as conn:
        conn.execute("create table motion_audits (camera_id text, created_at text)")
        conn.execute("insert into motion_audits values ('door', ?)",
                     (datetime(2026, 12, 20, 12, 0).astimezone().isoformat(),))
        conn.commit()
    code = fr.main(["--config", str(config), "--database-dir", str(database), "--day", "2026-12-20", "--dry-run",
                    "--recording-index", str(tmp_path / "missing.sqlite3")])
    assert code == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["triggers_from"] == "today's motion decisions and events"
    door = plan["cameras"]["door"]
    assert door["triggers"] == 1 and door["window_looks"] == 8 and door["sweep_looks"] == 8640
    assert plan["estimated_hours"] > 0 and "watched parts" in plan["note"]
    assert not (tmp_path / "missing.sqlite3").exists()  # nothing decoded, nothing created
    assert fr.main(["--config", str(config), "--database-dir", str(database), "--day", "2026-12-20",
                    "--from", "12:00", "--to", "13:00", "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["cameras"]["door"]["sweep_looks"] == 360
