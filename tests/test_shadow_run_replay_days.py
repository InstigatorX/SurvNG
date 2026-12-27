"""The multi-day replay batch: day discovery, calibration against the live store, variants, results, resume."""

from __future__ import annotations

import gc
import gzip
import hashlib
import json
import sqlite3
import subprocess
import tarfile
from contextlib import closing
from datetime import date, datetime

import numpy as np
import pytest

from survng.app.config import AppConfig
from survng.app.shadow_run import from_recordings as fr
from survng.app.shadow_run import replay_days as rd
from survng.app.shadow_run.engine import replay as replay_engine
from survng.app.shadow_run.settings import ShadowSettings
from survng.app.shadow_run.store import ShadowStore

DAY = date(2026, 12, 20)
T0 = datetime(2026, 12, 20, 12, 0).timestamp()


def _bright_person(image):
    """A detector stand-in: the bright box, as a person."""
    gray = image.mean(axis=2) if image.ndim == 3 else image
    ys, xs = np.nonzero(gray > 150)
    if len(xs) < 50:
        return []
    return [{"label": "person", "confidence": 0.9,
             "box": {"x1": float(xs.min()), "y1": float(ys.min()), "x2": float(xs.max()), "y2": float(ys.max())}}]


def _recording(tmp_path, camera, enter=None, seconds=60):
    path = tmp_path / "recordings" / f"{camera}.mp4"
    path.parent.mkdir(exist_ok=True)
    overlay = (f"[0][1]overlay=x='if(between(t,{enter},{enter + 6}),40+(t-{enter})*90,-200)':y=80"
               if enter is not None else "[0][1]overlay=x=-200:y=80")
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=c=0x3c3c3c:s=640x360:r=10:d={seconds}",
                    "-f", "lavfi", "-i", f"color=c=0xdcdcdc:s=70x220:r=10:d={seconds}", "-filter_complex", overlay,
                    "-c:v", "libx264", "-g", "20", "-pix_fmt", "yuv420p", str(path)], check=True)
    return path


@pytest.fixture()
def host(tmp_path, monkeypatch):
    data = tmp_path / "data"
    (data / "database").mkdir(parents=True)
    index = data / "recordings.sqlite3"
    paths = {"door": _recording(tmp_path, "door", enter=20), "gate": _recording(tmp_path, "gate")}
    with closing(sqlite3.connect(index)) as conn:
        conn.execute("create table recordings (path text, camera_id text, source text, start_epoch real, "
                     "duration_seconds real, end_epoch real)")
        for camera, path in paths.items():
            conn.execute("insert into recordings values (?,?,?,?,?,?)", (str(path), camera, "live", T0, 60.0, T0 + 60))
        conn.commit()
    config = AppConfig.model_validate({"shadow_run": {"enabled": True}, "cameras": [
        {"id": "door", "name": "Door", "stream_url": "rtsp://user:secret@example.invalid/a"},
        {"id": "gate", "name": "Gate", "stream_url": "rtsp://user:secret@example.invalid/b"}]})
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config.model_dump(mode="json")))
    monkeypatch.setattr(rd.Runner, "_detector", lambda self: _bright_person)
    # The "live" store for the calibration day: the same recordings looked at by the live planner.
    frames = fr.SequentialFrames(index, "ffmpeg", {}, fr.ReplaySettings())  # as the batch reads them
    inputs = []
    for camera in ("door", "gate"):
        sim = fr.CameraReplay(camera, ShadowSettings(), fr.ReplaySettings(looks_per_minute=10**6),
                              [fr.Input(T0 + 21, "trigger", "onvif:motion")] if camera == "door" else [],
                              fr.CameraFacts(), frames.frame_at, _bright_person, lambda: True, inputs.append,
                              sleep=lambda s: None)
        sim.run(T0, T0 + 60)
    frames.close()
    inputs = sorted((r for r in inputs if r["type"] in ("look", "trigger")), key=lambda r: r["t"])
    store = ShadowStore(data / "database")
    store.write(replay_engine(inputs, ShadowSettings()).records)
    del store
    gc.collect()  # the writer's connections close now, not during the read-only run
    return {"data": data, "index": index, "config": config_path, "out": tmp_path / "out"}


def _argv(host, *extra):
    return ["--days", "all", "--config", str(host["config"]), "--database-dir", str(host["data"] / "database"),
            "--recording-index", str(host["index"]),
            "--out-dir", str(host["out"]), "--window", "12:00-12:01", "--calibration-day", DAY.isoformat(),
            "--socket", str(host["data"] / "missing.sock"), "--gate-camera", "gate", "--no-hw-decode",
            "--max-hours-per-day", "100000", "--min-calibration-pairs", "5", "--stability-moments", "10", *extra]


def _digests(root):
    # SQLite's -wal/-shm side files come and go with any reader of a WAL database
    # (read-only ones too); the databases and recordings themselves must not change.
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob("*")
            if p.is_file() and not p.name.endswith(("-wal", "-shm"))}


