"""Shadow run plumbing: planner, store, report, runtime adapter, snapshot, flag."""

from __future__ import annotations

import itertools
import json
import sqlite3
import threading
import time
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from survng.app.config import AppConfig, CameraConfig
from survng.app.local_observability import build_runtime_status
from survng.app.onvif_inspector import ONVIF_INSPECTOR
from survng.app.shadow_run import replay as replay_cli
from survng.app.shadow_run.engine import ShadowEngine
from survng.app.shadow_run.model import Detection, Look
from survng.app.shadow_run.report import build_report, compare, read_real_incidents, render_markdown, summary, write_report
from survng.app.shadow_run.runtime import ShadowRuntime, frame_light
from survng.app.shadow_run.schedule import LIVE, RING, LookPlanner
from survng.app.shadow_run.settings import ShadowSettings
from survng.app.shadow_run.store import ShadowStore

NOON = datetime(2026, 12, 18, 12, 0, 0).timestamp()
PERSON = (0.4, 0.2, 0.5, 0.8)


def _walking(t, box=PERSON, speed=0.1, span=0.4):
    """A person pacing left and right (activity, not presence)."""
    phase = (t * speed) % (2 * span)
    dx = phase if phase <= span else 2 * span - phase
    return (box[0] + dx, box[1], box[2] + dx, box[3])


# ---------------------------------------------------------------- planner
def test_trigger_buys_ring_and_live_looks():
    planner = LookPlanner(ShadowSettings())
    assert planner.on_trigger("door", 100.0, window_active=False, stretch_open=False, cpu=False) == 8
    plans = planner.pending["door"]
    assert [(p.kind, p.target_t) for p in plans] == [
        (RING, 98.0), (RING, 99.0), (LIVE, 100.0), (LIVE, 100.5), (LIVE, 101.0), (LIVE, 103.0), (LIVE, 105.0), (LIVE, 108.0),
    ]
    assert [p.target_t for p in planner.due("door", 100.0, stretch_opened_t=None, cpu=False)] == [98.0, 99.0, 100.0]


def test_trigger_gets_a_full_window_even_with_a_start_up_look_queued():
    planner = LookPlanner(ShadowSettings())
    planner.startup_look("door", 99.0)
    assert planner.on_trigger("door", 100.0, window_active=False, stretch_open=False, cpu=False) == 8


def test_later_trigger_extends_with_spaced_looks_and_open_stretch_absorbs():
    planner = LookPlanner(ShadowSettings())
    planner.on_trigger("door", 100.0, window_active=False, stretch_open=False, cpu=False)
    planner.due("door", 105.0, stretch_opened_t=None, cpu=False)
    added = planner.on_trigger("door", 105.0, window_active=True, stretch_open=False, cpu=False)
    targets = sorted(p.target_t for p in planner.pending["door"])
    assert added == 2 and targets == [108.0, 110.0, 113.0]  # 108 was already planned
    assert planner.on_trigger("door", 106.0, window_active=True, stretch_open=False, cpu=False) == 0
    assert planner.on_trigger("door", 102.0, window_active=True, stretch_open=True, cpu=False) == 0


def test_cpu_fallback_limits_window_and_watch():
    planner = LookPlanner(ShadowSettings())
    assert planner.on_trigger("door", 100.0, window_active=False, stretch_open=False, cpu=True) == 5
    watch = LookPlanner(ShadowSettings())
    looks = [t for t in range(0, 40) if watch.due("door", float(t), stretch_opened_t=0.0, cpu=True)]
    assert looks[:3] == [0, 4, 8]


def test_open_stretch_is_watched_every_second_then_every_two():
    planner = LookPlanner(ShadowSettings())
    times = [t / 2 for t in range(0, 80)]
    looks = [t for t in times if planner.due("door", t, stretch_opened_t=0.0, cpu=False)]
    early = [t for t in looks if t < 20]
    late = [t for t in looks if 22 <= t < 40]
    assert len(early) == 20
    assert all(b - a == 2.0 for a, b in zip(late, late[1:]))


# ---------------------------------------------------------------- ring
def test_the_shadow_run_keeps_its_own_ring_of_live_frames(tmp_path):
    # SurvNG no longer keeps live history for tracking, so the looks before a
    # trigger come from the shadow run's own small ring.
    manager = _manager(tmp_path, _Detector([]))
    capture = manager.workers["door"].capture
    capture.image = np.zeros((720, 1280, 3), dtype=np.uint8)
    runtime = ShadowRuntime(manager, ShadowSettings(ring_fps=2.0, ring_seconds=2.0))
    for i in range(8):
        runtime._sample_ring(100.0 + i * 0.5)
    ring = runtime._rings["door"]
    assert len(ring) == 5  # 2 s at 2 fps, plus one
    assert all(image.shape[1] == 640 for _t, image, _seq, _token in ring)
    stream = runtime._stream_token("door", capture)
    t, image, seq = runtime._ring_frame_near("door", ring[1][0] + 0.1, stream)
    assert (t, seq) == (ring[1][0], ring[1][2])
    assert runtime._ring_frame_near("door", ring[-1][0] + 5, stream) is None
    assert runtime._ring_frame_near("door", ring[1][0], "another-capture") is None
    runtime._sample_ring(100.2 + 7 * 0.5)  # too soon after the last sample: nothing new
    assert len(ring) == 5 and ring[-1][2] == 8

