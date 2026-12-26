"""Scene writes that run under the main write lock must use indexes.

Production timings attributed a 19 s write-lock hold to the acquisition
snapshot refresh (it walked every observation without a snapshot).
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from random import Random

import pytest

from survng.app.event_store import EventStore
from survng.app.event_store.incident_priority import _supporting_subjects
from survng.app.event_store.scene_acquisition import REFRESH_SAMPLE_OBSERVATION_SNAPSHOTS_SQL
from survng.app.event_store.scenes import JOIN_SUBJECT_ALIASES_SQL, MERGE_INCIDENT_ALIASES_SQL, OPEN_EPISODE_SQL
from survng.app.main_database import MainDatabaseConnection


def _plan(db_path: Path, sql: str) -> list[str]:
    connection = sqlite3.connect(db_path)
    try:
        return [row[3] for row in connection.execute("explain query plan " + sql, ("a", "b"))]
    finally:
        connection.close()


@pytest.mark.parametrize("analyzed", [False, True])
def test_priority_lookup_work_depends_on_requested_ids(tmp_path: Path, analyzed: bool) -> None:
    store = EventStore(tmp_path)
    with store._connect() as connection:
        connection.executemany(
            "insert into acquired_observations values(?,?,?,?,'','')",
            ((f"old-{i}", "gate", i, '{}') for i in range(5_000)),
        )
        connection.executemany(
            "insert into acquired_observations values(?,?,0,?,'','')",
            [("a", "gate", '{"label":" Person "}'), ("b", "yard", '{"label":"dog"}'),
             ("c", "gate", '{"label":"CAR"}')],
        )
        if analyzed:
            connection.execute("analyze")
        ticks = 0

        def tick() -> int:
            nonlocal ticks
            ticks += 1
            return 0

        # Ties in priority are resolved in observation ID order.
        zones = {"c": ["road"], "missing": [], "b": ["yard"], "a": ["door", "path"]}
        connection.set_progress_handler(tick, 100)
        try:
            assert list(_supporting_subjects(connection, "gate", zones)) == [
                ("a", "person", ["door", "path"]), ("c", "car", ["road"]),
            ]
            assert list(_supporting_subjects(connection, "gate", {})) == []
        finally:
            connection.set_progress_handler(None, 0)
        assert ticks < 30


def test_scene_write_statements_search_indexes(tmp_path: Path) -> None:
    store = EventStore(tmp_path)

    refresh = _plan(store.db_path, REFRESH_SAMPLE_OBSERVATION_SNAPSHOTS_SQL)
    assert not any("acquired_observation_snapshot" in step for step in refresh), refresh
    assert any(
        step.startswith("SEARCH acquired_observations USING INDEX sqlite_autoindex")
        for step in refresh
    ), refresh

    steps = _plan(store.db_path, JOIN_SUBJECT_ALIASES_SQL)
    assert not any(step.startswith("SCAN ") for step in steps), steps
    assert any("scene_track_alias_object" in step for step in steps), steps


@pytest.mark.parametrize("upgrade", [False, True])
def test_incident_merge_seeks_aliases_by_destination(tmp_path: Path, upgrade: bool) -> None:
    store = EventStore(tmp_path)
    if upgrade:
        with store._connect() as conn:
            conn.execute("drop index if exists scene_aliases_incident")
            conn.executemany("insert into scene_aliases values(?,?)", [("old", "b"), ("older", "b")])
        store = EventStore(tmp_path)
    steps = _plan(store.db_path, MERGE_INCIDENT_ALIASES_SQL)
    assert any(step.startswith("SEARCH scene_aliases USING INDEX scene_aliases_incident") for step in steps), steps


def test_acquisition_refresh_still_fills_only_missing_snapshots(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    with sqlite3.connect(store.db_path) as connection:
        connection.executemany(
            "insert into acquired_observations values(?,?,?,?,?,?)",
            [("o1", "gate", 1.0, "{}", "", ""), ("o2", "gate", 1.0, "{}", "kept.jpg", ""),
             ("o3", "gate", 1.0, "{}", "", "")],
        )
        connection.executemany(
            "insert into acquired_sample_observations values(?,?)",
            [("s1", "o1"), ("s1", "o2"), ("s2", "o3")],
        )
        connection.execute(REFRESH_SAMPLE_OBSERVATION_SNAPSHOTS_SQL, ("new.jpg", "s1"))
        rows = dict(connection.execute("select id, snapshot_path from acquired_observations"))

    assert rows == {"o1": "new.jpg", "o2": "kept.jpg", "o3": ""}


def _looks(count: int) -> list[dict]:
    return [
        {"label": label, "confidence": 0.9, "captured_at_epoch": 1000 + index / 2, "frame_source": "recorded_main",
         "box": {"x1": left + index, "y1": 20, "x2": left + 40 + index, "y2": 90}, "scene_track_key": label,
         "detection_frame_width": 640, "detection_frame_height": 360, "zones": ["Drive"], "alert_eligible": True}
        for index in range(count) for label, left in (("person", 20), ("car", 200), ("dog", 400))
    ]


def test_replaying_an_incident_does_not_query_per_observation(tmp_path: Path, monkeypatch) -> None:
    """One refinement of a busy incident ran about 1,300 statements under the write lock."""
    store = EventStore(tmp_path)
    event = store.add_event("gate", "motion", created_at="1970-01-01T00:16:40+00:00")

    def refine(count: int) -> int:
        observations = _looks(count)
        calls = 0
        execute = MainDatabaseConnection._execute

        def counted(connection, call, sql, parameters):
            nonlocal calls
            calls += 1
            return execute(connection, call, sql, parameters)

        with monkeypatch.context() as patch:
            patch.setattr(MainDatabaseConnection, "_execute", counted)
            store.refine_event_evidence(event["id"], snapshot_path="", recording_path="", objects_json=json.dumps(
                [{"status": "scene_observations", "observations": observations}]))
        with store._connect() as connection:
            assert connection.execute("select count(*) from scene_observations").fetchone()[0] == len(observations)
            assert connection.execute("select count(*) from scene_objects").fetchone()[0] == 3
            assert connection.execute("select count(*) from scene_observation_zones").fetchone()[0] == len(observations)
        return calls

    first = refine(5)
    # Thirty-five more looks of three subjects, then the same forty again.
    assert refine(40) <= first + 10
    assert refine(40) <= first + 10


def test_association_reads_each_episode_once(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    event = store.add_event("gate", "motion", created_at="1970-01-01T00:16:40+00:00")
    before = store.scene_incident(event_id=event["id"])["revision"]
    samples = []
    for index in range(6):
        observation = {"label": "person", "confidence": 0.9, "captured_at_epoch": 1001 + index,
                       "box": {"x1": 20, "y1": 20, "x2": 60, "y2": 90}}
        samples.append(store.acquire_scene_sample(
            sample_id=f"live-{index}", camera_id="gate", captured_epoch=1001 + index, source="live_discovery",
            status="complete", observations=[observation])["id"])
    [update] = store.associate_scene_samples(samples)
    incident = store.scene_incident(event_id=event["id"])
    assert incident["revision"] == update["revision"] == before + 1
    assert sum(subject["observation_count"] for subject in incident["scene_objects"]) == 6


def test_settling_with_nothing_due_does_not_wait_for_the_event_writer(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    store.add_event("gate", "motion", created_at="1970-01-01T00:16:40+00:00")
    store.settle_scene_incidents(now=2000)
    with sqlite3.connect(store.db_path) as connection:
        assert connection.execute("select state from scene_incidents").fetchone()[0] == "complete"
    plan = _plan(store.db_path, "select id from scene_incidents where state='active' and ?!=?")
    assert any("scene_incident_active" in step for step in plan), plan

    finished = threading.Event()
    with store._lock:
        worker = threading.Thread(target=lambda: (store.settle_scene_incidents(now=2000), finished.set()))
        worker.start()
        settled = finished.wait(5)
    worker.join(5)
    assert settled


def test_open_episode_lookup_matches_the_full_scan_without_reading_history(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    random = Random(7)
    with store._connect() as conn:
        for index in range(3000):
            start = float(random.randrange(0, 400_000))
            # Lengths straddle the 900-second bound of the long-episode index.
            length = random.choice([0, 20, 899.5, 900, 900.5, 4000, 90_000 if index % 40 == 0 else 60])
            state = random.choice(["active", "complete", "complete", "unconfirmed"])
            conn.execute("insert into scene_incidents(id,start_epoch,end_epoch,state) values(?,?,?,?)",
                         (f"i{index}", start, start + length, state))
            conn.execute(
                "insert into scene_episodes(id,incident_id,camera_id,start_epoch,end_epoch,last_activity_epoch,"
                "coverage_json,boundary_locked) values(?,?,?,?,?,?,'{}',?)",
                (f"e{index}", f"i{index}", random.choice(["gate", "yard"]), start, start + length, start + length,
                 int(random.random() < .2)))

    def lookup(conn, at):
        return conn.execute(OPEN_EPISODE_SQL, {
            "camera": "gate", "latest": at + 45, "active_after": at - 45, "earliest": at - 946}).fetchone()

    with store._connect() as conn:
        matched = 0
        for _ in range(400):
            at = float(random.randrange(0, 500_000))
            expected = conn.execute(
                "select p.* from scene_episodes p join scene_incidents i on i.id=p.incident_id "
                "where i.state!='unconfirmed' and p.camera_id='gate' and p.boundary_locked=0 "
                "and p.start_epoch<=? and p.last_activity_epoch>=? "
                "order by p.start_epoch desc,p.end_epoch desc,p.rowid desc limit 1", (at + 45, at - 45)).fetchone()
            found = lookup(conn, at)
            assert (tuple(found) if found else None) == (tuple(expected) if expected else None)
            matched += expected is not None
        assert 0 < matched < 400

        conn.execute("delete from scene_episodes where last_activity_epoch-start_epoch>900")
        steps = [0]
        conn.set_progress_handler(lambda: steps.__setitem__(0, steps[0] + 1) or 0, 100)
        assert lookup(conn, 10_000_000.0) is None
        assert steps[0] < 5


@pytest.mark.parametrize("upgrade", [False, True])
def test_identity_linking_reads_only_its_own_events_activity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, upgrade: bool,
) -> None:
    """Production held the write lock for over a second reading every admission."""
    store = EventStore(tmp_path)
    if upgrade:
        with store._connect() as connection:
            connection.execute("drop index scene_activity_admission_event")
        store = EventStore(tmp_path)
    person = {
        "label": "person", "confidence": .9, "captured_at_epoch": 1_780_000_000,
        "detection_frame_width": 1000, "detection_frame_height": 500,
        "box": {"x1": 100, "y1": 100, "x2": 200, "y2": 300},
    }
    event = store.add_event(
        "gate", "motion", created_at="2026-05-28T20:26:40+00:00",
        objects_json=json.dumps([{"status": "scene_observations", "observations": [person]}]),
    )
    statements: list[str] = []
    connect = store._connect

    def traced(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(store, "_connect", traced)
    store.update_scene_identities(event["id"], [{"identity_id": 7, "status": "confirmed"}])
    monkeypatch.undo()

    lookups = [sql for sql in statements if "scene_activity_admissions" in sql]
    assert lookups
    with store._connect() as connection:
        for sql in lookups:
            plan = [row[3] for row in connection.execute("explain query plan " + sql)]
            assert not any(step.startswith("SCAN") for step in plan), plan