def test_the_batch_calibrates_replays_every_variant_and_packs_one_tgz(host, capsys):
    before = _digests(host["data"])
    assert rd.main(_argv(host)) == 0
    assert _digests(host["data"]) == before  # read-only on the databases and recordings
    out = host["out"]
    log = (out / "progress.log").read_text()
    assert "timing:" in log and "calibration:" in log and "live status not readable" in log
    (results,) = (out / "results").iterdir()  # one run, named by its key
    calibration = json.loads((results / "calibration.json").read_text())
    assert calibration["live"]["parts"] >= 1
    assert calibration["hours"] == ["12:00:00-12:01:00"] or calibration["hours"] == ["12:00-12:01"]
    assert calibration["stored_sweeps"]["matched_share"] == 1.0 and calibration["calibrated"] is True
    assert calibration["stored_sweeps"]["replay_matched_share"] == 1.0
    assert calibration["stored_sweeps"]["looks"]["share"] == 1.0  # the pass mark: looks agree
    assert set(calibration["luck"]["runs"]) == {"+0.0 s", "+0.2 s", "-0.2 s"} and "spread" in calibration["luck"]
    assert set(calibration["luck"]["self_agreement"]["normal"]["per_camera"]) == {"door"}
    stability = calibration["stability"]
    assert stability["moments"] >= 1 and {"time", "jitter"} <= set(stability["zoom"])
    assert stability["main_closeup"]["missing_frames"] >= 1  # no main-stream recording in this index: said so
    assert stability["live_region_overlap"].startswith("not recoverable")
    assert "replayed_sweeps" in calibration and calibration["motion_flag_agreement"] is not None
    day = results / DAY.isoformat()
    tables = json.loads((day / "tables.json").read_text())
    assert set(tables["variants"]) == set(rd.DAY_VARIANT_NAMES)  # the costly two only around brief visits
    current = tables["variants"]["current"]
    assert current["parts"] >= 1 and current["sounds"] >= 1 and current["detector_passes"] > 0
    assert tables["variants"]["lookback_on_hit"]["extra_passes"] >= 0
    for variant in rd.day_variants(False):
        with gzip.open(day / f"looks-{variant.name}.jsonl.gz", "rt") as handle:
            looks = [json.loads(line) for line in handle if '"look"' in line]
        assert looks and all("found_by" in d for r in looks for d in r["detections"])
    assert "triggers from shadow store" in tables["note"]
    assert (results / "closeups.txt").is_file() and "close-ups done" in log
    assert not (results / "pictures").exists()  # pictures stay out of the .tgz
    assert tables["run"] == results.name
    with tarfile.open(out / "replay-results.tgz") as archive:
        names = archive.getnames()
        assert "shadow-replays/tables.txt" in names and "shadow-replays/calibration.json" in names
        packed = b"".join(archive.extractfile(m).read() for m in archive.getmembers() if m.isfile())
    assert b"secret" not in packed and b"rtsp://" not in packed
    # Resume: a second run finds the day done and does not redo it.
    first = (day / "tables.json").stat().st_mtime_ns
    assert rd.main(_argv(host)) == 0
    assert (day / "tables.json").stat().st_mtime_ns == first


def test_it_refuses_to_start_when_free_space_is_low(host):
    assert rd.main(_argv(host, "--min-free-share", "0.9999")) == 2
    assert "refusing to start" in (host["out"] / "progress.log").read_text()


def test_days_are_planned_calibration_first_then_the_tuning_days_then_the_rest():
    found = {date(2026, 12, d): {"door": 86400.0} for d in range(14, 24)}
    found[date(2026, 12, 16)] = {"door": 3600.0}
    days, notes = rd.plan_days(found, "all", date(2026, 12, 24), media_free=0.5)
    assert days[:4] == [date(2026, 12, 23), date(2026, 12, 22), date(2026, 12, 21), date(2026, 12, 20)]
    assert days[4:] == [date(2026, 12, d) for d in (19, 18, 17, 16, 15, 14)]  # newest first
    assert any("2026-12-16: partly recorded" in note for note in notes)
    days, notes = rd.plan_days(found, "all", date(2026, 12, 24), media_free=0.06)
    assert days[4:] == [date(2026, 12, d) for d in (14, 15, 16, 17, 18, 19)]  # oldest first: they expire next
    assert any("oldest days go first" in note for note in notes)
    days, notes = rd.plan_days(found, "2026-12-15..2026-12-16,2026-12-01", date(2026, 12, 24), media_free=None)
    assert days == [date(2026, 12, 16), date(2026, 12, 15)]
    assert any("no recordings for: 2026-12-01" in n for n in notes) and any("not calibrated" in n for n in notes)


def test_parts_are_matched_one_to_one_on_camera_and_time():
    live = [{"camera": "door", "opened_t": T0, "closed_t": T0 + 30}, {"camera": "gate", "opened_t": T0, "closed_t": T0 + 5}]
    replayed = [{"camera": "door", "opened_t": T0 + 10, "closed_t": T0 + 50},
                {"camera": "door", "opened_t": T0 + 20, "closed_t": T0 + 25}]
    result = rd.match_parts(live, replayed, T0 + 3600)
    assert (result["matched"], result["only_live"], result["only_replay"], result["matched_share"]) == (1, 1, 1, 0.5)
    assert result["replay_matched_share"] == 0.5


def test_calibration_counts_both_ways_and_each_day_takes_its_own_verdict():
    live = [{"camera": "door", "opened_t": T0 + 100 * i, "closed_t": T0 + 100 * i + 20} for i in range(10)]
    invented = [{"camera": "door", "opened_t": T0 + 100 * i + 50, "closed_t": T0 + 100 * i + 55} for i in range(10)]
    result = rd.match_parts(live, live + invented, T0 + 3600)
    assert result["matched_share"] == 1.0 and result["replay_matched_share"] == 0.5  # invented parts count against it
    near = [{"camera": "door", "opened_t": T0 + 25, "closed_t": T0 + 30}]
    slack = rd.match_parts(live[:1], near, T0 + 3600)
    assert slack["matched_by_slack_only"] == 1 and slack["opened_difference_median_s"] == 25.0
    calibration = {"stored_sweeps": {"calibrated": True, "why": ""},
                   "replayed_sweeps": {"calibrated": False, "why": "80% of live parts matched"}}
    assert rd.verdict(calibration, stored=True) == (True, "")
    assert rd.verdict(calibration, stored=False) == (False, "replayed sweeps: 80% of live parts matched")
    assert rd.verdict(None, stored=True)[0] is False