# --------------------------------------------------------- store/report
def _run_day(engine: ShadowEngine) -> None:
    seq = itertools.count(1)
    engine.trigger("door", NOON)
    for t in (NOON - 2, NOON - 1):
        engine.look(Look(camera="door", t=t, seq=next(seq), source="ring"))
    t = NOON
    while t < NOON + 30:
        engine.look(Look(camera="door", t=t, seq=next(seq), detections=(Detection("person", 0.8, _walking(t), "Porch"),)))
        t += 1
    while engine.stretch_open("door") is not None:
        engine.look(Look(camera="door", t=t, seq=next(seq)))
        t += 2
    engine.tick(t + 120)


def test_store_records_and_daily_report_side_by_side(tmp_path):
    store = ShadowStore(tmp_path)
    engine = ShadowEngine()
    _run_day(engine)
    store.write(engine.drain())
    store.open_gap("garage", NOON - 600, "camera feed stalled", end_t=NOON - 300)
    real = [("real-1", "door", NOON + 1, NOON + 40), ("real-2", "garage", NOON + 3000, NOON + 3060)]
    report = write_report(store, date(2026, 12, 18), ShadowSettings(), tmp_path / "reports",
                          real_reader=lambda s, e: real, camera_facts={"sub_stream": {"door": "640x360"},
                                                                       "zoned_without_proven_alignment": 1})
    assert report["triggers"]["total"] == 1
    assert report["looks"]["ring"] == 2 and report["looks"]["run"] > 30
    assert report["stretches"]["opened"] == 1 and report["incidents"]["opened"] == 1
    assert report["would_be_sounds"]["total"] == 1
    assert report["would_be_ai_calls"] == 1
    assert report["comparison"]["real_incidents"] == 2
    assert report["comparison"]["real_incidents_missed_by_shadow"] == 1
    assert report["comparison"]["shadow_stretches_with_real_incident"] == 1
    assert report["could_not_look"][0]["reason"] == "camera feed stalled"
    assert report["settings"]["close_quiet_s"] == 30.0
    assert isinstance(report["ledger"], dict)
    markdown = (tmp_path / "reports" / "2026-12-18.md").read_text()
    assert "Fast-look recall" in markdown and "Thresholds in force" in markdown
    assert json.loads((tmp_path / "reports" / "2026-12-18.json").read_text())["day"] == "2026-12-18"
    digest = summary(report)
    assert digest["stretches"] == 1 and digest["real_incidents_missed"] == 1


def test_report_without_main_database_says_so(tmp_path):
    store = ShadowStore(tmp_path)
    report = build_report(store, date(2026, 12, 18), ShadowSettings())
    assert report["comparison"] == {"available": False}
    assert "could not be read" in render_markdown(report)


def test_store_interrupts_open_rows_at_start(tmp_path):
    store = ShadowStore(tmp_path)
    engine = ShadowEngine()
    engine.look(Look(camera="door", t=NOON, seq=1, detections=(Detection("person", 0.8, PERSON),)))
    engine.look(Look(camera="door", t=NOON + 1, seq=2, detections=(Detection("person", 0.8, (0.55, 0.2, 0.65, 0.8)),)))
    store.write(engine.drain())
    assert store.interrupt_open(NOON + 5) == 1
    row = store.rows("select closed_t, end_reason from shadow_stretches")[0]
    assert row["end_reason"] == "interrupted" and row["closed_t"] == NOON + 5
    store.save_state("engine", engine.export_state())
    again = ShadowStore(tmp_path)
    assert again.load_state("engine")["cameras"]["door"]["spots"]["spots"]


def test_recall_comparison_both_ways():
    rows = [{"camera": "door", "opened_t": 100.0, "closed_t": 150.0},
            {"camera": "yard", "opened_t": 500.0, "closed_t": 520.0}]
    result = compare([("a", "door", 140.0, 200.0), ("b", "drive", 100.0, 110.0)], rows, 10.0)
    assert result["real_incidents_with_shadow_stretch"] == 1
    assert result["real_incidents_missed_by_shadow"] == 1
    assert result["shadow_stretches_without_real_incident"] == 1


def test_real_incidents_are_read_read_only(tmp_path):
    path = tmp_path / "events.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(
            "create table scene_incidents (id text primary key, revision integer, start_epoch real, end_epoch real, "
            "state text, historical integer);"
            "create table scene_episodes (id text primary key, incident_id text, camera_id text, start_epoch real, "
            "end_epoch real, last_activity_epoch real, coverage_json text, boundary_locked integer);"
            "insert into scene_incidents values ('i1', 0, 100, 160, 'closed', 0), ('i2', 0, 120, 130, 'closed', 1);"
            "insert into scene_episodes values ('e1', 'i1', 'door', 100, 160, 160, '{}', 0),"
            "('e2', 'i2', 'door', 120, 130, 130, '{}', 0);"
        )
    conn.close()
    assert read_real_incidents(path, 0, 1000) == [("i1", "door", 100.0, 160.0)]
    assert read_real_incidents(tmp_path / "missing.db", 0, 1000) is None


def test_replay_cli_reads_a_store_day_and_reruns_with_other_thresholds(tmp_path, capsys):
    store = ShadowStore(tmp_path)
    engine = ShadowEngine()
    _run_day(engine)
    store.write(engine.drain())
    assert replay_cli.main(["--store", str(store.path), "--day", "2026-12-18"]) == 0
    baseline = json.loads(capsys.readouterr().out)
    assert baseline["stretches"] == 1 and baseline["would_be_sounds"] == 1
    out = tmp_path / "day.jsonl"
    assert replay_cli.main(["--store", str(store.path), "--day", "2026-12-18", "--export", str(out)]) == 0
    capsys.readouterr()
    assert replay_cli.main([str(out), "--set", "strong_confidence=0.9", "--set", "floor_confidence=0.85"]) == 0
    assert json.loads(capsys.readouterr().out)["stretches"] == 0


