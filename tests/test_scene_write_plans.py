"""Scene writes that run under the main write lock must use indexes.

Production timings attributed a 19 s write-lock hold to the acquisition
snapshot refresh (it walked every observation without a snapshot).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from survng.app.event_store import EventStore
from survng.app.event_store.incident_priority import _supporting_subjects
from survng.app.event_store.scene_acquisition import REFRESH_SAMPLE_OBSERVATION_SNAPSHOTS_SQL
from survng.app.event_store.scenes import JOIN_SUBJECT_ALIASES_SQL, MERGE_INCIDENT_ALIASES_SQL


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
                ("person", ["door", "path"]), ("car", ["road"]),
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
