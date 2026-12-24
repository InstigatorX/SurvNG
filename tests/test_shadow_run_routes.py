"""The shadow run comparison API, against a fixture day replayed into a store."""

from __future__ import annotations

import json
import asyncio
import sqlite3
import importlib.util
import sys
import threading
import time
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from survng.app.config import AppConfig, WebAuthConfig, WebUserConfig
from survng.app.security import (
    CSRF_COOKIE_NAME,
    CSRF_HEADER_NAME,
    encode_session,
    hash_password,
    issue_csrf_token,
    required_api_scope,
)
from survng.app.shadow_run import routes as shadow_routes
from survng.app.shadow_run.missed import explain_missed
from survng.app.shadow_run.pairs import pair_incidents
from survng.app.shadow_run.replay import replay_into_store
from survng.app.shadow_run.routes import ShadowRunRouteDependencies, create_shadow_run_router
from survng.app.shadow_run.settings import ShadowSettings

DAY = date(2026, 12, 18)


def _fixture():
    path = Path(__file__).parent / "fixtures" / "shadow_run_day.py"
    spec = importlib.util.spec_from_file_location("shadow_run_day", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["shadow_run_day"] = module
    spec.loader.exec_module(module)
    return module


FIXTURE = _fixture()


class _Runtime:
    def __init__(self, directory: Path, store) -> None:
        self.store = store
        self.settings = ShadowSettings()
        self.picture_dir = directory / "shadow-run-pictures"
        self.live_state = {"stretches": [], "incidents": [], "at": 0.0}

    def live(self):
        return dict(self.live_state)

    def status(self):
        return {"running": True}


@pytest.fixture(scope="module")
def seeded(tmp_path_factory):
    directory = tmp_path_factory.mktemp("shadow")
    store = replay_into_store(FIXTURE.inputs(DAY), directory, ShadowSettings(), synthetic_pictures=True)
    main_db = directory / "events.db"
    FIXTURE.write_main_db(main_db, FIXTURE.today(DAY))
    return directory, store, main_db


def _client(seeded, *, enabled=True, running=True):
    directory, store, main_db = seeded
    config = AppConfig.model_validate({"shadow_run": {"enabled": enabled}, "cameras": [
        {"id": "driveway", "name": "Driveway", "stream_url": "rtsp://example.invalid/a"},
        {"id": "front_door", "name": "Front door", "stream_url": "rtsp://example.invalid/b"},
    ]})
    manager = SimpleNamespace(shadow_run=_Runtime(directory, store) if running else None,
                              events=SimpleNamespace(db_path=main_db))
    app = FastAPI()
    app.include_router(create_shadow_run_router(ShadowRunRouteDependencies(
        get_config=lambda: config, get_manager=lambda: manager, manager_lock=threading.RLock(),
    )))
    return TestClient(app), manager


ROUTES = ("/api/shadow-run/day", "/api/shadow-run/pairs", "/api/shadow-run/live",
          "/api/shadow-run/pictures/1", "/api/shadow-run/stretches/x", "/api/shadow-run/incidents/x",
          "/api/shadow-run/cameras/x/activity?start=1&end=2")


def test_every_route_is_404_while_the_flag_is_off(seeded):
    client, _ = _client(seeded, enabled=False)
    for route in ROUTES:
        assert client.get(route).status_code == 404, route
    assert client.post("/api/shadow-run/verdicts", json={"pair_key": "0" * 16, "verdict": "unsure"}).status_code == 404


def test_flag_on_but_not_running_is_503(seeded):
    client, _ = _client(seeded, running=False)
    assert client.get("/api/shadow-run/day").status_code == 503


def test_the_api_is_administrator_only():
    for method, path in (("GET", "/api/shadow-run/day"), ("GET", "/api/shadow-run/pictures/3"),
                         ("POST", "/api/shadow-run/verdicts")):
        assert required_api_scope(method, path) == "admin"


def test_a_viewer_session_is_refused():
    from survng.app import main

    async def inner(_scope, _receive, _send):
        raise AssertionError("viewer reached the shadow run API")

    async def receive():
        await asyncio.sleep(0)
        return {"type": "http.disconnect"}

    messages: list[dict] = []

    async def send(message):
        messages.append(message)

    viewer = WebUserConfig(id="pat", username="pat", role="viewer", password_hash=hash_password("viewer-pass"))
    admin = WebUserConfig(id="alex", username="alex", role="admin", password_hash=hash_password("admin-pass"))
    web_auth = WebAuthConfig(enabled=True, session_key="a" * 64, users=[admin, viewer])
    token = encode_session("pat", web_auth.session_key)
    csrf = issue_csrf_token()
    with patch.object(main.config, "web_auth", web_auth):
        asyncio.run(main.SecurityBoundaryMiddleware(inner)({
            "type": "http", "scheme": "http", "method": "GET", "path": "/api/shadow-run/day",
            "headers": [(b"host", b"survng.local"),
                        (b"cookie", f"survng_session={token}; {CSRF_COOKIE_NAME}={csrf}".encode()),
                        (CSRF_HEADER_NAME.encode(), csrf.encode())],
        }, receive, send))
    assert messages[0]["status"] == 403


def test_day_side_by_side(seeded):
    client, _ = _client(seeded)
    body = client.get("/api/shadow-run/day", params={"day": "2026-12-18"}).json()
    cameras = {c["id"] for c in body["cameras"]}
    assert {"driveway", "front_door", "back_yard", "side_gate", "garage"} <= cameras
    assert {c["name"] for c in body["cameras"] if c["id"] == "driveway"} == {"Driveway"}
    normal = [s for s in body["stretches"] if not s["movement"]]
    assert len(normal) == 6 and sum(s["movement"] for s in body["stretches"]) == 1
    assert len(body["incidents"]) == 3
    delivery = next(i for i in body["incidents"] if len(i["parts"]) == 2)
    assert [p["camera_name"] for p in delivery["parts"]] == ["Driveway", "Front door"]
    assert delivery["cover_picture_id"] is not None
    # The cover's stored size and detections come with it, for the page's box overlay.
    cover = delivery["cover"]
    assert cover["id"] == delivery["cover_picture_id"] and cover["width"] > 0 and cover["height"] > 0
    assert cover["detections"] and {"kind", "confidence", "box", "in_zone", "at_spot"} <= set(cover["detections"][0])
    assert len(body["sounds"]) == 5
    assert body["parked"] and body["parked"][0]["camera"] == "driveway" and body["parked"][0]["end"] is None
    assert body["gaps"] == [{"camera": "garage", "start": pytest.approx(body["gaps"][0]["start"]),
                             "end": pytest.approx(body["gaps"][0]["end"]), "reason": "camera feed stalled"}]
    assert len(body["today"]) == 6 and body["today_available"]
    totals = body["totals"]
    assert totals["today_incidents"] == 5 and totals["shadow_incidents"] == 3
    assert totals["alerts_sent"] is None and "does not record" in totals["alerts_note"]
    assert totals["would_be_sounds"] == 5


def test_pairs_classes(seeded):
    client, _ = _client(seeded)
    body = client.get("/api/shadow-run/pairs", params={"day": "2026-12-18"}).json()
    classes = sorted(p["class"] for p in body["pairs"])
    assert classes == ["both", "longer", "merged", "only_today"]
    merged = next(p for p in body["pairs"] if p["class"] == "merged")
    assert len(merged["today"]) == 2 and merged["shadow"][0]["card"]["follow_ons"] == 2
    # The chain's last part closed, so the incident is not "still going".
    assert merged["shadow"][0]["card"]["status"] == "" and merged["shadow"][0]["card"]["end"] is not None
    assert body["thresholds"]["pair_duration_ratio"] == 2.0
    # Each of today's sides carries its per-camera windows, for the missed-pair panel.
    only_today = next(p for p in body["pairs"] if p["class"] == "only_today")
    windows = only_today["today"][0]["windows"]
    assert windows and {w["camera"] for w in windows} == set(only_today["today"][0]["cameras"])


def test_cover_ignores_faint_and_parked_boxes():
    from survng.app.shadow_run.routes import cover_picture

    faint_person = {"id": 1, "slot": "middle", "available": True,
                    "detections": [{"kind": "person", "confidence": 0.1, "box": [0, 0, 0.5, 0.5], "in_zone": True}]}
    vehicle = {"id": 2, "slot": "middle", "available": True,
               "detections": [{"kind": "vehicle", "confidence": 0.9, "box": [0, 0, 0.5, 0.5], "in_zone": True}]}
    parked = {"id": 3, "slot": "first", "available": True,
              "detections": [{"kind": "person", "confidence": 0.9, "box": [0, 0, 0.5, 0.5], "in_zone": True, "at_spot": True}]}
    assert cover_picture([faint_person, vehicle, parked])["id"] == 2


def test_the_cover_counts_only_the_incidents_kinds():
    # A confident "person" that never joined (it sat still in the treetops)
    # must not win the cover of a car's incident.
    from survng.app.shadow_run.routes import cover_picture

    treetop = {"id": 1, "slot": "last", "available": True,
               "detections": [{"kind": "person", "confidence": 0.73, "box": [0.80, 0.01, 0.84, 0.05], "in_zone": True}]}
    car = {"id": 2, "slot": "first", "available": True,
           "detections": [{"kind": "vehicle", "confidence": 0.9, "box": [0.1, 0.5, 0.4, 0.85], "in_zone": True}]}
    assert cover_picture([treetop, car])["id"] == 1  # without the kinds, the person ranks first
    assert cover_picture([treetop, car], kinds={"vehicle"})["id"] == 2


def test_a_faint_person_never_outranks_a_clearly_seen_vehicle_for_the_cover():
    from survng.app.shadow_run.routes import cover_picture

    weak_person = {"id": 1, "slot": "middle", "available": True,
                   "detections": [{"kind": "person", "confidence": 0.32, "box": [0.02, 0.62, 0.10, 0.92], "in_zone": True}]}
    strong_vehicle = {"id": 2, "slot": "first", "available": True,
                      "detections": [{"kind": "vehicle", "confidence": 0.97, "box": [0.1, 0.5, 0.4, 0.85], "in_zone": True}]}
    strong_person = {"id": 3, "slot": "middle", "available": True,
                     "detections": [{"kind": "person", "confidence": 0.8, "box": [0.5, 0.3, 0.6, 0.8], "in_zone": True}]}
    assert cover_picture([weak_person, strong_vehicle])["id"] == 2
    assert cover_picture([weak_person, strong_vehicle, strong_person])["id"] == 3  # then person first


def test_cover_a_normal_pass_person_beats_a_higher_confidence_crop_pass_one():
    from survng.app.shadow_run.routes import cover_picture

    crop = {"id": 1, "slot": "middle", "available": True,
            "detections": [{"kind": "person", "confidence": 0.95, "box": [0.1, 0.1, 0.5, 0.9], "in_zone": True, "found_by": "crop"}]}
    full = {"id": 2, "slot": "middle", "available": True,
            "detections": [{"kind": "person", "confidence": 0.6, "box": [0.5, 0.3, 0.6, 0.8], "in_zone": True, "found_by": "full"}]}
    unbacked = {"id": 3, "slot": "last", "available": True,
                "detections": [{"kind": "person", "confidence": 0.99, "box": [0, 0, 0.5, 0.9], "in_zone": True,
                                "found_by": "crop", "ignored": "crop_unbacked"}]}
    assert cover_picture([crop, full])["id"] == 2
    assert cover_picture([crop, unbacked])["id"] == 1  # an ignored one never wins
    assert cover_picture([unbacked]) is None


def test_gate_case_cover_shows_the_vehicle(tmp_path):
    # The owner's Gate case: a car at 97% gone in seconds, then a faint person
    # at a bush on and off. The cover is the car, not the empty driveway.
    from tests.test_shadow_run_rules import Feed, _gate_case

    feed = Feed()
    _gate_case(feed)
    records = feed.engine.drain()
    for record in records:
        if record["type"] == "picture":
            record["payload"] = b"\xff\xd8jpeg"
    store = replay_into_store([], tmp_path, ShadowSettings(), synthetic_pictures=False)
    from survng.app.shadow_run.store import write_picture_files
    write_picture_files(records, tmp_path / "shadow-run-pictures")
    store.write(records)
    manager = SimpleNamespace(shadow_run=_Runtime(tmp_path, store), events=SimpleNamespace(db_path=None))
    config = AppConfig.model_validate({"shadow_run": {"enabled": True}})
    app = FastAPI()
    app.include_router(create_shadow_run_router(ShadowRunRouteDependencies(
        get_config=lambda: config, get_manager=lambda: manager, manager_lock=threading.RLock())))
    client = TestClient(app)
    incident_id = store.rows("select id from shadow_incidents")[0]["id"]
    body = client.get(f"/api/shadow-run/incidents/{incident_id}").json()
    card = body["card"]
    assert [part["kinds"] for part in card["parts"]] == [["vehicle"]]
    cover = next(p for p in body["pictures"] if p["id"] == card["cover_picture_id"])
    assert any(d["kind"] == "vehicle" and d["confidence"] >= 0.9 for d in cover["detections"])


def test_pairing_rules_split_and_only_shadow():
    s = ShadowSettings()
    pairs = pair_incidents(
        [("t1", "door", 100, 400)],
        [("s1", "door", 90, 150), ("s2", "door", 300, 420), ("s3", "yard", 100, 200)],
        s,
    )
    assert sorted(p["class"] for p in pairs) == ["only_shadow", "split"]


def test_stretch_explained(seeded):
    client, _ = _client(seeded)
    day = client.get("/api/shadow-run/day", params={"day": "2026-12-18"}).json()
    car = next(s for s in day["stretches"] if s["camera"] == "driveway" and "vehicle" in s["kinds"]
               and s["kinds"]["vehicle"]["end"] == "parked")
    body = client.get(f"/api/shadow-run/stretches/{car['id']}").json()
    assert body["stretch"]["open_rule"] == "two strong frames (vehicle)"
    roles = {look["role"] for look in body["looks"]}
    assert {"open", "extend", "quiet", "close"} <= roles
    # The car pulls in slowly: the first two strong frames moved too little,
    # so the rule used the first three (activity, not presence).
    assert sum(look["opening"] for look in body["looks"]) == 3
    assert any(look["at_spot"] for look in body["looks"])  # the parked car, masked at the end
    slots = [p["slot"] for p in body["pictures"]]
    assert slots[0] == "before" and "first" in slots and "after" in slots and len(slots) <= 7


def test_incident_detail_and_picture_file(seeded):
    client, _ = _client(seeded)
    day = client.get("/api/shadow-run/day", params={"day": "2026-12-18"}).json()
    delivery = next(i for i in day["incidents"] if len(i["parts"]) == 2)
    body = client.get(f"/api/shadow-run/incidents/{delivery['id']}").json()
    assert len(body["stretches"]) == 2 and body["sounds"]
    response = client.get(f"/api/shadow-run/pictures/{delivery['cover_picture_id']}")
    assert response.status_code == 200 and response.headers["content-type"] == "image/jpeg"
    assert response.content[:2] == b"\xff\xd8"
    assert client.get("/api/shadow-run/pictures/999999").status_code == 404


def test_picture_outside_the_folder_is_refused(seeded, tmp_path):
    client, manager = _client(seeded)
    store = manager.shadow_run.store
    outside = tmp_path / "secret.jpg"
    outside.write_bytes(b"\xff\xd8nope")
    store._write(lambda conn: conn.execute(
        "insert into shadow_pictures (stretch_id, camera, slot, key, reason, t, seq, source, width, height, light, "
        "detections_json, path, bytes, written_t) values ('x','c','first','first-evil','',0,0,'',0,0,'','[]',?,0,0)",
        (str(outside),),
    ))
    picture_id = store.rows("select id from shadow_pictures where key='first-evil'")[0]["id"]
    assert client.get(f"/api/shadow-run/pictures/{picture_id}").status_code == 404


def test_verdict_is_stored_in_the_shadow_database_only(seeded):
    client, manager = _client(seeded)
    pair = client.get("/api/shadow-run/pairs", params={"day": "2026-12-18"}).json()["pairs"][0]
    response = client.post("/api/shadow-run/verdicts", json={"pair_key": pair["key"], "verdict": "shadow", "note": " ok "})
    assert response.status_code == 200 and response.json()["note"] == "ok"
    again = client.get("/api/shadow-run/pairs", params={"day": "2026-12-18"}).json()["pairs"][0]
    assert again["verdict"]["verdict"] == "shadow"
    client.post("/api/shadow-run/verdicts", json={"pair_key": pair["key"], "verdict": "clear"})
    assert client.get("/api/shadow-run/pairs", params={"day": "2026-12-18"}).json()["pairs"][0]["verdict"] is None
    assert client.post("/api/shadow-run/verdicts", json={"pair_key": "nothex", "verdict": "shadow"}).status_code == 422


def test_page_reads_never_wait_for_the_writer_and_lock_waits_are_counted(tmp_path):
    from survng.app.shadow_run.store import ShadowStore

    store = ShadowStore(tmp_path)
    held = threading.Event()
    release = threading.Event()

    def hold():
        with store._lock:
            held.set()
            release.wait(2)

    holder = threading.Thread(target=hold)
    holder.start()
    held.wait(2)
    started = time.monotonic()
    store.rows("select count(*) from shadow_looks")  # a page read while the writer lock is held
    assert time.monotonic() - started < 0.5
    threading.Timer(0.3, release.set).start()
    store.write([])  # the loop's write waits for the in-process lock: that wait is counted
    holder.join()
    assert store.ledger.totals()["store_lock_wait"]["seconds"] >= 0.2


def test_a_verdict_follows_its_pair_when_members_change(seeded):
    client, manager = _client(seeded)
    store = manager.shadow_run.store
    store.set_verdict("a" * 16, "shadow", "first look", ["incident-x", "i-y"])
    from survng.app.shadow_run.routes import attach_verdicts

    grown = [{"key": "b" * 16, "today": [{"id": "incident-x"}, {"id": "incident-z"}], "shadow": [{"id": "i-y"}]}]
    attach_verdicts(grown, store.verdicts())
    assert grown[0]["verdict"]["verdict"] == "shadow" and grown[0]["verdict"]["carried"] is True
    # Two judged pairs merge: the newest mark shows, the older is counted as superseded.
    store.set_verdict("c" * 16, "today", "", ["incident-z"])
    attach_verdicts(grown, store.verdicts())
    assert grown[0]["verdict"]["verdict"] == "today" and grown[0]["verdict"]["superseded"] == 1
    # Marking the merged pair replaces both older verdicts.
    store.set_verdict("b" * 16, "unsure", "", ["incident-x", "incident-z", "i-y"])
    assert [v["pair_key"] for v in store.verdicts()] == ["b" * 16]
    store.set_verdict("b" * 16, "clear", "", ["incident-x", "incident-z", "i-y"])
    assert store.verdicts() == []


def test_opening_looks_match_with_live_capture_times(tmp_path):
    from survng.app.shadow_run.engine import ShadowEngine
    from survng.app.shadow_run.model import Detection, Look

    engine = ShadowEngine()
    t0 = 1_797_590_520.123456  # a real receipt time, more than three decimals
    for i, offset in enumerate((0.0, 0.512345, 1.034567)):  # a car driving in
        x = 0.1 + 0.12 * i
        engine.look(Look(camera="driveway", t=t0 + offset, seq=i + 1,
                         detections=(Detection("car", 0.9, (x, 0.5, x + 0.3, 0.8), "Driveway"),)))
    store = replay_into_store([], tmp_path, ShadowSettings(), synthetic_pictures=False)
    store.write(engine.drain())
    stretch_id = store.rows("select id from shadow_stretches")[0]["id"]
    manager = SimpleNamespace(shadow_run=_Runtime(tmp_path, store), events=SimpleNamespace(db_path=None))
    config = AppConfig.model_validate({"shadow_run": {"enabled": True}})
    app = FastAPI()
    app.include_router(create_shadow_run_router(ShadowRunRouteDependencies(
        get_config=lambda: config, get_manager=lambda: manager, manager_lock=threading.RLock())))
    body = TestClient(app).get(f"/api/shadow-run/stretches/{stretch_id}").json()
    # Still open: the rule is known from the first record on, not only at close.
    assert body["stretch"]["closed_t"] is None and body["stretch"]["open_rule"] == "two strong frames (vehicle)"
    assert sum(look["opening"] for look in body["looks"]) == 2


def test_live_lists_open_stretches_with_their_first_picture(seeded):
    client, manager = _client(seeded)
    store = manager.shadow_run.store
    row = store.rows("select stretch_id from shadow_pictures where key='first' and path is not null limit 1")[0]
    manager.shadow_run.live_state = {"stretches": [{"id": row["stretch_id"], "camera": "driveway", "closed_t": None,
                                                    "kinds": {"vehicle": {}}}], "incidents": [], "at": 1.0}
    body = client.get("/api/shadow-run/live").json()
    assert body["stretches"][0]["first_picture_id"] is not None
    assert body["stretches"][0]["camera_name"] == "Driveway" and body["stretches"][0]["status"] == "still going"


def test_todays_cards_search_returns_incidents_with_detected_objects(tmp_path):
    """The shadow page asks the existing incident search with these parameters
    (frontend/src/shadowRun/todayCards.mjs, todayCardsQuery). Incidents with a
    detected object must come back: they are the ones that pair with shadow
    incidents. Without event_type the route's default ("motion") leaves them out."""
    import json as _json

    from survng.app.events import EventStore
    from survng.app.incident_queries import IncidentQueryDependencies, IncidentQueryService, create_incident_query_router

    store = EventStore(tmp_path)
    store.add_event("gate", "object", created_at="2026-12-19T10:49:00+00:00",
                    objects_json=_json.dumps([{"label": "person", "confidence": 0.9}]))
    store.add_event("downstairs", "motion", created_at="2026-12-19T10:58:00+00:00")
    manager = SimpleNamespace(events=store, face_identity_observations=lambda _ids: [])
    app = FastAPI()
    app.include_router(create_incident_query_router(IncidentQueryDependencies(
        get_manager=lambda: manager, manager_lock=threading.RLock()), IncidentQueryService()).router)
    client = TestClient(app)
    page = {"day": "2026-12-19", "event_type": "all", "compact": "true", "limit": "100", "offset": "0",
            "time_zone": "UTC"}
    body = client.get("/api/incidents/search", params=page).json()
    assert body["total"] == 2
    assert {item["camera_id"] for item in body["items"]} == {"gate", "downstairs"}
    with_object = next(item for item in body["items"] if item["camera_id"] == "gate")
    assert with_object["representative_event_id"] and "person" in with_object["labels"]
    default = client.get("/api/incidents/search", params={k: v for k, v in page.items() if k != "event_type"}).json()
    assert {item["camera_id"] for item in default["items"]} == {"downstairs"}  # why event_type=all is needed


# ------------------------------------------------------ missed-pair panel
def _activity(client, camera, start, end):
    return client.get(f"/api/shadow-run/cameras/{camera}/activity", params={"start": start, "end": end})


def test_activity_when_nothing_reached_the_shadow_run(seeded):
    client, _ = _client(seeded)
    t = FIXTURE._at(DAY, 8, 0)
    body = _activity(client, "front_door", t - 30, t + 60).json()
    assert body["triggers"] == body["looks"] == body["gaps"] == body["sweeps"] == []
    assert body["reason"]["code"] == "no_input" and body["camera_name"] == "Front door"


def test_activity_during_a_could_not_look_gap(seeded):
    client, _ = _client(seeded)
    t = FIXTURE._at(DAY, 3, 11)
    body = _activity(client, "garage", t - 30, t + 60).json()
    assert body["gaps"] and body["gaps"][0]["reason"] == "camera feed stalled"
    assert body["reason"]["code"] == "could_not_look" and "camera feed stalled" in body["reason"]["text"]


def test_activity_when_looks_saw_nothing(seeded):
    client, _ = _client(seeded)
    t = FIXTURE._at(DAY, 4, 5)
    body = _activity(client, "side_gate", t - 30, t + 40).json()
    assert body["triggers"][0] == {"t": t, "source": "onvif:motion", "absorbed": False}
    assert body["looks"] and all(look["detections"] == [] for look in body["looks"])
    assert body["reason"]["code"] == "nothing_seen" and "0.25" in body["reason"]["text"]


def test_activity_lists_detections_with_kind_zone_and_spot(seeded):
    client, _ = _client(seeded)
    t = FIXTURE._at(DAY, 22, 30)  # the parked car seen again
    body = _activity(client, "driveway", t - 30, t + 30).json()
    detections = [det for look in body["looks"] for det in look["detections"]]
    assert detections and {det["kind"] for det in detections} == {"vehicle"}
    assert all(det["out_of_zone"] is False for det in detections)
    assert any(det["at_spot"] for det in detections)
    assert {look["role"] for look in body["looks"]} <= {"window", "skipped", "paused", "open", "keep", "close", ""}


def test_activity_is_bounded(seeded, monkeypatch):
    client, _ = _client(seeded)
    assert _activity(client, "driveway", 10, 5).status_code == 422
    assert _activity(client, "driveway", 0, 3 * 3600).status_code == 422
    monkeypatch.setattr(shadow_routes, "ACTIVITY_MAX_LOOKS", 3)
    t = FIXTURE._at(DAY, 13, 0)
    body = _activity(client, "back_yard", t, t + 600).json()
    assert len(body["looks"]) == 3 and body["truncated"] is True


def _det(kind="person", confidence=0.6, out_of_zone=False, at_spot=False, crop_unbacked=False):
    return {"kind": kind, "confidence": confidence, "out_of_zone": out_of_zone, "at_spot": at_spot,
            "crop_unbacked": crop_unbacked}


def _seen(*dets, refused=False, still=False):
    return {"outcome": "counted", "detections": list(dets), "weak_refused": refused, "still": still}


@pytest.mark.parametrize("triggers, gaps, sweeps, looks, code", [
    ([], [], [], [], "no_input"),
    ([], [{"reason": "camera feed stalled"}], [], [], "could_not_look"),
    ([{"t": 1}], [], [], [{"outcome": "shed", "detections": []}], "could_not_look"),
    ([{"t": 1}], [], [], [_seen(_det(confidence=0.2)), _seen(_det(out_of_zone=True)), _seen(_det(kind=None))],
     "nothing_seen"),
    ([{"t": 1}], [], [], [_seen(_det(confidence=0.3), refused=True)], "weak_refused"),
    ([], [], [{"t": 1}], [_seen(_det(at_spot=True), _det(confidence=0.1))], "at_spot"),
    ([{"t": 1}], [], [], [_seen(_det(), still=True), _seen(_det())], "still"),
    ([{"t": 1}], [], [], [_seen(_det(crop_unbacked=True)), _seen(_det(at_spot=True), _det(crop_unbacked=True))], "zoomed_only"),
    ([{"t": 1}], [], [], [_seen(_det(crop_unbacked=True)), _seen(_det())], "rules_not_met"),
    ([{"t": 1}], [], [], [_seen(_det(at_spot=True)), _seen(_det())], "rules_not_met"),
])
def test_why_no_stretch_opened(triggers, gaps, sweeps, looks, code):
    assert explain_missed(triggers, gaps, sweeps, looks, ShadowSettings())["code"] == code


def test_the_activity_route_flags_crop_detections_no_normal_pass_backed_up():
    row = {"t": 1.0, "seq": 1, "outcome": "counted", "source": "live", "role": "", "crop": 1, "present_json": "{}",
           "detections_json": json.dumps([{"label": "person", "confidence": 0.9, "box": [0, 0, 0.1, 0.3],
                                           "found_by": "crop", "ignored": "crop_unbacked"},
                                          {"label": "car", "confidence": 0.9, "box": [0.5, 0.5, 0.9, 0.9], "found_by": "full"}])}
    look = shadow_routes._activity_look(row, ShadowSettings())
    assert [d["crop_unbacked"] for d in look["detections"]] == [True, False]
    reason = explain_missed([{"t": 1}], [], [], [{**look, "detections": look["detections"][:1]}], ShadowSettings())
    assert reason["code"] == "zoomed_only" and reason["text"].startswith("Only the zoomed pass saw it")


def test_cards_and_pairing_date_from_first_sight_and_keep_the_decision_time(tmp_path):
    from survng.app.shadow_run.engine import ShadowEngine
    from survng.app.shadow_run.model import Detection, Look

    t0 = datetime(2026, 12, 18, 13, 40, 22).timestamp()
    engine = ShadowEngine()
    engine.trigger("driveway", t0 + 2)
    # Seen on the ring look at t0; decided at t0 + 2.5, once it had moved.
    engine.look(Look(camera="driveway", t=t0, seq=1, source="ring", detections=(Detection("car", 0.9, (0.1, 0.5, 0.4, 0.8), "Driveway"),)))
    engine.look(Look(camera="driveway", t=t0 + 2, seq=2, detections=(Detection("car", 0.9, (0.1, 0.5, 0.4, 0.8), "Driveway"),)))
    engine.look(Look(camera="driveway", t=t0 + 2.5, seq=3, detections=(Detection("car", 0.9, (0.22, 0.5, 0.52, 0.8), "Driveway"),)))
    store = replay_into_store([], tmp_path, ShadowSettings(), synthetic_pictures=False)
    store.write(engine.drain())
    main_db = tmp_path / "events.db"
    FIXTURE.write_main_db(main_db, [("incident-x", "driveway", t0 - 40, t0 + 1)])  # ended before the decision
    manager = SimpleNamespace(shadow_run=_Runtime(tmp_path, store), events=SimpleNamespace(db_path=main_db))
    config = AppConfig.model_validate({"shadow_run": {"enabled": True}})
    app = FastAPI()
    app.include_router(create_shadow_run_router(ShadowRunRouteDependencies(
        get_config=lambda: config, get_manager=lambda: manager, manager_lock=threading.RLock())))
    client = TestClient(app)
    day = client.get("/api/shadow-run/day", params={"day": "2026-12-18"}).json()
    card = day["incidents"][0]
    assert card["start"] == pytest.approx(t0) and card["decided"] == pytest.approx(t0 + 2.5)
    assert day["stretches"][0]["seen_t"] == pytest.approx(t0) and day["stretches"][0]["opened_t"] == pytest.approx(t0 + 2.5)
    pairs = client.get("/api/shadow-run/pairs", params={"day": "2026-12-18"}).json()["pairs"]
    shadow_side = next(side for pair in pairs for side in pair["shadow"])
    assert shadow_side["start"] == pytest.approx(t0)  # paired from first sight


# ------------------------------------------------------------- daily collection
def _collection_dir(tmp_path, morning_labels=("person",)):
    directory = tmp_path / "database"
    directory.mkdir()
    store = replay_into_store(FIXTURE.inputs(DAY), directory, ShadowSettings(), synthetic_pictures=False)
    main_db = directory / "survng.sqlite3"
    today = FIXTURE.today(DAY)
    FIXTURE.write_main_db(main_db, today)
    only_today = [row for row in today if row[0] == "incident-fixture-morning"]
    with closing(sqlite3.connect(main_db)) as conn:
        conn.executescript("create table events (id integer primary key, camera_id text, kind text, objects_json text);"
                           "create table scene_event_membership (event_id integer primary key, episode_id text);")
        episodes = conn.execute("select id, incident_id from scene_episodes").fetchall()
        for n, (episode, incident) in enumerate(episodes):
            objects = [] if incident != "incident-fixture-morning" else [
                {"label": label, "confidence": 0.8} for label in morning_labels]
            conn.execute("insert into events values (?,?,?,?)", (n + 1, "x", "motion", json.dumps(objects)))
            conn.execute("insert into scene_event_membership values (?,?)", (n + 1, episode))
        conn.commit()
    return directory, store, only_today


def test_the_daily_collection_is_one_read_only_tgz(tmp_path, monkeypatch):
    import hashlib
    import tarfile

    from survng.app.shadow_run import collect

    directory, store, only_today = _collection_dir(tmp_path)
    pairs = _client((directory, store, directory / "survng.sqlite3"))[0].get(
        f"/api/shadow-run/pairs?day={DAY.isoformat()}").json()["pairs"]
    marked = next(p for p in pairs if p["class"] == "both")
    store.set_verdict(marked["key"], "false", "the person was a shadow")
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"shadow_run": {"enabled": True}, "cameras": [
        {"id": "driveway", "name": "Driveway", "stream_url": "rtsp://user:secret@example.invalid/a"},
        {"id": "front_door", "name": "Front door", "stream_url": "rtsp://user:secret@example.invalid/b"}]}))
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in directory.glob("*.sqlite3")}
    out = tmp_path / "day.tgz"
    monkeypatch.setattr(collect, "socket_status", lambda socket: {"available": False, "reason": "test"})
    assert collect.main(["--day", DAY.isoformat(), "--config", str(config), "--database-dir", str(directory),
                         "--out", str(out)]) == 0
    # Read-only: the databases are byte for byte what they were.
    assert {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in directory.glob("*.sqlite3")} == before
    with tarfile.open(out) as archive:
        files = {m.name.split("/", 1)[1]: archive.extractfile(m).read().decode() for m in archive.getmembers()}
    assert set(files) >= {"parts.tsv", "shadow_only.tsv", "missed.tsv", "motion_only.tsv", "sounds.tsv", "delays.tsv",
                          "verdicts.tsv", "replay_incidents.txt", "replay_summary.json", "report.md", "status.json",
                          "day.json", "pairs.json", "looks.jsonl", "README.txt"}
    everything = "".join(files.values())
    assert "secret" not in everything and "rtsp://" not in everything  # no stream URLs or credentials
    assert not any(name.endswith((".jpg", ".png")) for name in files)
    # Today's labelled part only today's system had is "missed", with the reason; motion-only parts are apart.
    assert "incident-fixture-morning" in files["missed.tsv"] and "person" in files["missed.tsv"]
    assert "no_input" in files["missed.tsv"] or "nothing_seen" in files["missed.tsv"] or "rules_not_met" in files["missed.tsv"]
    assert "incident-fixture-morning" not in files["motion_only.tsv"]
    assert "motion only" in files["parts.tsv"]
    assert "the person was a shadow" in files["verdicts.tsv"] and "the person was a shadow" in files["parts.tsv"]
    assert files["sounds.tsv"].count("\n") > 1 and files["delays.tsv"].count("\n") > 1
    assert json.loads(files["replay_summary.json"])["inputs"] == len(files["looks.jsonl"].splitlines())
    assert files["report.md"].startswith("#")


