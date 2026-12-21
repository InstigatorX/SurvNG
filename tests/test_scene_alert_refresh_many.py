"""The alert refresh of several events at once gives each event what the per-event refresh gave.

The per-event refresh it replaced is kept here as the definition of the result.
"""
import json
import random
import sqlite3

import pytest

from survng.app.event_store import EventStore, scenes
from survng.app.event_store.scene_alert_policy import notifying_subjects, visible_decision
from survng.app.event_store.scenes import _json

# The fixtures below have equal display confidence. Match the defined
# tie break independently of the batching query.
LIVE_SUPERSEDED_SQL = """
    select object_id,payload_json,observation_id from (
        select o.object_id,d.payload_json,o.id observation_id,o.captured_epoch,
               json_remove(d.payload_json,'$.label') outcome,
               row_number() over (partition by o.object_id,json_remove(d.payload_json,'$.label')
                                  order by o.captured_epoch desc,o.id,d.id) latest
        from scene_observations o join scene_observation_decisions d on d.observation_id=o.id
        where o.event_id=? and d.source!='explicit'
        and d.id not in (select decision_id from scene_retrospective_decisions)
        and o.object_id in (
            select x.object_id from scene_observations x join scene_observation_decisions a on a.observation_id=x.id
            where x.event_id=? and a.source='explicit' group by x.object_id
            having min(a.id in (select decision_id from scene_retrospective_decisions))=1))
    where latest=1 order by object_id,captured_epoch,outcome"""

REFERENCE_REBUILD_SQL = """
    insert into scene_alert_entries
    with policy as (
        select o.event_id,o.object_id,o.captured_epoch epoch,coalesce(o.object_index,2147483647) position,
               o.id observation_id,d.id decision_id,d.rowid decision_rowid,d.source,d.payload_json,
               json_remove(d.payload_json,'$.label') outcome
        from scene_observation_decisions d join scene_observations o on o.id=d.observation_id
        where o.event_id=?),
    kept as (
        select *,
               row_number() over (partition by object_id,outcome
                   order by epoch,position,observation_id,decision_rowid) earliest,
               row_number() over (partition by object_id,outcome
                   order by epoch desc,position desc,observation_id desc,decision_rowid desc) latest
        from policy
        where source='explicit' or object_id not in (select object_id from policy where source='explicit'))
    select f.event_id,f.object_id,f.outcome,f.source='explicit',
           f.epoch,f.position,f.observation_id,f.decision_id,
           l.epoch,l.position,l.observation_id,l.decision_id,l.payload_json
    from kept f join kept l on l.object_id=f.object_id and l.outcome=f.outcome and l.latest=1
    where f.earliest=1"""


