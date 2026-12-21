from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from survng.app import main_database
from survng.app.event_store import EventStore
from survng.app.main_database import (
    ClosingDatabaseConnection,
    closing_connection_factory,
    connect_main_database,
    database_metrics,
    database_metrics_snapshot,
)
from survng.app.media_exports import MediaExportStore
from survng.app.perf_samples import TimedLock
from survng.app.recording_process.index import RecordingIndexMixin
from survng.app.telemetry_store import TelemetryStore


@pytest.fixture()
def database(tmp_path: Path):
    path = tmp_path / "survng.sqlite3"
    lock = TimedLock(threading.RLock())

    def connect():
        return connect_main_database(path, timeout=1.0, write_lock=lock)

    with connect() as connection:
        connection.execute("create table t (value integer not null)")
    return connect, lock


def _main_count() -> int:
    return database_metrics("main").transactions.snapshot()["count"]


def test_write_transaction_records_duration_and_lock_hold(database) -> None:
    connect, lock = database
    before = _main_count()
    holds = lock.histograms()["hold"]["count"]

    with connect() as connection:
        connection.execute("insert into t(value) values (1)")
        time.sleep(0.02)

    assert _main_count() == before + 1
    histograms = lock.histograms()
    assert histograms["hold"]["count"] == holds + 1
    assert histograms["hold"]["max_ms"] >= 15.0
    assert database_metrics("main").transactions.snapshot()["max_ms"] >= 15.0
    # Reads do not take the shared writer lock.
    with connect() as connection:
        connection.execute("select count(*) from t").fetchone()
    assert lock.histograms()["hold"]["count"] == holds + 1


def test_contended_writer_records_wait(database) -> None:
    connect, lock = database
    started = threading.Event()
    before = database_metrics("main").snapshot()["write_lock_wait_ms"]["count"]

    def writer() -> None:
        started.set()
        with connect() as connection:
            connection.execute("insert into t(value) values (2)")

    with lock:
        worker = threading.Thread(target=writer)
        worker.start()
        assert started.wait(2.0)
        time.sleep(0.1)
    worker.join(2.0)
    assert not worker.is_alive()
    wait = lock.histograms()["wait"]
    assert lock.histograms()["contended"] >= 1
    assert wait["count"] >= 1 and wait["max_ms"] >= 50.0
    measured = database_metrics("main").snapshot()["write_lock_wait_ms"]
    assert measured["count"] == before + 1 and measured["max_ms"] >= 50.0


def test_exception_rolls_back_releases_lock_and_reraises_original(database) -> None:
    connect, lock = database
    failed = database_metrics("main").snapshot()["transactions_failed"]

    class Original(Exception):
        pass

    with pytest.raises(Original) as raised:
        with connect() as connection:
            connection.execute("insert into t(value) values (3)")
            raise Original("boom")
    assert str(raised.value) == "boom"
    assert database_metrics("main").snapshot()["transactions_failed"] == failed + 1
    assert lock.acquire(blocking=False)  # Released, not leaked to this thread.
    lock.release()
    _assert_free_from_other_thread(lock)
    with connect() as connection:
        assert connection.execute("select count(*) from t").fetchone()[0] == 0


def test_sql_error_and_busy_error_are_counted_and_propagate(database) -> None:
    connect, lock = database
    busy = database_metrics("main").snapshot()["busy_errors"]

    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        with connect() as connection:
            connection.execute("insert into t(value) values (4)")
            connection.execute("insert into missing(value) values (5)")
    assert database_metrics("main").snapshot()["busy_errors"] == busy
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        with connect() as connection:
            connection.execute("insert into t(value) values (6)")
            raise sqlite3.OperationalError("database is locked")
    assert database_metrics("main").snapshot()["busy_errors"] == busy + 1
    _assert_free_from_other_thread(lock)