def test_the_collection_defaults_to_yesterday(tmp_path, monkeypatch):
    from survng.app.shadow_run import collect

    seen = {}
    monkeypatch.setattr(collect, "collect", lambda directory, day, config, **kw: seen.setdefault("day", day) and {})
    config = tmp_path / "config.json"
    config.write_text("{}")
    collect.main(["--config", str(config), "--out", str(tmp_path / "x.tgz")])
    assert seen["day"] == date.today() - timedelta(days=1)


def test_a_motion_only_part_only_today_had_is_listed_apart_not_as_missed(tmp_path, monkeypatch):
    import tarfile

    from survng.app.shadow_run import collect

    directory, _store, _ = _collection_dir(tmp_path, morning_labels=())
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"shadow_run": {"enabled": True}}))
    monkeypatch.setattr(collect, "socket_status", lambda socket: {"available": False, "reason": "test"})
    out = tmp_path / "day.tgz"
    collect.main(["--day", DAY.isoformat(), "--config", str(config), "--database-dir", str(directory), "--out", str(out)])
    with tarfile.open(out) as archive:
        files = {m.name.split("/", 1)[1]: archive.extractfile(m).read().decode() for m in archive.getmembers()}
    assert "incident-fixture-morning" in files["motion_only.tsv"]
    assert files["missed.tsv"].count("\n") == 1  # the header only


