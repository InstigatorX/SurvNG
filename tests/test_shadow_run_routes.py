"""The shadow run comparison API, against a fixture day replayed into a store."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import threading
import time
from datetime import date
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
          "/api/shadow-run/pictures/1", "/api/shadow-run/stretches/x", "/api/shadow-run/incidents/x")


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


def test_cover_ignores_faint_and_parked_boxes():
    from survng.app.shadow_run.routes import cover_picture

    faint_person = {"id": 1, "slot": "middle", "available": True,
                    "detections": [{"kind": "person", "confidence": 0.1, "box": [0, 0, 0.5, 0.5], "in_zone": True}]}
    vehicle = {"id": 2, "slot": "middle", "available": True,
               "detections": [{"kind": "vehicle", "confidence": 0.9, "box": [0, 0, 0.5, 0.5], "in_zone": True}]}
    parked = {"id": 3, "slot": "first", "available": True,
              "detections": [{"kind": "person", "confidence": 0.9, "box": [0, 0, 0.5, 0.5], "in_zone": True, "at_spot": True}]}
    assert cover_picture([faint_person, vehicle, parked])["id"] == 2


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
    assert sum(look["opening"] for look in body["looks"]) == 2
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
    for i, offset in enumerate((0.0, 0.512345, 1.034567)):
        engine.look(Look(camera="driveway", t=t0 + offset, seq=i + 1,
                         detections=(Detection("car", 0.9, (0.1, 0.5, 0.4, 0.8), "Driveway"),)))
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