# ------------------------------------------------------------------ close-ups (main stream versus zoom)
def _scene(width, height, box=(0.4, 0.2, 0.5, 0.8)):
    image = np.full((height, width, 3), 60, np.uint8)
    x1, y1, x2, y2 = box
    image[int(y1 * height):int(y2 * height), int(x1 * width):int(x2 * width)] = 220
    return image


def test_a_close_up_moment_compares_the_four_passes_and_measures_the_offset(tmp_path):
    from survng.app.shadow_run.closeups import Closeups
    from survng.app.shadow_run.motion_replay import MotionSample, MotionTrack

    track = MotionTrack("door", True, [MotionSample(T0 - 0.5, "qualified", True, (0.38, 0.18, 0.52, 0.82), True)])
    closeups = Closeups(lambda camera, t: (t, _scene(640, 360)), lambda camera, t: (t + 0.04, _scene(1920, 1080)),
                        _bright_person, lambda camera, day: track, 0.15, 1.5, tmp_path / "pictures", lambda s: None)
    row = closeups.moment("door", T0, picture_name="one")
    assert row["region_from"] == "motion box"
    assert row["A_person"] and row["B_person"] and row["C_person"] and row["D"].startswith("person")
    assert closeups.offsets and closeups.offsets[0] < 0.05  # the same place in both streams
    assert closeups.stream_gaps == [pytest.approx(0.04)] and closeups.timings
    assert (tmp_path / "pictures" / "one.jpg").is_file()
    missing = Closeups(lambda camera, t: None, lambda camera, t: None, _bright_person, lambda c, d: None,
                       0.15, 1.5, None, lambda s: None).moment("door", T0)
    assert missing["missing"] == "sub-stream recording not on disk"


def test_gate_samples_take_only_unbacked_zoomed_people_and_strong_normal_ones(tmp_path):
    from survng.app.shadow_run.closeups import gate_samples

    day = date(2026, 12, 22)
    t = datetime(2026, 12, 22, 9, 0).timestamp()
    store = tmp_path / "shadow-run.sqlite3"
    with closing(sqlite3.connect(store)) as conn:
        conn.execute("create table shadow_looks (camera text, t real, status text, crop integer, detections_json text)")
        rows = [
            ("gate", t, "ok", 1, [{"label": "person", "confidence": 0.9, "box": [0, 0, 1, 1], "found_by": "crop",
                                   "ignored": "crop_unbacked"}]),
            ("gate", t + 1, "ok", 1, [{"label": "person", "confidence": 0.9, "box": [0, 0, 1, 1], "found_by": "crop"}]),
            ("gate", t + 2, "ok", 1, [{"label": "person", "confidence": 0.7, "box": [0, 0, 1, 1]}]),  # older look
            ("gate", t + 3, "ok", 0, [{"label": "person", "confidence": 0.85, "box": [0, 0, 1, 1], "found_by": "full"}]),
            ("gate", t + 4, "ok", 0, [{"label": "person", "confidence": 0.6, "box": [0, 0, 1, 1], "found_by": "full"}]),
            ("door", t + 5, "ok", 1, [{"label": "person", "confidence": 0.9, "box": [0, 0, 1, 1]}]),
        ]
        conn.executemany("insert into shadow_looks values (?,?,?,?,?)",
                         [(c, tt, st, cr, json.dumps(d)) for c, tt, st, cr, d in rows])
        conn.commit()
    false_people, controls = gate_samples(store, "gate", days=(day,))
    assert [round(s["t"] - t) for s in false_people] == [0, 2]  # the backed one at +1 is not a false person
    assert [round(s["t"] - t) for s in controls] == [3]


def test_the_close_up_groups_say_plainly_when_recordings_are_gone(tmp_path):
    from survng.app.shadow_run.closeups import Closeups, render, run_groups

    saved = []
    closeups = Closeups(lambda camera, t: None, lambda camera, t: None, _bright_person, lambda c, d: None,
                        0.15, 1.5, tmp_path / "pictures", lambda s: None)
    result = run_groups(closeups, tmp_path / "no-store.sqlite3", "gate", saved.append)
    assert len(saved) == 4  # saved after every group
    parts = result["2_zoom_only_parts"]["parts"]
    assert len(parts) == 15 and not any(p["on_disk"] for p in parts)
    assert "not on disk" in render(result) and "live_extra_delay_s_estimated" in result["measurements"]


def test_a_rule_change_is_a_new_run_that_redoes_the_day_and_reuses_the_detections(host):
    assert rd.main(_argv(host, "--skip-closeups")) == 0
    first = {p.name for p in (host["out"] / "results").iterdir()}
    config = json.loads(host["config"].read_text())
    config["shadow_run"]["thresholds"] = {"crop_backup_s": 0}
    host["config"].write_text(json.dumps(config))
    assert rd.main(_argv(host, "--skip-closeups")) == 0
    runs = {p.name for p in (host["out"] / "results").iterdir()}
    assert len(runs) == 2 and first < runs  # the old results are kept, the new run has its own
    (new,) = runs - first
    assert (host["out"] / "results" / new / DAY.isoformat() / "tables.json").is_file()
    log = (host["out"] / "progress.log").read_text()
    assert "detections reused" in log
    assert list((host["out"] / "detections-cache").glob("*.jsonl.gz"))
    # A shorter --window is a different run too.
    assert rd.run_key("12:00-12:01", ShadowSettings(), AppConfig(), rd.VARIANTS) != \
        rd.run_key("12:00-13:00", ShadowSettings(), AppConfig(), rd.VARIANTS)


