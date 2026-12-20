from __future__ import annotations

import json
import random
import sqlite3

from survng.app.event_store.scenes import LIVE_SUPERSEDED_EVENTS_SQL

# The original single-event statement. It is kept here as the
# definition of the result: one row per subject and policy outcome whose
# explicit decisions all came from retrospective analysis.
REFERENCE_SQL = (
    "select o.object_id,d.payload_json,o.id observation_id,max(o.captured_epoch) "
    "from scene_observation_decisions d join scene_observations o on o.id=d.observation_id "
    "where o.event_id=? and d.source!='explicit' "
    "and not exists(select 1 from scene_retrospective_decisions r where r.decision_id=d.id) "
    "and exists(select 1 from scene_observation_decisions x join scene_observations xo on xo.id=x.observation_id "
    "where xo.event_id=o.event_id and xo.object_id=o.object_id and x.source='explicit') "
    "and not exists(select 1 from scene_observation_decisions x join scene_observations xo on xo.id=x.observation_id "
    "where xo.event_id=o.event_id and xo.object_id=o.object_id and x.source='explicit' "
    "and not exists(select 1 from scene_retrospective_decisions r where r.decision_id=x.id)) "
    "group by o.object_id,json_remove(d.payload_json,'$.label') order by o.object_id,max(o.captured_epoch)"
)


def _database() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        create table scene_observations (
            id text primary key, event_id integer, object_id text, captured_epoch real not null,
            payload_json text default '{}');
        create index scene_observation_event_time on scene_observations(event_id,captured_epoch);
        create table scene_observation_decisions (
            id text primary key, observation_id text not null, source text not null, payload_json text not null);
        create index scene_decision_observation on scene_observation_decisions(observation_id);
        create table scene_retrospective_decisions (decision_id text primary key);
    """)
    return conn


def _fill(conn: sqlite3.Connection, seed: int, observations: int) -> None:
    rng = random.Random(seed)
    # Subjects of each kind: explicit decisions all retrospective, some live,
    # none at all, and observations with no subject.
    subjects = [f"subject-{index}" for index in range(8)] + [None]
    epoch = 1000.0
    for index in range(observations):
        event_id = rng.choice([1, 1, 1, 2])
        subject = rng.choice(subjects)
        # Distinct times: the newest observation of a group is then unambiguous.
        epoch += rng.uniform(0.1, 1.0)
        observation = f"observation-{index}"
        conn.execute("insert into scene_observations(id,event_id,object_id,captured_epoch) values(?,?,?,?)", (observation, event_id, subject, epoch))
        for number in range(rng.choice([0, 1, 1, 2])):
            decision = f"decision-{index}-{number}"
            explicit = rng.random() < 0.4
            payload = json.dumps({
                "label": rng.choice(["person", "car"]),
                "eligible": rng.random() < 0.5,
                "reasons": [rng.choice(["zone", "class", "size"])],
                "zones": [],
            })
            conn.execute(
                "insert into scene_observation_decisions values(?,?,?,?)",
                (decision, observation, "explicit" if explicit else "legacy", payload),
            )
            # Subjects 0-2 only ever get retrospective explicit decisions.
            always = explicit and subject in {"subject-0", "subject-1", "subject-2"}
            if always or rng.random() < 0.2:
                conn.execute("insert into scene_retrospective_decisions values(?)", (decision,))


def _actual(conn, event_id):
    rows = json.loads(conn.execute(LIVE_SUPERSEDED_EVENTS_SQL, {"events": json.dumps([event_id])}).fetchone()[0])
    return [(subject, payload, obs) for _, _, subject, payload, obs, _ in sorted(rows)]


def test_live_superseded_outcomes_match_the_statement_it_replaced() -> None:
    found = 0
    for seed in range(12):
        conn = _database()
        _fill(conn, seed, observations=150)
        for event_id in (1, 2, 3):
            expected = conn.execute(REFERENCE_SQL, (event_id,)).fetchall()
            actual = _actual(conn, event_id)
            assert sorted(actual) == sorted(row[:3] for row in expected)
            found += len(expected)
    # The data must exercise the case, not only the empty answer.
    assert found > 20


def test_live_superseded_outcomes_ignore_subjects_with_a_live_explicit_decision() -> None:
    conn = _database()
    payload = json.dumps({"label": "car", "eligible": True, "reasons": [], "zones": []})
    conn.executemany("insert into scene_observations(id,event_id,object_id,captured_epoch) values(?,?,?,?)", [
        ("a1", 1, "only-retrospective", 10.0), ("a2", 1, "only-retrospective", 11.0),
        ("b1", 1, "live-explicit", 12.0), ("b2", 1, "live-explicit", 13.0),
        ("c1", 1, None, 14.0), ("c2", 1, None, 15.0),
    ])
    conn.executemany("insert into scene_observation_decisions values(?,?,?,?)", [
        ("a1-legacy", "a1", "legacy", payload), ("a2-explicit", "a2", "explicit", payload),
        ("b1-legacy", "b1", "legacy", payload), ("b2-explicit", "b2", "explicit", payload),
        ("c1-legacy", "c1", "legacy", payload), ("c2-explicit", "c2", "explicit", payload),
    ])
    conn.executemany("insert into scene_retrospective_decisions values(?)", [("a2-explicit",), ("c2-explicit",)])

    rows = _actual(conn, 1)

    # An observation with no subject is nobody's legacy outcome.
    assert [(row[0], row[2]) for row in rows] == [("only-retrospective", "a1")]