def test_the_collection_includes_the_shadow_run_status_from_the_socket(tmp_path, monkeypatch):
    import tarfile

    from survng.app.shadow_run import collect

    directory, _store, _ = _collection_dir(tmp_path)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"shadow_run": {"enabled": True}}))
    asked = []

    def status(path, *, timeout):
        asked.append(path)
        return {"generated_at": "2026-12-19T00:00:00Z", "shadow_run": {"running": True, "cameras": 2}}

    monkeypatch.setattr(collect, "request_runtime_status", status)
    out = tmp_path / "day.tgz"
    collect.main(["--day", DAY.isoformat(), "--config", str(config), "--database-dir", str(directory),
                  "--socket", str(tmp_path / "obs.sock"), "--out", str(out)])
    with tarfile.open(out) as archive:
        member = next(m for m in archive.getmembers() if m.name.endswith("/status.json"))
        body = json.loads(archive.extractfile(member).read())
    assert asked == [tmp_path / "obs.sock"]
    assert body == {"available": True, "shadow_run": {"running": True, "cameras": 2}, "at": "2026-12-19T00:00:00Z"}

    def refused(path, *, timeout):
        raise PermissionError("not the service user")

    monkeypatch.setattr(collect, "request_runtime_status", refused)
    assert collect.socket_status(None) == {"available": False, "reason": "PermissionError"}

    def broken(path, *, timeout):
        raise ImportError("a bug, not an unavailable socket")

    monkeypatch.setattr(collect, "request_runtime_status", broken)
    with pytest.raises(ImportError):
        collect.socket_status(None)