def test_the_recordings_volumes_come_from_the_media_storage_config(tmp_path):
    logs = []
    config = AppConfig.model_validate({"media_storage": {"locations": [
        {"id": "media", "path": str(tmp_path), "roles": ["recordings", "snapshots"]},
        {"id": "exports", "path": str(tmp_path / "missing"), "roles": ["exports"]}]}})
    share = rd.recordings_free_share(config, None, logs.append)
    assert share is not None and 0 < share <= 1 and str(tmp_path) in logs[-1]
    gone = AppConfig.model_validate({"media_storage": {"locations": [
        {"id": "media", "path": str(tmp_path / "missing"), "roles": ["recordings"]}]}})
    logs.clear()
    assert rd.recordings_free_share(gone, None, logs.append) is None
    assert any("cannot be read" in line for line in logs) and "newest first" in logs[-1]


def test_which_build_made_todays_incidents():
    at = datetime(2026, 12, 22, 14, 5).timestamp()
    v30 = [{"start": at, "end": at + 60}]
    assert rd.today_build(date(2026, 12, 23), v30) == "v3.1"  # the owner switched before 23 Dec
    assert rd.today_build(date(2026, 12, 21), v30).startswith("v3.0")
    assert rd.today_build(date(2026, 12, 22), v30 + [{"start": at + 600, "end": at + 600}]) == \
        "mixed (v3.1-style parts from 14:15:00, v3.0 before)"


def test_waiting_for_live_work_has_an_overall_budget(monkeypatch):
    now = [0.0]
    logs = []
    admission = rd.BriefAdmission(None, 15.0, logs.append, sleep=lambda s: now.__setitem__(0, now[0] + s),
                                  budget_share=0.10, clock=lambda: now[0])
    monkeypatch.setattr(admission, "_busy", lambda: True)  # a gate that is always busy
    for _ in range(200):
        admission()
        now[0] += 1.0  # each look then takes a second
    assert admission.waited_s <= 0.10 * now[0] + 0.5  # never more than about a tenth of the time
    assert admission.day_waited_s == admission.waited_s
    assert any("10% of the elapsed time" in line for line in logs)


def test_calibrate_only_runs_the_calibration_day_and_stops(host):
    assert rd.main(_argv(host, "--calibrate-only")) == 0
    (results,) = (host["out"] / "results").iterdir()
    calibration = json.loads((results / "calibration.json").read_text())
    frames = calibration["stored_sweeps"]["frames"]
    assert frames["looks_without_a_recorded_frame"] == 0 and frames["offset_max_s"] <= 0.75
    assert not (results / DAY.isoformat()).exists()  # no variants, no days
    assert "calibration only" in (host["out"] / "progress.log").read_text()


def test_a_failed_calibration_stops_the_batch_unless_told_to_continue(host, monkeypatch):
    run = {"calibrated": False, "why": "looks agree on 80%", "frames": {},
           "looks": {"agree": 8, "pairs": 10, "share": 0.8, "live_only": 1, "replay_only": 2},
           "coverage": {"live_covered": 4, "live_parts": 6, "replay_covered": 4, "replay_parts": 4,
                        "splits": [], "merges": []}}
    monkeypatch.setattr(rd, "calibrate", lambda runner, day: {
        "calibrated": False, "why": "looks agree on 80%", "stored_sweeps": run, "replayed_sweeps": run,
        "luck": {"runs": {}, "spread": {"parts": 1, "sounds": 1, "missed_labelled": 0, "shadow_only": 1}}})
    assert rd.main(_argv(host, "--skip-closeups")) == 3
    log = (host["out"] / "progress.log").read_text()
    assert "stopping: calibration failed" in log and "normal pass agrees 8/10 (0.8)" in log
    (results,) = (host["out"] / "results").iterdir()
    assert not (results / DAY.isoformat()).exists()
    assert rd.main(_argv(host, "--skip-closeups", "--continue-uncalibrated")) == 0
    tables = json.loads((results / DAY.isoformat() / "tables.json").read_text())
    assert tables["calibrated"] is False and "stages_s" in tables


def test_only_live_detail_shows_both_sides_looks_around_a_missed_part():
    settings = ShadowSettings()
    live_parts = [{"camera": "door", "opened_t": T0, "seen_t": T0 - 1, "closed_t": T0 + 20, "open_rule": "two strong",
                   "kinds": {"person": {}}}]
    live_looks = [{"camera": "door", "t": T0, "source": "live", "motion": True, "crop": False,
                   "detections": [{"label": "person", "confidence": 0.8}]}]
    replay_looks = [{"camera": "door", "t": T0 + 0.4, "source": "live", "motion": False, "crop": False, "detections": []}]
    detail = rd.only_live_detail(live_parts, [], live_looks, replay_looks, T0 + 3600, settings)
    assert len(detail) == 1 and detail[0]["live_looks"][0]["seen"] == ["person 0.80"]
    assert detail[0]["replay_looks"][0]["seen"] == [] and detail[0]["replay_looks"][0]["motion"] is False