def test_metric_failures_cannot_break_or_mask_a_transaction(database, monkeypatch) -> None:
    connect, lock = database

    def explode(*_args, **_kwargs):
        raise RuntimeError("metrics failed")

    monkeypatch.setattr(main_database.DatabaseMetrics, "record_transaction", explode)
    monkeypatch.setattr(lock._hold_histogram, "record", explode)
    monkeypatch.setattr(lock._wait_histogram, "record", explode)
    failures = main_database._METRIC_FAILURES

    with connect() as connection:
        connection.execute("insert into t(value) values (7)")
    with pytest.raises(ValueError, match="original"):
        with connect() as connection:
            connection.execute("insert into t(value) values (8)")
            raise ValueError("original")

    assert main_database._METRIC_FAILURES >= failures + 2
    assert lock.histograms()["metric_failures"] >= 2
    _assert_free_from_other_thread(lock)
    with connect() as connection:
        assert connection.execute("select value from t").fetchall() == [(7,)]


@pytest.mark.parametrize("failure_at", ["acquire", "release"])
def test_cpu_timer_failure_preserves_commit_and_rollback(database, monkeypatch, failure_at):
    connect, lock = database
    failures = main_database._METRIC_FAILURES
    readings = iter(["acquire", "release", "acquire", "release"] if failure_at == "release"
                    else ["acquire", "acquire"])

    def clock():
        if next(readings) == failure_at:
            raise OSError("CPU timer unavailable")
        return 1.0

    monkeypatch.setattr(main_database.time, "thread_time", clock)
    with connect() as conn:
        conn.profile_phases("writer_cpu_ms")
        conn.execute("insert into t(value) values (1)")
    with pytest.raises(ValueError, match="original"):
        with connect() as conn:
            conn.profile_phases("writer_cpu_ms")
            conn.execute("insert into t(value) values (2)")
            raise ValueError("original")
    assert main_database._METRIC_FAILURES == failures + 2
    _assert_free_from_other_thread(lock)
    with connect() as conn:
        assert conn.execute("select value from t").fetchall() == [(1,)]


def test_changing_phase_profile_during_write_preserves_commit(database):
    connect, lock = database
    with connect() as conn:
        conn.profile_phases("writer_cpu_ms")
        conn.execute("insert into t(value) values (1)")
        conn.profile_phases("another_phase_ms")
    _assert_free_from_other_thread(lock)
    with connect() as conn:
        assert conn.execute("select value from t").fetchall() == [(1,)]


class _Interval:
    implementation = SimpleNamespace(name="cpython")

    def __init__(self, value=.005):
        self.value = value
        self.changes = []

    def getswitchinterval(self):
        return self.value

    def setswitchinterval(self, value):
        self.changes.append(value)
        # The CPython getter reports whole microseconds scaled back to seconds.
        self.value = int(value * 1_000_000) * 1e-6


def test_scene_write_interval_preserves_another_owner_and_custom_settings(monkeypatch):
    timer = _Interval()
    monkeypatch.setattr(main_database, "sys", timer)
    with main_database.scene_write_statements():
        assert timer.value < .005
        with main_database.scene_write_statements():
            assert len(timer.changes) == 1
        assert timer.value < .005
        timer.value = .002
    assert timer.value == .002
    with main_database.scene_write_statements():
        assert timer.value == .002
    timer.value = .005
    timer._is_gil_enabled = lambda: False
    with main_database.scene_write_statements():
        assert timer.value == .005
    assert len(timer.changes) == 1


def test_scene_write_interval_restores_on_error_and_never_masks_the_writer(monkeypatch):
    timer = _Interval()
    monkeypatch.setattr(main_database, "sys", timer)
    monkeypatch.setattr(main_database, "_INTERVAL_FAILURE_REPORTED", False)
    with pytest.raises(ValueError, match="original"):
        with main_database.scene_write_statements():
            assert timer.value < .005
            raise ValueError("original")
    assert timer.value == .005

    def fail(value):
        raise OSError("unavailable")

    monkeypatch.setattr(timer, "setswitchinterval", fail)
    with pytest.raises(ValueError, match="original"):
        with main_database.scene_write_statements():
            raise ValueError("original")
    assert main_database._INTERVAL_FAILURE_REPORTED
    assert not main_database._SCENE_WRITE_INTERVAL_OWNER.locked()