# ---------------------------------------------------------------- runtime
class _Capture:
    def __init__(self) -> None:
        self.sequence = 0
        self.base = time.time()
        self.image = np.full((360, 640, 3), (20, 120, 200), dtype=np.uint8)

    def latest(self, source):
        self.sequence += 1
        # Frames half a second apart, as a 2 fps sub-stream would give.
        return SimpleNamespace(image=self.image, captured_at_epoch=self.base + 0.5 * self.sequence,
                               sequence=self.sequence)

    def status(self):
        return {"live_frame_monotonic": time.monotonic(), "live_running": True,
                "stream_dimensions": {"live": {"width": 640, "height": 360}}}


class _Detector:
    def __init__(self, objects) -> None:
        self.objects = objects
        self.calls = 0

    def detect_enrichment(self, frame, confidence_threshold=None):
        self.calls += 1
        return list(self.objects)

    def cached_object_status(self):
        return {"loaded_device": "GPU"}

    def isolation_status(self):
        return {"fallback_active": False}


def _manager(tmp_path, detector):
    camera = CameraConfig(id="door", name="Door", stream_url="rtsp://example.invalid/main")
    worker = SimpleNamespace(camera=camera, capture=_Capture(), tracking_frames=None, motion_analysis=None,
                             _effective_spatial_alignment={"reliable": True})
    return SimpleNamespace(database_dir=tmp_path, workers={"door": worker}, detector=detector,
                           camera_fleet=SimpleNamespace(camera_enabled=lambda camera: True),
                           state_events=None, events=None)


def _drain(runtime, rounds=40, ahead=0.0):
    for _ in range(rounds):
        runtime._submit(time.time() + ahead)
        for _camera, (_job, future) in list(runtime._inflight.items()):
            future.result(timeout=5)
        runtime._collect()
        if not runtime._inflight and not any(runtime._queued.values()):
            break


class _WalkingDetector(_Detector):
    """The same person on every call, 60 px further along each time (walking)."""

    def detect_enrichment(self, frame, confidence_threshold=None):
        step = 60 * self.calls
        self.calls += 1
        return [{**item, "box": {**item["box"], "x1": item["box"]["x1"] + step, "x2": item["box"]["x2"] + step}}
                for item in self.objects]


def test_runtime_turns_an_onvif_trigger_into_looks_and_a_stretch(tmp_path):
    person = {"label": "person", "confidence": 0.9, "box": {"x1": 50, "y1": 60, "x2": 120, "y2": 300}}
    runtime = ShadowRuntime(_manager(tmp_path, _WalkingDetector([person])))
    runtime.start()
    runtime._stop.set()  # drive the steps by hand
    runtime._thread.join(timeout=5)
    runtime._thread = None
    try:
        ONVIF_INSPECTOR.record(camera_id="door", topic="tns1:RuleEngine/CellMotionDetector/Motion",
                               normalized_topic="tns1:ruleengine/cellmotiondetector/motion", active=True)
        runtime._poll_triggers()
        assert runtime.engine.counters["triggers"] == 1
        _drain(runtime, ahead=2.0)
        stretch = runtime.engine.stretch_open("door")
        assert stretch is not None and "person" in stretch.kinds
        looks = [r for r in runtime.engine.records if r["type"] == "look"]
        assert looks and all(r["light"] == "colour" for r in looks)
        assert looks[0]["detections"][0]["box"] == pytest.approx([50 / 640, 60 / 360, 120 / 640, 300 / 360], abs=1e-4)
        runtime._flush()
        assert runtime.status()["ledger"]["look"]["count"] >= 2
    finally:
        runtime._executor.shutdown(wait=True)
        runtime._executor = None


def test_runtime_sheds_a_look_not_admitted_within_the_budget(tmp_path):
    deferred = {"status": "inference_deferred", "error": "deferred for device capacity"}
    detector = _Detector([deferred])
    runtime = ShadowRuntime(_manager(tmp_path, detector), ShadowSettings(admission_budget_s=1.5))
    runtime._executor = __import__("concurrent.futures").futures.ThreadPoolExecutor(max_workers=1)
    try:
        runtime.planner.startup_look("door", time.time())
        _drain(runtime)
        assert runtime.engine.counters["looks_shed"] == 1
        assert detector.calls >= 2  # retried while shed, then gave up
        assert runtime.ledger.totals()["look"]["shed"] == 1
    finally:
        runtime._executor.shutdown(wait=True)


def test_shadow_look_never_queues_while_incident_or_optional_work_waits(tmp_path):
    person = {"label": "person", "confidence": 0.9, "box": {"x1": 1, "y1": 1, "x2": 50, "y2": 90}}
    detector = _Detector([person])
    detector.workload_status = lambda: {"security_waiting": 1, "optional_object_queue": {"waiting": 0}}
    runtime = ShadowRuntime(_manager(tmp_path, detector), ShadowSettings(admission_budget_s=1.0))
    objects, status = runtime._detect(np.zeros((10, 10, 3), dtype=np.uint8), time.monotonic() + 1.0)
    assert (objects, status, detector.calls) == ([], "shed", 0)
    detector.workload_status = lambda: {"security_waiting": 0, "optional_object_queue": {"waiting": 0}}
    objects, status = runtime._detect(np.zeros((10, 10, 3), dtype=np.uint8), time.monotonic() + 1.0)
    assert status == "ok" and detector.calls == 1