def test_looks_are_paired_within_0_3_s_and_agree_on_strong_kinds():
    settings = ShadowSettings()

    def look(t, *kinds, camera="door"):
        return {"camera": camera, "t": T0 + t, "status": "ok",
                "detections": [{"label": k, "confidence": c, "reporting": True} for k, c in kinds]}

    live = [look(0, ("person", 0.8)), look(1, ("car", 0.9)), look(2), look(5, ("person", 0.5))]
    replay = [look(0.1, ("person", 0.7)), look(1.2, ("person", 0.6)), look(2.05, ("person", 0.3)), look(9)]
    result = rd.look_agreement(live, replay, settings, min_pairs=1)
    # pairs: 0/0.1 agree; 1/1.2 differ (car vs person); 2/2.05 both saw nothing strong (left out of the
    # pass mark); 5 and 9 found no pair within 0.3 s
    assert (result["pairs"], result["agree"], result["live_only"], result["replay_only"]) == (2, 1, 1, 1)
    assert result["share"] == 0.5 and result["overall"]["pairs"] == 3 and result["overall"]["agree"] == 2
    assert result["normal_pass_disagreements"][0]["live_saw"] == ["vehicle"]
    assert result["normal_pass_disagreements"][0]["replay_saw"] == ["person"]


def test_a_blind_replay_fails_calibration():
    settings = ShadowSettings()
    live = [{"camera": "door", "t": T0 + i, "status": "ok",
             "detections": [{"label": "person", "confidence": 0.8, "reporting": True}] if i % 10 == 0 else []}
            for i in range(600)]
    blind = [{"camera": "door", "t": T0 + i + 0.01, "status": "ok", "detections": []} for i in range(600)]
    result = rd.look_agreement(live, blind, settings)
    assert result["overall"]["share"] == 0.9  # mostly empty looks: easy to agree on
    assert result["share"] == 0.0 and result["pairs"] == 60 and result["enough_pairs"]  # the pass mark fails
    assert result["camera_warnings"]


def test_the_zoomed_pass_is_measured_apart_from_the_normal_pass():
    settings = ShadowSettings()
    live = [{"camera": "door", "t": T0, "status": "ok", "crop": True,
             "detections": [{"label": "person", "confidence": 0.8, "reporting": True, "found_by": "full"},
                            {"label": "dog", "confidence": 0.6, "reporting": True, "found_by": "crop"}]}]
    replay = [{"camera": "door", "t": T0 + 0.05, "status": "ok", "crop": True,
               "detections": [{"label": "person", "confidence": 0.7, "reporting": True, "found_by": "full"}]}]
    result = rd.look_agreement(live, replay, settings, min_pairs=1)
    assert result["normal"]["agree"] == 1 and result["zoom"] == {"pairs": 1, "agree": 0, "share": 0.0}


def test_parts_are_covered_both_ways_with_splits_and_merges():
    live = [{"camera": "door", "opened_t": T0, "closed_t": T0 + 74, "kinds": {"person": {}}},
            {"camera": "door", "opened_t": T0 + 82, "closed_t": T0 + 280, "kinds": {"person": {}}},
            {"camera": "gate", "opened_t": T0, "closed_t": T0 + 10, "kinds": {"vehicle": {}}}]
    replay = [{"camera": "door", "opened_t": T0, "closed_t": T0 + 277, "kinds": {"person": {}}},
              {"camera": "gate", "opened_t": T0, "closed_t": T0 + 10, "kinds": {"person": {}}}]  # other kind
    result = rd.part_coverage(live, replay, T0 + 3600)
    assert (result["live_covered"], result["replay_covered"]) == (2, 1)
    assert len(result["merges"]) == 1 and result["merges"][0]["of"] == 2 and not result["splits"]
    assert result["live_not_covered"][0]["camera"] == "gate"


def test_differences_within_the_luck_spread_are_marked():
    current = {"parts": 10, "sounds": 8, "missed_labelled": 2, "shadow_only": 3}
    variant = {"parts": 11, "sounds": 12, "missed_labelled": 2, "shadow_only": 3}
    marks = rd.within_luck(variant, current, {"parts": 1, "sounds": 2, "missed_labelled": 0, "shadow_only": 0})
    assert marks == {"parts": True, "sounds": False, "missed_labelled": True, "shadow_only": True}
    table = rd.render_tables({"2026-12-20": {"run": "k", "note": "n", "calibrated": True, "why": "",
                                             "luck_spread": {"parts": 1},
                                             "variants": {"current": current, "x": {**variant, "within_luck": marks}}}})
    assert "11~" in table and "luck spread" in table


def test_every_look_can_be_shifted_for_the_luck_measure():
    def run(shift):
        asked = []

        def frame_at(camera, t):
            asked.append(t)
            return t, np.zeros((360, 640, 3), np.uint8)

        sim = fr.CameraReplay("door", ShadowSettings(sweep_enabled=False), fr.ReplaySettings(),
                              [fr.Input(T0, "trigger", "x")], fr.CameraFacts(), frame_at, lambda image: [],
                              lambda: True, lambda r: None, sleep=lambda s: None, clock=lambda: 0.0, look_shift_s=shift)
        sim.run(T0 - 1, T0 + 10)
        return asked

    base, later = run(0.0), run(0.2)
    assert len(base) == len(later) == 8 and all(abs(b + 0.2 - a) < 1e-6 for a, b in zip(later, base))


def test_a_slow_projection_stops_before_anything_else_unless_allowed(host, monkeypatch):
    monkeypatch.setattr(rd, "timing", lambda runner, day, days: {"hours_per_recorded_day": 5.0,
                                                                  "projected_hours_for_all_days": 5.0})
    assert rd.main(_argv(host, "--skip-closeups", "--max-hours-per-day", "3")) == 4
    log = (host["out"] / "progress.log").read_text()
    assert "projection: 5.0 h per recorded day" in log and "stopping: 5.0 h per recorded day is over 3 h" in log
    (results,) = (host["out"] / "results").iterdir()
    assert not (results / "calibration.json").exists()  # nothing else was started
    assert rd.main(_argv(host, "--skip-closeups", "--max-hours-per-day", "3", "--allow-slow")) == 0
    assert (results / "calibration.json").exists()


