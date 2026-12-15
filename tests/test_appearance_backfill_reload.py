"""A reload must not re-queue a job the previous backfill worker still holds.

A settings reload builds a new DeferredAppearanceBackfill while the old
worker is running. Restart recovery (every running job back to queued) runs
once per process; a stalled job is re-queued when a worker starts, but only
after STALLED_JOB_SECONDS without progress.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from survng.app import main_database
from survng.app.appearance_backfill import STALLED_JOB_SECONDS, DeferredAppearanceBackfill
from survng.app.appearance_index import AppearanceIndex
from survng.app.config import ObjectTrackingConfig
from survng.app.main_database import forget_startup_recovery


def _service(database: Path, root: Path) -> DeferredAppearanceBackfill:
    return DeferredAppearanceBackfill(
        database, root, ObjectTrackingConfig(), Mock(), AppearanceIndex(database), Mock(),
    )


def _running_job(database: Path, event_id: int, updated_at: str) -> None:
    with sqlite3.connect(database) as connection:
        connection.execute("insert or ignore into events values (?)", (event_id,))
        connection.execute(
            "insert into appearance_backfill_jobs(event_id, camera_id, state, available_at, "
            "created_at, updated_at) values (?, 'gate', 'running', 0, ?, ?)",
            (event_id, updated_at, updated_at),
        )


def _state(database: Path, event_id: int) -> str:
    with sqlite3.connect(database) as connection:
        return connection.execute(
            "select state from appearance_backfill_jobs where event_id = ?", (event_id,)
        ).fetchone()[0]


def _database(tmp_path: Path) -> Path:
    database = tmp_path / "events.db"
    with sqlite3.connect(database) as connection:
        connection.execute("create table events (id integer primary key)")
    return database


def test_reload_leaves_a_job_the_old_worker_holds(tmp_path: Path) -> None:
    database = _database(tmp_path)
    _service(database, tmp_path)
    _running_job(database, 7, datetime.now(timezone.utc).isoformat())

    _service(database, tmp_path)  # reload: same process
    assert _state(database, 7) == "running"

    forget_startup_recovery()
    _service(database, tmp_path)  # new process
    assert _state(database, 7) == "queued"


def test_starting_a_worker_requeues_only_stalled_jobs(tmp_path: Path) -> None:
    database = _database(tmp_path)
    service = _service(database, tmp_path)
    now = datetime.now(timezone.utc)
    _running_job(database, 7, (now - timedelta(seconds=STALLED_JOB_SECONDS + 60)).isoformat())
    _running_job(database, 8, now.isoformat())

    assert service._requeue_stalled_jobs() == 1
    assert _state(database, 7) == "queued"
    assert _state(database, 8) == "running"


@pytest.mark.parametrize("indexed", [False, True])
def test_clean_restart_requeues_running_jobs_without_historical_deletes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, indexed: bool,
) -> None:
    database = _database(tmp_path)
    _service(database, tmp_path)
    _running_job(database, 1, "time")
    _running_job(database, 25000, "time")
    if indexed:
        with sqlite3.connect(database) as conn:
            conn.execute("alter table events add column created_at text")
            conn.execute("alter table events add column objects_json text")
            conn.execute("create index idx_events_created_at on events(created_at desc)")
    statements = []
    original = DeferredAppearanceBackfill._connect

    def traced(owner):
        conn = original(owner)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(DeferredAppearanceBackfill, "_connect", traced)
    forget_startup_recovery()
    _service(database, tmp_path)
    assert _state(database, 1) == _state(database, 25000) == "queued"
    queries = [" ".join(sql.lower().split()) for sql in statements]
    assert not any(sql.startswith("delete from appearance_backfill_jobs") for sql in queries)
    assert not any("min(event_id), max(event_id)" in sql for sql in queries)
    if indexed:
        check = next(sql for sql in queries if "except" in sql and "appearance_backfill_jobs" in sql)
        with sqlite3.connect(database) as conn:
            plan = [row[3] for row in conn.execute("explain query plan " + check)]
        assert any("COVERING INDEX idx_appearance_backfill_" in step for step in plan), plan
        assert any("COVERING INDEX idx_events_created_at" in step for step in plan), plan


@pytest.mark.parametrize("mode", ["stable", "orphan", "ties", "writer", "invalid_text", "blob", "long"])
def test_backfill_pages_check_each_job_against_stable_events(tmp_path, monkeypatch, mode):
    from survng.app.event_store import EventStore

    store = EventStore(tmp_path)
    service = _service(store.db_path, tmp_path)
    monkeypatch.setattr(main_database, "_RECOVERY_PAGE_ROWS", 4, raising=False)
    ids = [-5, 0, 7, 20, 54, 60, 61, 68, 99, 2**35]
    with sqlite3.connect(store.db_path) as db:
        db.executemany(
            "insert into events(id,camera_id,kind,created_at) values (?,'gate','object',?)",
            [(key, str(i)) for i, key in enumerate(ids)],
        )
        db.executemany(
            "insert into appearance_backfill_jobs(event_id,camera_id,state,available_at,created_at,updated_at) "
            "values (?,'gate','queued',0,'time',?)",
            [(key, "tie" if mode == "ties" else str(i // 2)) for i, key in enumerate(ids)],
        )
        if mode == "orphan":
            db.execute("delete from events where id=?", (ids[-1],))
        elif mode == "invalid_text":
            db.execute("update appearance_backfill_jobs set updated_at=cast(x'ff' as text)")
        elif mode == "blob":
            db.execute("update appearance_backfill_jobs set updated_at=x'ff'")
        elif mode == "long":
            db.execute("update appearance_backfill_jobs set updated_at=printf('%0300d',event_id)")
    statements = []
    original = service._connect
    changed = False

    def observe(sql):
        nonlocal changed
        sql = " ".join(sql.lower().split())
        statements.append(sql)
        if mode == "writer" and not changed and "from events " in sql and "order by created_at" in sql:
            changed = True
            with sqlite3.connect(store.db_path) as writer:
                writer.execute("update appearance_backfill_jobs set event_id=-8 where event_id=-5")

    def traced():
        db = original()
        db.set_trace_callback(observe)
        return db

    monkeypatch.setattr(service, "_connect", traced)
    service._repair_orphan_jobs()
    assert changed == (mode == "writer")
    assert any("except select id from events" in sql for sql in statements) == (mode != "stable")
    with original() as db:
        remaining = [row[0] for row in db.execute("select event_id from appearance_backfill_jobs order by event_id")]
    assert remaining == (ids[1:] if changed else ids[:-1] if mode == "orphan" else ids)


def test_replacement_after_recovery_never_stamps_a_different_database(tmp_path, monkeypatch):
    database = tmp_path / "events.db"
    with closing(sqlite3.connect(database)) as db:
        db.execute("create table events (id integer primary key)")
    _service(database, tmp_path)
    replacement = tmp_path / "new.db"
    with closing(sqlite3.connect(database)) as source, closing(sqlite3.connect(replacement)) as db:
        source.backup(db)
        db.execute("insert into events values (8)")
        db.execute(
            "insert into appearance_backfill_jobs(event_id,camera_id,state,available_at,created_at,updated_at) "
            "values (8,'gate','running',0,'time','time')"
        )
        db.commit()
    forget_startup_recovery()
    original = DeferredAppearanceBackfill._repair_orphan_jobs

    def replace_after_scan(service):
        original(service)
        assert not any(tmp_path.glob("*.db-wal"))
        replacement.replace(database)

    with monkeypatch.context() as patch:
        patch.setattr(DeferredAppearanceBackfill, "_repair_orphan_jobs", replace_after_scan)
        with pytest.raises(RuntimeError, match="replaced"):
            _service(database, tmp_path)
    assert _state(database, 8) == "running"
    _service(database, tmp_path)
    assert _state(database, 8) == "queued"


def test_sparse_legacy_jobs_keep_valid_rows_and_delete_orphans(tmp_path: Path) -> None:
    database = _database(tmp_path)
    _service(database, tmp_path)
    for event_id in (1, 20001, 20002, 40008):
        _running_job(database, event_id, "time")
    with sqlite3.connect(database) as conn:
        conn.execute("pragma foreign_keys=off")
        conn.execute("delete from events where id in (1, 20002)")
    forget_startup_recovery()
    _service(database, tmp_path)
    with sqlite3.connect(database) as conn:
        assert conn.execute("select event_id,state from appearance_backfill_jobs order by event_id").fetchall() == [
            (20001, "queued"), (40008, "queued"),
        ]
