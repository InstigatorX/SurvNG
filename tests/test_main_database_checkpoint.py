"""Commits leave copying the write-ahead log to the background checkpointer."""
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest

from survng.app import main_database
from survng.app.main_database import MainDatabaseCheckpointer, connect_main_database


@pytest.fixture
def path(tmp_path: Path) -> Path:
    database = tmp_path / "main.db"
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("pragma journal_mode=wal")
        connection.execute("create table t (id integer primary key, v blob)")
    return database


def _wait(condition) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.005)


def _write(path: Path, count: int = 30) -> None:
    lock = threading.RLock()
    for _ in range(count):
        with connect_main_database(path, timeout=1, write_lock=lock) as connection:
            connection.execute("insert into t(v) values(zeroblob(400000))")


def _autocheckpoint(path: Path) -> int:
    with connect_main_database(path, timeout=1, write_lock=threading.RLock()) as connection:
        return connection.execute("pragma wal_autocheckpoint").fetchone()[0]


def test_commits_leave_the_database_file_to_the_checkpointer(path: Path) -> None:
    with closing(sqlite3.connect(path)) as reader:
        reader.execute("select * from t").fetchall()
        before = path.stat().st_size
        _write(path)
        assert path.stat().st_size > before  # Without the checkpointer a commit copies the log.

    checkpointer = MainDatabaseCheckpointer(path, interval=60)
    checkpointer.start()
    try:
        _wait(lambda: str(path) in main_database._CHECKPOINTED)
        before = path.read_bytes()
        _write(path)
        assert path.read_bytes() == before
        with closing(sqlite3.connect(path)) as connection:
            logged, copied = checkpointer.checkpoint(connection)
            assert logged == copied > 1000
            assert connection.execute("select count(*) from t").fetchone()[0] == 60
        assert path.read_bytes() != before
    finally:
        checkpointer.stop()


def test_checkpoint_does_not_wait_for_the_writer_or_a_reader(path: Path) -> None:
    lock = threading.RLock()
    with closing(sqlite3.connect(path)) as reader, closing(sqlite3.connect(path)) as control:
        reader.execute("begin")
        assert reader.execute("select count(*) from t").fetchone()[0] == 0
        _write(path, 1)
        with connect_main_database(path, timeout=1, write_lock=lock) as writer:
            writer.execute("insert into t(v) values(x'01')")
            started = time.monotonic()
            logged, copied = MainDatabaseCheckpointer.checkpoint(control)
            assert time.monotonic() - started < 1
            assert copied < logged  # The reader still needs the older pages.
        assert reader.execute("select count(*) from t").fetchone()[0] == 0
        reader.rollback()
        logged, copied = MainDatabaseCheckpointer.checkpoint(control)
        assert logged == copied


def test_commits_checkpoint_again_once_the_checkpointer_stops_or_fails(path: Path, monkeypatch) -> None:
    default = _autocheckpoint(path)
    checkpointer = MainDatabaseCheckpointer(path, interval=0.01)
    checkpointer.start()
    try:
        _wait(lambda: _autocheckpoint(path) == main_database.BACKSTOP_CHECKPOINT_PAGES)
        with monkeypatch.context() as patch:
            def fail(_connection):
                raise sqlite3.OperationalError("disk I/O error")

            patch.setattr(checkpointer, "checkpoint", fail)
            _wait(lambda: _autocheckpoint(path) == default)
        _wait(lambda: _autocheckpoint(path) == main_database.BACKSTOP_CHECKPOINT_PAGES)
    finally:
        checkpointer.stop()
    assert _autocheckpoint(path) == default
    assert not any(thread.name == "survng-database-checkpoint" for thread in threading.enumerate())