def test_an_error_is_written_to_the_logs_and_the_run_can_be_resumed(host, monkeypatch):
    def broken(runner, day):
        raise RuntimeError("decoder vanished")

    monkeypatch.setattr(rd, "calibrate", broken)
    assert rd.main(_argv(host, "--skip-closeups")) == 1
    errors = (host["out"] / "errors.log").read_text()
    assert "RuntimeError: decoder vanished" in errors and "Traceback" in errors
    assert "stopped on an error: RuntimeError: decoder vanished" in (host["out"] / "progress.log").read_text()


def test_the_stability_check_tells_a_steady_second_pass_from_an_unsteady_one():
    from types import SimpleNamespace

    from survng.app.shadow_run.motion_replay import MotionSample, MotionTrack

    track = MotionTrack("door", True, [MotionSample(T0, "qualified", True, (0.4, 0.2, 0.6, 0.8), True)])
    frame = np.zeros((360, 640, 3), np.uint8)

    def runner(detect):
        return SimpleNamespace(settings=ShadowSettings(), args=SimpleNamespace(stability_moments=10),
                               frame_at=lambda camera, t: (t, frame),
                               main_frame_at=lambda camera, t: (t, np.zeros((1080, 1920, 3), np.uint8)),
                               detect=detect)

    looks = [{"camera": "door", "t": T0 + 0.5, "crop": True}]
    steady = rd.pass_stability(runner(lambda image: [{"label": "person", "confidence": 0.8}]), looks, {"door": track})
    assert steady["zoom"]["time"]["share"] == 1.0 and steady["zoom"]["jitter"]["share"] == 1.0
    assert steady["main_closeup"]["jitter"]["share"] == 1.0
    ys, xs = np.mgrid[0:360, 0:640]
    frame[:] = ((xs + 3 * ys) % 256)[..., None]  # every position looks different
    seen = {}

    def fussy(image):  # sees a person only in exactly the region it saw first
        first = seen.setdefault("first", (image.shape[:2], int(image[0, 0, 0])))
        return [{"label": "person", "confidence": 0.8}] if (image.shape[:2], int(image[0, 0, 0])) == first else []

    unsteady = rd.pass_stability(runner(fussy), looks, {"door": track})
    assert unsteady["zoom"]["jitter"]["share"] < 0.5


def test_the_clock_offset_between_live_and_recorded_frames_is_measured():
    from types import SimpleNamespace

    slip = 0.3  # the recorded frame showing what live saw at t is stamped t + 0.3

    def frame_at(camera, t):
        image = np.zeros((360, 640, 3), np.uint8)
        image[0, 0, 0] = int(round((t - T0) * 10)) % 256  # tenths of a second
        return t, image

    def detect(image):  # a person walking right, 0.05 of the width per tenth of a second
        x = 0.05 * int(image[0, 0, 0]) * 640
        return [{"label": "person", "confidence": 0.9, "box": {"x1": x, "y1": 36, "x2": x + 64, "y2": 300}}]

    runner = SimpleNamespace(settings=ShadowSettings(), frame_at=frame_at, detect=detect)
    live = []
    for i in range(5):
        t = T0 + 1 + i
        x1 = 0.05 * round((t + slip - T0) * 10)
        live.append({"camera": "gate", "t": t, "status": "ok",
                     "detections": [{"label": "person", "confidence": 0.9, "box": [x1, 0.1, x1 + 0.1, 300 / 360],
                                     "found_by": "full", "reporting": True}]})
    result = rd.clock_offset(runner, live, samples=5)
    assert result["overall"]["n"] == 5 and result["overall"]["median_s"] == pytest.approx(0.3)
    assert result["per_camera"]["gate"]["median_s"] == pytest.approx(0.3)


def test_an_old_or_empty_timing_is_measured_again_never_taken_as_under_the_limit(host, monkeypatch):
    out = host["out"]
    out.mkdir(parents=True, exist_ok=True)
    # The previous build stored a timing without hours per recorded day, outside any run.
    (out / "state.json").write_text(json.dumps({"timing": {"projected_hours_for_all_days": 64.9}}))
    calls = []

    def measured(hours):
        def timing(runner, day, days):
            calls.append(hours)
            return {"hours_per_recorded_day": hours, "projected_hours_for_all_days": hours}
        return timing

    monkeypatch.setattr(rd, "timing", measured(0.0))  # unknown
    assert rd.main(_argv(host, "--skip-closeups")) == 4
    assert calls == [0.0] and "could not be measured" in (out / "progress.log").read_text()
    monkeypatch.setattr(rd, "timing", measured(1.5))
    assert rd.main(_argv(host, "--skip-closeups")) == 0
    assert calls == [0.0, 1.5]  # measured again: the empty one was not kept as a result
    assert rd.main(_argv(host, "--skip-closeups", "--motion-workers", "3")) == 0
    assert calls == [0.0, 1.5, 1.5]  # another worker count is measured again
    assert "projection: 1.5 h per recorded day" in (out / "progress.log").read_text()


