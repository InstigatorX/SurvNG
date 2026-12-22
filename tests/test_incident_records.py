"""Incident records: built from the shadow run's output, the owner's marks, retention, the review API."""

from __future__ import annotations

import importlib.util
import sys
import threading
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from survng.app.config import AppConfig
from survng.app.incident_records import routes as record_routes
from survng.app.incident_records.keep import keep_spans
from survng.app.incident_records.project import stretch_flags
from survng.app.incident_records.routes import IncidentRecordsRouteDependencies, create_incident_records_router
from survng.app.incident_records.service import IncidentRecords
from survng.app.incident_records.settings import RecordSettings
from survng.app.security import required_api_scope
from survng.app.shadow_run.engine import ShadowEngine
from survng.app.shadow_run.model import Look
from survng.app.shadow_run.replay import replay_into_store
from survng.app.shadow_run.settings import ShadowSettings
from survng.app.shadow_run.store import ShadowStore

DAY = date(2026, 12, 18)


def _fixture():
    path = Path(__file__).parent / "fixtures" / "shadow_run_day.py"
    spec = importlib.util.spec_from_file_location("shadow_run_day", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["shadow_run_day"] = module
    spec.loader.exec_module(module)
    return module


FIXTURE = _fixture()


def _feed(engine, record):
    """One recorded input into an engine, as the replay does."""
    kind, t = record.get("type"), float(record.get("t") or 0.0)
    if kind == "look":
        engine.look(Look.from_record(record))
    elif kind == "trigger":
        engine.trigger(str(record["camera"]), t, str(record.get("source") or ""))
    elif kind == "tick":
        engine.tick(t)
    elif kind == "gap":
        engine.gap(str(record["camera"]), t, record.get("end"), str(record.get("reason") or ""))


@pytest.fixture(scope="module")
def seeded(tmp_path_factory):
    """The fixture day replayed once into a shadow store (read-only for the tests that share it)."""
    directory = tmp_path_factory.mktemp("shadow")
    return replay_into_store(FIXTURE.inputs(DAY), directory, ShadowSettings(), synthetic_pictures=True)


def _day(tmp_path, shadow=None):
    """Records of the fixture day in their own file under ``tmp_path``."""
    if shadow is None:
        shadow = replay_into_store(FIXTURE.inputs(DAY), tmp_path, ShadowSettings(), synthetic_pictures=True)
    records = IncidentRecords(tmp_path, shadow_settings=ShadowSettings())
    records.rebuild(shadow)
    return shadow, records


def _table(records, table, order):
    return [dict(row) for row in records.store.rows(f"select * from {table} order by {order}")]


# ------------------------------------------------------------- projection
def test_records_are_built_from_the_shadow_runs_output(tmp_path, seeded):
    _shadow, records = _day(tmp_path, seeded)
    incidents = {row["id"]: row for row in _table(records, "record_incidents", "start_t")}
    roots = [row for row in incidents.values() if row["follow_on_of"] is None and not row["movement"]]
    assert len(roots) == 3
    # The garden afternoon: one first incident and two follow-ons pointing at it.
    garden = next(row for row in roots if "back_yard" in row["cameras_json"])
    follow = [row for row in incidents.values() if row["follow_on_of"] == garden["id"]]
    assert len(follow) == 2 and all(row["id"].startswith(garden["id"] + "~") for row in follow)
    # The delivery: two cameras, its would-be sounds numbered 1..n.
    delivery = next(row for row in roots if "front_door" in row["cameras_json"])
    sounds = records.store.rows("select n from record_sounds where incident_id=? order by n", (delivery["id"],))
    assert [row["n"] for row in sounds] == list(range(1, delivery["last_sound_n"] + 1)) and sounds
    # Something moved, nothing recognised: a Movement record of its own.
    assert sum(row["movement"] for row in incidents.values()) == 1
    # Pictures keep their role and order, with that frame's detections.
    pictures = records.store.rows("select role, n, detections_json from record_pictures where incident_id=? "
                                  "order by stretch_id, n", (delivery["id"],))
    assert pictures[0]["role"] == "before" and pictures[0]["n"] == 1
    assert {"first", "last", "after"} <= {row["role"] for row in pictures}
    # The could-not-look gap, from the shadow run's camera health.
    assert [(g["camera"], g["reason"]) for g in _table(records, "record_gaps", "start_t")] == [("garage", "camera feed stalled")]


def test_a_rebuild_gives_the_same_records_as_the_updates_after_each_write(tmp_path):
    settings = ShadowSettings()
    live_dir, rebuilt_dir = tmp_path / "live", tmp_path / "rebuilt"
    live_dir.mkdir()
    rebuilt_dir.mkdir()
    # Live: the engine's records written batch by batch, records updated after each write.
    shadow = ShadowStore(live_dir)
    records = IncidentRecords(live_dir, shadow_settings=settings)
    records.rebuild(shadow)  # the runtime's first flush rebuilds (empty here)
    engine = ShadowEngine(settings)
    batch_t = None
    for record in FIXTURE.inputs(DAY):
        _feed(engine, record)
        t = float(record.get("t") or 0)
        if batch_t is None or t - batch_t >= 30:
            batch = engine.drain()
            shadow.write(batch)
            records.sync_batch(shadow, batch, t)
            batch_t = t
    batch = engine.drain()
    shadow.write(batch)
    records.sync_batch(shadow, batch, 1e10)
    # Rebuilt: the same shadow rows, projected once.
    again = IncidentRecords(rebuilt_dir, shadow_settings=settings)
    again.rebuild(shadow)
    for table, order in (("record_incidents", "id"), ("record_stretches", "id"), ("record_sounds", "incident_id, n"),
                         ("record_keep_spans", "incident_id, camera, start_t")):
        drop = {"revision", "updated_t"}
        assert [{k: v for k, v in row.items() if k not in drop} for row in _table(records, table, order)] == \
            [{k: v for k, v in row.items() if k not in drop} for row in _table(again, table, order)], table


# ------------------------------------------------------------------ marks
def test_marks_survive_a_rebuild_after_the_shadow_store_pruned_the_day(tmp_path, seeded):
    shadow, records = _day(tmp_path)
    roots = [row["id"] for row in records.store.rows(
        "select id from record_incidents where follow_on_of is null and movement=0 order by start_t")]
    done, kept = roots[0], roots[1]
    records.store.set_mark(done, "done")
    records.store.set_mark(kept, "keep")
    links = [row["kept_path"] for row in records.store.rows(
        "select kept_path from record_pictures p join record_incidents i on i.id=p.incident_id "
        "where i.id=? or i.follow_on_of=?", (kept, kept))]
    assert links and all(link and Path(link).is_file() for link in links)
    # The shadow store prunes the day and its pictures; SurvNG restarts (rebuild).
    shadow.prune(1e12)
    shadow.prune_pictures(1e12, 0)
    restarted = IncidentRecords(tmp_path, shadow_settings=ShadowSettings())
    restarted.rebuild(shadow)
    marks = {row["id"]: row["mark"] for row in restarted.store.rows("select id, mark from record_incidents")}
    assert marks[done] == "done" and marks[kept] == "keep"
    assert len(marks) == len(_table(records, "record_incidents", "id"))  # nothing deleted
    assert all(Path(link).is_file() for link in links)  # the Kept pictures stay
    assert restarted.store.rows("select count(*) n from record_keep_spans where incident_id=?", (kept,))[0]["n"] > 0
    # And a later sync of the same incident never overwrites the mark.
    restarted.rebuild(seeded)  # the same day, still held elsewhere: projected again

    assert restarted.store.rows("select mark from record_incidents where id=?", (kept,))[0]["mark"] == "keep"


def test_a_mark_covers_the_follow_ons_present_and_future(tmp_path, seeded):
    _shadow, records = _day(tmp_path, seeded)
    follow = records.store.rows("select id, follow_on_of from record_incidents where follow_on_of is not null")[0]
    result = records.store.set_mark(follow["id"], "keep")  # marked from a follow-on: stored on the first
    assert result["id"] == follow["follow_on_of"]
    assert records.store.rows("select mark from record_incidents where id=?", (follow["id"],))[0]["mark"] == ""
    # A future follow-on of that incident is covered through follow_on_of.
    records.store.upsert([{"incidents": [{"id": follow["follow_on_of"] + "~later", "follow_on_of": follow["follow_on_of"],
                                          "movement": False, "start_t": 2e9, "end_t": None, "state": "open",
                                          "cameras": [], "kinds": ["person"], "cover_picture_id": None,
                                          "last_sound_n": 0, "presses": 0}],
                           "stretches": [], "pictures": [], "sounds": [], "keep_spans": []}])
    records.prune(3e9)  # far in the future: only Kept ones (and their follow-ons) stay
    left = {row["id"] for row in records.store.rows("select id from record_incidents")}
    assert follow["follow_on_of"] + "~later" in left and follow["follow_on_of"] in left


def test_done_to_here_marks_every_older_unmarked_incident_done(tmp_path, seeded):
    _shadow, records = _day(tmp_path, seeded)
    roots = records.store.rows("select id, start_t from record_incidents where follow_on_of is null and movement=0 "
                               "order by start_t")
    records.store.set_mark(roots[0]["id"], "keep")
    changed = records.store.done_to(roots[2]["start_t"])
    marks = [row["mark"] for row in records.store.rows(
        "select mark from record_incidents where follow_on_of is null and movement=0 order by start_t")]
    assert changed == 1 and marks == ["keep", "done", ""]  # Keep is never turned into Done
    assert records.store.state("done_to_t") == roots[2]["start_t"]


# --------------------------------------------------------------- retention
def test_unmarked_and_done_records_go_with_the_shadow_day_and_kept_ones_stay_until_unkept(tmp_path, seeded):
    _shadow, records = _day(tmp_path, seeded)
    roots = [row["id"] for row in records.store.rows(
        "select id from record_incidents where follow_on_of is null and movement=0 order by start_t")]
    records.store.set_mark(roots[0], "done")
    records.store.set_mark(roots[1], "keep")
    links = [row[0] for row in records.store.rows("select kept_path from record_pictures where kept_path is not null")]
    assert links
    now = datetime(2026, 12, 18, 12).timestamp() + 31 * 86400  # 31 days later: past store_keep_days (30)
    records.prune(now)
    left = {row["id"]: row["mark"] for row in records.store.rows("select id, mark from record_incidents where follow_on_of is null")}
    assert left == {roots[1]: "keep"}
    assert records.store.rows("select count(*) n from record_gaps")[0]["n"] == 0
    assert all(Path(link).is_file() for link in links)
    records.store.set_mark(roots[1], "")  # un-kept: now it follows the same rule
    records.prune(now)
    assert records.store.rows("select count(*) n from record_incidents")[0]["n"] == 0
    assert not any(Path(link).exists() for link in links)  # the Kept picture links go with their record


def test_retention_is_a_named_setting(tmp_path, seeded):
    shadow = seeded
    records = IncidentRecords(tmp_path, RecordSettings(keep_days=40), shadow_settings=ShadowSettings())
    records.rebuild(shadow)
    records.prune(datetime(2026, 12, 18, 12).timestamp() + 35 * 86400)
    assert records.store.rows("select count(*) n from record_incidents")[0]["n"] > 0  # 35 < 40 days
    assert IncidentRecords(tmp_path / "x", shadow_settings=ShadowSettings(store_keep_days=7)).keep_days() == 7


# ---------------------------------------------------------- flags and spans
def test_flags_from_what_the_shadow_run_recorded():
    settings = RecordSettings()
    base = {"closed_t": 10.0, "end_reason": "quiet", "paused_looks": 0, "zone_not_checked": False}
    assert stretch_flags(base, {"max_width": 1280}, settings) == []
    assert stretch_flags(dict(base, end_reason="interrupted"), {}, settings) == ["interrupted"]
    assert stretch_flags(dict(base, paused_looks=3), {}, settings) == ["partly_watched"]
    assert stretch_flags(dict(base, closed_t=None), {}, settings) == ["still_going"]
    assert stretch_flags(dict(base, end_reason="bound"), {}, settings) == ["still_going"]
    assert stretch_flags(dict(base, zone_not_checked=True), {}, settings) == ["zone_not_checked"]
    assert stretch_flags(base, {"waking": True}, settings) == ["camera_waking"]
    assert stretch_flags(base, {"max_width": 480}, settings) == ["low_detail"]
    assert stretch_flags(base, {"max_width": 480}, RecordSettings(low_detail_width=320)) == []


def test_camera_waking_and_low_detail_are_read_from_the_shadow_store(tmp_path):
    shadow = ShadowStore(tmp_path)
    t0 = 1_800_000_000.0
    shadow.open_gap("door", t0 - 300, "camera feed stalled", end_t=t0 - 30)  # ended 30 s before the open
    engine = ShadowEngine()
    for i, offset in enumerate((0.0, 0.5, 1.0)):
        x = 0.1 + 0.12 * i
        from survng.app.shadow_run.model import Detection

        engine.look(Look(camera="door", t=t0 + offset, seq=i + 1, width=480, height=270,
                         detections=(Detection("person", 0.9, (x, 0.2, x + 0.1, 0.7), "Porch"),)))
    shadow.write(engine.drain())
    records = IncidentRecords(tmp_path, shadow_settings=ShadowSettings())
    records.rebuild(shadow)
    flags = records.store.rows("select flags_json from record_stretches")[0]["flags_json"]
    assert "camera_waking" in flags and "low_detail" in flags and "still_going" in flags


def test_keep_spans_first_ten_minutes_and_thirty_seconds_around_each_change():
    stretches = [
        {"camera": "drive", "opened_t": 100.0, "last_presence_t": 900.0, "kinds": {
            "vehicle": {"confirmed_t": 100.0, "last_presence_t": 900.0},
            "person": {"confirmed_t": 800.0, "last_presence_t": 850.0},  # came at 800, went at 850
        }},
        {"camera": "door", "opened_t": 150.0, "last_presence_t": 200.0, "kinds": {"person": {"confirmed_t": 150.0}}},
    ]
    spans = keep_spans(stretches, RecordSettings())
    assert {(s["camera"], s["start_t"], s["end_t"]) for s in spans} == {
        ("drive", 100.0, 700.0), ("drive", 770.0, 880.0), ("door", 150.0, 750.0),
    }
    assert "person came" in next(s["why"] for s in spans if s["start_t"] == 770.0)


# ------------------------------------------------------------------ routes
class _Shadow:
    def __init__(self, records, picture_dir):
        self.records = records
        self.picture_dir = picture_dir


def _client(tmp_path, records, *, enabled=True, running=True, picture_dir=None):
    config = AppConfig.model_validate({
        "shadow_run": {"enabled": True}, "incident_records": {"enabled": enabled},
        "cameras": [{"id": "driveway", "name": "Driveway", "stream_url": "rtsp://example.invalid/a"},
                    {"id": "front_door", "name": "Front door", "stream_url": "rtsp://example.invalid/b"}],
    })
    picture_dir = picture_dir or tmp_path / "shadow-run-pictures"
    manager = SimpleNamespace(shadow_run=_Shadow(records, picture_dir) if running else None)
    app = FastAPI()
    app.include_router(create_incident_records_router(IncidentRecordsRouteDependencies(
        get_config=lambda: config, get_manager=lambda: manager, manager_lock=threading.RLock())))
    return TestClient(app)


def test_routes_are_404_while_off_503_while_not_running_and_admin_only(tmp_path, seeded):
    _shadow, records = _day(tmp_path, seeded)
    off = _client(tmp_path, records, enabled=False)
    for route in ("/api/incident-records/list", "/api/incident-records/incidents/x", "/api/incident-records/pictures/1"):
        assert off.get(route).status_code == 404
    assert off.post("/api/incident-records/done-to-here", json={"t": 1}).status_code == 404
    assert _client(tmp_path, records, running=False).get("/api/incident-records/list").status_code == 503
    for method, path in (("GET", "/api/incident-records/list"), ("POST", "/api/incident-records/incidents/x/mark")):
        assert required_api_scope(method, path) == "admin"


def test_the_list_folds_follow_ons_shows_thin_rows_and_hides_movement_by_default(tmp_path, seeded):
    _shadow, records = _day(tmp_path, seeded)
    client = _client(tmp_path, records)
    body = client.get("/api/incident-records/list", params={"time_zone": "UTC"}).json()
    types = [row["type"] for row in body["rows"]]
    assert types.count("incident") == 3 and "gap" in types
    assert not any(row.get("movement") for row in body["rows"])
    garden = next(row for row in body["rows"] if row["type"] == "incident" and row["follow_ons"])
    assert garden["follow_ons"] == 2 and garden["same_kinds_since"] is not None
    assert garden["end_t"] > garden["start_t"] + 3000  # folded: to the last follow-on's end
    delivery = next(row for row in body["rows"] if row["type"] == "incident" and len(row["cameras"]) == 2)
    assert [c["name"] for c in delivery["cameras"]] == ["Driveway", "Front door"]
    # The cover's stored size and detections, for the page's box overlay.
    assert delivery["cover"]["id"] == delivery["cover_picture_id"] and delivery["cover"]["width"] > 0
    assert delivery["cover"]["detections"] and "box" in delivery["cover"]["detections"][0]
    assert body["not_done"] == 3
    with_movement = client.get("/api/incident-records/list", params={"movement": "true"}).json()
    assert sum(1 for row in with_movement["rows"] if row.get("movement")) == 1
    paged = client.get("/api/incident-records/list", params={"limit": 2}).json()
    assert len(paged["rows"]) == 2 and paged["next_before"] == paged["rows"][-1]["t"]


def test_days_follow_the_configured_time_zone(tmp_path, monkeypatch):
    # 23:30 on 18 Dec in New York is 04:30 on 19 Dec in UTC.
    zone = ZoneInfo("America/New_York")
    late = datetime(2026, 12, 18, 23, 30, tzinfo=zone).timestamp()
    records = IncidentRecords(tmp_path, shadow_settings=ShadowSettings())
    records.store.upsert([{"incidents": [{"id": "i-late", "follow_on_of": None, "movement": False, "start_t": late,
                                          "end_t": late + 60, "state": "closed", "cameras": [], "kinds": ["person"],
                                          "cover_picture_id": None, "last_sound_n": 0, "presses": 0}],
                           "stretches": [], "pictures": [], "sounds": [], "keep_spans": []}])
    monkeypatch.setattr(record_routes.time, "time", lambda: datetime(2026, 12, 19, 0, 10, tzinfo=zone).timestamp())
    client = _client(tmp_path, records)
    local = client.get("/api/incident-records/list", params={"time_zone": "America/New_York"}).json()
    assert local["today"] == "2026-12-19" and local["rows"][0]["day"] == "2026-12-18"
    assert local["not_done_today"] == 0 and local["not_done"] == 1  # yesterday, in New York
    utc = client.get("/api/incident-records/list", params={"time_zone": "UTC"}).json()
    assert utc["rows"][0]["day"] == "2026-12-19" and utc["not_done_today"] == 1
    assert client.get("/api/incident-records/list", params={"time_zone": "Mars/Base"}).status_code == 422


def test_the_incident_page_marks_and_pictures(tmp_path, seeded):
    _shadow, records = _day(tmp_path, seeded)
    client = _client(tmp_path, records, picture_dir=seeded.path.parent / "shadow-run-pictures")
    row = next(r for r in client.get("/api/incident-records/list").json()["rows"]
               if r["type"] == "incident" and len(r["cameras"]) == 2)
    body = client.get(f"/api/incident-records/incidents/{row['id']}").json()
    assert [c["name"] for c in body["cameras"]] == ["Driveway", "Front door"]
    part = body["cameras"][0]["parts"][0]
    assert part["pictures"] and part["start_facts"] and part["fact_line"]
    assert body["sounds"][0]["n"] == 1 and body["keep_spans"] and body["keep_pins_nothing"] is True
    picture = part["pictures"][1]
    response = client.get(f"/api/incident-records/pictures/{picture['id']}")
    assert response.status_code == 200 and response.headers["content-type"] == "image/jpeg"
    assert client.post(f"/api/incident-records/incidents/{row['id']}/mark", json={"mark": "keep"}).json()["mark"] == "keep"
    assert client.get(f"/api/incident-records/incidents/{row['id']}").json()["mark"] == "keep"
    assert client.post(f"/api/incident-records/incidents/{row['id']}/mark", json={"mark": "later"}).status_code == 422
    assert client.post("/api/incident-records/incidents/nope/mark", json={"mark": "done"}).status_code == 404
    done = client.post("/api/incident-records/done-to-here", json={"t": 2e9}).json()
    assert done["done"] == 2 and done["done_to_t"] == 2e9


def test_a_picture_outside_the_two_picture_folders_is_refused(tmp_path, seeded):
    _shadow, records = _day(tmp_path, seeded)
    outside = tmp_path / "elsewhere.jpg"
    outside.write_bytes(b"\xff\xd8")
    picture_id = records.store.rows("select id from record_pictures limit 1")[0]["id"]
    records.store._write(lambda conn: conn.execute(
        "update record_pictures set path=?, kept_path=null where id=?", (str(outside), picture_id)))
    assert _client(tmp_path, records).get(f"/api/incident-records/pictures/{picture_id}").status_code == 404


# ------------------------------------------------------------ config, hook
def test_incident_records_require_the_shadow_run():
    with pytest.raises(ValueError, match="requires shadow_run.enabled"):
        AppConfig.model_validate({"incident_records": {"enabled": True}})
    assert AppConfig().incident_records.enabled is False
    assert AppConfig.model_validate({"shadow_run": {"enabled": True}, "incident_records": {"enabled": True}})


def test_the_shadow_runtime_keeps_records_in_step_and_never_fails_for_them(tmp_path):
    from survng.app.shadow_run.runtime import ShadowRuntime

    manager = SimpleNamespace(database_dir=tmp_path, workers={}, events=SimpleNamespace(db_path=None))
    records = IncidentRecords(tmp_path, shadow_settings=ShadowSettings())
    runtime = ShadowRuntime(manager, ShadowSettings(), records=records)
    for record in FIXTURE.inputs(DAY):
        _feed(runtime.engine, record)
    runtime._flush()  # first flush: rebuild
    assert records.store.rows("select count(*) n from record_incidents")[0]["n"] == 4 + 2  # 3 roots, 2 follow-ons, 1 Movement
    assert runtime.ledger.totals()["records"]["count"] == 1

    class Broken:
        def sync_batch(self, *args):
            raise RuntimeError("records file locked")

    runtime.records = Broken()
    runtime.engine.trigger("driveway", 2e9)
    runtime._flush()  # the shadow store is written; the records failure is counted, not raised
    assert runtime.store.rows("select count(*) n from shadow_triggers where t=2e9")[0]["n"] == 1
    assert runtime.ledger.totals()["loop_error"]["failed"] == 1


def test_a_record_dates_from_first_sight(tmp_path):
    from survng.app.shadow_run.model import Detection

    t0 = 1_800_000_000.0
    shadow = ShadowStore(tmp_path)
    engine = ShadowEngine()
    engine.trigger("driveway", t0 + 2)
    engine.look(Look(camera="driveway", t=t0, seq=1, source="ring", detections=(Detection("car", 0.9, (0.1, 0.5, 0.4, 0.8), "Driveway"),)))
    engine.look(Look(camera="driveway", t=t0 + 2, seq=2, detections=(Detection("car", 0.9, (0.1, 0.5, 0.4, 0.8), "Driveway"),)))
    engine.look(Look(camera="driveway", t=t0 + 2.5, seq=3, detections=(Detection("car", 0.9, (0.22, 0.5, 0.52, 0.8), "Driveway"),)))
    shadow.write(engine.drain())
    records = IncidentRecords(tmp_path, shadow_settings=ShadowSettings())
    records.rebuild(shadow)
    assert records.store.rows("select start_t from record_incidents")[0]["start_t"] == t0  # seen on the ring look
    assert records.store.rows("select start_t from record_stretches")[0]["start_t"] == t0
    assert shadow.rows("select opened_t from shadow_stretches")[0]["opened_t"] == t0 + 2.5  # the decision, unchanged
    assert records.store.rows("select min(start_t) s from record_keep_spans")[0]["s"] == t0


def test_a_rejoined_part_is_under_the_same_record_and_the_card_spans_both(tmp_path):
    # A person moving around the room, out of view behind the counter for 35 s of looks.
    from survng.app.shadow_run.model import Detection

    t0 = 1_800_000_000.0
    engine = ShadowEngine()
    seq = iter(range(1, 10_000))

    def walking(t):
        x = 0.1 + 0.6 * abs(((t - t0) / 12.0) % 2 - 1)  # 0.1 of the frame a second: walking
        return (Detection("person", 0.85, (x, 0.3, x + 0.1, 0.8), "Lounge"),)

    engine.trigger("downstairs", t0)
    for start, end, step, seen in ((0, 20, 1, True), (20, 55, 2, False), (55, 65, 1, True)):
        t = t0 + start
        while t < t0 + end:
            engine.look(Look(camera="downstairs", t=t, seq=next(seq), detections=walking(t) if seen else ()))
            t += step
    engine.tick(t0 + 200)
    shadow = ShadowStore(tmp_path)
    shadow.write(engine.drain())
    records = IncidentRecords(tmp_path, shadow_settings=ShadowSettings())
    records.rebuild(shadow)
    incidents = records.store.rows("select id, start_t, end_t from record_incidents")
    parts = records.store.rows("select incident_id, start_t, end_t from record_stretches order by start_t")
    assert len(incidents) == 1 and len(parts) == 2 and {p["incident_id"] for p in parts} == {incidents[0]["id"]}
    body = _client(tmp_path, records).get("/api/incident-records/list", params={"time_zone": "UTC"}).json()
    card = next(row for row in body["rows"] if row["type"] == "incident")
    assert [c["camera"] for c in card["cameras"]] == ["downstairs"]  # the camera once
    assert card["start_t"] == parts[0]["start_t"] and card["end_t"] == parts[1]["end_t"]  # spanning both parts