def reference_refresh(conn, event_id):
    conn.execute("delete from scene_alert_dirty_events where event_id=?", (event_id,))
    if conn.execute("insert or ignore into scene_alert_state values(?)", (event_id,)).rowcount:
        conn.execute("delete from scene_alert_entries where event_id=?", (event_id,))
        conn.execute(REFERENCE_REBUILD_SQL, (event_id,))
    rows = conn.execute("select e.event_id,e.last_observation,e.object_id,e.outcome,e.explicit,e.payload_json "
                        "from scene_alert_entries e "
                        "join scene_observation_decisions d on d.id=e.first_decision where e.event_id=? "
                        "order by e.first_epoch,e.first_index,e.first_observation,d.rowid", (event_id,)).fetchall()
    alerts = [{**json.loads(o["payload_json"]), "object_id": o["object_id"], "observation_id": o["last_observation"]}
              for o in rows]
    superseded = []
    if (conn.execute("select 1 from scene_retrospective_decisions limit 1").fetchone()
            and conn.execute("select 1 from scene_retrospective_decisions r join scene_observation_decisions d "
                             "on d.id=r.decision_id join scene_observations o on o.id=d.observation_id "
                             "where o.event_id=? limit 1", (event_id,)).fetchone()):
        for alert, entry in zip(alerts, rows):
            live = conn.execute(
                "select 1 from scene_observation_decisions d join scene_observations o on o.id=d.observation_id "
                "where o.event_id=? and o.object_id=? and (d.source='explicit')=? "
                "and json_remove(d.payload_json,'$.label')=? "
                "and not exists(select 1 from scene_retrospective_decisions r where r.decision_id=d.id) limit 1",
                (entry["event_id"], entry["object_id"], int(entry["explicit"]), entry["outcome"]),
            ).fetchone()
            if live is None:
                alert["retrospective"] = True
        superseded = [{**json.loads(o["payload_json"]), "object_id": o["object_id"], "observation_id": o["observation_id"]}
                      for o in conn.execute(LIVE_SUPERSEDED_SQL, (event_id, event_id))]
    payload = {"event_id": event_id, "objects": alerts, "eligible": any(o["eligible"] for o in alerts)}
    if superseded:
        payload["live_superseded_objects"] = superseded
    payload = _json(payload)
    old = conn.execute("select payload_json from scene_alert_decisions where event_id=?", (event_id,)).fetchone()
    conn.execute("insert into scene_alert_decisions values(?,?) on conflict(event_id) do update "
                 "set payload_json=excluded.payload_json", (event_id, payload))
    return old is None or old[0] != payload


def reference_outcomes(conn, event_id):
    """Each stored notifying outcome with the (subject, explicit) pairs behind it (slice 3's reads)."""
    outcomes = {}
    for object_id, outcome, explicit in conn.execute(
            "select e.object_id,e.outcome,e.explicit from scene_alert_entries e where e.event_id=? and exists("
            "select 1 from scene_observation_decisions d join scene_observations o on o.id=d.observation_id "
            "where o.event_id=e.event_id and o.object_id=e.object_id and (d.source='explicit')=e.explicit "
            "and json_remove(d.payload_json,'$.label')=e.outcome "
            "and not exists(select 1 from scene_retrospective_decisions r where r.decision_id=d.id))", (event_id,)):
        outcomes.setdefault(outcome, set()).add((object_id, bool(explicit)))
    for object_id, outcome in conn.execute(
            "select object_id,json_remove(payload_json,'$.label') from (" + LIVE_SUPERSEDED_SQL + ")",
            (event_id, event_id)):
        outcomes.setdefault(outcome, set()).add((object_id, False))
    return outcomes


def fill(conn, seed):
    """Events with subjects, explicit and legacy decisions, several labels, retrospective marks and stale state."""
    rng = random.Random(seed)
    tied = seed % 3 == 0
    conn.execute("insert into scene_incidents(id,state,revision,start_epoch,end_epoch) values('i','complete',1,0,200)")
    conn.execute("insert into scene_episodes(id,incident_id,camera_id,start_epoch,end_epoch,last_activity_epoch,"
                 "coverage_json) values('p','i','camera-01',0,200,100,'[]')")
    events = list(range(1, rng.randint(2, 5) + 1))
    subjects = [f"s{index}" for index in range(rng.randint(2, 4))]
    for subject in subjects:
        conn.execute("insert into scene_objects(id,episode_id) values(?,'p')", (subject,))
    epoch, number = 100.0, 0
    for event_id in events:
        conn.execute("insert into events(id,camera_id,kind,created_at,objects_json) "
                     "values(?,'camera-01','motion','2027-01-01T00:00:00+00:00','[]')", (event_id,))
        for _ in range(rng.randint(1, 8)):
            # Every third store reuses capture times, as frames do: ties in
            # the first, latest and newest-observation orders.
            if tied:
                epoch = 100.0 + rng.choice([0.0, 0.5, 1.0])
            else:
                epoch += rng.uniform(0.1, 1.0)
            number += 1
            observation = f"o{number:03d}"
            conn.execute("insert into scene_observations(id,event_id,episode_id,object_id,camera_id,captured_epoch,"
                         "track_key,object_index,payload_json,snapshot_path,recording_path) "
                         "values(?,?,'p',?,'camera-01',?,'',?,'{}','','')",
                         (observation, event_id, rng.choice(subjects), epoch, rng.choice([None, 0, 1])))
            labels = rng.sample(["person", "car", "dog"], rng.choice([1, 1, 2]))
            for label in labels:
                for source in rng.sample(["explicit", "legacy"], rng.choice([1, 1, 2])):
                    decision = {"label": label, "eligible": rng.random() < 0.6,
                                "reasons": [rng.choice(["zone", "class"])], "zones": rng.choice([[], ["a"]])}
                    payload = _json(decision)
                    decision_id = f"d-{observation}-{label}-{source}"
                    conn.execute("insert into scene_observation_decisions values(?,?,?,?)",
                                 (decision_id, observation, source, payload))
                    if rng.random() < 0.35:
                        conn.execute("insert into scene_retrospective_decisions values(?)", (decision_id,))
    return events, subjects, rng