def test_the_costly_variants_run_only_around_brief_visits_unless_asked(host, monkeypatch):
    monkeypatch.setattr(rd, "BRIEF_CASES", (("door", "2026-12-20 12:00:30", "Door test visit"),))
    assert rd.main(_argv(host, "--skip-closeups")) == 0
    (results,) = (host["out"] / "results").iterdir()
    tables = json.loads((results / DAY.isoformat() / "tables.json").read_text())
    assert "brief visits only" in tables["cases_note"] and "followups_1_2_4" not in tables["variants"]
    (row,) = tables["cases"]
    assert row["brief_visits_only"] and set(rd.CASE_VARIANTS) <= set(row)
    log = (host["out"] / "progress.log").read_text()
    assert "calibration written and packed" in log and "detections reused" in log  # the day reused calibration's
    assert "finishing about" in log
    assert (results / "calibration.txt").read_text().startswith("Calibration 2026-12-20")
    assert rd.main(_argv(host, "--skip-closeups", "--full-variants")) == 0
    full = [p for p in (host["out"] / "results").iterdir() if p != results]
    (full_results,) = full  # a different run: other variants
    assert set(json.loads((full_results / DAY.isoformat() / "tables.json").read_text())["variants"]) == \
        {v.name for v in rd.VARIANTS}


def test_a_long_variant_saves_its_detections_every_half_hour(tmp_path):
    from types import SimpleNamespace

    saved = []
    runner = SimpleNamespace(cache_saved={"door": -1e9}, save_cache=lambda camera: saved.append(camera))
    rd.Runner.checkpoint(runner, "door")
    assert saved == ["door"]  # more than 30 minutes since the last save
    runner.cache_saved["door"] = __import__("time").monotonic()
    rd.Runner.checkpoint(runner, "door")
    assert saved == ["door"]


def test_timing_twice_in_one_out_dir_reports_the_same_motion_cost(host):
    assert rd.main(_argv(host, "--skip-closeups", "--motion-workers", "1")) == 0
    assert rd.main(_argv(host, "--skip-closeups", "--motion-workers", "2")) == 0  # measured again: hour cached
    state = json.loads((host["out"] / "state.json").read_text())
    (run,) = state["runs"].values()
    motion = [t["motion_s_per_recorded_hour"] for t in run["timing"].values()]
    assert len(motion) == 2 and motion[0] > 0 and motion[0] == motion[1]


def _agreement(overall, **cameras):
    """look_agreement's shape from (agree, pairs) per camera."""
    def measure(pair):
        return {"agree": pair[0], "pairs": pair[1], "share": round(pair[0] / pair[1], 3) if pair[1] else None}
    return ({**measure(overall), "min_pairs": 50, "per_camera": {c: {"normal": measure(p)} for c, p in cameras.items()}},
            {"overall": measure(overall), "per_camera": {c: measure(p) for c, p in cameras.items()}})


def test_the_pass_mark_is_the_replays_own_agreement_less_three_points_per_camera():
    _, itself = _agreement((186, 200), gate=(93, 100), new=(93, 100), idle=(0, 0))
    good, _ = _agreement((180, 200), gate=(90, 100), new=(90, 100), idle=(0, 0))
    assert rd.judge(good, itself) == (True, "")  # exactly 3 points below; a camera that saw nothing is not judged
    gate_low, _ = _agreement((184, 200), gate=(85, 100), new=(99, 100))
    ok, why = rd.judge(gate_low, itself)
    assert not ok and "gate's normal pass agrees on 85.0%" in why and "new" not in why  # overall alone would pass
    few, _ = _agreement((140, 149), gate=(94, 100), new=(46, 49))
    ok, why = rd.judge(few, itself)
    assert not ok and "new's normal pass: too few to judge, 49 pairs" in why


def test_calibration_uses_chosen_hours_and_each_other_cameras_busiest():
    from types import SimpleNamespace

    def look(camera, hour, minute):
        return {"camera": camera, "t": datetime(2026, 12, 20, hour, minute).timestamp(), "status": "ok",
                "detections": [{"label": "person", "confidence": 0.9, "found_by": "full"}]}
    args = SimpleNamespace(window=None, calibration_hours="12:00-15:00,17:00-18:00", gate_camera="gate",
                           min_calibration_pairs=5)
    looks = [look("gate", 12, m) for m in range(10)] + [look("gate", 3, m) for m in range(30)] \
        + [look("new", 13, m) for m in range(10)] + [look("new", 9, m) for m in range(20)]
    at = lambda h: datetime(2026, 12, 20, h).timestamp()  # noqa: E731
    windows = rd.calibration_windows(DAY, args, looks, ShadowSettings())
    assert windows == [(at(9), at(10)), (at(12), at(15)), (at(17), at(18))]
    args.window = "12:00-13:00"
    assert rd.calibration_windows(DAY, args, looks, ShadowSettings()) == [(at(12), at(13))]