def test_records_survive_a_failed_store_write(tmp_path):
    runtime = ShadowRuntime(_manager(tmp_path, _Detector([])))
    runtime.engine.trigger("door", NOON)
    real_write = runtime.store.write
    runtime.store.write = Mock(side_effect=sqlite3.OperationalError("locked"))
    with pytest.raises(sqlite3.OperationalError):
        runtime._flush()
    runtime.store.write = real_write
    runtime._flush()
    assert runtime.store.rows("select count(*) n from shadow_triggers")[0]["n"] == 1


def test_report_shows_unrecorded_movement_and_reappeared_departures(tmp_path):
    store = ShadowStore(tmp_path)
    store.write([
        {"type": "window", "camera": "yard", "t": NOON, "outcome": "movement_unrecorded"},
        {"type": "window", "camera": "yard", "t": NOON + 5, "outcome": "movement_unrecorded"},
        {"type": "window", "camera": "yard", "t": NOON + 9, "outcome": "nothing"},
        {"type": "spot", "camera": "drive", "t": NOON, "event": "departed", "fact": "gone", "spot": {}},
        {"type": "spot", "camera": "drive", "t": NOON + 60, "event": "reappeared", "spot": {}},
    ])
    report = build_report(store, date(2026, 12, 18), ShadowSettings())
    assert report["movement"]["unrecorded"] == 2 and report["movement"]["unrecorded_by_camera"] == {"yard": 2}
    assert report["looks"]["empty_windows"] == 1
    assert report["departures_reappeared"] == 1
    assert summary(report)["movement_unrecorded"] == 2 and summary(report)["departures_reappeared"] == 1
    assert "not counted in that share" in render_markdown(report)


def test_lost_broker_events_and_inspector_gaps_are_counted(tmp_path):
    from survng.app.state_events import StateEventBroker

    broker = StateEventBroker(subscriber_queue_size=8)
    manager = _manager(tmp_path, _Detector([]))
    manager.state_events = broker
    runtime = ShadowRuntime(manager)
    runtime.start()
    try:
        runtime._stop.set()  # stop the loop; drive the drain thread by hand below
        runtime._thread.join(timeout=5)
        runtime._state_thread.join(timeout=5)
        runtime._stop.clear()
        subscriber = runtime._state_queue
        for i in range(20):  # more than the subscriber queue holds: the broker drops the oldest
            broker.publish("motion", {"camera_id": "door", "timestamp": NOON + i, "source": "visual_backup"})
        drain = threading.Thread(target=runtime._drain_state_events, args=(broker, subscriber))
        drain.start()
        time.sleep(0.3)
        broker.publish("motion", {"camera_id": "door", "timestamp": NOON + 30, "source": "visual_backup"})
        time.sleep(0.3)
        runtime._stop.set()
        drain.join(timeout=3)
        assert runtime.ledger.totals()["trigger_lost"]["count"] == 12
        runtime._poll_triggers()
        assert runtime.engine.counters["triggers"] == 9  # every event the broker still held
        cursor = runtime._inspector_cursor
        for _ in range(1003):  # more notices than the inspector keeps
            ONVIF_INSPECTOR.record(camera_id="elsewhere", topic="t/Motion", normalized_topic="t/motion", active=True)
        runtime._poll_triggers()
        assert runtime.ledger.totals()["trigger_lost"]["count"] >= 12 + 3
        assert runtime._inspector_cursor > cursor
    finally:
        runtime._thread = None
        runtime._executor.shutdown(wait=True)


def test_a_failed_gap_close_keeps_engine_and_store_in_step(tmp_path):
    manager = _manager(tmp_path, _Detector([]))
    runtime = ShadowRuntime(manager)
    stale = time.monotonic() - 60
    manager.workers["door"].capture.status = lambda: {"live_frame_monotonic": stale, "live_running": True}
    runtime._health(NOON)
    manager.workers["door"].capture.status = lambda: {"live_frame_monotonic": time.monotonic(), "live_running": True}
    real_close = runtime.store.close_gap
    runtime.store.close_gap = Mock(side_effect=sqlite3.OperationalError("locked"))
    runtime._health(NOON + 30)
    cam = runtime.engine.camera("door")
    assert cam.gap_since is None and cam.gap_total == 30  # the engine's clock moves on
    assert "door" not in runtime._gaps and runtime._gap_retries
    runtime.store.close_gap = real_close
    runtime._retry_gap_writes()
    row = runtime.store.rows("select end_t from shadow_gaps")[0]
    assert row["end_t"] == NOON + 30 and not runtime._gap_retries


def test_a_replaced_capture_restarts_the_sequence_baseline(tmp_path):
    manager = _manager(tmp_path, _Detector([]))
    runtime = ShadowRuntime(manager)
    worker = manager.workers["door"]
    first = runtime._stream_token("door", worker.capture)
    assert runtime._stream_token("door", worker.capture) == first
    worker.capture = _Capture()  # a replacement capture service; its sequence restarts at 1
    second = runtime._stream_token("door", worker.capture)
    assert second != first
    runtime.engine.look(Look(camera="door", t=NOON, seq=500, stream=first))
    assert runtime.engine.look(Look(camera="door", t=NOON + 1, seq=1, stream=second)) == "counted"


def test_today_digest_says_when_it_was_built_and_refreshes_after_a_change(tmp_path):
    runtime = ShadowRuntime(_manager(tmp_path, _Detector([])))
    runtime._refresh_today()
    built = runtime.status()["today"]["built_at"]
    assert datetime.fromisoformat(built).tzinfo is not None
    assert not runtime._today_due(31.0)  # nothing changed: no rebuild before 10 minutes
    assert runtime._today_due(600.0)
    runtime.engine.trigger("door", time.time())  # something it counts changed
    assert not runtime._today_due(10.0)  # but not on every loop
    assert runtime._today_due(31.0)
    runtime._refresh_today()
    assert runtime.status()["today"]["triggers"] == 1
    assert not runtime._today_due(31.0)