def stored(conn):
    return (conn.execute("select event_id,payload_json from scene_alert_decisions order by event_id").fetchall(),
            conn.execute("select * from scene_alert_entries order by event_id,object_id,outcome").fetchall(),
            conn.execute("select * from scene_alert_state order by event_id").fetchall(),
            conn.execute("select * from scene_alert_dirty_events order by event_id").fetchall())


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    return EventStore(tmp_path_factory.mktemp("schema"))


@pytest.mark.parametrize("seed", range(150))
def test_refreshing_events_together_stores_what_refreshing_each_stored(tmp_path, store, seed):
    connections = []
    for name in ("reference", "many"):
        conn = sqlite3.connect(tmp_path / f"{name}.sqlite3")
        conn.row_factory = sqlite3.Row
        store_conn = sqlite3.connect(store.db_path)
        store_conn.backup(conn)
        store_conn.close()
        connections.append(conn)
    reference, many = connections
    for conn in connections:
        events, subjects, rng = fill(conn, seed)
    # A first refresh, then a change that keeps some state and drops the rest.
    for event_id in events:
        reference_refresh(reference, event_id)
    store._scene_refresh_alerts_many(many, events)
    change = random.Random(seed + 1000)
    moved = change.sample(range(1, 40), 4)
    pinned = change.sample(range(1, 40), 3)
    for conn in connections:
        for number in moved:
            conn.execute("update scene_observations set object_id=? where id=?",
                         (subjects[number % len(subjects)], f"o{number:03d}"))
        for number in pinned:
            conn.execute("insert or ignore into scene_retrospective_decisions select id from scene_observation_decisions "
                         "where observation_id=? and source='legacy'", (f"o{number:03d}",))
    expected = {event_id: reference_refresh(reference, event_id) for event_id in events}
    outcomes = {event_id: reference_outcomes(reference, event_id) for event_id in events}
    found = store._scene_refresh_alerts_many(many, events)
    assert {event_id: state.changed for event_id, state in found.items()} == expected
    assert {event_id: state.outcomes for event_id, state in found.items()} == outcomes
    assert stored(many) == stored(reference)
    for event_id, state in found.items():
        assert state.decision == json.loads(dict(stored(many)[0])[event_id])
    # And once more with nothing changed: nothing is reported changed.
    assert not any(state.changed for state in store._scene_refresh_alerts_many(many, events).values())