@pytest.mark.parametrize("late, walking, result", [(8.0, True, "holds"), (0.0, True, "fails"), (8.0, False, "not shown")])
def test_a_correction_is_checked_against_live_looks(monkeypatch, tmp_path, late, walking, result):
    """The recorder's labels were ``late`` s late; the correction takes 8 s off either way (a real clock
    jump looks the same in the index, and then the correction is what is wrong)."""
    from types import SimpleNamespace

    from survng.app.shadow_run.segment_times import Episode

    def picture(true_t):
        frame = np.zeros((90, 160, 3), np.uint8)
        x = int((true_t - T0) * 20 % 600) if walking else 60  # crosses the view, once every 30 s
        frame[20:70, min(x, 160):min(x + 30, 160)] = 255
        return frame

    def detect(frame):
        return _bright_person(frame)

    def look(t):
        (found,) = detect(picture(t))
        b = found["box"]
        return {"type": "look", "camera": "gate", "t": t, "status": "ok", "detections": [
            {"label": "person", "confidence": 0.9, "found_by": "full",
             "box": [b["x1"] / 160, b["y1"] / 90, b["x2"] / 160, b["y2"] / 90]}]}
    monkeypatch.setattr(rd, "read_store", lambda path, day: [look(T0 + 303 + 30 * i) for i in range(6)])
    (tmp_path / "shadow").touch()
    runner = SimpleNamespace(
        settings=ShadowSettings(), shadow_path=tmp_path / "shadow", detect=detect, main_frame_at=None, main_frames=None,
        frames=SimpleNamespace(correction_at=lambda camera, t: 8.0),
        frame_at=lambda camera, t: (t, picture(t + 8.0 - late)))  # corrected time t was labelled t + 8
    (proof,) = rd.prove_corrections(runner, [Episode("gate", "live", "a" * 32, T0 + 100, T0 + 900, 8.0, 9.0)])
    assert proof["result"] == result
    if result == "holds":
        assert abs(proof["after_median_s"]) <= 0.2 and proof["before_median_s"] == pytest.approx(8.0, abs=0.2)
    if result == "fails":
        assert abs(proof["before_median_s"]) <= 0.2 and proof["after_median_s"] == pytest.approx(-8.0, abs=0.2)


def test_a_failed_check_stops_before_anything_long(host, monkeypatch):
    proof = {"camera": "gate", "stream": "live", "from": T0, "result": "fails", "looks_matched": 5, "looks_tried": 6,
             "before_median_s": 0.1, "after_median_s": -8.0}
    monkeypatch.setattr(rd, "prove_corrections", lambda runner, episodes: [proof])
    assert rd.main(_argv(host, "--skip-closeups")) == 5
    log = (host["out"] / "progress.log").read_text()
    assert "do not match the live looks" in log and "timing:" not in log and "calibration on" not in log


def test_detections_away_from_corrected_times_are_reused(tmp_path):
    from types import SimpleNamespace

    raw = [{"path": f"/r/{i}", "start_epoch": T0 + 10 * i, "end_epoch": T0 + 10 * i + 10} for i in range(30)]
    moved = [dict(r, start_epoch=r["start_epoch"] - 4, end_epoch=r["end_epoch"] - 4, label_correction_s=4.0)
             if 10 <= i < 15 else r for i, r in enumerate(raw)]
    config = AppConfig.model_validate({"cameras": []})
    runner = SimpleNamespace(
        cameras=["gate"], out=tmp_path, config=config, settings=ShadowSettings(), args=SimpleNamespace(main_width=1920),
        replay=fr.ReplaySettings(), log=lambda text: None, cache_files={}, cache_saved={}, main_frames=SimpleNamespace(
            _rows=lambda *a, **k: []),
        frames=SimpleNamespace(widths={}, _rows=lambda camera, a, b, corrected=True: raw if not corrected else moved))
    key = rd.detections_key(config, runner.settings.floor_confidence, raw, [None, 1920])
    old = {("gate", T0 + t, "full"): [{"t": t}] for t in (5.0, 94.0, 120.0, 151.0, 200.0)}
    rd.save_detections(tmp_path / "detections-cache" / f"gate-{DAY.isoformat()}-{key}.jsonl.gz", old)
    caches = rd.Runner.day_caches(runner, DAY, T0, T0 + 300)
    assert {k[1] - T0 for k in caches["gate"]} == {5.0, 94.0, 200.0}  # 96..150 s moved, and a little around it


def _late_labels(host):
    """The door's recording as the recorder would have labelled it four hours into a 9 s delivery delay."""
    from tests.test_shadow_run_segment_times import HOUR, _recorded

    rows, truth = _recorded(lambda t: 9.0 if t >= HOUR else 0.0, hours=5, seconds=60.0, t0=T0 - 4 * HOUR)
    at = min(range(len(rows)), key=lambda i: abs(truth[i] - T0))
    with closing(sqlite3.connect(host["index"])) as conn:
        (real,) = conn.execute("select path from recordings where camera_id='door'").fetchone()
        conn.execute("alter table recordings add column modified_at real")
        conn.execute("delete from recordings where camera_id='door'")
        for i, row in enumerate(rows):
            path = host["index"].parent / row["path"].rsplit("/", 1)[1]
            if i == at:
                path.write_bytes(open(real, "rb").read())
            moved = T0 - truth[at]
            conn.execute("insert into recordings values (?,?,?,?,?,?,?)", (
                str(path), "door", "live", row["start_epoch"] + moved, row["duration_seconds"],
                row["end_epoch"] + moved, row["modified_at"] + moved))
        conn.commit()


@pytest.mark.parametrize("correct", [True, False])
def test_a_day_with_late_labels_calibrates_only_when_they_are_corrected(host, monkeypatch, correct):
    _late_labels(host)
    if not correct:
        monkeypatch.setattr(fr.segment_times, "corrections", lambda *a, **k: ({}, []))
    before = _digests(host["data"])
    code = rd.main(_argv(host, "--calibrate-only", "--min-calibration-pairs", "3"))
    assert _digests(host["data"]) == before
    log = (host["out"] / "progress.log").read_text()
    (results,) = (host["out"] / "results").iterdir()
    calibration = json.loads((results / "calibration.json").read_text())
    if correct:
        assert code == 0 and calibration["calibrated"], calibration["why"]
        assert "recording labels corrected: door live" in log and "check against live, door live" in log
        (proof,) = json.loads((results / "label-corrections.json").read_text())
        assert proof["result"] != "fails" and proof["looks_matched"] >= 1
        assert abs(proof["after_median_s"]) <= 0.5 and proof["before_median_s"] > 7
    else:
        assert code == 3 and not calibration["calibrated"] and "corrected: none" in log