def test_weak_only_kinds_ignored_inside_open_stretches_are_counted_for_the_report(tmp_path):
    runtime = ShadowRuntime(_manager(tmp_path, _Detector([])))
    runtime.engine.counters["looks_weak_ignored"] += 7
    runtime._flush()
    runtime.engine.counters["looks_weak_ignored"] += 2
    runtime._flush()
    assert runtime.ledger.totals()["weak_ignored"]["count"] == 9
    report = build_report(runtime.store, date.today(), ShadowSettings())
    assert report["ledger"]["weak_ignored"]["count"] == 9
    assert summary(report)["weak_ignored"] == 9
    assert "weak-only kind was ignored inside an open stretch: 9" in render_markdown(report)
    runtime.engine.counters["weak_open_refused"] += 3
    runtime._flush()
    report = build_report(runtime.store, date.today(), ShadowSettings())
    assert summary(report)["weak_open_refused"] == 3
    assert "weak opening was refused at a place that never had a strong detection: 3" in render_markdown(report)


def test_kinds_ignored_as_not_moving_are_counted_for_the_report_and_snapshot(tmp_path):
    runtime = ShadowRuntime(_manager(tmp_path, _Detector([])))
    runtime.engine.counters["looks_still_ignored"] += 5
    runtime._flush()
    runtime.engine.counters["looks_still_ignored"] += 4
    runtime._flush()
    assert runtime.ledger.totals()["still_ignored"]["count"] == 9
    report = build_report(runtime.store, date.today(), ShadowSettings())
    assert summary(report)["still_ignored"] == 9
    assert "present kind was ignored because it did not move: 9" in render_markdown(report)
    service = Mock()
    service.status.return_value = {"running": True, "ledger": {"still_ignored": {"count": 9}},
                                   "today": {"still_ignored": 9}}
    config = AppConfig.model_validate({"shadow_run": {"enabled": True}})
    status = build_runtime_status(config, SimpleNamespace(shadow_run=service), instance_id="one",
                                  uptime_seconds=1.0, stopping=False)["shadow_run"]
    assert status["ledger"]["still_ignored"]["count"] == 9 and status["today"]["still_ignored"] == 9


def test_clear_person_openings_are_counted_for_the_report_and_snapshot(tmp_path):
    runtime = ShadowRuntime(_manager(tmp_path, _Detector([])))
    runtime.engine.counters["clear_person_opened"] += 2
    runtime._flush()
    runtime.engine.counters["clear_person_opened"] += 1
    runtime._flush()
    assert runtime.ledger.totals()["clear_person"]["count"] == 3
    report = build_report(runtime.store, date.today(), ShadowSettings())
    assert summary(report)["clear_person_openings"] == 3
    assert "clearly seen, large person that had not moved yet: 3" in render_markdown(report)
    service = Mock()
    service.status.return_value = {"running": True, "ledger": {"clear_person": {"count": 3}},
                                   "today": {"clear_person_openings": 3}}
    config = AppConfig.model_validate({"shadow_run": {"enabled": True}})
    status = build_runtime_status(config, SimpleNamespace(shadow_run=service), instance_id="one",
                                  uptime_seconds=1.0, stopping=False)["shadow_run"]
    assert status["ledger"]["clear_person"]["count"] == 3 and status["today"]["clear_person_openings"] == 3


class _SequenceDetector(_Detector):
    """Returns the next answer on each call (the last one repeats)."""

    def __init__(self, answers):
        super().__init__([])
        self.answers = list(answers)

    def detect_enrichment(self, frame, confidence_threshold=None):
        self.calls += 1
        return list(self.answers.pop(0) if len(self.answers) > 1 else self.answers[0])


def _sweep_runtime(tmp_path, detector, change=True):
    manager = _manager(tmp_path, detector)
    worker = manager.workers["door"]
    worker.capture.frame_ready = lambda source: True
    worker.motion_runtime = SimpleNamespace(scene_change_since=lambda epoch: change)
    runtime = ShadowRuntime(manager)
    runtime._executor = __import__("concurrent.futures").futures.ThreadPoolExecutor(max_workers=1)
    return runtime


def _step(runtime, mono, ahead=0.0):
    runtime._plan_sweeps(time.time(), mono)
    for _ in range(20):
        runtime._submit(time.time() + ahead)
        for _camera, (_job, future) in list(runtime._inflight.items()):
            future.result(timeout=5)
        runtime._collect()
        if not runtime._inflight and not any(runtime._queued.values()):
            break