@pytest.mark.parametrize("concurrent", [False, True])
def test_scene_write_interval_rechecks_ownership_after_transient_reset_failure(monkeypatch, concurrent):
    timer = _Interval()
    monkeypatch.setattr(main_database, "sys", timer)
    monkeypatch.setattr(main_database, "_INTERVAL_FAILURE_REPORTED", False)
    change = timer.setswitchinterval

    def fail_reset(value):
        if value == .005:
            timer.setswitchinterval = change
            if concurrent:
                timer.value = .002
            raise OSError("transient")
        change(value)

    timer.setswitchinterval = fail_reset
    with pytest.raises(ValueError, match="original"):
        with main_database.scene_write_statements():
            assert timer.value < .005
            raise ValueError("original")
    assert main_database._INTERVAL_FAILURE_REPORTED
    assert not main_database._SCENE_WRITE_INTERVAL_OWNER.locked()
    assert timer.value == (.002 if concurrent else .005)


def test_recorded_sample_writer_scope_ends_before_commit_or_rollback(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    timer = _Interval()
    monkeypatch.setattr(main_database, "sys", timer)
    connection = main_database.MainDatabaseConnection
    close, authorize = connection.__exit__, connection._authorize
    callbacks = []

    def count(conn, *args):
        if timer.value < .005:
            callbacks.append(args[0])
        return authorize(conn, *args)

    def finish(conn, *args):
        assert timer.value == .005
        return close(conn, *args)

    monkeypatch.setattr(connection, "_authorize", count)
    monkeypatch.setattr(connection, "__exit__", finish)
    request = dict(camera_id="gate", captured_epoch=100, source="recorded_main", status="complete")
    store.acquire_scene_sample(sample_id="first", observations=[], **request)
    with pytest.raises(ValueError, match="label"):
        store.acquire_scene_sample(sample_id="bad", observations=[{}], **request)
    assert not callbacks and len(timer.changes) == 4 and timer.value == .005
    assert store.scene_sample("first") and store.scene_sample("bad") is None


@pytest.mark.parametrize("snapshot", ["", "first.webp"])
def test_evidence_interval_only_covers_owned_projection(tmp_path, monkeypatch, snapshot):
    writer = TimedLock(threading.RLock())
    store = EventStore(tmp_path, database_write_lock=writer)
    timer = _Interval()
    monkeypatch.setattr(main_database, "sys", timer)
    connection = main_database.MainDatabaseConnection
    authorize, close, commit = connection._authorize, connection.__exit__, connection.commit
    ingest = store._scene_ingest
    callbacks, projections = [], []

    def count(conn, *args):
        if timer.value < .005:
            callbacks.append(args[0])
        return authorize(conn, *args)

    def project(conn, *args, **kwargs):
        assert conn.in_transaction and conn._writer_lock_held
        assert timer.value < .005
        projections.append(kwargs.get("recorded_refinement", False))
        return ingest(conn, *args, **kwargs)

    def finish(conn, *args):
        assert timer.value == .005  # Restore before commit or rollback.
        return close(conn, *args)

    def check_commit(conn):
        assert timer.value == .005
        return commit(conn)

    monkeypatch.setattr(connection, "_authorize", count)
    monkeypatch.setattr(connection, "__exit__", finish)
    monkeypatch.setattr(connection, "commit", check_commit)
    monkeypatch.setattr(store, "_scene_ingest", project)
    route = dict(route_origin_camera_id="yard", route_origin_event_id=42, detection_intent_id="visit")
    event = store.add_event("gate", "motion", snapshot_path=snapshot, **route)
    holds = writer.histograms()["hold"]["count"]
    assert not store.add_event("gate", "motion", **route)["created"]
    assert writer.histograms()["hold"]["count"] == holds
    changes = dict(snapshot_path="later.webp", recording_path="", objects_json="[]")
    assert store.refine_event_evidence(-1, **changes) is None
    assert store.refine_event_evidence(event["id"], **changes)
    assert projections == [False, True]
    assert not callbacks
    assert len(timer.changes) == 4 and timer.value == .005


@pytest.mark.parametrize("refine", [False, True])
def test_committed_event_allows_another_writer_while_connection_closes(tmp_path, monkeypatch, refine):
    store = EventStore(tmp_path)
    if refine:
        event = store.add_event("gate", "motion")
    disposing = threading.Event()
    resume = threading.Event()
    connection = main_database.MainDatabaseConnection
    close = connection.close

    def pause_close(conn):
        try:
            if conn._profile_label == "episode_lookup":
                disposing.set()
                assert resume.wait(5)
        finally:
            close(conn)

    def save():
        if refine:
            return store.refine_event_evidence(event["id"], snapshot_path="later.webp",
                                               recording_path="", objects_json="[]")
        return store.add_event("gate", "motion", snapshot_path="later.webp")

    monkeypatch.setattr(connection, "close", pause_close)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(save)
        try:
            assert disposing.wait(5)
            assert store._lock.acquire(False)
            try:
                assert store._database_write_lock.acquire(False)
                try:
                    with store._connect() as other:
                        other.execute("begin immediate")
                        assert other.execute("select snapshot_path from events").fetchone()[0] == "later.webp"
                finally:
                    store._database_write_lock.release()
            finally:
                store._lock.release()
        finally:
            resume.set()
        assert result.result()


@pytest.mark.parametrize("refine", [False, True])
def test_failed_evidence_projection_restores_interval_before_rollback(tmp_path, monkeypatch, refine):
    store = EventStore(tmp_path)
    if refine:
        event = store.add_event("gate", "motion")
    timer = _Interval()
    monkeypatch.setattr(main_database, "sys", timer)
    close = main_database.MainDatabaseConnection.__exit__

    def check(conn, *args):
        assert timer.value == .005
        return close(conn, *args)

    def fail(conn, *args, **kwargs):
        assert timer.value < .005 and conn._writer_lock_held
        raise ValueError("projection failed")

    monkeypatch.setattr(main_database.MainDatabaseConnection, "__exit__", check)
    monkeypatch.setattr(store, "_scene_ingest", fail)
    with pytest.raises(ValueError, match="projection failed"):
        if refine:
            store.refine_event_evidence(event["id"], snapshot_path="new.webp", recording_path="", objects_json="[]")
        else:
            store.add_event("gate", "motion")
    assert timer.value == .005
    with store._connect() as conn:
        assert [r[0] for r in conn.execute("select snapshot_path from events")] == ([""] if refine else [])


def test_recorded_tracking_interval_excludes_read_ahead_and_commit(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    event = store.add_event("gate", "motion")
    timer = _Interval()
    monkeypatch.setattr(main_database, "sys", timer)
    connect = store._connect
    prefetch = store._prefetch_tracking_pages
    valid = store._scene_tracking_lease_valid
    checks = []
    commits = []

    def probe(conn, *args):
        assert timer.value == .005 and not conn.in_transaction

        def trace(sql):
            if sql.upper() == "COMMIT":
                commits.append((timer.value, conn._writer_lock_held))

        conn.set_trace_callback(trace)
        checks.append("prefetch")
        return prefetch(conn, *args)

    def check(conn, event_id, payload):
        assert conn.in_transaction and conn._writer_lock_held
        checks.append("recorded" if timer.value < .005 else "ordinary")
        return valid(conn, event_id, payload)

    exit_connection = main_database.MainDatabaseConnection.__exit__

    def close(conn, *args):
        assert timer.value == .005
        return exit_connection(conn, *args)

    monkeypatch.setattr(store, "_prefetch_tracking_pages", probe)
    monkeypatch.setattr(store, "_scene_tracking_lease_valid", check)
    monkeypatch.setattr(main_database.MainDatabaseConnection, "__exit__", close)
    # A stale lease exits before applying any tracking. It still restores.
    store.update_object_tracking(event["id"], {"scene_analysis_job": {"episode_id": "missing"}})
    store.update_object_tracking(event["id"], {"state": "active"})
    assert checks == ["prefetch", "recorded", "prefetch", "ordinary"]
    assert commits == [(.005, True), (.005, True)]
    assert timer.value == .005
    with connect() as conn:
        assert conn.execute("select count(*) from events").fetchone()[0] == 1


def test_domain_factories_are_labelled_and_bounded(tmp_path: Path) -> None:
    class _Index(RecordingIndexMixin):
        def __init__(self, path):
            self.index_path = path

    events = EventStore(tmp_path)
    expected = {
        "main": events._connect,
        "jobs": events._connect_jobs,
        "telemetry": TelemetryStore(tmp_path)._connect,
        "recording_index": _Index(tmp_path / "recording-index.sqlite3")._index_connection,
        "exports": MediaExportStore(tmp_path)._connect,
    }
    for domain, factory in expected.items():
        connection = factory()
        assert isinstance(connection, ClosingDatabaseConnection)
        assert connection.metrics_domain == domain
        before = database_metrics(domain).transactions.snapshot()["count"]
        with connection:
            connection.execute("select 1").fetchone()
        assert database_metrics(domain).transactions.snapshot()["count"] == before + 1

    snapshot = database_metrics_snapshot()
    assert set(expected) <= set(snapshot["domains"])
    assert closing_connection_factory("jobs") is closing_connection_factory("jobs")
    with pytest.raises(ValueError):
        closing_connection_factory("SELECT * FROM events")


def _assert_free_from_other_thread(lock) -> None:
    result: list[bool] = []

    def probe() -> None:
        acquired = lock.acquire(blocking=False)
        result.append(acquired)
        if acquired:
            lock.release()

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join(2.0)
    assert result == [True]


@pytest.mark.parametrize("kind", ["cursor", "comment", "cte", "batch", "script", "exclusive", "savepoint"])
def test_all_writer_paths_serialize_even_after_commit_and_rollback(database, kind):
    connect, lock = database

    def write(conn):
        if kind == "cursor":
            conn.cursor().execute("insert into t values (1)")
        elif kind == "comment":
            conn.execute("/* audit */ -- write\ninsert into t values (1)")
        elif kind == "cte":
            conn.execute("with input(v) as (values (1)) insert into t select v from input")
        elif kind == "batch":
            conn.cursor().executemany("insert into t values (?)", [(1,), (2,)])
        elif kind == "script":
            conn.cursor().executescript("select 1; insert into t values (1);")
        elif kind == "savepoint":
            conn.execute("savepoint outermost")
        else:
            conn.execute("begin exclusive")

    with connect() as conn:
        for release in (conn.commit, conn.rollback, conn.commit):
            before = lock.histograms()["hold"]["count"]
            write(conn)
            release()
            assert lock.histograms()["hold"]["count"] == before + 1
            _assert_free_from_other_thread(lock)


def test_wal_snapshot_readers_can_run_while_cte_writer_waits(database):
    connect, lock = database
    with connect() as conn:
        conn.execute("pragma journal_mode=wal")
    entered, done = threading.Event(), threading.Event()

    def write():
        with connect() as conn:
            entered.set()
            conn.cursor().execute("with v(n) as (values(7)) insert into t select n from v")
        done.set()

    with lock:
        worker = threading.Thread(target=write)
        worker.start()
        assert entered.wait(2)
        assert not done.wait(0.05)
        with connect() as reader:
            reader.execute("begin")
            assert reader.cursor().execute("with v as (select * from t) select * from v").fetchall() == []
            assert not reader._writer_lock_held
    worker.join(2)
    assert done.is_set()
    with connect() as reader:
        assert reader.execute("select value from t").fetchall() == [(7,)]


def test_stores_apply_settings_on_every_open_and_close(tmp_path):
    from survng.app.ema_route_cache import EmaRouteCandidateCache
    from survng.app.face_capture.store import FaceCaptureStore
    from survng.app.speech.store import SpeechStore
    from survng.app.storage_maintenance import StorageReconciler
    from survng.app.volume_identity import VolumeIdentityStore

    events = EventStore(tmp_path)
    recording = RecordingIndexMixin()
    recording.index_path = tmp_path / "recordings.sqlite3"
    cache = EmaRouteCandidateCache(tmp_path / "ema.sqlite3")
    with closing(sqlite3.connect(":memory:")) as raw:
        default_fk = raw.execute("pragma foreign_keys").fetchone()[0]
    reconciler = StorageReconciler(tmp_path, events.db_path, recorder=None)
    with reconciler._connect() as db:
        assert db.execute("pragma foreign_keys").fetchone()[0] == default_fk
    for domain, factory, timeout, sync in [
        ("main", events._connect, 10000, 2),
        ("jobs", events._connect_jobs, 10000, 2),
        ("recording_index", recording._index_connection, 10000, 2),
        ("exports", MediaExportStore(tmp_path)._connect, 10000, 2),
        ("face", FaceCaptureStore(tmp_path)._connect, 10000, 2),
        ("speech", SpeechStore(tmp_path)._connect, 2000, 1),
        ("telemetry", TelemetryStore(tmp_path)._connect, 2000, 1),
        ("volume_identity", VolumeIdentityStore(tmp_path / "volume-identity.sqlite3")._connect, 5000, 2),
        ("ema", lambda: cache._connect(timeout=2.0), 2000, 2),
    ]:
        for _ in range(2):
            with factory() as conn:
                assert conn.metrics_domain == domain
                assert conn.execute("pragma busy_timeout").fetchone()[0] == timeout
                assert conn.execute("pragma synchronous").fetchone()[0] == sync
                expected_fk = 1 if domain in {"main", "telemetry"} else default_fk
                assert conn.execute("pragma foreign_keys").fetchone()[0] == expected_fk
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                conn.execute("select 1")


def test_cte_failure_rolls_back_and_failed_commit_keeps_writer_until_rollback(database):
    connect, lock = database
    with pytest.raises(ValueError, match="abort"):
        with connect() as conn:
            conn.execute("with source(n) as (values(42)) insert into t select n from source")
            raise ValueError("abort")
    with connect() as conn:
        assert conn.execute("select * from t").fetchall() == []
        conn.execute("pragma foreign_keys=on")
        conn.executescript("""
            create table parent(id integer primary key);
            create table child(parent_id integer references parent(id) deferrable initially deferred);
        """)
        conn.execute("insert into child values (1)")
        with pytest.raises(sqlite3.IntegrityError):
            conn.commit()
        assert conn.in_transaction and conn._writer_lock_held
        conn.rollback()
        _assert_free_from_other_thread(lock)


def test_transaction_phase_histograms_include_cursor_work_and_explicit_commit(database):
    connect, _ = database
    before = database_metrics("main").snapshot()
    with connect() as conn:
        conn.cursor().execute("insert into t values (1)")
        conn.commit()
    after = database_metrics("main").snapshot()
    for key in ("transaction_ms", "statements_ms", "write_lock_hold_ms", "commit_ms"):
        assert after[key]["count"] == before[key]["count"] + 1
        assert after[key]["max_ms"] > 0
    # A writer acquisition without contention has no measured wait.
    assert after["write_lock_wait_ms"]["count"] == before["write_lock_wait_ms"]["count"]


@pytest.mark.parametrize("setup", ["ddl", "script", "pragma"])
def test_standalone_setup_does_not_leave_subsequent_cte_in_autocommit(database, setup):
    connect, lock = database
    with connect() as conn:
        if setup == "ddl":
            conn.execute("create table extra (id integer)")
        elif setup == "script":
            conn.executescript("create table extra (id integer);")
        else:
            conn.execute("pragma user_version=1")
        _assert_free_from_other_thread(lock)
        conn.execute("with source(n) as (values(1)) insert into t select n from source")
        conn.rollback()
        assert conn.execute("select * from t").fetchall() == []


def test_cte_executemany_rolls_back_all_rows(database):
    connect, lock = database
    with connect() as conn:
        conn.cursor().executemany(
            "with source(n) as (values(?)) insert into t select n from source", [(1,), (2,)]
        )
        conn.rollback()
        _assert_free_from_other_thread(lock)
        assert conn.execute("select * from t").fetchall() == []


@pytest.mark.parametrize("readonly", [False, True])
def test_main_rejects_untracked_incremental_blob_handles(database, readonly):
    connect, lock = database
    with connect() as db:
        db.execute("insert into t values (zeroblob(2))")
        db.commit()
        with pytest.raises(sqlite3.NotSupportedError, match="incremental BLOB"):
            db.blobopen("t", "value", 1, readonly=readonly)
        assert not db.in_transaction
        _assert_free_from_other_thread(lock)
        db.execute("update t set value = ?", (b"xy",))
    with connect() as db:
        assert db.execute("select value from t").fetchone() == (b"xy",)


@pytest.mark.parametrize("explicit", [False, True])
def test_cancelled_partial_reader_releases_wal_with_traceback_retained(database, tmp_path, explicit):
    connect, _ = database
    with closing(sqlite3.connect(tmp_path / "survng.sqlite3")) as observer:
        assert observer.execute("pragma journal_mode=wal").fetchone() == ("wal",)
        with observer:
            observer.execute("insert into t values (1), (2), (3)")
        observer.execute("pragma wal_checkpoint(passive)").fetchone()

        def read_then_cancel():
            with connect() as db:
                if explicit:
                    db.execute("begin")
                cursor = db.execute("select value from t order by rowid")
                reverse = db.execute("select value from t order by rowid desc")
                assert next(cursor) == (1,)
                assert reverse.fetchmany(1) == [(3,)]
                with connect() as writer:
                    writer.execute("insert into t values (4)")
                _, frames, done = observer.execute("pragma wal_checkpoint(passive)").fetchone()
                assert done < frames
                raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError) as retained:
            read_then_cancel()
        # The traceback still owns the unconsumed cursor in the cancelled
        # frame. WAL progress must not depend on collecting that frame.
        assert retained.value.__traceback__ is not None
        status, frames, done = observer.execute("pragma wal_checkpoint(passive)").fetchone()
        assert status == 0 and done == frames > 0


@pytest.mark.parametrize("reader", ["transaction", "cursor"])
def test_reader_promotion_never_waits_for_a_writer_that_needs_its_snapshot(database, reader):
    connect, lock = database
    entered, finish = threading.Event(), threading.Event()
    waited = []

    def writer():
        with lock:
            entered.set()
            # A competing writer may be blocked in SQLite until this reader
            # closes. Detect waiting on the outer lock without hanging the suite.
            waited.append(not finish.wait(2))

    with connect() as db:
        db.execute("insert into t values (1), (2)")
        db.commit()
        if reader == "transaction":
            db.execute("begin deferred transaction")
            db.execute("select * from t").fetchall()
        else:
            cursor = db.execute("select * from t")
            assert cursor.fetchone() == (1,)
            assert not db.in_transaction
        thread = threading.Thread(target=writer)
        thread.start()
        try:
            assert entered.wait(2)
            with pytest.raises(sqlite3.OperationalError, match="busy"):
                db.execute("insert into t values (3)")
        finally:
            if reader == "cursor":
                cursor.close()
            db.rollback()
            finish.set()
            thread.join(2)
        assert waited == [False]
        assert db.execute("select * from t").fetchall() == [(1,), (2,)]
        db.execute("insert into t values (4)")


def test_savepoint_release_and_explicit_transaction_control(database):
    connect, lock = database
    with connect() as db:
        for _ in range(2):
            db.execute("savepoint outermost")
            db.execute("insert into t values (1)")
            db.execute("savepoint inner")
            db.execute("insert into t values (2)")
            db.execute("rollback to inner")
            db.execute("release inner")
            assert db.in_transaction and db._writer_lock_held
            db.execute("release outermost")
            _assert_free_from_other_thread(lock)
        assert db.execute("select * from t").fetchall() == [(1,), (1,)]
        for end in ("commit", "rollback", "end"):
            db.execute("begin immediate")
            db.execute("delete from t")
            db.execute(end)
            _assert_free_from_other_thread(lock)


def test_interruption_while_writing_rolls_back_and_releases_ownership(database):
    connect, lock = database
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        with connect() as db:
            db.execute("begin immediate")
            db.execute("insert into t values(99)")
            db.set_progress_handler(lambda: 1, 100)
            try:
                db.execute("""
                    with recursive items(n) as (
                        select 1 union all select n+1 from items where n < 1000
                    ) insert into t select n from items
                """)
            finally:
                db.set_progress_handler(None, 0)
    _assert_free_from_other_thread(lock)
    with connect() as db:
        assert db.execute("select * from t").fetchall() == []


def test_real_busy_timeout_keeps_sqlite_errors_distinct_from_lock_waits(tmp_path):
    path = tmp_path / "busy.sqlite3"
    lock = TimedLock(threading.RLock())
    before = database_metrics("main").snapshot()
    with closing(sqlite3.connect(path)) as external:
        external.execute("begin immediate")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            with connect_main_database(path, timeout=0.01, write_lock=lock) as db:
                db.execute("begin immediate")
        _assert_free_from_other_thread(lock)
    after = database_metrics("main").snapshot()
    assert after["busy_errors"] == before["busy_errors"] + 1
    assert after["transactions_failed"] == before["transactions_failed"] + 1
    assert after["write_lock_wait_ms"]["count"] == before["write_lock_wait_ms"]["count"]


def test_sql_batch_consumed_once_and_failing_iterator_rolled_back(database):
    connect, lock = database
    seen = []

    def rows():
        for n in (1, 2):
            seen.append(n)
            yield (n,)
        raise ValueError("cancel batch")

    with pytest.raises(ValueError, match="cancel batch"):
        with connect() as db:
            db.executemany("/* batch */ insert into t values (?)", rows())
    _assert_free_from_other_thread(lock)
    assert seen == [1, 2]
    with connect() as db:
        assert db.execute("select * from t").fetchall() == []


def test_historical_and_legacy_reads_use_escaped_read_only_paths_and_close(tmp_path, monkeypatch):
    from survng.app import volume_identity

    root = tmp_path / "volume"
    root.mkdir()
    folder = tmp_path / "db #1?mode=rw%00"
    folder.mkdir()
    legacy = folder / "legacy.sqlite3"
    history = folder / "exports.sqlite3"
    with closing(sqlite3.connect(legacy)) as db, db:
        db.execute("create table volume_identity(root text primary key, token text not null, external integer not null)")
        db.execute("insert into volume_identity values (?, 'old', 1)", (str(root),))
    with closing(sqlite3.connect(history)) as db, db:
        db.execute("create table media_exports(output_path text, status text)")
        db.execute("insert into media_exports values ('', 'running')")

    # Observe the actual SQLite opens, including the pre-bootstrap history
    # check that is intentionally independent of the legacy token import.
    opened = []
    original = sqlite3.connect

    def tracked(database, *args, **kw):
        db = original(database, *args, **kw)
        if kw.get("uri") and database.endswith("?mode=ro"):
            assert db.metrics_domain == "volume_identity"
            opened.append((db, database, db.execute("pragma busy_timeout").fetchone()[0]))
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                db.execute("pragma user_version=42")
        return db

    monkeypatch.setattr(sqlite3, "connect", tracked)
    fields = (("media_exports", "output_path"),)
    missing = folder / "missing.sqlite3"
    store = volume_identity.VolumeIdentityStore(folder / "current.sqlite3")
    store.import_legacy(missing, [root])
    assert not volume_identity._has_media_history(missing, root, tmp_path, fields)
    assert not missing.exists()
    assert volume_identity._has_media_history(history, root, tmp_path, fields, unlocated_exports=True)
    store.import_legacy(legacy, [root])
    assert store.get(root).token == "old"
    assert [(uri, timeout) for _, uri, timeout in opened] == [
        (history.as_uri() + "?mode=ro", 2000),
        (legacy.as_uri() + "?mode=ro", 5000),
    ]
    for db, _, _ in opened:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            db.execute("select 1")
    store.path.rename(folder / "removed.sqlite3")
    with pytest.raises(volume_identity.VolumeStoreUnavailable):
        store.get(root)
    assert not store.path.exists()  # Reopens are mode=rw, never mode=rwc.


def test_ema_worker_owns_one_connection_across_batches_and_closes(tmp_path, monkeypatch):
    from survng.app.ema_route_cache import EmaRouteCandidateCache

    cache = EmaRouteCandidateCache(tmp_path / "ema.sqlite3", batch_size=1)
    factory = cache._connect
    opened = []
    closed = []

    def observe(*, timeout):
        db = factory(timeout=timeout)
        opened.append(db.execute("pragma busy_timeout").fetchone()[0])
        close = db.close

        def record_close():
            close()
            closed.append(True)

        db.close = record_close
        return db

    monkeypatch.setattr(cache, "_connect", observe)
    cache.start()
    try:
        for index in range(3):
            cache.submit("test", time.time() + index, {"accepted": True})
    finally:
        cache.close()
    assert cache.status()["persisted"] == 3
    assert cache.status()["batches"] == 3
    assert opened == [25]
    assert closed == [True]