def test_requested_pass_runs_on_worker_and_failure_releases_waiter(path: Path, monkeypatch) -> None:
    worker = MainDatabaseCheckpointer(path, interval=60)
    assert worker.request_checkpoint() is None
    worker.start()
    try:
        _wait(lambda: _autocheckpoint(path) == main_database.BACKSTOP_CHECKPOINT_PAGES)
        before = path.stat().st_size
        _write(path, 3)
        assert path.stat().st_size == before
        done = worker.request_checkpoint()
        assert done is not None and done.wait(5)
        assert path.stat().st_size > before

        def fail(_connection):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(worker, "checkpoint", fail)
        worker.retention_timing.start_run()
        done = worker.request_checkpoint()
        assert done is not None and done.wait(5)
        metrics = worker.retention_timing.snapshot(finish=True)
        assert metrics["failed_passes"] == metrics["requested_passes"] == 1
        assert metrics["max_backlog_frames"] is None
        assert metrics["slowest_pass"]["failed"] == 1
        _wait(lambda: _autocheckpoint(path) != main_database.BACKSTOP_CHECKPOINT_PAGES)
        assert worker.request_checkpoint() is None
    finally:
        worker.stop()
    assert worker.request_checkpoint() is None


def test_requests_during_pass_share_the_next_attempt(path: Path, monkeypatch) -> None:
    worker = MainDatabaseCheckpointer(path, interval=60)
    entered, release = threading.Event(), threading.Event()
    worker.start()
    try:
        _wait(lambda: _autocheckpoint(path) == main_database.BACKSTOP_CHECKPOINT_PAGES)
        calls = []

        def checkpoint(connection):
            calls.append(threading.current_thread())
            entered.set()
            release.wait(5)
            return MainDatabaseCheckpointer.checkpoint(connection)

        monkeypatch.setattr(worker, "checkpoint", checkpoint)
        first = worker.request_checkpoint()
        assert first is not None and entered.wait(5)
        second = worker.request_checkpoint()
        assert second is not None and second is not first
        assert worker.request_checkpoint() is second
        assert not first.is_set() and not second.is_set()
        release.set()
        assert second.wait(5) and first.is_set()
        assert calls == [worker._thread, worker._thread]
    finally:
        release.set()
        worker.stop()


def test_requested_checkpoint_backs_off_when_reader_pins_wal(path: Path) -> None:
    worker = MainDatabaseCheckpointer(path, interval=60)
    worker.start()
    try:
        _wait(lambda: _autocheckpoint(path) == main_database.BACKSTOP_CHECKPOINT_PAGES)
        with closing(sqlite3.connect(path)) as reader:
            reader.execute("begin")
            reader.execute("select * from t").fetchall()
            _write(path, 1)
            worker.retention_timing.start_run()
            done = worker.request_checkpoint()
            assert done is not None and done.wait(5)
            metrics = worker.retention_timing.snapshot(finish=True)
            assert metrics["incomplete_passes"] == 1
            sample = metrics["slowest_pass"]
            assert metrics["max_backlog_frames"] == sample["logged_frames"] - sample["copied_frames"] > 0
            assert worker.request_checkpoint() is None
            assert not reader.execute("select * from t").fetchall()
        _wait(lambda: worker.request_checkpoint() is not None)
    finally:
        worker.stop()


def test_stop_releases_active_and_pending_requests_before_restart(path: Path, monkeypatch) -> None:
    worker = MainDatabaseCheckpointer(path, interval=60)
    entered = threading.Event()

    def wait_for_stop(_connection):
        entered.set()
        worker._stop.wait(5)
        return 0, 0

    worker.start()
    try:
        _wait(lambda: _autocheckpoint(path) == main_database.BACKSTOP_CHECKPOINT_PAGES)
        with monkeypatch.context() as patch:
            patch.setattr(worker, "checkpoint", wait_for_stop)
            active = worker.request_checkpoint()
            assert active is not None and entered.wait(5)
            pending = worker.request_checkpoint()
            assert pending is not None and not pending.is_set()
            worker.stop()
            assert active.is_set() and pending.is_set()

        worker.start()
        _wait(lambda: _autocheckpoint(path) == main_database.BACKSTOP_CHECKPOINT_PAGES)
        fresh = worker.request_checkpoint()
        assert fresh is not None and fresh is not pending and fresh.wait(5)
    finally:
        worker.stop()