def test_a_camera_without_triggers_finds_a_night_cat_by_sweeping(tmp_path):
    faint = {"label": "cat", "confidence": 0.3, "box": {"x1": 300, "y1": 200, "x2": 360, "y2": 260}}
    def strong(x):  # the cat walks 40 px (two thirds of its height) between looks
        return {"label": "cat", "confidence": 0.8, "box": {"x1": x, "y1": 200, "x2": x + 60, "y2": 260}}
    runtime = _sweep_runtime(tmp_path, _SequenceDetector([[faint]] + [[strong(300 + 40 * i)] for i in range(6)]))
    try:
        _step(runtime, 0.0)  # the first sweep sees a faint cat: it starts a look window
        assert runtime.engine.counters["triggers"] == 1
        _step(runtime, 0.5, ahead=1.2)  # the window's first looks see it clearly
        stretch = runtime.engine.stretch_open("door")
        assert stretch is not None and "animal" in stretch.kinds and stretch.trigger_source == "sweep"
        triggers = [r for r in runtime.engine.records if r["type"] == "trigger"]
        assert [r["source"] for r in triggers] == ["sweep"]
        assert runtime.ledger.totals()["sweep"]["count"] == 1 and runtime.ledger.totals()["sweep_window"]["count"] == 1
        # While the stretch is open, sweeps are skipped (its watch looks cover it).
        runtime._plan_sweeps(time.time(), 500.0)
        assert not any(plan.reason == "sweep" for plan in runtime._queued.get("door", []))
        runtime._flush()
        report = build_report(runtime.store, date.today(), ShadowSettings())
        assert report["sweep"]["looks"] == 1 and report["sweep"]["windows"] == 1 and report["sweep"]["stretches"] == 1
        assert summary(report)["sweep_stretches"] == 1
    finally:
        runtime._executor.shutdown(wait=True)


def test_a_camera_with_nothing_in_view_sweeps_but_opens_nothing(tmp_path):
    runtime = _sweep_runtime(tmp_path, _Detector([]))
    try:
        for mono in (0.0, 10.0, 20.0, 30.0):
            _step(runtime, mono)
        assert runtime.ledger.totals()["sweep"]["count"] == 4
        assert runtime.engine.counters["triggers"] == 0 and runtime.engine.stretch_open("door") is None
        assert "sweep_window" not in runtime.ledger.totals()
    finally:
        runtime._executor.shutdown(wait=True)


def test_the_sweep_cadence_follows_the_change_signal(tmp_path):
    for change, expected in ((True, [0.0, 10.0, 20.0, 30.0]), (False, [0.0, 120.0])):
        runtime = _sweep_runtime(tmp_path / str(change), _Detector([]), change=change)
        due = []
        for mono in [i * 5.0 for i in range(26)]:  # 0..125 s
            if runtime._sweep_due("door", runtime.manager.workers["door"], mono):
                due.append(mono)
                runtime._last_sweep["door"] = (time.time(), mono)
        assert due[:len(expected)] == expected if change else due == expected
        runtime._executor.shutdown(wait=True)


def test_sweeps_skip_a_camera_in_a_gap_switched_off_or_without_a_fresh_frame(tmp_path):
    runtime = _sweep_runtime(tmp_path, _Detector([]))
    try:
        worker = runtime.manager.workers["door"]
        runtime._gaps["door"] = (1, "camera feed stalled")
        runtime._plan_sweeps(time.time(), 0.0)
        assert not runtime._queued.get("door")
        runtime._gaps.clear()
        worker.capture.frame_ready = lambda source: False
        runtime._plan_sweeps(time.time(), 0.0)
        assert not runtime._queued.get("door")
        worker.capture.frame_ready = lambda source: True
        runtime.manager.camera_fleet = SimpleNamespace(camera_enabled=lambda camera: False)
        runtime._plan_sweeps(time.time(), 0.0)
        assert not runtime._queued.get("door")
        runtime.manager.camera_fleet = SimpleNamespace(camera_enabled=lambda camera: True)
        runtime._plan_sweeps(time.time(), 0.0)
        assert [plan.reason for plan in runtime._queued["door"]] == ["sweep"]
    finally:
        runtime._executor.shutdown(wait=True)


def test_untrusted_geometry_on_a_zoned_camera_is_flagged_not_zoned(tmp_path):
    camera = CameraConfig(
        id="door", name="Door", stream_url="rtsp://example.invalid/main",
        zones=[{"name": "Porch", "behavior": "incident",
                "points": [{"x": 0, "y": 0}, {"x": 1, "y": 0}, {"x": 1, "y": 0.5}, {"x": 0, "y": 0.5}]}],
    )
    runtime = ShadowRuntime(_manager(tmp_path, _Detector([])))
    policy = runtime._policy("door", camera)
    box = {"label": "person", "confidence": 0.9, "box": {"x1": 10, "y1": 10, "x2": 50, "y2": 100}}
    trusted = runtime._zoned([box], 640, 360, policy, True, 0, 0, 640, 360)[0]
    assert trusted.zone == "Porch" and trusted.reporting and trusted.zone_checked
    outside = dict(box, box={"x1": 10, "y1": 250, "x2": 50, "y2": 350})
    assert not runtime._zoned([outside], 640, 360, policy, True, 0, 0, 640, 360)[0].reporting
    untrusted = runtime._zoned([box], 640, 360, policy, False, 0, 0, 640, 360)[0]
    assert not untrusted.zone_checked and untrusted.zone is None


def test_frame_light_tells_colour_from_infrared():
    assert frame_light(np.full((90, 160, 3), (10, 90, 200), dtype=np.uint8)) == "colour"
    assert frame_light(np.full((90, 160, 3), 128, dtype=np.uint8)) == "infrared"


def test_stale_live_feed_opens_and_closes_a_could_not_look_gap(tmp_path):
    manager = _manager(tmp_path, _Detector([]))
    runtime = ShadowRuntime(manager)
    stale = time.monotonic() - 60
    manager.workers["door"].capture.status = lambda: {"live_frame_monotonic": stale, "live_running": True}
    runtime._health(NOON)
    assert runtime._gaps["door"][1] == "camera feed stalled"
    manager.workers["door"].capture.status = lambda: {"live_frame_monotonic": time.monotonic(), "live_running": True}
    runtime._health(NOON + 30)
    assert "door" not in runtime._gaps
    row = runtime.store.rows("select start_t, end_t, reason from shadow_gaps")[0]
    assert (row["start_t"], row["end_t"]) == (NOON, NOON + 30)


