"""Scene writes that run under the main write lock must use indexes.

Production timings attributed a 19 s write-lock hold to the acquisition
snapshot refresh (it walked every observation without a snapshot) and 3-4 s
holds to subject joins (full scans of appearance_embeddings).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from survng.app.appearance_index import AppearanceIndex
from survng.app.event_store import EventStore
from survng.app.event_store.incident_priority import _supporting_subjects
from survng.app.event_store.scene_acquisition import REFRESH_SAMPLE_OBSERVATION_SNAPSHOTS_SQL
from survng.app.event_store.scenes import (
    JOIN_SUBJECT_ALIASES_SQL,
    JOIN_SUBJECT_EMBEDDINGS_SQL,
    JOIN_SUBJECT_SIGHTINGS_SQL,
    JOIN_SUBJECT_SPAN_SQL,
    SUBJECT_NOT_LIVE_SQL,
)


def test_tracking_polls_do_not_scan_archived_incidents_or_jobs(tmp_path: Path) -> None:
    from unittest.mock import patch

    from survng.app.database_polling import database_polling_session, polling_connection

    store = EventStore(tmp_path)
    queries = []
    with database_polling_session(), polling_connection(store.db_path) as reader:
        reader.set_trace_callback(queries.append)
        assert store.next_scene_analysis_delay_seconds("gate") is None
    with store._connect() as writer:
        writer.set_trace_callback(queries.append)
        store._defer_lapsed_demand(writer, 1000.)
    writer = store._connect()
    writer.set_trace_callback(queries.append)
    with patch.object(store, "_connect", return_value=writer):
        store.settle_scene_incidents(1000.)

    def plan(start):
        query = next(sql for sql in queries if sql.lstrip().startswith(start))
        return " ".join(_plan(store.db_path, query, ()))

    blockers = plan("with blockers")
    assert "scene_analysis_jobs_camera" in blockers and "scene_analysis_jobs_demand_running" in blockers
    assert "SCAN scene_analysis_jobs" not in blockers and "SCAN job" not in blockers
    assert "scene_analysis_jobs_demand_queued" in plan("update scene_analysis_jobs")
    assert "scene_incidents_active" in plan("select i.id from scene_incidents")


def test_episode_link_probes_are_clustered_after_upgrade(tmp_path: Path) -> None:
    from unittest.mock import patch

    store = EventStore(tmp_path)
    event = store.add_event("gate", "motion", objects_json=(
        '[{"label":"person","confidence":0.8,"temporal_observations":5,'
        '"box":{"x1":10,"y1":15,"x2":35,"y2":45}}]'
    ))
    with store._connect() as conn:
        episode, at = conn.execute("select id,start_epoch from scene_episodes").fetchone()
        # Reopen a populated store with only the original sample-first key.
        conn.execute("drop index if exists acquired_episode_samples")
        conn.executemany(
            "insert into acquired_samples values(?,'gate',?,'tracking','complete','{}','','',0)",
            [(f"old-{i}", at - i) for i in range(500)],
        )
        conn.execute("insert into acquired_sample_episodes select id,? from acquired_samples where id like 'old-%'",
                     (episode,))

    store = EventStore(tmp_path)
    with store._connect() as conn:
        columns = [row[2] for row in conn.execute("pragma index_info(acquired_episode_samples)")]
        assert columns == ["episode_id", "sample_id"]
        assert conn.execute("select count(*) from acquired_sample_episodes").fetchone()[0] == 501
        conn.execute("insert into acquired_samples values('late','gate',?,'tracking','complete','{}','','',0)", (at,))
        window = {"camera": "gate", "episode": episode, "start": at - 500, "end": at}
        for analyzed in (False, True):
            if analyzed:
                conn.execute("analyze")
            for checkpoint in (False, True):
                reads = []
                conn.set_trace_callback(reads.append)
                assert store._unlinked_context_ids(conn, window, checkpoint) == ["late"]
                conn.set_trace_callback(None)
                query, = reads
                plan = [r[3] for r in conn.execute("explain query plan " + query)]
                assert any("SEARCH a USING COVERING INDEX acquired_episode_samples" in step for step in plan), plan
                assert any("SEARCH s USING COVERING INDEX acquired_sample_camera_id" in step for step in plan), plan
                assert not any("TEMP B-TREE" in step for step in plan), plan
        # A legacy binary key cannot be put into a JSON aggregate. It must
        # not prevent the worker from processing the valid text ID beside it.
        conn.execute("insert into acquired_samples values(?,'gate',?,'tracking','complete','{}','','',0)",
                     (b"legacy", at))
        conn.execute(
            "insert into scene_context_projection_jobs(episode_id,anchor_event_id,context_start,context_end,created_at) "
            "values(?,?,?,?,?)", (episode, event["id"], at - 500, at, at),
        )

    # The durable worker reads rows directly and must use the same layout.
    writer = store._connect()
    reads = []
    writer.set_trace_callback(reads.append)
    with patch.object(store, "_connect", return_value=writer):
        assert store.project_pending_scene_context() > 0
    assert store.project_pending_scene_context() == 0
    with store._connect() as conn:
        assert conn.execute("select 1 from acquired_sample_episodes where sample_id='late'").fetchone()
    query = next(sql for sql in reads if "from acquired_sample_episodes a " in sql)
    assert any("SEARCH a USING COVERING INDEX acquired_episode_samples" in step
               for step in _plan(store.db_path, query, ()))


def test_tracking_and_repair_page_reads_use_index_probes(tmp_path: Path) -> None:
    from survng.app.event_store.scene_repair import REPAIR_PAGES_SQL
    from survng.app.event_store.store import TRACKING_CHILD_PAGES_SQL, TRACKING_PAGES_SQL

    store = EventStore(tmp_path)
    with store._connect() as conn:
        hints = dict.fromkeys(("samples", "observations", "decisions"), '["a","b"]')
        tracking = [r[3] for r in conn.execute("explain query plan " + TRACKING_PAGES_SQL, hints)]
        hints["measurements"] = '["m"]'
        children = [r[3] for r in conn.execute("explain query plan " + TRACKING_CHILD_PAGES_SQL, hints)]
        repair = [r[3] for r in conn.execute("explain query plan " + REPAIR_PAGES_SQL, ("[1,2]",))]
    # Earlier samples, observations and their decisions must touch the table
    # pages needed by replay, while retaining a keyed seek for each probe.
    assert sum("SEARCH x USING" in step for step in tracking) == 14, tracking
    assert sum("SEARCH x USING INDEX" in step for step in tracking) == 5, tracking
    for table in ("o", "m"):
        assert any(f"SEARCH {table} USING INDEX" in step for step in children), children
    assert any("SEARCH a USING" in step for step in children), children
    for table in ("o", "d", "r"):
        assert any(f"SEARCH {table} USING" in step for step in repair), repair


def test_tracking_prefetch_bounds_established_sample_probes(tmp_path: Path) -> None:
    from survng.app.event_store.store import TRACKING_ADMISSION_PAGES_SQL

    store = EventStore(tmp_path)
    event = store.add_event(camera_id="gate", kind="motion")
    params = {"event_id": event["id"]}
    with store._connect() as conn:
        conn.execute(
            "with recursive i(v) as (values(1) union all select v+1 from i where v<5000) "
            "insert into acquired_samples select cast(v as text),'gate',0,'tracking','complete','{}','','',0 from i"
        )
        conn.execute("update scene_activity_decisions set sample_ids_json="
                     "(select json_group_array(id) from acquired_samples where captured_epoch=0)")
        conn.execute("insert into acquired_sample_events select id,:event_id from acquired_samples "
                     "where captured_epoch=0", params)
        for analyzed in (False, True):
            if analyzed:
                conn.execute("analyze")
            plan = [r[3] for r in conn.execute("explain query plan " + TRACKING_ADMISSION_PAGES_SQL, params)]
            for table in ("scene_event_establishment", "scene_decision_samples", "s", "e"):
                assert any(f"SEARCH {table} USING" in step for step in plan), plan
            assert not any("TEMP B-TREE" in step for step in plan), plan
            assert tuple(conn.execute(TRACKING_ADMISSION_PAGES_SQL, params).fetchone()) == (2048, 2048)


def test_tracking_prefetch_uses_sample_index_even_with_skewed_statistics(tmp_path: Path) -> None:
    from survng.app.event_store.store import TRACKING_CHILD_PAGES_SQL, TRACKING_PAGES_SQL

    store = EventStore(tmp_path)
    with store._connect() as conn:
        conn.execute("insert into acquired_samples values('many','gate',0,'tracking','complete','{}','','',0)")
        conn.execute(
            "with recursive i(v) as (values(1) union all select v+1 from i where v<20000) "
            "insert into scene_activity_measurements select cast(v as text),'many','{}',0 from i"
        )
        conn.execute("insert into acquired_observations select id,'gate',0,'{}','','' from scene_activity_measurements")
        conn.execute("insert into acquired_sample_observations select 'many',id from acquired_observations")
        conn.execute("analyze")
        hints = {"samples": '["missing","many"]', "measurements": '["1"]', "observations": '[]', "decisions": '[]'}
        plan = [r[3] for r in conn.execute("explain query plan " + TRACKING_CHILD_PAGES_SQL, hints)]
        # An automatic covering index would read every measurement before
        # applying the limit, even when the requested sample is absent.
        assert any("SEARCH m USING INDEX scene_measurement_sample" in step for step in plan), plan
        assert any("SEARCH a USING COVERING INDEX" in step for step in plan), plan
        assert tuple(conn.execute(TRACKING_CHILD_PAGES_SQL, hints).fetchone()) == (1, 100, 100, 1)
        # The first probe only needs to visit the index once for each key.
        assert tuple(conn.execute(TRACKING_PAGES_SQL, hints).fetchone())[1:5] == (1, 0, 0, 1)


def _plan(db_path: Path, sql: str, parameters: tuple = ("a", "b")) -> list[str]:
    connection = sqlite3.connect(db_path)
    try:
        return [row[3] for row in connection.execute("explain query plan " + sql, parameters)]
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
    AppearanceIndex(store.db_path)

    refresh = _plan(store.db_path, REFRESH_SAMPLE_OBSERVATION_SNAPSHOTS_SQL)
    assert not any("acquired_observation_snapshot" in step for step in refresh), refresh
    assert any(
        step.startswith("SEARCH acquired_observations USING INDEX sqlite_autoindex")
        for step in refresh
    ), refresh

    for sql, index in (
        (JOIN_SUBJECT_EMBEDDINGS_SQL, "idx_appearance_scene_object"),
        (JOIN_SUBJECT_ALIASES_SQL, "scene_track_alias_object"),
    ):
        steps = _plan(store.db_path, sql)
        assert not any(step.startswith("SCAN ") for step in steps), steps
        assert any(index in step for step in steps), steps


def test_subject_join_check_seeks_each_subject_by_time(tmp_path: Path) -> None:
    """The check once compared every sighting of one subject with every sighting of the other."""
    store = EventStore(tmp_path)
    for sql, parameters in (
        (JOIN_SUBJECT_SPAN_SQL, ("a", "a")),
        (JOIN_SUBJECT_SIGHTINGS_SQL, ("a", 1.0, 2.0)),
    ):
        steps = _plan(store.db_path, sql, parameters)
        searches = [step for step in steps if "scene_observations" in step]
        assert searches and all(
            step.startswith("SEARCH ") and "scene_observation_object (object_id=?" in step for step in searches
        ), steps
    assert any("captured_epoch>? AND captured_epoch<?" in step
               for step in _plan(store.db_path, JOIN_SUBJECT_SIGHTINGS_SQL, ("a", 1.0, 2.0)))


def test_continuation_checks_trust_only_in_the_time_window(tmp_path: Path) -> None:
    from survng.app.event_store.scenes import _continuation_rows

    store = EventStore(tmp_path)
    with store._connect() as conn:
        reads = []
        conn.set_trace_callback(reads.append)
        assert _continuation_rows(conn, "episode", 12, 34) == []
        conn.set_trace_callback(None)
    query, = reads
    steps = _plan(store.db_path, query, ())
    assert any("scene_observation_episode (episode_id=? AND captured_epoch>? AND captured_epoch<?)" in step
               for step in steps), steps


def test_live_only_subject_lookup_reads_one_subject(tmp_path: Path) -> None:
    """Asked of a candidate subject when untrusted live geometry is involved."""
    store = EventStore(tmp_path)
    steps = _plan(store.db_path, SUBJECT_NOT_LIVE_SQL, ("subject",))
    assert steps and all(step.startswith("SEARCH ") and "(object_id=?)" in step for step in steps), steps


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
