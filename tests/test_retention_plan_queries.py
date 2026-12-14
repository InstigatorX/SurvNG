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


def test_snapshot_planning_reads_covering_index(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    ranked = EventStore._latest_snapshot_refs_cte()
    connection = sqlite3.connect(store.db_path)
    plan = _plan_steps(connection, ranked + " select count(*) from ranked where snapshot_rank = 1")

    assert any(step.startswith("SCAN events USING COVERING INDEX") for step in plan), plan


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
    paths.remove(segment)
    batch = service._candidates(
        plan, now_epoch=now, quota_reclaim_bytes=0, free_reclaim_by_location={},
    )
    assert [row["path"] for row in batch] == [segment]
    assert len(connections) == 1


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