def test_start_records_a_restart_gap_and_one_look_per_camera(tmp_path):
    manager = _manager(tmp_path, _Detector([]))
    first = ShadowRuntime(manager)
    first.store.write([])  # stamps last_ledger_t
    runtime = ShadowRuntime(manager)
    runtime.start()
    try:
        gaps = runtime.store.rows("select reason, end_t from shadow_gaps")
        assert gaps and gaps[0]["reason"] == "SurvNG restarting" and gaps[0]["end_t"] is not None
        deadline = time.monotonic() + 5
        while "look" not in runtime.ledger.totals() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert runtime.ledger.totals()["look"]["count"] >= 1  # the start-up look ran
    finally:
        runtime.stop()


# ---------------------------------------------------------- snapshot/flag
def test_shadow_run_is_off_by_default_and_the_snapshot_says_only_that():
    config = AppConfig()
    assert config.shadow_run.enabled is False
    manager = SimpleNamespace(shadow_run=None)
    status = build_runtime_status(config, manager, instance_id="one", uptime_seconds=1.0, stopping=False)
    assert status["shadow_run"] == {"enabled": False, "running": False}


def test_shadow_run_snapshot_is_allowlisted():
    secret = "rtsp://user:pass@camera.invalid/stream"
    service = Mock()
    service.status.return_value = {
        "running": True, "device": "gpu", "cameras": 3, "open_stretches": 1, "open_incidents": 1, "open_gaps": 0,
        "ledger": {"look": {"count": 5, "seconds": 0.2, "shed": 1, "failed": 0, "url": secret},
                   "unknown_stage": {"count": 1}},
        "today": {"day": "2026-12-18", "triggers": 4, "stretches": 2, "movement_share": 0.5, "real_incidents": None,
                  "note": secret, "built_at": "2026-12-18T10:00:00+00:00"},
        "last_report": {"day": "2026-12-17", "built_at": secret},
        "last_report_day": secret, "last_error": "OperationalError", "stream": secret,
    }
    config = AppConfig.model_validate({"shadow_run": {"enabled": True}})
    status = build_runtime_status(config, SimpleNamespace(shadow_run=service), instance_id="one",
                                  uptime_seconds=1.0, stopping=False)["shadow_run"]
    assert status["enabled"] and status["running"] and status["device"] == "gpu"
    assert status["ledger"] == {"look": {"count": 5, "seconds": 0.2, "shed": 1, "failed": 0}}
    assert status["today"]["triggers"] == 4 and status["today"]["real_incidents"] is None
    assert status["today"]["built_at"] == "2026-12-18T10:00:00+00:00"
    assert status["last_report"]["built_at"] is None
    assert status["last_report_day"] is None and status["last_error"] == "OperationalError"
    assert secret not in json.dumps(status)


def test_shadow_run_config_rejects_unknown_keys_and_takes_threshold_overrides():
    with pytest.raises(ValueError):
        AppConfig.model_validate({"shadow_run": {"enabled": True, "send_alerts": True}})
    config = AppConfig.model_validate({"shadow_run": {"thresholds": {"close_quiet_s": 45, "spots_max": 12}}})
    settings = ShadowSettings.from_record(config.shadow_run.thresholds)
    assert settings.close_quiet_s == 45.0 and settings.spots_max == 12 and isinstance(settings.spots_max, int)


def test_manager_starts_nothing_when_the_flag_is_off():
    from survng.app.manager import AppManager

    fake = SimpleNamespace(config=AppConfig(), shadow_run=None)
    AppManager._start_shadow_run(fake)
    assert fake.shadow_run is None


def test_each_cameras_recording_mode_reaches_the_report_and_the_snapshot(tmp_path):
    manager = _manager(tmp_path, _Detector([]))
    worker = manager.workers["door"]
    worker.camera = SimpleNamespace(id="door", zones=[], record=True, recording_fragmented=True, record_sub=True)
    runtime = ShadowRuntime(manager)
    facts = runtime.camera_facts()
    assert facts["recording"]["door"] == {"main_recorded": True, "main_fragmented": True, "sub_recorded": True}
    facts["sub_stream"] = {"door": "896x672"}
    facts["recording"]["gate"] = {"main_recorded": True, "main_fragmented": "yes", "sub_recorded": None}  # junk
    report = build_report(runtime.store, date.today(), ShadowSettings(), camera_facts=facts)
    markdown = render_markdown(report)
    assert "- door: sub-stream 896x672 · main recorded fragmented · sub-stream recorded" in markdown
    assert "- gate: main recording unknown · sub-stream recording unknown" in markdown
    digest = summary(report)
    assert digest["recording"]["door"]["main_fragmented"] is True
    assert digest["recording"]["gate"] == {"main_recorded": True, "main_fragmented": None, "sub_recorded": None}
    # The snapshot allowlists it: booleans only, camera ids as identifiers.
    service = Mock()
    service.status.return_value = {"running": True, "today": {**digest, "recording": {
        **digest["recording"], "bad id!": {"main_fragmented": True}, "side": {"main_fragmented": 1, "sub_recorded": "x"}}}}
    config = AppConfig.model_validate({"shadow_run": {"enabled": True}})
    status = build_runtime_status(config, SimpleNamespace(shadow_run=service), instance_id="one",
                                  uptime_seconds=1.0, stopping=False)["shadow_run"]
    recording = status["today"]["recording"]
    assert recording["door"] == {"main_recorded": True, "main_fragmented": True, "sub_recorded": True}
    assert recording["side"] == {"main_recorded": None, "main_fragmented": None, "sub_recorded": None}
    assert "bad id!" not in recording
    # The live digest (built during the day) carries it too.
    runtime._refresh_today()
    assert runtime.status()["today"]["recording"]["door"]["main_fragmented"] is True