@pytest.mark.parametrize("seed", range(30))
def test_join_merges_only_valid_summaries_and_matches_rebuilding(store, seed, monkeypatch):
    from survng.app.event_store import scenes

    with store._connect() as conn:
        events, subjects, _ = fill(conn, seed)
        store._scene_refresh_alerts_many(conn, events)
        # A partial move before the join may have invalidated one event.
        stale = events[-1] if seed % 2 else None
        if stale is not None:
            conn.execute("delete from scene_alert_state where event_id=?", (stale,))
        retained, duplicate = subjects[:2]
        conn.execute("savepoint before_join")
        conn.execute("update scene_observations set object_id=? where object_id=?", (retained, duplicate))
        expected_queue = [r[0] for r in conn.execute("select event_id from scene_alert_dirty_events order by event_id")]
        expected = store._scene_refresh_alerts_many(conn, events)
        tables = stored(conn)
        conn.execute("rollback to before_join")
        rebuilt = []
        rebuild = scenes._rebuild_alert_entries

        def record(db, keys):
            rebuilt.extend(json.loads(keys))
            rebuild(db, keys)

        monkeypatch.setattr(scenes, "_rebuild_alert_entries", record)
        assert store._scene_join_subjects(conn, retained, duplicate, authority="operator")
        assert [r[0] for r in conn.execute("select event_id from scene_alert_dirty_events order by event_id")] == expected_queue
        actual = store._scene_refresh_alerts_many(conn, events)
        assert rebuilt == ([] if stale is None else [stale])
        assert actual == expected
        assert stored(conn) == tables
        conn.rollback()


def test_cached_outcomes_survive_only_retrospective_additions(tmp_path):
    store = EventStore(tmp_path)
    with store._connect() as conn:
        events, _, _ = fill(conn, 33)
        conn.execute("delete from scene_observation_decisions")
        owners = [conn.execute("select id from scene_observations where event_id=? limit 1",
                               (ev,)).fetchone()[0] for ev in events[:2]]
        a, b = owners
        live = {"label": "person", "alert_eligible": True}
        silent = {"label": "person", "alert_eligible": False}
        for obs in owners:
            store._scene_record_decision(conn, obs, silent, retrospective=True)
        store._scene_record_decision(conn, a, live)
        scans = []
        execute = conn.execute

        def watch(sql, *args):
            if sql == scenes.ALERT_LIVE_OUTCOMES_SQL:
                scans.append(json.loads(args[0]["events"]))
            return execute(sql, *args)

        conn.execute = watch

        def refresh():
            results = store._scene_refresh_alerts_many(conn, [1, 2])
            for ev, value in results.items():
                assert value.outcomes == reference_outcomes(conn, ev)
            return results

        initial = refresh()
        assert initial[1].outcomes and not initial[2].outcomes
        assert scans == [[1, 2]]
        refresh()
        # Mix two actual owners, an ignored live decision and a new
        # retrospective outcome. Empty live sets are cacheable too.
        extra = {**live, "zones": ["road"]}
        rows = [store._scene_decision_row(obs, item) for obs, item in ((a, live), (a, extra), (b, extra))]
        assert store._scene_store_decisions(conn, rows, True)
        assert refresh()[1].outcomes == initial[1].outcomes
        assert scans == [[1, 2]]
        conn.execute("savepoint before_pin")
        live_id = rows[0][0]
        conn.execute("insert into scene_retrospective_decisions values(?)", (live_id,))
        assert not refresh()[1].outcomes
        assert scans[-1] == [1]
        conn.execute("rollback to before_pin")
        conn.execute("release before_pin")
        assert refresh()[1].outcomes == initial[1].outcomes
        assert len(scans) == 2
        # A direct live insert and reassigning a retrospective mark must
        # invalidate both its old and new owners, even without a move.
        conn.execute("insert into scene_observation_decisions values(?,?,?,?)", (live_id+"-b", b, *rows[0][2:]))
        assert refresh()[2].outcomes
        assert scans[-1] == [2]
        conn.execute("update scene_retrospective_decisions set decision_id=? where decision_id=?",
                     (live_id+"-b", rows[1][0]))
        assert not refresh()[2].outcomes
        assert scans[-1] == [1, 2]
        conn.execute("delete from scene_retrospective_decisions where decision_id=?", (live_id+"-b",))
        assert refresh()[2].outcomes
        assert scans[-1] == [2]
        # An entirely live event in a mixed archive stays live through
        # automatic saves. The first retrospective addition changes that.
        conn.execute("delete from scene_retrospective_decisions where decision_id in "
                     "(select id from scene_observation_decisions where observation_id=?)", (a,))
        refresh()
        with_live = len(scans)
        store._scene_record_decision(conn, a, {**live, "zones": ["live"]})
        assert refresh()[1].outcomes
        assert len(scans) == with_live
        store._scene_record_decision(conn, a, {**live, "zones": ["late"]}, retrospective=True)
        assert refresh()[1].outcomes
        assert scans[with_live:] == [[1]]


