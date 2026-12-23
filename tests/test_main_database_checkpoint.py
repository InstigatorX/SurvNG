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