def test_same_camera_rejoins_are_counted_for_the_report_and_snapshot(tmp_path):
    runtime = ShadowRuntime(_manager(tmp_path, _Detector([])))
    runtime.engine.counters["same_camera_rejoins"] += 2
    runtime._flush()
    runtime.engine.counters["same_camera_rejoins"] += 1
    runtime._flush()
    assert runtime.ledger.totals()["same_camera_rejoin"]["count"] == 3
    report = build_report(runtime.store, date.today(), ShadowSettings())
    assert summary(report)["same_camera_rejoins"] == 3
    assert "rejoined their camera's previous incident (the subject out of view briefly): 3" in render_markdown(report)
    service = Mock()
    service.status.return_value = {"running": True, "ledger": {"same_camera_rejoin": {"count": 3}},
                                   "today": {"same_camera_rejoins": 3}}
    config = AppConfig.model_validate({"shadow_run": {"enabled": True}})
    status = build_runtime_status(config, SimpleNamespace(shadow_run=service), instance_id="one",
                                  uptime_seconds=1.0, stopping=False)["shadow_run"]
    assert status["ledger"]["same_camera_rejoin"]["count"] == 3 and status["today"]["same_camera_rejoins"] == 3


def test_replay_prints_incidents_with_the_rejoin_on_and_off(tmp_path, capsys):
    from survng.app.shadow_run.model import Detection

    store = ShadowStore(tmp_path)
    engine = ShadowEngine()
    seq = itertools.count(1)
    t = NOON
    engine.trigger("door", t)
    for phase, (start, end, step) in enumerate(((0, 20, 1), (20, 55, 2), (55, 65, 1))):
        t = NOON + start
        while t < NOON + end:
            dets = () if phase == 1 else (Detection("person", 0.8, _walking(t), "Porch"),)
            engine.look(Look(camera="door", t=t, seq=next(seq), detections=dets))
            t += step
    engine.tick(NOON + 200)
    store.write(engine.drain())
    assert replay_cli.main(["--store", str(store.path), "--day", "2026-12-18", "--incidents"]) == 0
    on = capsys.readouterr().out
    assert "2 part(s)" in on and "(joined: door rejoin)" in on
    on_summary = json.loads(on[on.index("{"):])
    assert on_summary["incidents"] == 1 and on_summary["parts_per_incident"] == 2.0 and on_summary["same_camera_rejoins"] == 1
    assert replay_cli.main(["--store", str(store.path), "--day", "2026-12-18", "--incidents",
                            "--set", "same_camera_rejoin_s=0"]) == 0
    off = capsys.readouterr().out
    off_summary = json.loads(off[off.index("{"):])
    assert off_summary["incidents"] == 2 and off_summary["same_camera_rejoins"] == 0


def test_detections_from_the_crop_pass_are_marked_as_found_by_it(tmp_path):
    person = {"label": "person", "confidence": 0.8, "box": {"x1": 10, "y1": 10, "x2": 60, "y2": 150}}
    detector = _SequenceDetector([[], [person]])  # nothing on the whole frame, a person in the crop
    manager = _manager(tmp_path, detector)
    worker = manager.workers["door"]
    result = SimpleNamespace(features={"motion_regions": [[0.4, 0.2, 0.6, 0.8]]})
    worker.motion_analysis = SimpleNamespace(qualification_results_since=lambda since: [(time.time(), result)])
    runtime = ShadowRuntime(manager)
    from survng.app.shadow_run.runtime import _Job
    from survng.app.shadow_run.schedule import PlannedLook

    image = np.zeros((360, 640, 3), dtype=np.uint8)
    now = time.time()
    job = _Job(PlannedLook(now, now, "door", "live"), image, now, 1, "s", "live", time.monotonic() + 5, False)
    look, crop_hit = runtime._run_look(worker, job)
    assert look.crop and crop_hit
    assert [d.found_by for d in look.detections] == ["crop"]
    assert look.to_record()["detections"][0]["found_by"] == "crop"


def test_crop_unbacked_detections_are_counted_for_the_report_and_snapshot(tmp_path):
    runtime = ShadowRuntime(_manager(tmp_path, _Detector([])))
    runtime.engine.counters["crop_unbacked"] += 4
    runtime._flush()
    runtime.engine.counters["crop_unbacked"] += 3
    runtime._flush()
    assert runtime.ledger.totals()["crop_unbacked"]["count"] == 7
    report = build_report(runtime.store, date.today(), ShadowSettings())
    assert summary(report)["crop_unbacked"] == 7
    assert "only the zoomed (crop) pass saw, with no normal pass to back them up, ignored: 7" in render_markdown(report)
    service = Mock()
    service.status.return_value = {"running": True, "ledger": {"crop_unbacked": {"count": 7}}, "today": {"crop_unbacked": 7}}
    config = AppConfig.model_validate({"shadow_run": {"enabled": True}})
    status = build_runtime_status(config, SimpleNamespace(shadow_run=service), instance_id="one",
                                  uptime_seconds=1.0, stopping=False)["shadow_run"]
    assert status["ledger"]["crop_unbacked"]["count"] == 7 and status["today"]["crop_unbacked"] == 7
