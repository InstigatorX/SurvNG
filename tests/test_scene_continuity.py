"""Long incidents, per-event alert decisions and notification snapshots."""
import json
import random
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from survng.app.event_store import EventStore
from survng.app.event_store.scenes import MAX_SCENE_EPISODE_SECONDS
from survng.app.main_database import forget_startup_recovery
from survng.app.schema_migrations import MIGRATIONS
from tests.scene_activity_helpers import add_recorded_looks


def person():
    return {"label": "person", "confidence": .75, "incident_eligible": False,
            "box": {"x1": 10, "y1": 10, "x2": 30, "y2": 70},
            "detection_frame_width": 100, "detection_frame_height": 100}


def create_event(store, epoch):
    return store.add_event(camera_id="gate", kind="motion",
                           created_at=datetime.fromtimestamp(epoch, timezone.utc).isoformat(),
                           objects_json=json.dumps([person()]))


def test_historical_decisions_backfill_once_per_event(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    eligible = {"alert_eligible": True, "alert_reasons": [], "zones": []}
    looks = [{**person(), **eligible, "captured_at_epoch": 1001 + i / 2} for i in range(4)]
    add_recorded_looks(store, event["id"], looks)
    observation_ids = ("select id from scene_observations where event_id=? "
                       "and json_type(payload_json,'$.alert_eligible') is not null")
    with store._connect() as conn:
        observations = conn.execute(observation_ids, (event["id"],)).fetchall()
        assert len(observations) == 4
        conn.execute("delete from scene_observation_decisions where observation_id in "
                     "(select id from scene_observations where event_id=?)", (event["id"],))
        conn.execute("delete from scene_event_decision_backfill where event_id=?", (event["id"],))

    add_recorded_looks(store, event["id"], looks)
    decisions = ("select count(distinct observation_id) from scene_observation_decisions where source='explicit' "
                 "and observation_id in (select id from scene_observations where event_id=?)")
    with store._connect() as conn:
        assert conn.execute(decisions, (event["id"],)).fetchone()[0] == len(observations)

    store._scene_record_decisions = Mock(wraps=store._scene_record_decisions)
    add_recorded_looks(store, event["id"], [{**person(), **eligible, "captured_at_epoch":1010}])
    recorded = {row[1] for call in store._scene_record_decisions.call_args_list for row in call.args[1] if row}
    assert recorded
    assert not recorded & {row[0] for row in observations}
    with store._connect() as conn:
        assert conn.execute(decisions, (event["id"],)).fetchone()[0] == len(observations) + 1


def test_notification_snapshot_matches_lifecycle_payloads_without_history(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    add_recorded_looks(store, event["id"], [{**person(), "captured_at_epoch": 1001 + i} for i in range(6)])
    full = store.list_scene_incidents()
    assert max(len(subject["observations"]) for subject in full[0]["scene_objects"]) > 1
    pending = {item["incident_id"]: item["payload"] for item in store.scene_pending_notifications()}
    snapshot = store.list_scene_incident_notifications()
    assert [item["id"] for item in snapshot] == [item["id"] for item in full]
    assert all(len(subject["observations"]) == 1 for subject in snapshot[0]["scene_objects"])
    assert snapshot[0] == pending[snapshot[0]["id"]]


def test_long_activity_continues_the_incident_in_a_bounded_episode(tmp_path):
    store = EventStore(tmp_path)
    events = [create_event(store, 1000 + offset) for offset in range(0, int(MAX_SCENE_EPISODE_SECONDS) + 120, 40)]
    with store._connect() as conn:
        rows = conn.execute("select m.event_id,p.id,p.incident_id,p.start_epoch,p.boundary_locked from scene_event_membership m "
                            "join scene_episodes p on p.id=m.episode_id order by m.event_id").fetchall()
    episodes = list(dict.fromkeys(row["id"] for row in rows))
    assert len(rows) == len(events)
    assert len(episodes) == 2
    assert len({row["incident_id"] for row in rows}) == 1
    first = [row for row in rows if row["id"] == episodes[0]]
    assert max(row["event_id"] for row in first) < min(row["event_id"] for row in rows if row["id"] == episodes[1])
    assert all(row["boundary_locked"] == 1 for row in first)
    assert {row["boundary_locked"] for row in rows if row["id"] == episodes[1]} == {0}
    with store._connect() as conn:
        second_start = conn.execute("select start_epoch from scene_episodes where id=?", (episodes[1],)).fetchone()[0]
    assert second_start - 1000 >= MAX_SCENE_EPISODE_SECONDS


def _reference_alerts(conn, event_id):
    def canonical(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":"))
    policy = conn.execute("select o.id,o.object_id,d.source,d.payload_json "
                          "from scene_observation_decisions d join scene_observations o on o.id=d.observation_id "
                          "where o.event_id=? order by o.captured_epoch,coalesce(o.object_index,2147483647),o.id,d.rowid",
                          (event_id,)).fetchall()
    explicit = {o["object_id"] for o in policy if o["source"] == "explicit"}
    decisions = {}
    for o in policy:
        if o["source"] != "explicit" and o["object_id"] in explicit:
            continue
        decision = {**json.loads(o["payload_json"]), "object_id": o["object_id"], "observation_id": o["id"]}
        decisions[(decision["object_id"], decision["eligible"], canonical(decision["reasons"]),
                   canonical(decision["zones"]))] = decision
    return list(decisions.values())


def test_alert_decisions_keep_first_position_and_latest_observation(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    add_recorded_looks(store, event["id"], [{**person(), "alert_eligible": True, "alert_reasons": [], "zones": [],
                               "captured_at_epoch":1001+i} for i in range(3)] + [
                              {**person(), "label": "car", "box": {"x1": 60, "y1": 60, "x2": 95, "y2": 95},
                               "alert_eligible": True, "alert_reasons": [], "zones": [],
                               "captured_at_epoch":1001.5}])
    with store._connect() as conn:
        rows = conn.execute("select id,object_id from scene_observations where event_id=? "
                            "order by captured_epoch", (event["id"],)).fetchall()
        assert len({row["object_id"] for row in rows}) >= 2
        for index, row in enumerate(rows):
            conn.execute("insert into scene_observation_decisions values(?,?,?,?)", (
                f"legacy-{index}", row["id"], "legacy",
                json.dumps({"eligible": index % 2 == 0, "label": "person", "reasons": ["legacy"], "zones": []},
                           sort_keys=True, separators=(",", ":"))))
            conn.execute("insert into scene_observation_decisions values(?,?,?,?)", (
                f"relabel-{index}", row["id"], "explicit",
                json.dumps({"eligible": index < 2, "label": f"label-{index}", "reasons": ["zone"], "zones": ["a"]},
                           sort_keys=True, separators=(",", ":"))))
        conn.commit()
        conn.execute("begin immediate")
        assert store._scene_refresh_alerts(conn, event["id"])
        changes = conn.total_changes
        assert not store._scene_refresh_alerts(conn, event["id"])
        assert conn.total_changes == changes
        stored = json.loads(conn.execute("select payload_json from scene_alert_decisions where event_id=?",
                                         (event["id"],)).fetchone()[0])
        reference = _reference_alerts(conn, event["id"])
        conn.rollback()
    assert stored["objects"] == reference
    assert stored["eligible"] is any(item["eligible"] for item in reference)


def test_incremental_alert_decisions_match_a_full_recompute(tmp_path):
    store = EventStore(tmp_path)
    rng = random.Random(7)
    events = [create_event(store, 1000), create_event(store, 5000)]
    counter = iter(range(1, 10**6))
    with store._connect() as conn:
        scope = {}
        for event in events:
            episode = conn.execute("select episode_id from scene_event_membership where event_id=?",
                                   (event["id"],)).fetchone()[0]
            objects = [f"object-{event['id']}-{n}" for n in range(3)]
            conn.executemany("insert into scene_objects(id,episode_id) values(?,?)", [(o, episode) for o in objects])
            scope[event["id"]] = (episode, objects)
        conn.commit()
        incremental = 0
        for _step in range(400):
            event_id = rng.choice(list(scope))
            episode, objects = scope[event_id]
            observations = [r[0] for r in conn.execute("select id from scene_observations where event_id=? "
                                                       "and id like 'obs-%'", (event_id,))]
            decisions = [r[0] for r in conn.execute(
                "select d.id from scene_observation_decisions d join scene_observations o on o.id=d.observation_id "
                "where o.event_id=? and d.id like 'decision-%'", (event_id,))]
            operation = rng.choices(["observe", "decide", "move", "retime", "undecide", "unobserve"],
                                    weights=[3, 8, 1, 1, 1, 1])[0]
            if operation == "observe" or not observations:
                conn.execute("insert into scene_observations(id,event_id,episode_id,object_id,camera_id,captured_epoch,"
                             "track_key,object_index,payload_json,snapshot_path,recording_path) values(?,?,?,?,?,?,?,?,?,?,?)",
                             (f"obs-{next(counter)}", event_id, episode, rng.choice(objects), "gate",
                              rng.choice([1001.0, 1002.0, 1003.0]), "track", rng.choice([None, 0, 1]), "{}", "", ""))
            elif operation == "decide":
                payload = {"label": rng.choice(["person", "car"]), "eligible": rng.random() < .5,
                           "reasons": rng.choice([[], ["zone"]]), "zones": rng.choice([[], ["a"]])}
                # Repeated decisions on one observation exercise rowid tie-breaks.
                observation = rng.choice(observations[:3] if rng.random() < .7 else observations)
                conn.execute("insert into scene_observation_decisions values(?,?,?,?)", (
                    f"decision-{next(counter)}", observation, rng.choice(["explicit", "legacy"]),
                    json.dumps(payload, sort_keys=True, separators=(",", ":"))))
            elif operation == "move":
                conn.execute("update scene_observations set object_id=? where id=?", (rng.choice(objects), rng.choice(observations)))
            elif operation == "retime":
                conn.execute("update scene_observations set captured_epoch=? where id=?",
                             (rng.choice([1001.0, 1002.0, 1003.0]), rng.choice(observations)))
            elif operation == "undecide" and decisions:
                conn.execute("delete from scene_observation_decisions where id=?", (rng.choice(decisions),))
            elif operation == "unobserve":
                conn.execute("delete from scene_observations where id=?", (rng.choice(observations),))
            for refreshed in scope:
                incremental += conn.execute("select count(*) from scene_alert_state where event_id=?", (refreshed,)).fetchone()[0]
                store._scene_refresh_alerts(conn, refreshed)
                stored = json.loads(conn.execute("select payload_json from scene_alert_decisions where event_id=?",
                                                 (refreshed,)).fetchone()[0])
                assert stored["objects"] == _reference_alerts(conn, refreshed)
            conn.commit()
        assert incremental > 400


def test_looked_at_footage_reads_as_sampled_unless_an_older_version_stored_gaps(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    add_recorded_looks(store, event["id"], [{**person(), "captured_at_epoch": 1001}])

    def coverage():
        return store.list_scene_incidents()[0]["coverage"]

    assert coverage()["state"] == "sampled"
    assert coverage()["gaps"] == []

    gap = {"start_epoch": 1002, "end_epoch": 1004, "reason": "recording missing"}
    with store._connect() as conn:
        conn.execute("update scene_episodes set coverage_json=json_set(coverage_json,'$.gaps',json(?))",
                     (json.dumps([gap]),))
    add_recorded_looks(store, event["id"], [{**person(), "captured_at_epoch": 1006}])
    assert coverage()["state"] == "incomplete"
    assert coverage()["gaps"] == [gap]


@pytest.fixture
def legacy_store(tmp_path, monkeypatch):
    with monkeypatch.context() as previous:
        previous.setitem(MIGRATIONS, "main", MIGRATIONS["main"][:6])
        return EventStore(tmp_path)


def test_database_used_by_the_object_tracker_opens_and_keeps_its_incidents(tmp_path, legacy_store):
    store = legacy_store
    event = create_event(store, 1000)
    add_recorded_looks(store, event["id"], [{**person(), "captured_at_epoch": 1001}])
    before = store.list_scene_incidents()[0]
    with store._connect() as conn:
        conn.execute("create table appearance_embeddings(event_id integer, embedding blob)")
        conn.execute("create table appearance_backfill_jobs(event_id integer primary key, state text)")
        conn.execute("insert into appearance_embeddings values(?,x'00')", (event["id"],))
        episode = conn.execute("select * from scene_episodes").fetchone()
        conn.execute("insert into scene_analysis_jobs(episode_id,event_id,camera_id,event_epoch,start_epoch,end_epoch) "
                     "values(?,?,'gate',1000,1000,1010)", (episode["id"], event["id"]))
        stored = json.loads(conn.execute("select objects_json from events").fetchone()[0])
        stored.append({"status": "object_tracking", "object_tracking": {
            "state": "complete", "tracks": [{"track_id": 1, "label": "person"}]}})
        conn.execute("update events set objects_json=?", (json.dumps(stored),))

    forget_startup_recovery()
    reopened = EventStore(tmp_path)
    with reopened._connect() as conn:
        tables = {row[0] for row in conn.execute("select name from sqlite_master where type='table'")}
    assert not tables & {"appearance_embeddings", "appearance_backfill_jobs", "scene_analysis_jobs"}
    after = reopened.list_scene_incidents()[0]
    assert after["id"] == before["id"]
    assert after["episodes"] == before["episodes"]
    assert [item["id"] for item in after["scene_objects"]] == [item["id"] for item in before["scene_objects"]]
    assert reopened.next_camera_work_delay_seconds("gate") is None
    add_recorded_looks(reopened, event["id"], [{**person(), "captured_at_epoch": 1003}])
    assert reopened.list_scene_incidents()[0]["id"] == before["id"]


@pytest.mark.parametrize("state,reason", [
    ("queued", "recorded analysis queued"),
    ("deferred", "recorded analysis deferred until viewed"),
    ("running", "active"),
    (None, "analysis pending"),
    ("complete", "recording missing"),
])
def test_retired_analysis_clears_pending_reasons_without_losing_evidence(tmp_path, legacy_store, state, reason):
    store = legacy_store
    event = create_event(store, 1000)
    add_recorded_looks(store, event["id"], [{**person(), "captured_at_epoch": 1001}])
    incident = store.list_scene_incidents()[0]
    episode = incident["episodes"][0]
    gap = {"start_epoch": 1002, "end_epoch": 1004, "reason": "recording missing"}
    coverage = dict(episode["coverage"], state="incomplete", reason=reason, gaps=[gap])
    with store._connect() as conn:
        conn.execute("update scene_episodes set coverage_json=? where id=?", (json.dumps(coverage), episode["id"]))
        # A pre-upgrade episode can survive deletion of the job's event.
        if state is not None:
            conn.execute("insert into scene_analysis_jobs(episode_id,event_id,camera_id,event_epoch,start_epoch,end_epoch,state) "
                         "values(?,?,'gate',1000,1000,1010,?)", (episode["id"], event["id"], state))

    if state != "complete":
        coverage["reason"] = "recorded analysis discontinued"
    for _ in range(2):
        forget_startup_recovery()
        reopened = EventStore(tmp_path)
        after = reopened.scene_incident(incident["id"])
        assert after["episodes"][0]["coverage"] == coverage
        assert after["revision"] == incident["revision"] + int(state != "complete")
        with reopened._connect() as conn:
            assert not conn.execute("select 1 from sqlite_schema where name='scene_analysis_jobs'").fetchone()


def test_retiring_analysis_skips_damaged_coverage_and_revises_an_incident_once(tmp_path, legacy_store):
    store = legacy_store
    event = create_event(store, 1000)
    add_recorded_looks(store, event["id"], [{**person(), "captured_at_epoch": 1001}])
    incident = store.list_scene_incidents()[0]
    pending = json.dumps({"state": "incomplete", "reason": "analysis pending", "gaps": []})
    with store._connect() as conn:
        conn.executemany(
            "insert into scene_episodes(id,incident_id,camera_id,start_epoch,end_epoch,last_activity_epoch,coverage_json) "
            "values(?,?,'gate',1000,1001,1001,?)",
            [("damaged", incident["id"], "{"), ("pending-1", incident["id"], pending),
             ("pending-2", incident["id"], pending)],
        )
    forget_startup_recovery()
    reopened = EventStore(tmp_path)
    with reopened._connect() as conn:
        rows = dict(conn.execute("select id,coverage_json from scene_episodes"))
        assert rows["damaged"] == "{"
        for key in ("pending-1", "pending-2"):
            assert json.loads(rows[key])["reason"] == "recorded analysis discontinued"
        revision = conn.execute("select revision from scene_incidents where id=?", (incident["id"],)).fetchone()[0]
        assert revision == incident["revision"] + 1


@pytest.mark.parametrize("published", [False, True])
def test_analysis_rollover_keeps_only_one_alert_per_continuing_visit(tmp_path, monkeypatch, published):
    from survng.app.event_store import scenes
    from survng.app.incident_lifecycle import IncidentLifecycle
    from tests.test_scene_zone_admission import box, commit, policy, zone

    monkeypatch.setattr(scenes, "MAX_SCENE_EPISODE_SECONDS", 60)
    zones = policy(zone("West", "incident", 0, 1))
    delivered = []

    def reopen():
        return EventStore(tmp_path, zone_alert_rules=lambda _: {"West": True})

    def drain():
        IncidentLifecycle(store, lambda p: delivered.extend(
            item["alert_id"] for item in p.get("zone_alerts", [])
        )).run_once()

    def look(at, label):
        monkeypatch.setattr("time.time", lambda: 10001 + at)
        frames = [[(label, box(x, 40))] for x in (20, 50)]
        commit(store, "one", 10000 + at, frames, zones, label=label,
               confidence=.95, alert=True, named=["West"])
        if published:
            drain()

    store = reopen()
    for at in (0, 30, 55, 60, 85, 90, 120):
        look(at, "marten" if at in (55, 85) else "otter")
    store = reopen()
    drain()
    assert len(set(delivered)) == len(delivered) == 2
    look(181, "otter")
    drain()
    assert len(set(delivered)) == len(delivered) == 3


def test_manual_boundary_survives_rejoin_after_analysis_rollover(tmp_path, monkeypatch):
    from survng.app.event_store import scenes
    from tests.test_scene_zone_admission import box, commit, policy, zone

    monkeypatch.setattr(scenes, "MAX_SCENE_EPISODE_SECONDS", 60)
    zones = policy(zone("West", "incident", 0, 1))
    store = EventStore(tmp_path, zone_alert_rules=lambda _: {"West": True})
    for at in (0, 30, 60):
        monkeypatch.setattr("time.time", lambda: 10001 + at)
        event, _ = commit(store, "one", 10000 + at, [[("marten", box(x, 40))] for x in (20, 50)],
                          zones, label="marten", confidence=.95, alert=at != 60, named=["West"])
    visit = store.scene_incident(event_id=event["id"])
    episode = next(e["id"] for e in visit["episodes"] if event["id"] in e["event_ids"])
    store.correct_scene_incident(visit["id"], visit["revision"], {"operation": "split", "episode_ids": [episode]})
    first = store.scene_incident(visit["id"])
    last = store.scene_incident(event_id=event["id"])
    store.correct_scene_incident(first["id"], first["revision"], {
        "operation": "merge", "incident_ids": [last["id"]], "expected_revisions": {last["id"]: last["revision"]},
    })
    with store._connect() as db:
        objects = json.loads(db.execute("select objects_json from events where id=?", (event["id"],)).fetchone()[0])
    for obj in objects:
        for item in [obj, *(obj.get("observations") or [])]:
            if item.get("label"):
                item.update(incident_eligible=True, alert_eligible=True)
    for _ in range(2):
        store.refine_event_evidence(event["id"], objects_json=json.dumps(objects), snapshot_path="", recording_path="")
    with store._connect() as db:
        assert db.execute("select count(distinct alert_id) from scene_zone_alerts").fetchone()[0] == 2