def test_the_outcomes_read_back_are_text(tmp_path, store):
    """The live-outcome and superseded reads return each outcome as the text json_remove made.

    Both read ``json_remove(...)`` through a subquery or common table
    expression into ``json_array``. Were a SQLite upgrade to carry the JSON
    subtype through, the outcome would arrive as an object, stop matching
    the alert entries' text outcomes, and mark every alert retrospective.
    """
    conn = sqlite3.connect(tmp_path / "x.sqlite3")
    source = sqlite3.connect(store.db_path)
    source.backup(conn)
    source.close()
    conn.execute("insert into scene_incidents(id,state,revision,start_epoch,end_epoch) values('i','complete',1,0,200)")
    conn.execute("insert into scene_episodes(id,incident_id,camera_id,start_epoch,end_epoch,last_activity_epoch,"
                 "coverage_json) values('p','i','camera-01',0,200,100,'[]')")
    conn.execute("insert into scene_objects(id,episode_id) values('s','p')")
    conn.execute("insert into events(id,camera_id,kind,created_at,objects_json) "
                 "values(1,'camera-01','motion','2027-01-01T00:00:00+00:00','[]')")
    conn.execute("insert into scene_observations(id,event_id,episode_id,object_id,camera_id,captured_epoch,track_key,"
                 "object_index,payload_json,snapshot_path,recording_path) values('o',1,'p','s','camera-01',100,'',0,'{}','','')")
    payload = _json({"label": "person", "eligible": True, "reasons": [], "zones": ["a"]})
    conn.execute("insert into scene_observation_decisions values('x','o','explicit',?)", (payload,))
    conn.execute("insert into scene_observation_decisions values('l','o','legacy',?)", (payload,))
    conn.execute("insert into scene_retrospective_decisions values('x')")
    outcome = conn.execute("select json_remove(?,'$.label')", (payload,)).fetchone()[0]
    events = {"events": "[1]"}
    [live] = json.loads(conn.execute(scenes.ALERT_LIVE_OUTCOMES_SQL, events).fetchone()[0])
    [superseded] = json.loads(conn.execute(scenes.LIVE_SUPERSEDED_EVENTS_SQL, events).fetchone()[0])
    assert live == [1, "s", 0, outcome]
    assert superseded[-1] == outcome and isinstance(superseded[-1], str)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("hidden_time, retrospective, expected", [
    (100, False, "visible"), (100.001, False, "hidden"), (100, True, "hidden"),
])
def test_superseded_visibility_uses_only_the_newest_live_instant(tmp_path, reverse, hidden_time, retrospective, expected):
    store = EventStore(tmp_path)
    with store._connect() as conn:
        conn.execute("insert into scene_incidents(id,state,revision,start_epoch,end_epoch) values('i','complete',1,0,200)")
        conn.execute("insert into scene_episodes(id,incident_id,camera_id,start_epoch,end_epoch,last_activity_epoch,"
                     "coverage_json) values('p','i','cam',0,200,100,'{}')")
        conn.execute("insert into scene_objects(id,episode_id) values('s','p')")
        for event_id in (1, 2):
            conn.execute("insert into events(id,camera_id,kind,created_at,objects_json) "
                         "values(?,'cam','motion','2027-01-01T00:00:00+00:00','[]')", (event_id,))
        rows = [("hidden", 1, hidden_time, False), ("visible", 1, 100, True), ("other", 2, 101, True)]
        for obs, event_id, epoch, visible in reversed(rows) if reverse else rows:
            conn.execute("insert into scene_observations(id,event_id,episode_id,object_id,camera_id,captured_epoch,"
                         "track_key,payload_json,snapshot_path,recording_path) values(?,?,'p','s','cam',?,'',?,'','')",
                         (obs, event_id, epoch, _json({"confidence_eligible": visible})))
            store._scene_record_decision(conn, obs, {"label": "person", "incident_eligible": True},
                                         legacy=True, retrospective=retrospective and visible and event_id == 1)
            store._scene_record_decision(conn, obs, {"label": "person", "alert_eligible": True}, retrospective=True)
        if reverse:
            conn.execute("analyze")
        store._scene_refresh_alerts(conn, 1)
        states = store._scene_refresh_alerts_many(conn, [2, 1])
        assert not states[1].changed
        assert states[2].decision["live_superseded_objects"][0]["observation_id"] == "other"
        decision = states[1].decision
        assert decision["live_superseded_objects"][0]["observation_id"] == expected
        assert bool(notifying_subjects(visible_decision(decision, {"visible"}))) == (expected == "visible")


