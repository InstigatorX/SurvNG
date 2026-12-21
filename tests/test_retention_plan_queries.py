"""Retention planning reads index pages, not table rows.

Production timing (InstigatorX/SurvNG retention probe): the recording plan
took 93 s on a 2.6 GB recording index, scanning a non-covering index and
reading every segment's table row; the snapshot plan and candidate scan took
10-25 s reading every snapshot-bearing event row (with its objects_json).
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from survng.app.config import CameraConfig, RecordingRetentionConfig
from survng.app.event_store import EventStore
from survng.app.main_database import closing_connection_factory, database_metrics
from survng.app.recording_process.index import RecordingIndexMixin
from survng.app.recording_retention import (
    EXPIRED_TOTALS_SQL,
    GROUP_TOTALS_SQL,
    PROTECTED_EXPIRED_SQL,
    RETENTION_TOTALS_INDEX,
    RecordingRetentionService,
)

DAY = 86400.0


class _Index(RecordingIndexMixin):
    def __init__(self, root: Path) -> None:
        self.index_path = root / "recordings.sqlite3"
        self.recordings_dir = root / "recordings"
        self.media_storage = None


def _recording_index(tmp_path: Path) -> Path:
    index = _Index(tmp_path)
    index._init_recording_index()
    return index.index_path


def _connect(path: Path):
    def connect() -> sqlite3.Connection:
        connection = sqlite3.connect(path)
        connection.row_factory = sqlite3.Row
        return connection
    return connect


def _insert_clips(index: Path, clips: list[tuple[str, str, int, int, str]]) -> None:
    with sqlite3.connect(index) as conn:
        conn.executemany(
            "insert into recordings(path, camera_id, source, name, size_bytes, modified_at, "
            "start_epoch, duration_seconds, end_epoch, location_id) "
            "values (?, ?, 'main', 'clip.mp4', 1, 0, ?, 1, ?, ?)",
            clips,
        )


def _plan_steps(connection: sqlite3.Connection, sql: str) -> list[str]:
    return [row[3] for row in connection.execute("explain query plan " + sql)]


def test_recording_totals_come_from_the_covering_index(tmp_path: Path) -> None:
    path = _recording_index(tmp_path)
    connection = sqlite3.connect(path)
    connection.execute(
        "create temp table retention_policy (camera_id text not null, source text not null, "
        "cutoff real not null, primary key (camera_id, source)) without rowid"
    )
    connection.execute("create temp table retention_protected (path text primary key) without rowid")

    totals = _plan_steps(connection, GROUP_TOTALS_SQL.format(hint=f"INDEXED BY {RETENTION_TOTALS_INDEX}"))
    expired = _plan_steps(connection, EXPIRED_TOTALS_SQL.format(
        hint=f"INDEXED BY {RETENTION_TOTALS_INDEX}", protection="",
    ))
    protected = _plan_steps(connection, PROTECTED_EXPIRED_SQL)
    indexes = [row[1] for row in connection.execute("pragma index_list(recordings)")]

    assert any(f"COVERING INDEX {RETENTION_TOTALS_INDEX}" in step for step in totals), totals
    assert not any("policy" in step for step in totals), totals
    assert any(f"SEARCH r USING COVERING INDEX {RETENTION_TOTALS_INDEX}" in step
               and "end_epoch<?" in step for step in expired), expired
    assert protected[0] == "SCAN protected", protected  # protected paths drive the join
    assert "recordings_retention_expiry" not in indexes  # superseded by the covering index


def test_totals_seek_stream_boundaries_and_preserve_extrema(tmp_path: Path) -> None:
    path = _recording_index(tmp_path)
    # The earliest start need not have the earliest end. Include a skewed
    # stream and keys that would be lost by a nonempty initial seek.
    with _connect(path)() as conn:
        conn.executemany(
            "insert into recordings(path, camera_id, source, name, size_bytes, "
            "modified_at, start_epoch, duration_seconds, end_epoch) "
            "values (?, ?, ?, 'clip', ?, 0, ?, 1, ?)",
            [
                ("long", "a", "live", 11, -10, 50000),
                ("empty", "", "main", 12, 12, 13),
                ("unknown", "a", "other", 13, 0, 1),
                ("short", "z", "live", 7, 4, 5),
                *((str(i), "a", "live", 3, i, i + 1) for i in range(10000)),
            ],
        )
        expected = [tuple(r) for r in conn.execute(GROUP_TOTALS_SQL.format(hint=""))]
        steps = 0

        def tick() -> int:
            nonlocal steps
            steps += 100
            return 0

        conn.set_progress_handler(tick, 100)
        groups, hint = RecordingRetentionService._group_totals(conn)
        conn.set_progress_handler(None, 0)
        assert [tuple(row) for row in groups] == expected
        assert RETENTION_TOTALS_INDEX in hint
        # Leave room for VM differences. The old grouped min/max scan takes
        # about 200k instructions for this fixture.
        assert steps < 120_000
        conn.execute("drop index recordings_range")
        fallback, _ = RecordingRetentionService._group_totals(conn)
        assert [tuple(row) for row in fallback] == expected


def test_daily_totals_reuse_and_recheck_retired_buckets(tmp_path: Path) -> None:
    path = _recording_index(tmp_path)
    _insert_clips(path, [(str(i), "gate", i, i + 1, "default") for i in range(40_000)])
    ticks = 0

    def measure():
        nonlocal ticks
        ticks += 1
        return 0

    class Measured(sqlite3.Connection):
        def set_progress_handler(self, callback, interval):
            # Keep the counter active when the planner installs cancellation.
            super().set_progress_handler(lambda: measure() or (callback and callback()), 100)

    def connect():
        c = sqlite3.connect(path, factory=Measured)
        c.row_factory = sqlite3.Row
        c.set_progress_handler(lambda: 0, 100)
        return c

    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", connect, RecordingRetentionConfig(main_days=7),
    )

    def totals():
        plan = service.plan(now_epoch=4 * DAY)["indexed"]
        return plan["file_count"], plan["bytes"]

    assert totals() == (40000, 40000)
    first = ticks
    ticks = 0
    assert totals() == (40000, 40000)
    assert ticks < first // 5
    with sqlite3.connect(path) as writer:
        writer.execute("update recordings set size_bytes=20, end_epoch=? where path='1'", (DAY,))
        writer.execute("delete from recordings where path='2'")
    assert totals() == (39999, 40018)
    with sqlite3.connect(path) as writer:
        # REPLACE does not fire a delete trigger for the conflicting path.
        writer.execute("pragma recursive_triggers=off")
        writer.execute("insert or replace into recordings(path,camera_id,source,name,size_bytes,modified_at,"
                       "start_epoch,duration_seconds,end_epoch) values ('3','yard','main','x',10,0,0,1,?)",
                       (2 * DAY,))
    assert totals() == (39999, 40027)
    with sqlite3.connect(path) as writer:
        writer.execute("update or replace recordings set path='4' where path='3'")
    assert totals() == (39998, 40026)


def test_changed_day_is_reread_with_expiry_and_a_new_stream(tmp_path: Path) -> None:
    path = _recording_index(tmp_path)
    _insert_clips(path, [("one", "gate", 0, 5, "default"), ("two", "gate", 5, 10, "default")])
    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", _connect(path), RecordingRetentionConfig(main_days=7),
    )
    prepare = service._totals.prepare

    def concurrent(connect, stopping):
        ready = prepare(connect, stopping)
        assert ready is not None
        with sqlite3.connect(path, timeout=0) as writer:
            writer.execute("update recordings set size_bytes=9 where path='one'")
            writer.execute("update recordings set camera_id='yard',end_epoch=? where path='two'", (9 * DAY,))
        return ready

    service._totals.prepare = concurrent
    plan = service.plan(now_epoch=10 * DAY)
    assert [(r["camera_id"], r["bytes"], r["expired_bytes"]) for r in plan["per_camera"]] == [
        ("gate", 9, 9), ("yard", 1, 0),
    ]


def test_drop_revision_trigger_falls_back_to_uncached_totals(tmp_path: Path) -> None:
    path = _recording_index(tmp_path)
    _insert_clips(path, [("one", "gate", 0, 5, "default")])
    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", _connect(path), RecordingRetentionConfig(),
    )
    assert service.plan()["indexed"]["bytes"] == 1
    with sqlite3.connect(path) as writer:
        definition = writer.execute(
            "select sql from sqlite_schema where name='retention_days_update'"
        ).fetchone()[0]
        writer.execute("drop trigger retention_days_update")
        writer.execute("update recordings set size_bytes=9")
    assert service.plan()["indexed"]["bytes"] == 9
    with sqlite3.connect(path) as writer:
        writer.execute(definition)
    assert service.plan()["indexed"]["bytes"] == 9


def test_totals_do_not_rewrite_markers_on_rescan(tmp_path: Path) -> None:
    path = _recording_index(tmp_path)
    _insert_clips(path, [("one", "gate", 0, 5, "default")])
    with sqlite3.connect(path) as conn:
        before = conn.total_changes
        conn.execute(
            "insert into recordings(path,camera_id,source,name,size_bytes,modified_at,"
            "start_epoch,duration_seconds,end_epoch) values ('one','gate','main','clip',1,1,0,5,5) "
            "on conflict(path) do update set size_bytes=excluded.size_bytes,"
            "modified_at=excluded.modified_at,end_epoch=excluded.end_epoch"
        )
        assert conn.total_changes - before == 1
        conn.execute("update recordings set size_bytes=20 where path='one'")
        assert conn.total_changes - before == 3


def test_recording_plan_splits_expired_segments_by_protection(tmp_path: Path) -> None:
    path = _recording_index(tmp_path)
    now = time.time()
    rows = []
    # (camera, source, age in days, size, protected)
    layout = [
        ("gate", "main", 10, 100, False), ("gate", "main", 9, 200, True),
        ("gate", "main", 1, 400, False), ("gate", "live", 30, 800, False),
        ("gate", "live", 25, 1600, True), ("yard", "main", 8, 3200, False),
        ("yard", "main", 2, 6400, True),
    ]
    protected_paths = set()
    for index, (camera, source, age, size, protected) in enumerate(layout):
        segment = str(tmp_path / "recordings" / camera / source / f"{index}.mp4")
        start = now - age * DAY
        rows.append((segment, camera, source, f"{index}.mp4", size, start, start, 10.0, start + 10.0))
        if protected:
            protected_paths.add(segment)
    with sqlite3.connect(path) as connection:
        connection.executemany(
            "insert into recordings(path, camera_id, source, name, size_bytes, modified_at, "
            "start_epoch, duration_seconds, end_epoch) values (?,?,?,?,?,?,?,?,?)",
            rows,
        )
    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", _connect(path),
        RecordingRetentionConfig(main_days=7, live_days=21, storage_limit_tb=1),
        protected_paths_provider=lambda: set(protected_paths),
    )
    service._cameras = {
        camera: CameraConfig(id=camera, name=camera, stream_url="rtsp://camera/main")
        for camera in ("gate", "yard")
    }

    groups = {
        (item["camera_id"], item["source"]): item
        for item in service.plan(now_epoch=now)["per_camera"]
    }

    assert (groups[("gate", "main")]["expired_files"], groups[("gate", "main")]["expired_bytes"]) == (1, 100)
    assert (groups[("gate", "main")]["protected_expired_files"],
            groups[("gate", "main")]["protected_expired_bytes"]) == (1, 200)
    assert groups[("gate", "main")]["file_count"] == 3
    assert groups[("gate", "main")]["bytes"] == 700
    assert (groups[("gate", "live")]["expired_files"], groups[("gate", "live")]["expired_bytes"]) == (1, 800)
    assert groups[("gate", "live")]["protected_expired_bytes"] == 1600
    assert (groups[("yard", "main")]["expired_files"], groups[("yard", "main")]["expired_bytes"]) == (1, 3200)
    assert groups[("yard", "main")]["protected_expired_files"] == 0  # protected but not expired


@pytest.mark.parametrize("fallback", [False, True])
def test_plan_checks_a_sparse_expired_prefix_after_releasing_index(tmp_path: Path, fallback: bool) -> None:
    path = _recording_index(tmp_path)
    clips = [str(tmp_path / f"{i}.mp4") for i in range(5000)]
    _insert_clips(path, [(clip, "gate", 0, 1, "default") for clip in clips])
    with sqlite3.connect(path) as conn:
        conn.executemany(
            "insert into recordings(path,camera_id,source,name,size_bytes,modified_at,"
            "start_epoch,duration_seconds,end_epoch) values (?,'gate','main','clip',1,0,?,1,?)",
            ((f"new-{i}", 2_000_000, 2_000_001) for i in range(20000)),
        )
    opened = []

    def connect():
        connection = _connect(path)()
        opened.append(connection)
        return connection

    def subset(paths):
        assert paths == set(clips)
        assert all(not conn.in_transaction for conn in opened)
        with sqlite3.connect(path, timeout=0) as writer:
            writer.execute("delete from recordings where path=?", (clips[0],))
        return None if fallback else {clips[0]}

    full = Mock(return_value={clips[0]})
    probe = Mock(side_effect=subset)
    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", connect, RecordingRetentionConfig(main_days=7),
        protected_paths_provider=full, protected_subset_provider=probe,
    )
    group, = service.plan(now_epoch=2_000_000)["per_camera"]
    assert (group["file_count"], group["expired_files"], group["protected_expired_files"]) == (25000, 4999, 1)
    assert probe.call_count == 1
    assert full.call_count == int(fallback)


@pytest.mark.parametrize("layout", ["clustered", "interleaved", "reversed", "fragmented", "damaged"])
def test_large_sparse_plan_reads_paths_in_ranges_without_inferring_age_from_names(
    tmp_path: Path, layout: str,
) -> None:
    path = _recording_index(tmp_path)
    now = 2_000_000.0
    names = [str(tmp_path / f"{i:06d}.mp4") for i in range(25_000)]
    order = list(range(25_000))
    if layout == "interleaved":
        order = order[::5] + [i for i in order if i % 5]
    if layout == "fragmented":
        first = list(range(0, 2560, 5))
        order = first + order[2560:] + [i for i in range(2560) if i % 5]
    if layout == "reversed":
        order.reverse()
    # Age follows end_epoch, even for out-of-order and differently sized files.
    rows = []
    for i, key in enumerate(order):
        end = i if i < 5000 else now - 7 * DAY
        rows.append((names[key], i + 1, end - 1, end))
    with sqlite3.connect(path) as writer:
        writer.execute("pragma journal_mode=wal")
        writer.executemany(
            "insert into recordings(path,camera_id,source,name,size_bytes,modified_at,"
            "start_epoch,duration_seconds,end_epoch) values (?,'gate','main','clip',?,0,?,1,?)",
            rows,
        )
        if layout == "damaged":
            # A nonexpired, malformed legacy filename sorts among the hits.
            writer.execute(
                "update recordings set path=cast(? as text) where path=?",
                (names[1].encode() + b"\xff", names[-1]),
            )
        writer.commit()
        ranges = []
        before = {row[0] for row in rows[:5000]}
        moved = str(tmp_path / "renamed.mp4")
        prior = rows[123][0]

        def trace(sql):
            query = " ".join(sql.lower().split())
            if "from recordings where path >" in query:
                ranges.append(sql)
                if len(ranges) == 1:
                    writer.execute("update recordings set path=? where path=?", (moved, prior))
                    writer.commit()

        def connect():
            conn = _connect(path)()
            conn.set_trace_callback(trace)
            return conn

        seen = []

        def subset(paths):
            seen.append(paths.copy())
            return {prior, rows[4999][0]} & paths

        service = RecordingRetentionService(
            tmp_path, tmp_path / "recordings", connect, RecordingRetentionConfig(main_days=7),
            protected_paths_provider=Mock(side_effect=AssertionError("unexpected full scan")),
            protected_subset_provider=subset,
        )
        first, = service.plan(now_epoch=now)["per_camera"]
        assert seen == [before]
        assert first["protected_expired_bytes"] == 124 + 5000
        assert first["expired_bytes"] == sum(range(1, 5001)) - 124 - 5000
        if layout == "reversed":
            assert not ranges
            return
        assert ranges
        assert any("COVERING INDEX" in detail for detail in _plan_steps(writer, ranges[0]))
        if layout == "interleaved":
            assert 0 < len(ranges) < 5  # bound unproductive probes
        elif layout != "damaged":
            assert len(ranges) > 1
        second, = service.plan(now_epoch=now)["per_camera"]
        assert seen[1] == (before - {prior}) | {moved}
        assert second["protected_expired_bytes"] == 5000


def test_repeat_plan_reuses_stable_paths_but_rechecks_age_and_protection(tmp_path: Path) -> None:
    path = _recording_index(tmp_path)
    cutoff = int(3 * DAY + 6000)
    now = cutoff + 7 * DAY
    older = {str(tmp_path / f"{i:05d}.mp4") for i in range(5000)}
    before, after = str(tmp_path / "before.mp4"), str(tmp_path / "after.mp4")
    _insert_clips(path, [
        *((name, "gate", i, i + 1, "") for i, name in enumerate(sorted(older))),
        (before, "gate", cutoff - 2, cutoff - 1, ""),
        (after, "gate", cutoff, cutoff + 1, ""),
        *((f"keep{i}", "gate", now - 1, now, "") for i in range(16_000)),
    ])
    reads = []

    def trace(sql: str) -> None:
        query = " ".join(sql.lower().split())
        if "from recordings where rowid in" in query or "from recordings where path >" in query:
            reads.append(query)

    def connect():
        db = _connect(path)()
        db.set_trace_callback(trace)
        return db

    requests = []
    protected = {before}

    def lookup(paths):
        requests.append(set(paths))
        return protected & paths

    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", connect, RecordingRetentionConfig(main_days=7),
        protected_paths_provider=Mock(side_effect=AssertionError("unexpected full scan")),
        protected_subset_provider=lookup,
    )

    def check(expected: set[str]) -> None:
        requests.clear()
        reads.clear()
        row, = service.plan(now_epoch=now)["per_camera"]
        assert requests == [expected]
        assert row["protected_expired_files"] == len(expected & protected)
        assert row["expired_files"] == len(expected - protected)
        assert row["expired_bytes"] == len(expected - protected)

    check(older | {before})
    assert reads
    protected.clear()
    check(older | {before})
    assert not reads

    # These same-day retimes leave the daily revision alone. A fresh cutoff
    # scan must still exclude the first row and include the second.
    with sqlite3.connect(path) as db:
        db.execute("update recordings set end_epoch=? where path=?", (cutoff, before))
        db.execute("update recordings set end_epoch=? where path=?", (cutoff - 1, after))
    protected.add(after)
    check(older | {after})
    assert 0 < len(reads) < 3

    original = min(older)
    renamed = str(tmp_path / "renamed.mp4")
    with sqlite3.connect(path) as db:
        db.execute("update recordings set path=? where path=?", (renamed, original))
    protected.add(renamed)
    check((older - {original}) | {renamed, after})
    assert reads

    # With recursive triggers off, REPLACE can displace a row silently.
    # A new path at the same rowid must still reach the protection lookup.
    with sqlite3.connect(path) as db:
        db.execute("pragma recursive_triggers=off")
        db.execute(
            "insert or replace into recordings(rowid, path, camera_id, source, name, "
            "size_bytes, modified_at, start_epoch, duration_seconds, end_epoch) "
            "select rowid, ?, camera_id, source, name, size_bytes, modified_at, "
            "start_epoch, duration_seconds, end_epoch from recordings where path=?",
            (original, renamed),
        )
    protected.add(original)
    check(older | {after})
    assert reads

    # Without a required trigger, even repeated reads must avoid reuse.
    with sqlite3.connect(path) as db:
        db.execute("drop trigger retention_days_update")
    for _ in range(2):
        check(older | {after})
        assert reads


def test_plan_cancellation_between_short_pages_skips_reference_lookup(tmp_path: Path) -> None:
    path = _recording_index(tmp_path)
    _insert_clips(path, [(f"{5000 - i:05d}", "gate", i, i + 1, "") for i in range(5000)])
    _insert_clips(path, [(f"keep{i}", "gate", 2_000_000, 2_000_001, "") for i in range(15000)])
    pages = []

    def trace(sql):
        if "where rowid in (" in sql.lower():
            pages.append(sql)
            service._stop.set()

    def connect():
        conn = sqlite3.connect(path, cached_statements=0)
        conn.row_factory = sqlite3.Row
        conn.set_trace_callback(trace)
        return conn

    lookup = Mock(return_value=set())
    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", connect, RecordingRetentionConfig(main_days=7),
        protected_paths_provider=Mock(side_effect=AssertionError("unexpected full scan")),
        protected_subset_provider=lookup,
    )
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        service.plan(now_epoch=2_000_000.0)
    assert len(pages) == 1
    lookup.assert_not_called()


def test_protected_expiry_reads_interleaved_segments_by_rowid(tmp_path: Path) -> None:
    path = _recording_index(tmp_path)
    now = 2_000_000.0
    rows = []
    protected = set()
    # Interleave different stream policies on disk. Include the exact age
    # boundary, protected keys outside the expired set and one unknown source.
    for i in range(2051):
        for camera, source, days, size in (("gate", "main", 7, 100), ("yard", "live", 21, 17)):
            segment = str(tmp_path / f"{camera}-{i}.mp4")
            end = now - days * DAY - i
            rows.append((segment, camera, source, size, end - 10, end))
            if i != 3:
                protected.add(segment)
    unknown = str(tmp_path / "other.mp4")
    rows.append((unknown, "yard", "other", 999, 0, 10))
    protected.add(unknown)
    with sqlite3.connect(path) as conn:
        conn.executemany(
            "insert into recordings(path,camera_id,source,name,size_bytes,modified_at,"
            "start_epoch,duration_seconds,end_epoch) values (?,?,?,'clip.mp4',?,0,?,10,?)",
            rows,
        )
    queries = []

    def measured():
        conn = _connect(path)()
        conn.set_trace_callback(queries.append)
        return conn

    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", measured,
        RecordingRetentionConfig(main_days=7, live_days=21),
        protected_paths_provider=lambda: protected,
        protected_subset_provider=lambda _: pytest.fail("unexpected subset for large expiry"),
    )
    groups = service.plan(now_epoch=now)["per_camera"]
    assert [
        (row["source"], row["expired_files"], row["expired_bytes"],
         row["protected_expired_files"], row["protected_expired_bytes"])
        for row in groups
    ] == [("main", 1, 100, 2049, 204900), ("live", 1, 17, 2049, 34833)]
    lookups = [sql for sql in queries if "rowid in" in sql.lower()]
    assert len(lookups) == 1
    with sqlite3.connect(path) as conn:
        conn.execute("create temp table retention_policy(camera_id text, source text, cutoff real)")
        steps = _plan_steps(conn, lookups[0])
        assert any(f"COVERING INDEX {RETENTION_TOTALS_INDEX}" in step for step in steps), steps
        assert any("SEARCH" in step and "INTEGER PRIMARY KEY" in step for step in steps), steps
        assert not any("TEMP B-TREE FOR GROUP BY" in step for step in steps), steps
        conn.execute(f"drop index {RETENTION_TOTALS_INDEX}")
    # An older index must preserve counts even without the covering hint.
    assert service.plan(now_epoch=now)["per_camera"] == groups


def test_snapshot_reference_cleanup_does_not_scan_unrelated_events(tmp_path: Path) -> None:
    """An asset-only expiry must be a point lookup even when no event owns it."""
    store = EventStore(tmp_path)
    ticks = 0

    def progress():
        nonlocal ticks
        ticks += 1
        return 0

    with store._connect() as db:
        db.executemany(
            "insert into events(camera_id,kind,snapshot_path,created_at) values ('a','motion',?,'2025')",
            ((f"keep/{i}.jpg",) for i in range(4000)),
        )
        db.execute("insert into scene_snapshot_assets values ('expired.jpg','a','2024',12)")
    with store._lock, store._connect() as db:
        db.execute("begin immediate")
        db.set_progress_handler(progress, 100)
        store._clear_snapshot_references(db, ["expired.jpg"])
        db.set_progress_handler(None, 0)
        assert db.execute("select count(*) from scene_snapshot_assets").fetchone()[0] == 0
        assert db.execute("select count(*) from events where snapshot_path != ''").fetchone()[0] == 4000
        assert db.execute("select count(*) from event_evidence_outbox").fetchone()[0] == 0
    # Two full event scans cost over 24,000 SQLite instructions per image.
    assert ticks * 100 < 4000


@pytest.mark.parametrize("cleared", [0, 4096])
def test_sparse_snapshot_expiry_does_not_rank_recent_history(tmp_path: Path, monkeypatch, cleared) -> None:
    store = EventStore(tmp_path)
    with store._connect() as db:
        # Clearing a snapshot leaves its old event in the historical archive.
        db.executemany(
            "insert into events(camera_id,kind,snapshot_path,created_at) values ('a','motion','','2021')",
            [()] * cleared,
        )
        db.executemany(
            "insert into scene_snapshot_assets values (?, 'a', '2025', 10)",
            ((f"keep/{i}.jpg",) for i in range(4000)),
        )
        db.executemany(
            "insert into events(camera_id,kind,snapshot_path,snapshot_size_bytes,created_at) "
            "values ('a','motion',?,?,?)",
            [("", 0, "2022"), ("keep/0.jpg", 99, "2023"), ("reused.jpg", 13, "2025"),
             ("first.jpg", 3, "2023"), ("first.jpg", 7, "2023"), ("tied.jpg", 21, "2024")],
        )
        db.executemany(
            "insert into scene_snapshot_assets values (?, 'a', '2024', ?)",
            [("reused.jpg", 17), ("tied.jpg", 19), ("last.jpg", 9)],
        )

    ticks = 0
    connect = store._connect

    def progress():
        nonlocal ticks
        ticks += 1
        return 0

    def measured():
        db = connect()
        db.set_progress_handler(progress, 100)
        return db

    monkeypatch.setattr(store, "_connect", measured)
    rows = store._snapshot_retention_candidates("2025", 10)
    assert [tuple(row) for row in rows] == [("first.jpg", 7), ("last.jpg", 9), ("tied.jpg", 21)]
    # Sparse expiry must only visit old candidates and exact path rechecks.
    assert ticks * 100 < 10_000


@pytest.mark.parametrize("old_absolute", [False, True])
@pytest.mark.parametrize("protection", ["event", "asset", "cover", "claim"])
def test_snapshot_expiry_rechecks_both_path_aliases(tmp_path, monkeypatch, old_absolute, protection):
    store = EventStore(tmp_path)
    image = tmp_path / "snapshots" / "shared.jpg"
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(b"keep")
    old, alias = "snapshots/shared.jpg", str(image)
    if old_absolute:
        old, alias = alias, old
    with store._connect() as db:
        event_id = db.execute(
            "insert into events(camera_id,kind,created_at,snapshot_path) values ('a','motion','1969',?)", (old,),
        ).lastrowid
    discover = store._snapshot_retention_candidates

    def late(cutoff, limit):
        rows = discover(cutoff, limit)
        assert [r["snapshot_path"] for r in rows] == [old]
        with store._connect() as db:
            if protection == "event":
                db.execute(
                    "insert into events(camera_id,kind,created_at,snapshot_path) values ('b','motion','1971',?)",
                    (alias,),
                )
            elif protection == "asset":
                db.execute("insert into scene_snapshot_assets values (?, 'b', '1971', 4)", (alias,))
            elif protection == "cover":
                db.execute(
                    "insert into event_cover_requirements "
                    "(event_id,state,deadline_epoch,available_at_epoch,payload_json,created_at,updated_at) "
                    "values (?,'pending',unixepoch()+300,0,json_object('snapshot_path',?),0,0)",
                    (event_id, alias),
                )
            else:
                db.execute("insert into media_deletion_claims values (?, 'snapshot', '9999')", (alias,))
        return rows

    monkeypatch.setattr(store, "_snapshot_retention_candidates", late)
    result = store.apply_snapshot_retention(0, 1)
    assert image.is_file() and image.read_bytes() == b"keep"
    assert result["selected_files"] == 0
    with store._connect() as db:
        assert db.execute("select snapshot_path from events where id=?", (event_id,)).fetchone()[0] == old
        claims = [row[0] for row in db.execute("select path from media_deletion_claims")]
        assert claims == ([alias] if protection == "claim" else [])


@pytest.mark.parametrize("mode", ["one", "batch", "restart"])
def test_expired_snapshot_aliases_are_retired_once(tmp_path, mode):
    from survng.app.main_database import forget_startup_recovery

    store = EventStore(tmp_path)
    image = tmp_path / "snapshots" / "shared.jpg"
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(b"old")
    with store._connect() as db:
        db.execute("insert into events(camera_id,kind,created_at,snapshot_path,snapshot_size_bytes) "
                   "values ('a','motion','1969-01-01T00:00:00+00:00','snapshots/shared.jpg',3)")
        db.execute("insert into scene_snapshot_assets values (?,'b','1968',3)", (str(image),))
        if mode == "restart":
            db.execute("insert into media_deletion_claims values (?, 'snapshot', '1969')", (str(image),))
    if mode == "restart":
        image.unlink()
        forget_startup_recovery()
        store = EventStore(tmp_path)
    else:
        result = store.apply_snapshot_retention(0, 1 if mode == "one" else 50)
        assert (result["selected_files"], result["deleted_files"], result["missing_files"]) == (1, 1, 0)
        assert result["deleted_bytes"] == 3 and result["failed_files"] == 0
    assert not image.exists()
    with store._connect() as db:
        assert tuple(db.execute("select snapshot_path,snapshot_size_bytes,evidence_revision from events").fetchone()) == (
            "", 0, 1,
        )
        assert db.execute("select count(*) from scene_snapshot_assets").fetchone()[0] == 0
        assert db.execute("select count(*) from media_deletion_claims").fetchone()[0] == 0
        assert db.execute(
            "select count(*) from event_evidence_outbox where json_extract(payload_json,'$.reason')='snapshot_expired'"
        ).fetchone()[0] == 1
    assert store.apply_snapshot_retention(0, 10)["selected_files"] == 0


@pytest.mark.parametrize("existing", [False, True])
def test_scene_observation_cannot_adopt_claimed_snapshot(tmp_path, existing):
    import json

    store = EventStore(tmp_path)
    image = tmp_path / "snapshots" / "busy.jpg"
    person = {"label": "person", "confidence": 0.9, "box": {"x1": 5, "y1": 5, "x2": 20, "y2": 70}}
    offered = {**person, "snapshot_path": "snapshots/busy.jpg", "snapshot_size_bytes": -1}
    with store._connect() as db:
        db.execute("insert into media_deletion_claims values (?, 'snapshot', '9999')", (str(image),))
    event = store.add_event("a", "motion", objects_json=json.dumps([person if existing else offered]))
    with store._lock, store._connect() as db:
        row = dict(db.execute("select * from events where id=?", (event["id"],)).fetchone())
        if existing:
            store._scene_ingest(db, row, force_revision=True, objects=[offered])
        assert [r[0] for r in db.execute("select snapshot_path from scene_observations")] == [""]
        assert db.execute("select count(*) from scene_snapshot_assets").fetchone()[0] == 0
        db.execute("delete from media_deletion_claims")
        store._scene_ingest(db, row, force_revision=True, objects=[offered])
        assert [r[0] for r in db.execute("select snapshot_path from scene_observations")] == ["snapshots/busy.jpg"]
        assert db.execute("select snapshot_size_bytes from scene_snapshot_assets").fetchone()[0] == 0


@pytest.mark.parametrize("protection", ["event", "asset", "cover", "claim"])
def test_snapshot_expiry_skips_protected_alias_before_limit(tmp_path, protection):
    store = EventStore(tmp_path)
    image = tmp_path / "snapshots" / "keep.jpg"
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(b"keep")
    other = image.with_name("old.jpg")
    other.write_bytes(b"old")
    with store._connect() as db:
        event_id = db.execute(
            "insert into events(camera_id,kind,created_at,snapshot_path) "
            "values ('a','motion','1967-01-01T00:00:00+00:00','snapshots/keep.jpg')"
        ).lastrowid
        db.execute("insert into scene_snapshot_assets values ('snapshots/old.jpg', 'a', '1969', 3)")
        if protection == "event":
            db.execute("insert into events(camera_id,kind,created_at,snapshot_path) "
                       "values ('b','motion','1971',?)", (str(image),))
        elif protection == "asset":
            db.execute("insert into scene_snapshot_assets values (?, 'b', '1971', 4)", (str(image),))
        elif protection == "cover":
            db.execute(
                "insert into event_cover_requirements "
                "(event_id,state,deadline_epoch,available_at_epoch,payload_json,created_at,updated_at) "
                "values (?,'pending',unixepoch()+300,0,json_object('snapshot_path',?),0,0)",
                (event_id, str(image)),
            )
        else:
            db.execute("insert into media_deletion_claims values (?, 'snapshot', '9999')", (str(image),))
    result = store.apply_snapshot_retention(0, 1)
    assert image.exists() and not other.exists()
    assert result["deleted_files"] == 1 and result["selected_files"] == 1


@pytest.mark.parametrize("protection", ["event", "asset", "claim"])
def test_replaced_snapshot_preserves_absolute_owner(tmp_path, protection):
    store = EventStore(tmp_path)
    image = tmp_path / "snapshots" / "keep.jpg"
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(b"keep")
    with store._connect() as db:
        if protection == "event":
            db.execute("insert into events(camera_id,kind,created_at,snapshot_path) "
                       "values ('a','motion','1971',?)", (str(image),))
        elif protection == "asset":
            db.execute("insert into scene_snapshot_assets values (?, 'a', '1971', 4)", (str(image),))
        else:
            db.execute("insert into media_deletion_claims values (?, 'snapshot', '9999')", (str(image),))
    store._delete_snapshot_if_unreferenced("snapshots/keep.jpg")
    assert image.exists()


def test_replaced_snapshot_claims_through_unlink(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    other_writer = EventStore(tmp_path)
    image = tmp_path / "snapshots" / "replaced.jpg"
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(b"old")
    gate = store._snapshot_gate()
    unlink = gate.unlink
    adopted = []

    def adopt_while_unlinking(path, *, missing_ok):
        event = other_writer.add_event("a", "motion", snapshot_path=str(path))
        adopted.append(event["snapshot_path"])
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(gate, "unlink", adopt_while_unlinking)
    store._delete_snapshot_if_unreferenced("snapshots/replaced.jpg")
    assert not image.exists()
    assert adopted == [""]
    with store._connect() as db:
        assert db.execute("select count(*) from media_deletion_claims").fetchone()[0] == 0


@pytest.mark.parametrize("unrelated", [0, 1200])
def test_snapshot_discovery_orders_physical_winners_in_one_read(tmp_path, monkeypatch, unrelated):
    store = EventStore(tmp_path)
    connect = store._connect
    alias = str(tmp_path / "snapshots" / "shared.jpg")
    with connect() as db:
        db.execute("insert into events(camera_id,kind,created_at,snapshot_path) "
                   "values ('a','motion','1965','snapshots/shared.jpg')")
        db.executemany(
            "insert into events(camera_id,kind,created_at,snapshot_path) values ('a','motion','1969-05',?)",
            [(f"backlog/{i}.jpg",) for i in range(unrelated)],
        )
        db.executemany(
            "insert into scene_snapshot_assets values (?, 'a', ?, ?)",
            [("earlier.jpg", "1967", 3), (alias, "1968", 7), ("later.jpg", "1969", 9)],
        )
    moved = False

    def move_after_count(sql):
        nonlocal moved
        if not moved and sql.lstrip().lower().startswith("with"):
            with connect() as writer:
                writer.execute("update scene_snapshot_assets set created_at='1971' where snapshot_path='earlier.jpg'")
            moved = True

    def observed():
        db = connect()
        db.set_trace_callback(move_after_count)
        return db

    monkeypatch.setattr(store, "_connect", observed)
    initial = store._snapshot_retention_candidates("1970", 2)
    assert moved
    assert [tuple(row) for row in initial] == [("earlier.jpg", 3), (alias, 7)]
    current = store._snapshot_retention_candidates("1970", 2)
    assert [tuple(row) for row in current] == [(alias, 7), ("later.jpg", 9)]


@pytest.mark.parametrize("operation", ["expiry", "replacement"])
def test_snapshot_redirect_does_not_authorize_removing_another_image(tmp_path, operation):
    store = EventStore(tmp_path)
    current = tmp_path / "snapshots" / "current.jpg"
    current.parent.mkdir(parents=True, exist_ok=True)
    current.write_bytes(b"retained")
    store.add_event("a", "motion", snapshot_path=str(current))
    old = "snapshots/old.jpg"
    (tmp_path / old).symlink_to(current)
    if operation == "expiry":
        with store._connect() as db:
            db.execute("insert into scene_snapshot_assets values (?, 'a', '1969', 4)", (old,))
        result = store.apply_snapshot_retention(0, 1)
        assert result["failed_files"] == 1
    else:
        store._delete_snapshot_if_unreferenced(old)
    assert current.read_bytes() == b"retained"
    with store._connect() as db:
        assert db.execute("select count(*) from media_deletion_claims").fetchone()[0] == 0


def _linked_snapshot_root(tmp_path, *, external=False):
    from survng.app.config import MediaStorageConfig, MediaStorageLocationConfig
    from survng.app.media_storage import MediaStorageRegistry

    real = tmp_path / "real"
    real.mkdir()
    root = tmp_path / "configured"
    root.symlink_to(real, target_is_directory=True)
    storage = tmp_path / "metadata" if external else root
    if external:
        storage.mkdir()
    registry = MediaStorageRegistry(storage, MediaStorageConfig(locations=[
        MediaStorageLocationConfig(id="photos", path=str(root), roles=["snapshots"]),
    ]))
    registry.configure_volume_identity(database_dir=tmp_path / "db", recording_index_dir=tmp_path / "index")
    store = EventStore(storage, tmp_path / "db", registry)
    image = registry.directory("snapshots", "a") / "image.jpg"
    image.write_bytes(b"keep")
    relative = image.relative_to(real).as_posix()
    return store, image, {"relative": relative, "configured": str(root / relative), "real": str(image)}


@pytest.fixture
def linked_snapshot_root(tmp_path):
    return _linked_snapshot_root(tmp_path)


@pytest.fixture(params=["real", "configured"])
def external_snapshot_location(tmp_path, request):
    store, image, paths = _linked_snapshot_root(tmp_path, external=True)
    other = "configured" if request.param == "real" else "real"
    return store, image, paths[request.param], paths[other]


@pytest.mark.parametrize("prebound", [False, True])
@pytest.mark.parametrize("recover", [False, True])
@pytest.mark.parametrize("external", [True, False], ids=["external", "primary"])
def test_snapshot_retarget_after_restart_preserves_unrelated_media(tmp_path, recover, prebound, external):
    from survng.app.config import MediaStorageConfig, MediaStorageLocationConfig
    from survng.app.main_database import forget_startup_recovery
    from survng.app.media_storage import MediaStorageRegistry

    store, original, names = _linked_snapshot_root(tmp_path, external=external)
    replacement = tmp_path / "sibling"
    replacement.mkdir()
    if prebound:
        sibling = MediaStorageRegistry(store.storage_dir, MediaStorageConfig(locations=[
            MediaStorageLocationConfig(id="sibling", path=str(replacement), roles=["snapshots"]),
        ]))
        sibling.configure_volume_identity(database_dir=tmp_path / "db", recording_index_dir=tmp_path / "index")
        sibling.directory("snapshots", "b")
        assert sibling.volume_gate().store.get(replacement).history_verified
    if external:
        event = store.add_event("a", "motion", snapshot_path=names["configured"],
                                created_at="1969-01-01T00:00:00+00:00")
        assert event["snapshot_path"] == names["configured"]
    else:
        # New primary events use portable names. A legacy asset can still
        # contain the absolute configured name alone.
        with store._connect() as db:
            db.execute("insert into scene_snapshot_assets values (?,'a','1969',4)", (names["configured"],))
    if recover:
        with store._connect() as db:
            db.execute("insert into media_deletion_claims values (?, 'snapshot', '1969')", (names["configured"],))

    # Reconstruct both the registry and the event store after the link changes.
    # The new location did not own this image, even if it contains a namesake.
    unrelated = replacement / names["relative"]
    unrelated.parent.mkdir(parents=True, exist_ok=True)
    if not recover:
        unrelated.write_bytes(b"unrelated")
    configured = tmp_path / "configured"
    configured.unlink()
    configured.symlink_to(replacement, target_is_directory=True)
    forget_startup_recovery()
    registry = MediaStorageRegistry(store.storage_dir, store.media_storage.config)
    registry.configure_volume_identity(database_dir=tmp_path / "db", recording_index_dir=tmp_path / "index")
    reopened = EventStore(store.storage_dir, tmp_path / "db", registry)
    if prebound:
        # The ambiguous old key must not consume the only slot and prevent
        # progress on a separate, independently owned physical path.
        owned = unrelated.with_name("owned.jpg")
        owned.write_bytes(b"expired")
        reopened.add_event("b", "motion", snapshot_path=str(owned), created_at="1969-02-01T00:00:00+00:00")
    result = reopened.apply_snapshot_retention(0, 1)
    if not recover:
        assert unrelated.read_bytes() == b"unrelated"
    spare = unrelated.with_name("unused.jpg")
    spare.write_bytes(b"other")
    reopened._delete_snapshot_if_unreferenced(str(Path(names["configured"]).with_name("unused.jpg")))
    assert spare.read_bytes() == b"other"
    assert result["deleted_files"] == int(prebound) and result["missing_files"] == 0
    if prebound:
        assert not owned.exists()
    assert original.read_bytes() == b"keep"
    with reopened._connect() as db:
        if external:
            row = db.execute("select snapshot_path from events where id=?", (event["id"],)).fetchone()
        else:
            row = db.execute("select snapshot_path from scene_snapshot_assets").fetchone()
        assert row and row[0] == names["configured"]
        assert db.execute("select count(*) from media_deletion_claims").fetchone()[0] == int(recover)


@pytest.mark.parametrize("portable", [True, False])
def test_linked_snapshot_root_needs_independent_owner_without_registry(tmp_path, portable):
    real = tmp_path / "real"
    image = real / "snapshots" / "image.jpg"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"keep")
    root = tmp_path / "configured"
    root.symlink_to(real, target_is_directory=True)
    store = EventStore(root, tmp_path / "db")
    relative = "snapshots/image.jpg"
    with store._connect() as db:
        db.execute("insert into scene_snapshot_assets values (?, 'a', '1969', 4)", (str(root / relative),))
    assert store.apply_snapshot_retention(0, 1)["selected_files"] == 0
    assert image.read_bytes() == b"keep"

    with store._connect() as db:
        db.execute("insert into events(camera_id,kind,created_at,snapshot_path) values ('b','motion','1968',?)",
                   (relative if portable else str(image),))
    result = store.apply_snapshot_retention(0, 1)
    assert (result["deleted_files"], result["deleted_bytes"]) == (1, 4)
    assert not image.exists()
    with store._connect() as db:
        assert not db.execute("select 1 from events where snapshot_path!=''").fetchone()
        assert not db.execute("select 1 from scene_snapshot_assets").fetchone()


def test_external_snapshot_recovery_after_reference_commit(tmp_path, monkeypatch):
    from survng.app.main_database import forget_startup_recovery

    store, image, names = _linked_snapshot_root(tmp_path, external=True)
    store.add_event("a", "motion", snapshot_path=names["real"], created_at="1968-01-01T00:00:00+00:00")
    store.add_event("b", "motion", snapshot_path=names["configured"], created_at="1969-01-01T00:00:00+00:00")

    def interrupt(leases):
        raise RuntimeError("before lease release")

    monkeypatch.setattr(store, "_release_snapshot_claims", interrupt)
    with pytest.raises(RuntimeError, match="before lease release"):
        store.apply_snapshot_retention(0, 1)
    assert not image.exists()
    with store._connect() as db:
        assert not db.execute("select 1 from events where snapshot_path!=''").fetchone()
        assert db.execute("select path from media_deletion_claims").fetchone()[0] == names["real"]
    forget_startup_recovery()
    reopened = EventStore(store.storage_dir, store.db_path.parent, store.media_storage)
    with reopened._connect() as db:
        assert not db.execute("select 1 from media_deletion_claims").fetchone()


def test_external_snapshot_rechecks_physical_owner_before_claim(tmp_path, monkeypatch):
    store, image, names = _linked_snapshot_root(tmp_path, external=True)
    store.add_event("a", "motion", snapshot_path=names["real"], created_at="1968-01-01T00:00:00+00:00")
    store.add_event("b", "motion", snapshot_path=names["configured"], created_at="1969-01-01T00:00:00+00:00")
    discover = store._snapshot_retention_candidates

    def late(cutoff, limit):
        rows = discover(cutoff, limit)
        assert [row["snapshot_path"] for row in rows] == [names["configured"]]
        with store._connect() as db:
            db.execute("update events set snapshot_path='' where snapshot_path=?", (names["real"],))
        return rows

    monkeypatch.setattr(store, "_snapshot_retention_candidates", late)
    result = store.apply_snapshot_retention(0, 1)
    assert image.read_bytes() == b"keep"
    assert result["selected_files"] == 0


def test_external_snapshot_location_preserves_newer_event(external_snapshot_location):
    store, image, old, fresh = external_snapshot_location
    store.add_event("a", "motion", snapshot_path=old, created_at="1969-01-01T00:00:00+00:00")
    store.add_event("b", "motion", snapshot_path=fresh, created_at="1971-01-01T00:00:00+00:00")
    result = store.apply_snapshot_retention(0, 1)
    assert image.read_bytes() == b"keep"
    assert result["selected_files"] == 0
    assert set(store._snapshot_aliases(old)) == {old, fresh}


def test_external_snapshot_location_replacement_and_claim(external_snapshot_location):
    store, image, offered, owner = external_snapshot_location
    with store._connect() as db:
        db.execute("insert into media_deletion_claims values (?, 'snapshot', '9999')", (owner,))
    event = store.add_event("a", "motion", snapshot_path=offered)
    assert event["snapshot_path"] == ""
    store._delete_snapshot_if_unreferenced(offered)
    assert image.read_bytes() == b"keep"
    with store._connect() as db:
        assert db.execute("select path from media_deletion_claims").fetchone()[0] == owner
        db.execute("delete from media_deletion_claims")
    store.add_event("b", "motion", snapshot_path=owner)
    store._delete_snapshot_if_unreferenced(offered)
    assert image.read_bytes() == b"keep"


@pytest.mark.parametrize("restart", [False, True])
def test_external_snapshot_location_retires_both_names_once(external_snapshot_location, restart):
    from survng.app.main_database import forget_startup_recovery

    store, image, older, newer = external_snapshot_location
    store.add_event("a", "motion", snapshot_path=older, created_at="1968-01-01T00:00:00+00:00")
    store.add_event("b", "motion", snapshot_path=newer, created_at="1969-01-01T00:00:00+00:00")
    if restart:
        with store._connect() as db:
            db.execute("insert into media_deletion_claims values (?, 'snapshot', '1969')", (newer,))
        image.unlink()
        forget_startup_recovery()
        store = EventStore(store.storage_dir, store.db_path.parent, store.media_storage)
    else:
        result = store.apply_snapshot_retention(0, 10)
        assert (result["selected_files"], result["deleted_files"], result["deleted_bytes"]) == (1, 1, 4)
    assert not image.exists()
    with store._connect() as db:
        assert not db.execute("select 1 from events where snapshot_path!=''").fetchone()
        assert not db.execute("select 1 from media_deletion_claims").fetchone()


@pytest.mark.parametrize("old,other", [
    ("relative", "real"), ("real", "relative"), ("configured", "real"), ("real", "configured"),
])
@pytest.mark.parametrize("protection", ["event", "claim"])
def test_linked_snapshot_root_rechecks_late_owner(linked_snapshot_root, monkeypatch, old, other, protection):
    store, image, names = linked_snapshot_root
    with store._connect() as db:
        db.execute("insert into scene_snapshot_assets values (?,'a','1969',4)", (names[old],))
        if old == "configured":
            # The configured winner needs an independently stored owner
            # before we can exercise the race between discovery and claim.
            db.execute("insert into scene_snapshot_assets values (?,'a','1968',4)", (names["relative"],))
    discover = store._snapshot_retention_candidates

    def late(cutoff, limit):
        rows = discover(cutoff, limit)
        assert [row["snapshot_path"] for row in rows] == [names[old]]
        with store._connect() as db:
            if protection == "event":
                db.execute("insert into events(camera_id,kind,created_at,snapshot_path) "
                           "values ('b','motion','1971',?)", (names[other],))
            else:
                db.execute("insert into media_deletion_claims values (?, 'snapshot', '9999')", (names[other],))
        return rows

    monkeypatch.setattr(store, "_snapshot_retention_candidates", late)
    result = store.apply_snapshot_retention(0, 1)
    assert image.read_bytes() == b"keep"
    assert result["selected_files"] == 0


@pytest.mark.parametrize("claimed", ["relative", "real", "configured"])
def test_linked_snapshot_root_claim_prevents_adoption_and_replacement(linked_snapshot_root, claimed):
    import json

    store, image, names = linked_snapshot_root
    with store._connect() as db:
        db.execute("insert into media_deletion_claims values (?, 'snapshot', '9999')", (names[claimed],))
    offered = {"label": "person", "confidence": 0.9, "snapshot_path": names["relative"]}
    event = store.add_event("a", "motion", snapshot_path=names["configured"], objects_json=json.dumps([offered]))
    assert not event["snapshot_path"]
    with store._connect() as db:
        assert not db.execute("select 1 from scene_observations where snapshot_path!=''").fetchone()
        assert not db.execute("select 1 from acquired_observations where snapshot_path!=''").fetchone()
        assert not db.execute("select 1 from scene_snapshot_assets").fetchone()
    store._delete_snapshot_if_unreferenced(names["real"])
    assert image.read_bytes() == b"keep"


@pytest.mark.parametrize("recovery", [None, "relative", "real", "configured"])
def test_linked_snapshot_root_retires_all_owners_once(linked_snapshot_root, recovery):
    from survng.app.main_database import forget_startup_recovery

    store, image, names = linked_snapshot_root
    with store._connect() as db:
        db.executemany("insert into scene_snapshot_assets values (?, 'a', ?, 4)", [
            (names["relative"], "1966"), (names["real"], "1967"), (names["configured"], "1969"),
        ])
        if recovery:
            db.execute("insert into media_deletion_claims values (?,'snapshot','1969')", (names[recovery],))
    if recovery:
        image.unlink()
        forget_startup_recovery()
        store = EventStore(store.storage_dir, store.db_path.parent, store.media_storage)
    else:
        result = store.apply_snapshot_retention(0, 10)
        assert (result["selected_files"], result["deleted_files"], result["deleted_bytes"]) == (1, 1, 4)
    assert not image.exists()
    with store._connect() as db:
        assert not db.execute("select 1 from scene_snapshot_assets").fetchone()
        assert not db.execute("select 1 from media_deletion_claims").fetchone()


@pytest.mark.parametrize("absolute", [False, True])
def test_late_scene_snapshot_refreshes_the_retained_asset(tmp_path, monkeypatch, absolute):
    import json

    store = EventStore(tmp_path)
    image = tmp_path / "snapshots" / "busy.jpg"
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(b"fresh")
    path = "snapshots/busy.jpg"
    person = {"label": "person", "confidence": 0.9, "captured_at_epoch": 1000,
              "box": {"x1": 5, "y1": 5, "x2": 20, "y2": 70}}
    # Reusing an acquired frame supplies a supporting picture to the existing
    # observation, without creating another acquisition to refresh the asset.
    batch = {"status": "scene_observations", "samples": [
        {"id": "saved", "captured_epoch": 1000, "source": "legacy"},
    ]}
    at = "1970-01-01T00:16:40+00:00"
    event = store.add_event("a", "motion", created_at=at, objects_json=json.dumps([person, batch]))
    with store._connect() as db:
        db.execute("insert into scene_snapshot_assets values (?,'a','1969',2)", (path,))
    discover = store._snapshot_retention_candidates

    def late(cutoff, limit):
        rows = discover(cutoff, limit)
        assert [row["snapshot_path"] for row in rows] == [path]
        offered = {**person, "snapshot_path": str(image) if absolute else path, "snapshot_size_bytes": 5}
        with store._lock, store._connect() as db:
            row = dict(db.execute("select * from events where id=?", (event["id"],)).fetchone())
            store._scene_ingest(db, row, force_revision=True, objects=[offered, batch])
            assert [r[0] for r in db.execute("select snapshot_path from scene_observations")] == [path]
        return rows

    monkeypatch.setattr(store, "_snapshot_retention_candidates", late)
    result = store.apply_snapshot_retention(0, 1)
    assert image.read_bytes() == b"fresh"
    assert result["selected_files"] == 0
    with store._connect() as db:
        assert [tuple(r) for r in db.execute("select * from scene_snapshot_assets")] == [(path, "a", at, 5)]


def test_linked_snapshot_root_cannot_redirect_to_another_verified_volume(tmp_path):
    from survng.app.config import MediaStorageConfig, MediaStorageLocationConfig
    from survng.app.media_storage import MediaStorageRegistry

    first, other = tmp_path / "first", tmp_path / "other"
    configured = tmp_path / "configured"
    configured.symlink_to(first, target_is_directory=True)
    for disk in (first, other):
        (disk / "snapshots").mkdir(parents=True)
    registry = MediaStorageRegistry(configured, MediaStorageConfig(locations=[
        MediaStorageLocationConfig(id="old", path=str(configured), roles=["snapshots"]),
        MediaStorageLocationConfig(id="new", path=str(other), roles=["snapshots"]),
    ]))
    registry.configure_volume_identity(database_dir=tmp_path / "db", recording_index_dir=tmp_path / "index")
    store = EventStore(configured, tmp_path / "db", registry)
    path = "snapshots/image.jpg"
    for disk in (first, other):
        assert registry.volume_gate().enroll(disk)
        (disk / path).write_bytes(b"keep")
    with store._connect() as db:
        db.execute("insert into scene_snapshot_assets values (?, 'a', '1969', 4)", (path,))
    configured.unlink()
    configured.symlink_to(other, target_is_directory=True)
    result = store.apply_snapshot_retention(0, 1)
    assert result["deleted_files"] == 0 and result["failed_files"] == 1
    assert (first / path).read_bytes() == (other / path).read_bytes() == b"keep"
    with store._connect() as db:
        assert db.execute("select snapshot_path from scene_snapshot_assets").fetchone()[0] == path


def test_snapshot_planning_reads_covering_index(tmp_path: Path, monkeypatch) -> None:
    store = EventStore(tmp_path)
    ranked = EventStore._latest_snapshot_refs_cte()
    queries = []
    real = store._connect

    def measured():
        conn = real()
        conn.set_trace_callback(queries.append)
        return conn

    monkeypatch.setattr(store, "_connect", measured)
    store.snapshot_retention_plan(0)
    projections = [sql for sql in queries if "from events " in sql.lower()]
    assert len(projections) == 1
    with real() as connection:
        fast = _plan_steps(connection, projections[0])
        plan = _plan_steps(connection, ranked + " select count(*) from ranked where snapshot_rank = 1")

    assert any(step.startswith("SCAN events USING COVERING INDEX") for step in fast), fast
    assert not any("TEMP B-TREE" in step for step in fast), fast
    assert any(step.startswith("SCAN events USING COVERING INDEX") for step in plan), plan


def test_large_snapshot_rollup_skips_the_discarded_projection(tmp_path, monkeypatch):
    from survng.app.event_store import store as module

    store = EventStore(tmp_path)
    with store._connect() as db:
        db.executemany("insert into scene_snapshot_assets values (?,?,?,?)",
                       [(f"asset-{i}", "a", "1969", i) for i in range(6)])
        db.execute("insert into events(camera_id,kind,snapshot_path,snapshot_size_bytes,created_at) "
                   "values ('b','test','asset-1',20,'1971')")
    expected = store.snapshot_retention_plan(0)
    monkeypatch.setattr(module, "_SNAPSHOT_ASSET_THRESHOLD", 5)
    # Asset-only ledgers need very little memory for expanded event winners.
    # Repeated references to a single path still count as one winner.
    with store._connect() as db:
        db.executemany("insert into events(camera_id,kind,snapshot_path,snapshot_size_bytes,created_at) "
                       "values ('b','test','asset-1',20,?)", [("1969",)] * 6)
    monkeypatch.setattr(module, "_SNAPSHOT_EVENT_THRESHOLD", 2)
    assert store.snapshot_retention_plan(0) == expected
    assert "merge_ms" in store.snapshot_rollup_timing.snapshot()["last"]
    monkeypatch.setattr(module, "_SNAPSHOT_EVENT_THRESHOLD", 1)
    assert store.snapshot_retention_plan(0) == expected
    stages = store.snapshot_rollup_timing.snapshot()["last"]
    assert "fallback_ms" in stages
    assert "assets_ms" not in stages and "merge_ms" not in stages


def test_snapshot_rollup_cost_and_winners(tmp_path: Path, monkeypatch) -> None:
    store = EventStore(tmp_path)
    old = "1969-01-01T00:00:00+00:00"
    boundary = "1970-01-01T00:00:00+00:00"
    n = 1500
    with store._connect() as db:
        db.executemany(
            "insert into events(camera_id,kind,snapshot_path,snapshot_size_bytes,created_at) "
            "values (?,'test',?,?,?)",
            [(cam, str(i), size, old) for i in range(n) for cam, size in (("old", 11), ("b", 7))]
            + [("a", "", 999, old), ("a", None, 999, old), ("a", "unknown", 0, old)],
        )
        db.executemany(
            "insert into scene_snapshot_assets values (?,?,?,?)",
            [(str(i), "a", old if i % 2 else boundary, 2) for i in range(n)]
            + [("checked", "a", old, 0), ("other", "c", boundary, 4)],
        )
        db.execute("insert into snapshot_size_migration values ('checked', ?)", (old,))
    ticks = 0
    real = store._connect

    def progress():
        nonlocal ticks
        ticks += 1
        return 0

    materialized = 0

    def measured():
        conn = real()
        conn.set_progress_handler(progress, 100)
        factory = conn.row_factory

        def counted(cursor, fields):
            nonlocal materialized
            materialized += 1
            return factory(cursor, fields)

        conn.row_factory = counted
        return conn

    monkeypatch.setattr(store, "_connect", measured)
    expected = {
        "file_count": n + 3, "bytes": 9 * n // 2 + 4, "unindexed_files": 1,
        "expired_files": n // 2 + 2, "expired_bytes": 7 * n // 2,
        "per_camera": [
            {"camera_id": "a", "file_count": n // 2 + 2, "bytes": n},
            {"camera_id": "b", "file_count": n // 2, "bytes": 7 * n // 2},
            {"camera_id": "c", "file_count": 1, "bytes": 4},
        ],
    }
    assert store.snapshot_retention_plan(0) == expected
    # These positional projections need no per-file named row objects.
    assert materialized < 10
    # Two streaming projections. Ranking both sources with windows uses
    # over 200 VM instructions per path even with the covering index.
    assert ticks * 100 < n * 80
    monkeypatch.setattr("survng.app.event_store.store._SNAPSHOT_PLAN_BYTES", 128)
    assert store.snapshot_retention_plan(0) == expected


def test_snapshot_merge_releases_reader_and_preserves_winners_across_pages(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from survng.app.event_store import store as module

    store = EventStore(tmp_path)
    real = store._connect
    # Include a duplicate group larger than a page, a high UTF-8 key,
    # embedded JSON punctuation and negative legacy rowids in the asset table.
    names = [f"image-π-{i:05}" for i in range(5000)]
    names[2800] = 'image-π-\x00"[]'
    with real() as db:
        db.executemany(
            "insert into events(camera_id,kind,snapshot_path,snapshot_size_bytes,created_at) "
            "values (?,'test',?,?,?)",
            [("old", "first", 33, "1968")] * 5000
            + [("winner", "first", 7, "1969")]
            + [("b", name, 4, "1969") for name in names],
        )
        db.executemany(
            "insert into scene_snapshot_assets(rowid,snapshot_path,camera_id,snapshot_size_bytes,created_at) "
            "values (?,?,'a',8,?)",
            [(i - 3000, name, "1971" if i % 2 else "1969") for i, name in enumerate(names)],
        )

    active = 0
    reads = 0
    original = module._SnapshotCounts
    held = []

    @contextmanager
    def observe():
        nonlocal active, reads
        with real() as db:
            active += 1
            reads += 1
            try:
                yield db
            finally:
                active -= 1

    def counts():
        held.append(active)
        return original()

    monkeypatch.setattr(store, "_connect", observe)
    monkeypatch.setattr(module, "_SnapshotCounts", counts)
    assert store.snapshot_retention_plan(0) == {
        "file_count": 5001, "bytes": 30007, "unindexed_files": 0,
        "expired_files": 2501, "expired_bytes": 10007,
        "per_camera": [
            {"camera_id": "a", "file_count": 2500, "bytes": 20000},
            {"camera_id": "b", "file_count": 2500, "bytes": 10000},
            {"camera_id": "winner", "file_count": 1, "bytes": 7},
        ],
    }
    assert reads == 1
    assert held == [0, 0, 0]


@pytest.mark.parametrize("unusual", ["wide", "blob", "real", "null", "wide-check", "invalid-check", "invalid-event"])
def test_snapshot_fallback_discards_partial_capture(tmp_path, monkeypatch, unusual):
    from contextlib import contextmanager

    store = EventStore(tmp_path)
    real = store._connect
    with real() as writer:
        writer.execute("insert into events(camera_id,kind,snapshot_path,snapshot_size_bytes,created_at) "
                       "values ('before','test','first',9,'1969')")
        writer.execute("insert into scene_snapshot_assets values ('prior','before','1970',17)")
        if unusual == "invalid-event":
            writer.execute("update events set snapshot_path=cast(x'80' as text)")
        elif unusual == "invalid-check":
            writer.execute("insert into snapshot_size_migration values (cast(x'80' as text),'1969')")
        elif unusual == "wide-check":
            writer.execute("insert into snapshot_size_migration values (?, '1969')", ("m" * 50_000,))
        else:
            path = {"wide": "\x01" * 50_000, "blob": b"blob", "real": "asset", "null": None}[unusual]
            writer.execute("insert into scene_snapshot_assets values (?, 'before','1969',?)",
                           (path, 4.5 if unusual == "real" else 3))

    opens = 0

    @contextmanager
    def replaced():
        nonlocal opens
        opens += 1
        if opens == 2:
            with real() as writer:
                writer.execute("delete from events")
                writer.execute("delete from scene_snapshot_assets")
                writer.execute("delete from snapshot_size_migration")
                writer.execute("insert into scene_snapshot_assets values ('current','after','1971',13)")
        with real() as reader:
            limit = reader.getlimit(sqlite3.SQLITE_LIMIT_LENGTH)
            yield reader
            assert reader.getlimit(sqlite3.SQLITE_LIMIT_LENGTH) == limit

    monkeypatch.setattr(store, "_connect", replaced)
    plan = store.snapshot_retention_plan(0)
    assert opens == 2
    assert plan["per_camera"] == [{"camera_id": "after", "file_count": 1, "bytes": 13}]
    assert plan["expired_files"] == plan["expired_bytes"] == 0


@pytest.mark.parametrize("encoding", ["UTF-16le", "UTF-16be", "UTF-8"])
def test_snapshot_projection_falls_back_for_other_text_encodings(tmp_path, encoding):
    with sqlite3.connect(tmp_path / "survng.sqlite3") as setup:
        setup.execute(f"pragma encoding='{encoding}'")
        setup.execute("create table origin(id integer)")
        setup.execute("drop table origin")
    store = EventStore(tmp_path)
    with store._connect() as db:
        assert db.execute("pragma encoding").fetchone()[0] == encoding
        db.execute("insert into events(camera_id,kind,snapshot_path,snapshot_size_bytes,created_at) "
                   "values ('event','test','first',5,'1969')")
        if encoding == "UTF-8":
            # Legacy paths can contain bytes SQLite can group but JSON cannot decode.
            db.execute("insert into scene_snapshot_assets values (cast(x'80' as text),'asset','1971',7)")
        else:
            db.execute("insert into scene_snapshot_assets values ('other','asset','1971',7)")
    plan = store.snapshot_retention_plan(0)
    assert plan["per_camera"] == [
        {"camera_id": "asset", "file_count": 1, "bytes": 7},
        {"camera_id": "event", "file_count": 1, "bytes": 5},
    ]
    assert plan["expired_files"] == 1 and plan["expired_bytes"] == 5


def test_snapshot_capture_propagates_database_error(tmp_path):
    store = EventStore(tmp_path)
    with store._connect() as db:
        db.execute("drop table scene_snapshot_assets")
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        store.snapshot_retention_plan(0)


def test_snapshot_rollup_delegates_null_assets_and_overflow_to_sql(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    with store._connect() as conn:
        conn.executemany(
            "insert into scene_snapshot_assets values (null,?,?,?)",
            [("b", "1968", 1), ("a", "1969", 2)],
        )
    assert store.snapshot_retention_plan(0)["per_camera"] == [
        {"camera_id": "a", "file_count": 1, "bytes": 2},
    ]
    with store._connect() as conn:
        conn.execute("delete from scene_snapshot_assets")
        conn.executemany(
            "insert into scene_snapshot_assets values (?,'a','1969',?)",
            [("a", 2**63 - 1), ("b", 1)],
        )
    with pytest.raises(sqlite3.OperationalError, match="integer overflow"):
        store.snapshot_retention_plan(0)


def test_snapshot_rollup_reads_one_snapshot_during_path_move(tmp_path: Path, monkeypatch) -> None:
    store = EventStore(tmp_path)
    with store._connect() as db:
        db.execute("insert into events(camera_id,kind,snapshot_path,snapshot_size_bytes,created_at) "
                   "values ('a','test','before',7,'1969')")
    real = store._connect
    moved = False

    def move_between_reads(sql: str) -> None:
        nonlocal moved
        if not moved and "from scene_snapshot_assets" in sql.lower():
            with real() as writer:
                writer.execute("update events set snapshot_path=''")
                writer.execute("insert into scene_snapshot_assets values ('after','b','1971',3)")
            moved = True

    def intercepted():
        conn = real()
        conn.set_trace_callback(move_between_reads)
        return conn

    monkeypatch.setattr(store, "_connect", intercepted)
    first = store.snapshot_retention_plan(0)
    assert moved
    assert first["per_camera"] == [{"camera_id": "a", "file_count": 1, "bytes": 7}]
    assert store.snapshot_retention_plan(0)["per_camera"] == [{"camera_id": "b", "file_count": 1, "bytes": 3}]


def test_idle_plan_skips_protection_but_a_newly_expired_batch_checks_it(tmp_path: Path) -> None:
    path = _recording_index(tmp_path)
    now = 2_000_000.0
    cutoff = now - 7 * DAY
    segment = str(tmp_path / "recordings" / "old.mp4")
    with sqlite3.connect(path) as conn:
        conn.execute(
            "insert into recordings(path, camera_id, source, name, size_bytes, modified_at, "
            "start_epoch, duration_seconds, end_epoch) values (?, 'retired', 'main', 'old.mp4', "
            "123, 0, ?, 10, ?)", (segment, cutoff - 10, cutoff),
        )
    protected = Mock(return_value={segment})
    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", _connect(path),
        RecordingRetentionConfig(main_days=7), protected_paths_provider=protected,
    )
    plan = service.plan(now_epoch=now)
    assert plan["reclaim"]["expired_files"] == 0
    assert plan["indexed"]["bytes"] == 123
    protected.assert_not_called()

    # The previous plan knows nothing about a newly expired or newly leased segment.
    def candidates(at, quota=0, pressure=None):
        return service._candidates(
            plan, now_epoch=at, quota_reclaim_bytes=quota, free_reclaim_by_location=pressure or {},
        )

    assert candidates(now) == []
    protected.assert_not_called()
    assert candidates(now + 1) == []
    protected.assert_called_once_with()
    # Quota and disk pressure may select an unexpired file, but never bypass protection.
    assert candidates(now, quota=1) == []
    assert candidates(now, pressure={"default": 1}) == []
    assert protected.call_count == 3
    protected.return_value = set()
    for rows in (candidates(now + 1), candidates(now, quota=1), candidates(now, pressure={"default": 1})):
        assert [row["path"] for row in rows] == [segment]


def test_small_expiry_does_not_stage_all_protected_paths(tmp_path: Path) -> None:
    path = _recording_index(tmp_path)
    now = 2_000_000.0
    segment = str(tmp_path / "recordings" / "old.mp4")
    with sqlite3.connect(path) as conn:
        conn.execute(
            "insert into recordings(path, camera_id, source, name, size_bytes, modified_at, "
            "start_epoch, duration_seconds, end_epoch) values (?, 'gate', 'main', 'old.mp4', "
            "123, 0, 0, 10, 10)", (segment,),
        )
    paths = {str(tmp_path / f"{i}.mp4") for i in range(5_000)} | {segment}
    statements = []
    connections = []

    def measured():
        conn = _connect(path)()
        conn.set_trace_callback(statements.append)
        connections.append(conn)
        return conn

    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", measured,
        RecordingRetentionConfig(main_days=7), protected_paths_provider=lambda: paths,
    )
    plan = service.plan(now_epoch=now)
    assert plan["reclaim"]["protected_expired_files"] == 1
    assert plan["reclaim"]["protected_expired_bytes"] == 123
    assert plan["reclaim"]["expired_files"] == 0
    # Staging even a single SQL executemany() executes once per protected path.
    assert len(statements) < 50
    # With known expiry go straight to selection, rechecking the released lease.
    connections.clear()
    statements.clear()
    paths.remove(segment)
    batch = service._candidates(
        plan, now_epoch=now, quota_reclaim_bytes=0, free_reclaim_by_location={},
    )
    assert [row["path"] for row in batch] == [segment]
    # One short read captures the rowid bounds, then one page supplies the
    # candidate. Neither an idle expiry probe nor a second page is needed.
    statements = [s for s in statements if s.lstrip().lower().startswith("select")]
    assert len(connections) == len(statements) == 2
    assert "max(rowid)" in statements[0].lower()
    assert "order by start_epoch" in statements[1].lower()


@pytest.mark.parametrize("backlog", [False, True])
def test_retention_uses_one_recording_snapshot_while_writers_commit(tmp_path: Path, backlog: bool) -> None:
    path = _recording_index(tmp_path)
    segment = str(tmp_path / "recordings" / "protected.mp4")
    insert = (
        "insert into recordings(path, camera_id, source, name, size_bytes, modified_at, "
        "start_epoch, duration_seconds, end_epoch) values (?, 'gate', 'main', 'old.mp4', "
        "?, 0, 0, 10, 10)"
    )
    with sqlite3.connect(path) as conn:
        conn.execute(insert, (segment, 123))
        if backlog:
            conn.execute(insert, ("other.mp4", 40))

    def protected() -> set[str]:
        # A separate WAL writer removes the protected row after we counted it.
        with sqlite3.connect(path, timeout=0) as writer:
            writer.execute("delete from recordings where path=?", (segment,))
        return {segment}

    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", _connect(path),
        RecordingRetentionConfig(main_days=7), protected_paths_provider=protected,
    )
    first = service.plan(now_epoch=2_000_000)
    assert first["indexed"]["bytes"] == (163 if backlog else 123)
    assert first["reclaim"]["protected_expired_bytes"] == 123
    assert first["reclaim"]["expired_bytes"] == (40 if backlog else 0)
    second = service.plan(now_epoch=2_000_000)
    assert second["indexed"]["bytes"] == (40 if backlog else 0)
    assert second["reclaim"]["protected_expired_bytes"] == 0
    assert second["reclaim"]["expired_bytes"] == (40 if backlog else 0)


def test_pressure_seeks_only_matching_locations_and_merges_streams(tmp_path: Path) -> None:
    path = _recording_index(tmp_path)
    now = 2_000_000
    with sqlite3.connect(path) as conn:
        conn.executemany(
            "insert into recordings(path, camera_id, source, name, size_bytes, modified_at, "
            "start_epoch, duration_seconds, end_epoch, location_id) "
            "values (?, ?, 'main', 'clip.mp4', 1, 0, ?, 10, ?, ?)",
            [(f"/other/{i}", "gate", i, i + 10, "other") for i in range(12000)]
            + [("/a", "gate", 20000, 20010, "one"), ("/b", "gate", 19900, 19910, "two"),
               ("/c", "yard", 19950, 19960, "one"), ("/d", "gate", 19800, 19810, "two")],
        )

    ticks = 0

    def tick() -> int:
        nonlocal ticks
        ticks += 1
        return 0

    def measured():
        conn = _connect(path)()
        conn.set_progress_handler(tick, 100)
        return conn

    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", measured, RecordingRetentionConfig(),
        protected_paths_provider=lambda: {"/d"},
    )
    groups = [{"camera_id": k, "source": "main", "retention_days": 30} for k in ("gate", "yard")]
    rows = service._candidates(
        {"per_camera": groups, "reclaim": {"pressure_location_ids": {"pool": ["one", "two"]}}},
        now_epoch=now, quota_reclaim_bytes=0, free_reclaim_by_location={"pool": 2},
    )
    assert [row["path"] for row in rows] == ["/b", "/c"]
    assert ticks < 50, ticks


@pytest.mark.parametrize("mode", ["age", "quota", "pooled"])
def test_global_batch_bounds_probes_of_younger_protected_stream(tmp_path: Path, mode: str) -> None:
    index = _recording_index(tmp_path)
    cameras = ("gate", "yard", "shop")
    # Ties preserve camera order, then rowid within a stream, even when the
    # pressure group lists its two locations in the opposite insertion order.
    oldest = [
        (f"/clip/{i}", cameras[i % 4 // 2], i // 4, i // 4 + 1, "a" if i % 2 else "b")
        for i in range(100)
    ]
    newer = [(f"/shop/{i}", "shop", 100 + i, 101 + i, "a") for i in range(8192)]
    _insert_clips(index, oldest + newer)
    protected = {row[0] for row in newer}
    subset = Mock(side_effect=protected.intersection)
    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", _connect(index), RecordingRetentionConfig(),
        protected_paths_provider=lambda: pytest.fail("unexpected full scan"),
        protected_subset_provider=subset,
    )
    groups = [
        {"camera_id": camera, "source": "main", "retention_days": 7 if mode == "age" else 30}
        for camera in cameras
    ]
    rows = service._candidates(
        {"per_camera": groups, "policy": {"cleanup_batch_files": 100},
         "reclaim": {"pressure_location_ids": {"pool": ["a", "b"]}}},
        now_epoch=2_000_000, quota_reclaim_bytes=100 if mode == "quota" else 0,
        free_reclaim_by_location={"pool": 100} if mode == "pooled" else {},
    )
    assert [row["path"] for row in rows] == [row[0] for row in oldest]
    assert sum(len(call.args[0]) for call in subset.call_args_list) <= 256


@pytest.mark.parametrize("mode", ["age", "quota", "pooled"])
def test_selection_releases_index_before_each_protection_lookup(tmp_path: Path, mode: str) -> None:
    index = _recording_index(tmp_path)
    # Equal timestamps force continuation through the rowid tie-breaker.
    clips = [(f"/gate/{i}", "gate", 1, 2, "a" if i % 2 else "b") for i in range(800)]
    _insert_clips(index, clips)
    protected = {row[0] for row in clips[:750]}

    def subset(paths):
        # A writer can commit even when a WAL reader still pins old frames.
        # Truncation also requires all the recording readers to have left.
        with sqlite3.connect(index, timeout=0) as writer:
            writer.execute("update recordings set modified_at=modified_at+1 where path='/gate/0'")
            writer.commit()
            assert writer.execute("pragma wal_checkpoint(truncate)").fetchone() == (0, 0, 0)
        return protected.intersection(paths)

    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", _connect(index), RecordingRetentionConfig(),
        protected_paths_provider=set, protected_subset_provider=subset,
    )
    groups = [{"camera_id": "gate", "source": "main", "retention_days": 7 if mode == "age" else 30}]
    rows = service._candidates(
        {"per_camera": groups, "reclaim": {"pressure_location_ids": {"pool": ["a", "b"]}}},
        now_epoch=2_000_000, quota_reclaim_bytes=50 if mode == "quota" else 0,
        free_reclaim_by_location={"pool": 50} if mode == "pooled" else {},
    )
    assert [row["path"] for row in rows] == [row[0] for row in clips[750:]]


@pytest.mark.parametrize("earlier", [True, False])
def test_retiming_across_an_oldest_page_retries_in_order(tmp_path: Path, earlier: bool) -> None:
    index = _recording_index(tmp_path)
    _insert_clips(index, [(f"/gate/{i}", "gate", i, i + 1, "a") for i in range(1024)])
    first = 128 if earlier else 1023
    protected = {f"/gate/{i}" for i in range(first)}
    moved = False

    def subset(paths):
        nonlocal moved
        if not moved:
            moved = True
            with sqlite3.connect(index) as writer:
                start, path = (126.5, "/gate/128") if earlier else (900.5, "/gate/0")
                writer.execute("update recordings set start_epoch=?,end_epoch=? where path=?",
                               (start, start + 1, path))
        return paths & protected

    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", _connect(index), RecordingRetentionConfig(),
        protected_paths_provider=set, protected_subset_provider=subset,
    )
    rows = service._candidates(
        {"per_camera": [{"camera_id": "gate", "source": "main", "retention_days": 7}],
         "policy": {"cleanup_batch_files": 1}},
        now_epoch=2_000_000, quota_reclaim_bytes=0, free_reclaim_by_location={},
    )
    assert [row["path"] for row in rows] == [f"/gate/{first}"]


def test_continuous_retiming_defers_selection_after_one_retry(tmp_path: Path) -> None:
    index = _recording_index(tmp_path)
    _insert_clips(index, [(f"/gate/{i}", "gate", i, i + 1, "a") for i in range(256)])
    protected = {f"/gate/{i}" for i in range(128)}
    attempts = 0

    def subset(paths):
        nonlocal attempts
        if "/gate/0" in paths:
            attempts += 1
            with sqlite3.connect(index) as writer:
                writer.execute("update recordings set start_epoch=start_epoch-1 where path='/gate/0'")
        return paths & protected

    def measured():
        connection = sqlite3.connect(index, factory=closing_connection_factory("recording_index"))
        connection.row_factory = sqlite3.Row
        return connection

    metrics = database_metrics("recording_index")
    before = metrics.snapshot()["transactions_failed"]
    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", measured, RecordingRetentionConfig(),
        protected_paths_provider=set, protected_subset_provider=subset,
    )
    assert service._candidates(
        {"per_camera": [{"camera_id": "gate", "source": "main", "retention_days": 7}]},
        now_epoch=2_000_000, quota_reclaim_bytes=0, free_reclaim_by_location={},
    ) == []
    assert attempts == 2
    assert metrics.snapshot()["transactions_failed"] == before


def test_selection_does_not_chase_new_or_retimed_clips(tmp_path: Path) -> None:
    index = _recording_index(tmp_path)
    clips = [(f"/gate/{i}", "gate", i, i + 1, "a") for i in range(1024)]
    _insert_clips(index, clips)
    with sqlite3.connect(index) as writer:
        # Rowids are signed. A negative maximum is still a nonempty archive.
        writer.execute("update recordings set rowid=rowid-2048")
    visits: list[str] = []

    def subset(paths):
        if not visits:
            # A backfill lands in the unread suffix and the first page moves
            # past the end. The next cleanup pass can inspect those changes.
            _insert_clips(index, [("/new", "gate", 900, 901, "a")])
            with sqlite3.connect(index) as writer:
                writer.execute("update recordings set start_epoch=2000,end_epoch=2001 where path='/gate/0'")
        visits.extend(paths)
        return paths

    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", _connect(index), RecordingRetentionConfig(),
        protected_paths_provider=set, protected_subset_provider=subset,
    )
    assert service._candidates(
        {"per_camera": [{"camera_id": "gate", "source": "main", "retention_days": 7}]},
        now_epoch=2_000_000, quota_reclaim_bytes=0, free_reclaim_by_location={},
    ) == []
    # One re-read of the original range after the timing correction.
    # Neither attempt can chase the new backfill.
    assert sorted(visits) == sorted([row[0] for row in clips] * 2)


def test_long_protected_prefix_uses_fewer_bounded_lookups(tmp_path: Path) -> None:
    index = _recording_index(tmp_path)
    clips = [(f"/gate/{i}", "gate", i, i + 1, "a") for i in range(8192 + 100)]
    _insert_clips(index, clips)
    protected = {row[0] for row in clips[:8192]}
    sizes = []

    def subset(paths):
        sizes.append(len(paths))
        paths.intersection_update(protected)
        return paths

    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", _connect(index), RecordingRetentionConfig(),
        protected_paths_provider=lambda: pytest.fail("unexpected full scan"),
        protected_subset_provider=subset,
    )
    rows = service._candidates(
        {"per_camera": [{"camera_id": "gate", "source": "main", "retention_days": 7}]},
        now_epoch=2_000_000, quota_reclaim_bytes=0, free_reclaim_by_location={},
    )
    assert [row["path"] for row in rows] == [row[0] for row in clips[8192:]]
    assert max(sizes) <= 1024
    assert len(sizes) <= 16


def test_stop_during_protected_prefix_cancels_remaining_passes(tmp_path: Path) -> None:
    index = _recording_index(tmp_path)
    _insert_clips(index, [(f"/clip/{i}", "gate", i, i + 1, "a") for i in range(1024)])
    calls = []

    def lookup(paths):
        calls.append(len(paths))
        service._stop.set()
        return paths

    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", _connect(index), RecordingRetentionConfig(),
        protected_paths_provider=lambda: pytest.fail("unexpected full scan"),
        protected_subset_provider=lookup,
    )
    result = service._apply_plan(
        {"per_camera": [{"camera_id": "gate", "source": "main", "retention_days": 7}]},
        apply=True, now_epoch=2_000_000, planned_reclaim_bytes=100,
        quota_reclaim_bytes=100, free_reclaim_by_location={"a": 100},
    )
    assert len(calls) == 1
    assert result["cancelled"] and result["selected_files"] == 0
    timing = service.cleanup_timing.snapshot()
    assert (timing["attempts"], timing["cancelled"], timing["failed"]) == (1, 1, 0)
    assert timing["last"]["cancelled"] == 1 and timing["last"]["failed"] == 0
    assert "media_ms" not in timing["last"] and "index_commit_ms" not in timing["last"]


def test_merged_pages_preserve_stream_limits_before_retries(tmp_path: Path) -> None:
    index = _recording_index(tmp_path)
    gate = [(f"/gate/{i}", "gate", i, i + 1, "a") for i in range(420)]
    yard = [("/yard/0", "yard", 1000, 1001, "b")]
    _insert_clips(index, gate + yard)
    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", _connect(index), RecordingRetentionConfig(),
        protected_paths_provider=lambda: {"/gate/0"},
        protected_subset_provider=lambda paths: paths & {"/gate/0"},
    )
    # The protected first clip does not consume a slot. The next 399 clips
    # are waiting for retry and do count toward the 400-row age pass limit.
    service._delete_retry_after = {f"/gate/{i}": float("inf") for i in range(1, 400)}
    groups = [{"camera_id": c, "source": "main", "retention_days": 7} for c in ("gate", "yard")]
    rows = service._candidates(
        {"per_camera": groups, "policy": {"cleanup_batch_files": 100}},
        now_epoch=2_000_000, quota_reclaim_bytes=0, free_reclaim_by_location={},
    )
    assert [row["path"] for row in rows] == ["/gate/400", "/yard/0"]


def test_recorder_checks_only_candidate_references_and_fresh_leases(tmp_path: Path) -> None:
    from survng.app.recorder import Recorder

    store = EventStore(tmp_path)
    recorder = Recorder(
        "ffmpeg", tmp_path, protected_recording_paths=lambda: pytest.fail("full history read"),
        protected_recording_subset=store.protected_recording_subset,
        retention_config=RecordingRetentionConfig(main_days=7),
    )
    paths = [str(tmp_path / "recordings" / f"{i}.mp4") for i in range(260)]
    with recorder._index_connection() as conn:
        conn.executemany(
            "insert into recordings(path, camera_id, source, name, size_bytes, modified_at, "
            "start_epoch, duration_seconds, end_epoch) values (?, 'gate','main','clip',1,0,?,1,?)",
            [(p, i, i+1) for i, p in enumerate(paths)],
        )
    with store._connect() as conn:
        conn.executemany(
            "insert into acquired_observations values(?, 'gate', 1, '{}', '', ?)",
            [(str(i), f"recordings/{i}.mp4") for i in range(257)],
        )
    service = recorder.retention
    now = 2_000_000
    plan = service.plan(now_epoch=now)
    assert plan["reclaim"]["protected_expired_files"] == 257
    service._delete_retry_after[paths[257]] = float("inf")
    recorder._playback_leases[paths[258]] = float("inf")

    def selected():
        return [r["path"] for r in service._candidates(
            plan, now_epoch=now, quota_reclaim_bytes=0, free_reclaim_by_location={},
        )]

    assert selected() == [paths[259]]
    recorder._playback_leases.clear()
    with store._connect() as conn:
        conn.execute("update acquired_observations set recording_path=? where id='0'", (paths[259],))
    assert selected() == [paths[0], paths[258]]


@pytest.mark.parametrize("in_place", [False, True])
def test_playback_lease_and_incident_sets_stay_independent(tmp_path: Path, in_place: bool) -> None:
    from survng.app.recorder import Recorder

    clip = str(tmp_path / "recordings" / "leased.mp4")
    references: set[str] = set()

    def subset(paths):
        if in_place:
            paths.intersection_update(references)
            return paths
        return references

    recorder = Recorder(
        "ffmpeg", tmp_path,
        protected_recording_paths=lambda: references,
        protected_recording_subset=subset,
    )
    requested = {clip}
    recorder._playback_leases[clip] = float("inf")
    assert recorder._protected_recording_subset(requested) == {clip}
    assert requested == {clip}
    recorder._playback_leases.clear()
    assert recorder._protected_recording_subset({clip}) == set()
    assert references == set()


@pytest.mark.parametrize("fallback", [False, True])
def test_batch_rechecks_reference_moved_between_pages(tmp_path: Path, fallback: bool) -> None:
    store = EventStore(tmp_path)
    index = _recording_index(tmp_path)
    clips = [str(tmp_path / "recordings" / f"{i}.mp4") for i in range(129)]
    _insert_clips(index, [(path, "gate", i, i + 1, "default") for i, path in enumerate(clips)])
    with store._connect() as writer:
        writer.execute(
            "insert into acquired_observations values('event', 'gate', 1, '{}', '', ?)",
            (clips[-1],),
        )

    pages = []

    def lookup(paths):
        pages.append(paths)
        if fallback and len(pages) == 2:
            return None
        protected = store.protected_recording_subset(paths)
        if len(pages) == 1:
            # Move the only reference to a file already checked in this page.
            with store._connect() as writer:
                writer.execute("update acquired_observations set recording_path=?", (clips[0],))
        return protected

    full = Mock(wraps=store.protected_recording_paths)
    delete = Mock(return_value=False)
    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", _connect(index), RecordingRetentionConfig(),
        protected_paths_provider=full, protected_subset_provider=lookup,
        volume_verdict=lambda path: "present", delete_recording_provider=delete,
    )
    service._apply_plan(
        {"per_camera": [{"camera_id": "gate", "source": "main", "retention_days": 7}],
         "policy": {"cleanup_batch_files": len(clips)}},
        apply=True, now_epoch=2_000_000, planned_reclaim_bytes=0,
        quota_reclaim_bytes=0, free_reclaim_by_location={},
    )

    assert clips[0] in pages[0] and clips[-1] not in pages[0]
    assert [str(call.args[0]) for call in delete.call_args_list] == clips[1:]
    assert full.call_count == int(fallback)


@pytest.mark.parametrize("provider", ["full", "fallback", "mutating_fallback"])
def test_batch_refreshes_full_protection_after_retry_filtering(tmp_path, monkeypatch, provider):
    store = EventStore(tmp_path)
    index = _recording_index(tmp_path)
    clips = [str(tmp_path / "recordings" / f"{i}.mp4") for i in range(3)]
    _insert_clips(index, [(path, "gate", i, i + 1, "default") for i, path in enumerate(clips)])

    def reference(i):
        with store._connect() as writer:
            writer.execute(
                "insert into acquired_observations values(?, 'gate', 1, '{}', '', ?)",
                (str(i), f"./recordings/{i}.mp4"),
            )

    def lookup(paths):
        if provider == "mutating_fallback":
            paths.clear()
        return None

    def retry_ready(path):
        if path == clips[1]:
            reference(1)
        return True

    reference(0)
    delete = Mock(return_value=False)
    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", _connect(index), RecordingRetentionConfig(),
        protected_paths_provider=store.protected_recording_paths,
        protected_subset_provider=None if provider == "full" else lookup,
        volume_verdict=lambda path: "present", delete_recording_provider=delete,
    )
    monkeypatch.setattr(service, "_candidate_retry_ready", retry_ready)
    service._apply_plan(
        {"per_camera": [{"camera_id": "gate", "source": "main", "retention_days": 7}]},
        apply=True, now_epoch=2_000_000, planned_reclaim_bytes=0,
        quota_reclaim_bytes=0, free_reclaim_by_location={},
    )
    delete.assert_called_once_with(Path(clips[2]))


def test_idle_snapshot_pass_skips_ranking_but_expired_asset_still_qualifies(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    with store._connect() as conn:
        conn.executemany(
            "insert into scene_snapshot_assets values (?, 'gate', '2026-01-01', 10)",
            [(f"snapshot/{i}.jpg",) for i in range(10_000)],
        )
    statements = []
    connect = store._connect

    def measured():
        conn = connect()
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(store, "_connect", measured)
    assert store._snapshot_retention_candidates("2026-01-01", 10) == []
    assert not any("row_number" in sql.lower() for sql in statements)
    with connect() as conn:
        conn.execute("insert into scene_snapshot_assets values ('old.jpg','gate','2025-01-01',10)")
    assert [row["snapshot_path"] for row in store._snapshot_retention_candidates(
        "2026-01-01", 10,
    )] == ["old.jpg"]


def test_alias_heavy_selection_falls_back_once_per_scan_and_final_check(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    path = _recording_index(tmp_path)
    with sqlite3.connect(path) as conn:
        conn.executemany(
            "insert into recordings(path, camera_id, source, name, size_bytes, modified_at, "
            "start_epoch, duration_seconds, end_epoch) values (?, 'gate','main','clip',1,0,?,1,?)",
            [(str(tmp_path / f"{i}.mp4"), i, i+1) for i in range(501)],
        )
    with store._connect() as conn:
        conn.executemany(
            "insert into acquired_observations values(?, 'gate', 1, '{}', '', ?)",
            [(str(i), f"./{i}.mp4") for i in range(500)],
        )
    full = Mock(wraps=store.protected_recording_paths)
    subset = Mock(wraps=store.protected_recording_subset)
    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", _connect(path), RecordingRetentionConfig(),
        protected_paths_provider=full, protected_subset_provider=subset,
    )
    groups = [{"camera_id": "gate", "source": "main", "retention_days": 7}]

    def selected():
        return [row["path"] for row in service._candidates(
            {"per_camera": groups}, now_epoch=2_000_000, quota_reclaim_bytes=2,
            free_reclaim_by_location={"default": 2},
        )]

    assert selected() == [str(tmp_path / "500.mp4")]
    assert full.call_count == subset.call_count == 2
    with store._connect() as conn:
        conn.execute("update acquired_observations set recording_path='./500.mp4' where id='1'")
    assert selected() == [str(tmp_path / "1.mp4")]
    assert full.call_count == subset.call_count == 4


def test_subset_only_cannot_fall_back_to_unprotected_cleanup(tmp_path: Path) -> None:
    from survng.app.recorder import Recorder

    with pytest.raises(ValueError, match="full protection"):
        Recorder("ffmpeg", tmp_path, protected_recording_subset=lambda _: None)
    with pytest.raises(ValueError, match="full protection"):
        RecordingRetentionService(
            tmp_path, tmp_path / "recordings", _connect(tmp_path / "index.db"),
            RecordingRetentionConfig(), protected_subset_provider=lambda _: None,
        )


@pytest.mark.parametrize("mode", ["age", "quota", "pooled"])
def test_deferred_younger_generation_is_not_drained_before_the_oldest_batch(tmp_path: Path, mode: str) -> None:
    index = _recording_index(tmp_path)
    generation = "f" * 32
    oldest = [(f"/old/{i}", "first", i, i + 1, "a") for i in range(150)]
    later = [
        (f"/later/20250101-000000.000000+0000-{generation}-{i:09}.mp4",
         "second", 200 + i, 201 + i, "b")
        for i in range(8192)
    ]
    _insert_clips(index, oldest + later)
    fetched = 0

    def count_rows(cursor, values):
        nonlocal fetched
        fetched += 1
        return sqlite3.Row(cursor, values)

    def connect():
        conn = sqlite3.connect(index)
        conn.row_factory = count_rows
        return conn

    shared = set()
    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", connect, RecordingRetentionConfig(),
        protected_paths_provider=set, protected_subset_provider=lambda paths: shared,
    )
    service._deferred_timings.add(generation)
    groups = [
        {"camera_id": camera, "source": "main", "retention_days": 7 if mode == "age" else 30}
        for camera in ("first", "second")
    ]
    selected = service._candidates(
        {"per_camera": groups, "policy": {"cleanup_batch_files": 100},
         "reclaim": {"pressure_location_ids": {"pool": ["a", "b"]}}},
        now_epoch=2_000_000, quota_reclaim_bytes=100 if mode == "quota" else 0,
        free_reclaim_by_location={"pool": 100} if mode == "pooled" else {},
    )
    assert [row["path"] for row in selected] == [row[0] for row in oldest[:100]]
    assert fetched <= 256
    assert not shared


@pytest.mark.parametrize("fail_second", [False, True])
def test_retention_stage_timing_separates_probes_media_and_index(tmp_path, fail_second):
    index = _recording_index(tmp_path)
    directory = tmp_path / "recordings"
    directory.mkdir(exist_ok=True)
    files = [directory / f"{i}.mp4" for i in range(2)]
    for path in files:
        path.write_bytes(b"x")
    _insert_clips(index, [(str(p), "gate", i, i + 1, "default") for i, p in enumerate(files)])
    millis = 0
    order = []

    def acquire(paths):
        nonlocal millis
        millis += 13
        order.append("acquired")
        return Mock(close=lambda: order.append("released")), paths

    def protected(paths):
        nonlocal millis
        if order:  # The initial selection also checks protection before taking a lease.
            millis += 17
            order.append("rechecked")
        return set()

    class Connection(sqlite3.Connection):
        deleting = False

        def execute(self, sql, parameters=()):
            nonlocal millis
            if sql.startswith("SELECT 1 FROM recordings WHERE path = ?"):
                millis += 2
            return super().execute(sql, parameters)

        def executemany(self, sql, rows):
            self.deleting = sql.startswith("DELETE FROM recordings WHERE")
            return super().executemany(sql, rows)

        def __exit__(self, *args):
            nonlocal millis
            result = super().__exit__(*args)
            if self.deleting:
                millis += 11  # Count the writer's commit, not only executemany.
                order.append("committed")
            return result

    def connect():
        db = sqlite3.connect(index, factory=Connection)
        db.row_factory = sqlite3.Row
        return db

    def probe(path):
        nonlocal millis
        millis += 3
        return "present"

    def delete(path):
        nonlocal millis
        millis += 7
        order.append("delete")
        if fail_second and path == files[1]:
            raise RuntimeError("private callback detail")
        path.unlink()
        return True

    service = RecordingRetentionService(
        tmp_path, directory, connect, RecordingRetentionConfig(),
        volume_verdict=probe, delete_recording_provider=delete,
        recording_locks=Mock(exclusive_available=acquire),
        protected_paths_provider=set, protected_subset_provider=protected,
    )
    plan = {"per_camera": [{"camera_id": "gate", "source": "main", "retention_days": 7}]}
    options = dict(now_epoch=2_000_000, planned_reclaim_bytes=2, quota_reclaim_bytes=2,
                   free_reclaim_by_location={})
    service.cleanup_timing.clock_ns = lambda: millis * 1_000_000
    service._apply_plan(plan, apply=False, **options)
    assert service.cleanup_timing.snapshot()["attempts"] == 0
    if fail_second:
        with pytest.raises(RuntimeError, match="private callback detail"):
            service._apply_plan(plan, apply=True, **options)
    else:
        result = service._apply_plan(plan, apply=True, **options)
        assert result["deleted_files"] == 2 and "media_ms" not in result
    timing = service.cleanup_timing.snapshot()
    assert timing["attempts"] == 1 and timing["failed"] == int(fail_second)
    assert "private" not in repr(timing) and str(tmp_path) not in repr(timing)
    sample = timing["last"]
    assert (sample["probe_ms"], sample["identity_ms"], sample["media_ms"]) == (6, 4, 14)
    assert (sample["ownership_ms"], sample["recheck_ms"]) == (13, 17)
    assert sample["index_commit_ms"] == 11 and sample["total_ms"] == 65
    assert order == ["acquired", "rechecked", "delete", "delete", "committed", "released"]
    assert "snapshot_cleanup_ms" not in sample
    with _connect(index)() as db:
        assert db.execute("select count(*) from recordings").fetchone()[0] == int(fail_second)
    assert not files[0].exists() and files[1].exists() == fail_second


@pytest.mark.parametrize("initial,confirmation", [
    ("confirmed_absent", "present"), ("confirmed_absent", "confirmed_absent"),
    ("present", "unavailable"), ("present", "confirmed_absent"),
])
def test_retention_stage_timing_includes_final_volume_probe(tmp_path, initial, confirmation):
    index = _recording_index(tmp_path)
    clip = tmp_path / "recordings" / "clip.mp4"
    clip.parent.mkdir(exist_ok=True)
    _insert_clips(index, [(str(clip), "gate", 0, 1, "default")])
    millis = 0
    verdicts = iter([(initial, 3), (confirmation, 6000)])

    def probe(path):
        nonlocal millis
        verdict, elapsed = next(verdicts)
        millis += elapsed
        if verdict == "present":
            path.write_bytes(b"existing")
        return verdict

    def unlink_race(path):
        nonlocal millis
        millis += 5
        path.unlink()  # Another actor removed the file before our unlink.
        raise FileNotFoundError

    service = RecordingRetentionService(
        tmp_path, clip.parent, _connect(index), RecordingRetentionConfig(),
        volume_verdict=probe, delete_recording_provider=unlink_race,
    )
    service.cleanup_timing.clock_ns = lambda: millis * 1_000_000
    result = service._apply_plan(
        {"per_camera": [{"camera_id": "gate", "source": "main", "retention_days": 7}]},
        apply=True, now_epoch=2_000_000, planned_reclaim_bytes=1,
        quota_reclaim_bytes=1, free_reclaim_by_location={},
    )
    sample = service.cleanup_timing.snapshot()["last"]
    assert sample["probe_ms"] == 6003
    assert sample.get("media_ms") == (5 if initial == "present" else None)
    assert sample["total_ms"] == (6008 if initial == "present" else 6003)
    missing = confirmation == "confirmed_absent"
    assert result["deleted_files"] == 0 and result["missing_files"] == int(missing)
    assert result["failed_files"] == int(confirmation == "unavailable")
    assert clip.exists() == (confirmation == "present")
    with _connect(index)() as db:
        assert db.execute("select count(*) from recordings").fetchone()[0] == int(not missing)


def test_retention_stage_timing_distinguishes_rollup_and_fallback(tmp_path, monkeypatch):
    from itertools import count

    from survng.app.event_store import store as module

    store = EventStore(tmp_path)
    with store._connect() as db:
        db.execute("insert into scene_snapshot_assets values ('private.jpg', 'a', '1969', 4)")
    metrics = store.snapshot_rollup_timing
    metrics.clock_ns = count(step=1_000_000).__next__
    expected = store.snapshot_retention_plan(0)
    metrics.clock_ns = lambda: 0
    first = metrics.snapshot()["last"]
    assert {"reader_ms", "events_ms", "assets_ms", "merge_ms"} <= first.keys()
    assert "fallback_ms" not in first and "reader_ms" not in expected
    with module._SNAPSHOT_PLAN_SLOT:
        assert store.snapshot_retention_plan(0) == expected
    busy = metrics.snapshot()["last"]
    assert "fallback_ms" in busy and "reader_ms" not in busy
    monkeypatch.setattr(module, "_SNAPSHOT_PLAN_BYTES", 128)
    assert store.snapshot_retention_plan(0) == expected
    discarded = metrics.snapshot()["last"]
    assert {"reader_ms", "fallback_ms"} <= discarded.keys() and "merge_ms" not in discarded
    metrics.clock_ns = Mock(side_effect=RuntimeError("private clock detail"))
    assert store.snapshot_retention_plan(0) == expected
    invalid = metrics.snapshot()
    assert invalid["metric_failures"] == 1 and "last" not in invalid
    assert "private" not in repr(invalid)
    assert invalid["slowest"] == first
    metrics.clock_ns = lambda: 0
    assert store.snapshot_retention_plan(0) == expected
    recovered = metrics.snapshot()
    assert recovered["last"]["total_ms"] == 0 < first["total_ms"]
    assert recovered["slowest"] == first