def test_legacy_fallback_only_scans_events_with_uncovered_live_subjects(tmp_path):
    store = EventStore(tmp_path)
    with store._connect() as conn:
        conn.execute("insert into scene_incidents(id,state,revision,start_epoch,end_epoch) values('i','complete',1,0,200)")
        conn.execute("insert into scene_episodes(id,incident_id,camera_id,start_epoch,end_epoch,last_activity_epoch,"
                     "coverage_json) values('p','i','cam',0,200,100,'{}')")
        conn.executemany("insert into scene_objects(id,episode_id) values(?,'p')", [("s",), ("t",)])
        for event_id in (1, 2, 3):
            conn.execute("insert into events(id,camera_id,kind,created_at,objects_json) "
                         "values(?,'cam','motion','2027-01-01T00:00:00+00:00','[]')", (event_id,))
            for subject in ("s", "t"):
                obs = f"{event_id}-{subject}"
                conn.execute("insert into scene_observations(id,event_id,episode_id,object_id,camera_id,captured_epoch,"
                             "track_key,payload_json,snapshot_path,recording_path) values(?,?,'p',?,'cam',100,'','{}','','')",
                             (obs, event_id, subject))
                store._scene_record_decision(conn, obs, {"label": "person", "incident_eligible": True}, legacy=True)
                # Event 3 has a legacy-only subject and retrospective
                # decisions on another subject. No legacy alert was displaced.
                if obs == "3-s":
                    continue
                store._scene_record_decision(conn, obs, {"label": "person", "alert_eligible": True}, retrospective=True)
                if obs != "2-s":
                    store._scene_record_decision(conn, obs, {"label": "person", "alert_eligible": False})

        execute = conn.execute
        scans = []

        def watch(sql, *args):
            if sql == scenes.LIVE_SUPERSEDED_EVENTS_SQL:
                scans.append(json.loads(args[0]["events"]))
            return execute(sql, *args)

        conn.execute = watch
        store._scene_refresh_alerts(conn, 1)
        assert scans == []
        states = store._scene_refresh_alerts_many(conn, [1, 2, 3])
        assert scans == [[2]]
        assert not states[3].decision.get("live_superseded_objects")
        legacy, = [o for o in states[3].decision["objects"] if o["object_id"] == "s"]
        assert legacy["observation_id"] == "3-s" and not legacy.get("retrospective")
        assert not states[1].changed and not states[1].decision.get("live_superseded_objects")
        assert [o["observation_id"] for o in states[2].decision["live_superseded_objects"]] == ["2-s"]
