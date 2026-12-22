"""Admin database status must never cause startup recovery or silently discard unknowns."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from unittest.mock import Mock

import pytest

from survng.app import database_health as health
from survng.app.database_health import DatabaseHealth
from survng.app.event_store import EventStore
from survng.app.media_exports import DELETION_BATCH_SIZE, MediaExportStore
from survng.app.operations_routes import OperationsRouteDependencies, create_operations_router
from survng.app.schema_migrations import MIGRATIONS, SchemaMigrationError
from survng.app.security import required_api_scope
from survng.app.telemetry_store import TelemetryStore


def _owner(root):
    return DatabaseHealth(TelemetryStore(root), root / "missing" / "recordings.sqlite3", None)


def _add_job(store, status, phase, path, size, protected):
    job = store.create(dict(kind="recording", camera_id="test", source="main", start_epoch=1, end_epoch=2))
    store.update(job["id"], status=status, phase=phase, output_path=path, size_bytes=size, protected=protected)
    return job["id"]


def test_retired_crops_are_distinct_from_automatic_retries(tmp_path, monkeypatch):
    from survng.app.face_capture.store import FaceCaptureStore

    store = FaceCaptureStore(tmp_path)
    with store._connect() as conn:
        if not conn.execute("select 1 from sqlite_schema where name='face_crop_deletions'").fetchone():
            assert _owner(tmp_path).snapshot()["files"]["face"]["crop_deletions"] is None
            conn.execute("create table face_crop_deletions(crop_path text not null primary key, "
                         "witness text not null, attempts integer not null default 0)")
        conn.executemany("insert into face_crop_deletions(crop_path,witness,attempts) values(?,'',?)",
                         [("one", 0), ("two", 3), ("three", -1)])
    data = _owner(tmp_path).snapshot()["files"]["face"]
    assert (data["crop_deletions"], data["crop_held"]) == (2, 1)
    monkeypatch.setattr(health, "MAX_QUEUE_ROWS", 2)
    data = _owner(tmp_path).snapshot()["files"]["face"]
    assert data["crop_deletions"] is data["crop_held"] is None
    monkeypatch.setattr(health, "MAX_QUEUE_ROWS", 3)
    with store._connect() as conn:
        conn.execute("update face_crop_deletions set attempts='unknown' where crop_path='one'")
    data = _owner(tmp_path).snapshot()["files"]["face"]
    assert data["crop_deletions"] is data["crop_held"] is None


def test_export_rollback_matches_worker_and_excludes_protected_failure(tmp_path):
    owner = _owner(tmp_path)
    store = MediaExportStore(tmp_path)
    eligible = {
        _add_job(store, "deleting", "Cleaning up", "private", 32, False),
        _add_job(store, "failed", "Rollback pending", "", 64, False),
        _add_job(store, "cancelled", "Interrupted by restart", "", 128, False),
    }
    _add_job(store, "failed", "Failed", "private", 256, True)
    assert set(store.pending_deletion_ids("")) == eligible
    row = owner.snapshot()["files"]["exports"]
    assert (row["pending_exports"], row["pending_bytes"]) == (3, 224)
    assert "private" not in json.dumps(row)


def test_pending_index_survives_table_rename_and_reopen(tmp_path):
    owner = _owner(tmp_path)
    store = MediaExportStore(tmp_path)
    job = _add_job(store, "failed", "Rollback pending", "", 64, False)
    with store._connect() as conn:
        conn.execute("alter table media_exports rename to saved")
        conn.execute("alter table saved rename to media_exports")
    assert MediaExportStore(tmp_path).pending_deletion_ids("") == [job]
    row = owner.snapshot()["files"]["exports"]
    assert row["status"] == "ready"
    assert (row["pending_exports"], row["pending_bytes"]) == (1, 64)


@pytest.mark.parametrize("predicate", ["", "where id is not null", "where status='deleting'"])
def test_restored_full_or_unrelated_index_is_never_a_queue(tmp_path, predicate):
    owner = _owner(tmp_path)
    store = MediaExportStore(tmp_path)
    with store._connect() as conn:
        conn.execute("drop index media_exports_pending")
        conn.execute(f"create index media_exports_pending on media_exports(id,size_bytes) {predicate}")
    row = owner.snapshot()["files"]["exports"]
    assert row["status"] == "partial" and "pending_exports" not in row


@pytest.mark.parametrize("variant", ["quoted", "wider", "wrong_keys"])
def test_restored_export_index_requires_worker_terms_and_keys(tmp_path, variant):
    owner = _owner(tmp_path)
    store = MediaExportStore(tmp_path)
    _add_job(store, "deleting", "Cleaning up", "", 123, False)
    with store._connect() as conn:
        ddl = conn.execute("select sql from sqlite_schema where name='media_exports_pending'").fetchone()[0]
        conn.execute("drop index media_exports_pending")
        if variant == "quoted":
            conn.execute(ddl.replace("status", '"status"').replace("WHERE", "where"))
        elif variant == "wider":
            conn.execute(ddl + " OR 1")
        else:
            conn.execute(ddl.replace("(id, size_bytes)", "(size_bytes, id)"))
    row = owner.snapshot()["files"]["exports"]
    if variant == "quoted":
        assert row["status"] == "ready" and row["pending_bytes"] == 123
    else:
        assert row["status"] == "partial" and "pending_exports" not in row


def test_export_queue_covers_every_worker_page_without_scanning_other_exports(tmp_path):
    owner = _owner(tmp_path)
    store = MediaExportStore(tmp_path)
    states = [
        ("failed", "Rolling back", "", 0, True),
        ("deleting", "Cleaning up", "", 1, True),
        ("failed", "Failed", "file", 0, True),
        ("cancelled", "Cancelled", "file", 0, True),
        ("failed", "Failed", "", 0, False),
        ("failed", "Rolled back", "", 0, False),
        ("cancelled", "Rollback pending", "", 1, False),
        ("completed", "Done", "file", 0, False),
        ("running", "Running", "file", 0, False),
    ]
    expected = {}
    rows = []
    for i in range(DELETION_BATCH_SIZE * 5):
        status, phase, path, protected, eligible = states[i % len(states)]
        job_id = f"{i:08}"
        rows.append((job_id, status, phase, path, i, protected))
        if eligible:
            expected[job_id] = i
    with store._connect() as conn:
        conn.executemany(
            "insert into media_exports(id,kind,camera_id,source,start_epoch,end_epoch,options_json,"
            "created_at,status,phase,output_path,size_bytes,protected) "
            "values(?, 'recording','test','main',1,2,'{}','', ?,?,?,?,?)", rows,
        )
        statements = []
        conn.set_trace_callback(statements.append)
        assert MediaExportStore.pending_deletion_totals(conn) == (len(expected), sum(expected.values()))
        sql = statements[-1]
        plan = [str(row[3]) for row in conn.execute("explain query plan " + sql)]
        assert any("SEARCH media_exports" in detail and "INDEX media_exports_pending" in detail for detail in plan)
    actual = []
    while page := store.pending_deletion_ids(actual[-1] if actual else ""):
        assert not actual or page[0] > actual[-1]
        actual.extend(page)
    assert len(actual) > 2 * DELETION_BATCH_SIZE and actual == sorted(expected)
    row = owner.snapshot()["files"]["exports"]
    assert row["pending_exports"] == len(actual)
    assert row["pending_bytes"] == sum(expected[job_id] for job_id in actual)


@pytest.mark.parametrize("invalid", [-1, 0.25, "bad", b"bad"])
def test_corrupt_export_size_does_not_count_as_zero(tmp_path, invalid):
    owner = _owner(tmp_path)
    store = MediaExportStore(tmp_path)
    _add_job(store, "deleting", "Cleaning up", "file", invalid, False)
    _add_job(store, "failed", "Rollback pending", "", 128, False)
    row = owner.snapshot()["files"]["exports"]
    assert row["pending_exports"] == 2 and row["pending_bytes"] is None


def test_status_reads_actual_work_without_creating_a_queue_or_repairing_an_index(tmp_path, monkeypatch):
    owner = _owner(tmp_path)
    main = EventStore(tmp_path)
    export = MediaExportStore(tmp_path)
    with main._connect() as conn:
        conn.execute("insert into media_deletion_claims values('private1','snapshot','time')")
        conn.execute("insert into media_deletion_claims values('private2','motion_audit','time')")
    with export._connect() as conn:
        conn.execute("drop index media_exports_pending")
    data = owner.snapshot()["files"]
    assert data["main"]["snapshot_claims"] == 1
    assert data["main"]["motion_deletions"] is None
    assert data["exports"]["status"] == "partial"
    assert "pending_exports" not in data["exports"]
    with main._connect() as conn:
        conn.execute("create table media_deletion_work(path text primary key,role text,created_at text)")
        conn.executemany("insert into media_deletion_work values(?, ?, 'time')", [
            ("private2", "motion_audit"), ("private3", "motion_audit"), ("other", "other"),
        ])
    assert _owner(tmp_path).snapshot()["files"]["main"]["motion_deletions"] == 2
    with monkeypatch.context() as budget:
        budget.setattr(health, "MAX_QUEUE_ROWS", 2)
        assert _owner(tmp_path).snapshot()["files"]["main"]["motion_deletions"] is None
    with main._connect() as conn:
        conn.execute("alter table media_deletion_work rename column role to wrong")
    assert _owner(tmp_path).snapshot()["files"]["main"]["motion_deletions"] is None
    with export._connect() as conn:
        assert not conn.execute("select 1 from sqlite_schema where name='media_exports_pending'").fetchone()
    assert _owner(tmp_path).snapshot()["files"]["exports"]["status"] == "partial"
    MediaExportStore(tmp_path)
    assert _owner(tmp_path).snapshot()["files"]["exports"]["pending_exports"] == 0


def test_status_is_cached_wal_aware_and_never_opens_missing_files(tmp_path, monkeypatch):
    root = tmp_path / "db #1?query"
    owner = _owner(root)
    store = MediaExportStore(root)
    with closing(sqlite3.connect(store.path)) as writer:
        writer.execute("pragma wal_autocheckpoint=0")
        _add_job(store, "deleting", "Cleaning up", "hidden", 50, False)
        writer.execute("update media_exports set size_bytes=200")
        writer.execute("update schema_migrations set applied_at='hidden'")
        writer.commit()
        writer.execute("begin immediate")
        writer.execute("update media_exports set size_bytes=500")
        opened, statements = [], []
        connect = sqlite3.connect

        def observer(path, *args, **kwargs):
            opened.append(path)
            assert kwargs["uri"] and path.endswith("?mode=ro")
            conn = connect(path, *args, **kwargs)
            conn.set_trace_callback(statements.append)
            return conn

        with monkeypatch.context() as patch:
            patch.setattr(health.sqlite3, "connect", observer)
            data = owner.snapshot()
            assert owner.snapshot() is data
        row = data["files"]["exports"]
        assert row["status"] == "ready" and row["pending_bytes"] == 200
        assert row["wal_bytes"] > 0 and row["free_bytes"] > 0
        assert row["version"] == row["target_version"] == 1
        assert row["history"][0]["applied_at"] is None
        assert len(opened) == 2
        assert all("checkpoint" not in stmt.lower() for stmt in statements)
        assert data["files"]["volume_identity"]["status"] == "unconfigured"
        assert data["files"]["recordings"]["status"] == "missing"
        assert not owner.paths["recordings"].parent.exists()
        assert str(tmp_path) not in json.dumps(data) and "hidden" not in json.dumps(data)
        writer.rollback()


def test_contention_or_missing_stores_are_not_reported_as_healthy(tmp_path):
    owner = _owner(tmp_path)
    store = MediaExportStore(tmp_path)
    with closing(sqlite3.connect(store.path)) as conn:
        conn.execute("pragma journal_mode=delete")
        conn.execute("begin exclusive")
        assert owner.snapshot()["files"]["exports"]["status"] == "busy"
    owner = _owner(tmp_path)
    owner.paths["main"].write_bytes(b"invalid file" * 60)
    owner.paths["speech"].symlink_to(owner.telemetry.path)
    with store._connect() as conn:
        conn.execute("pragma user_version=99")
    owner.telemetry.path.rename(tmp_path / "preserved")
    data = owner.snapshot()["files"]
    assert data["exports"]["status"] == "incompatible"
    assert data["main"]["status"] == "unavailable"
    assert data["speech"]["status"] == "unavailable"
    assert data["telemetry"]["status"] == "missing"
    owner.sample_sizes(3600)
    assert not owner.telemetry.path.exists()


def test_shadow_run_file_is_monitored_only_while_the_shadow_run_is_on(tmp_path):
    from survng.app.shadow_run.store import ShadowStore

    root = tmp_path / "db"
    off = DatabaseHealth(TelemetryStore(root), root / "recordings.sqlite3", None)
    assert "shadow" not in off.snapshot()["files"]
    on = DatabaseHealth(TelemetryStore(root), root / "recordings.sqlite3", None,
                        optional={"shadow": root / "shadow-run.sqlite3"})
    assert on.snapshot()["files"]["shadow"]["status"] == "missing"  # on, but not started yet
    ShadowStore(root)
    on._expires = 0.0
    shadow = on.snapshot()["files"]["shadow"]
    assert shadow["status"] == "ready" and shadow["version"] == shadow["target_version"]
    on.sample_sizes(3600 * 500)
    with on.telemetry._connect() as conn:
        assert conn.execute("select count(*) from database_file_sizes where domain='shadow'").fetchone()[0] == 1


def test_inaccessible_history_is_distinct_from_an_empty_history(tmp_path):
    owner = _owner(tmp_path)
    MediaExportStore(tmp_path)
    initial = owner.snapshot()["files"]["exports"]
    assert initial["trend"] == "insufficient" and initial["history_hours"] == 0
    owner.telemetry.path.rename(tmp_path / "preserved")
    owner._expires = 0
    after = owner.snapshot()["files"]["exports"]
    assert after["trend"] == "unavailable" and "history_hours" not in after


def test_upgrade_from_v3_keeps_existing_telemetry_receipts_and_retries_interrupted_migration(tmp_path, monkeypatch):
    with monkeypatch.context() as setup:
        setup.setitem(MIGRATIONS, "telemetry", MIGRATIONS["telemetry"][:1])
        store = TelemetryStore(tmp_path)
        with store._connect() as conn:
            conn.execute("insert into telemetry_metadata values('marker','original')")
            previous = tuple(conn.execute("select * from schema_migrations").fetchone())
            assert conn.execute("pragma user_version").fetchone()[0] == 1
            assert store._schema_version(conn) == 4
    assert DatabaseHealth(store, tmp_path / "absent", None).snapshot()["files"]["telemetry"]["status"] == "upgrade_required"
    with store._connect() as conn:
        conn.execute("create trigger interrupt before insert on schema_migrations "
                     "when new.version=2 begin select raise(abort,'interrupted'); end")
    with pytest.raises(sqlite3.DatabaseError, match="interrupted"):
        TelemetryStore(tmp_path)
    with store._connect() as conn:
        assert conn.execute("pragma user_version").fetchone()[0] == 1
        assert not conn.execute("select 1 from sqlite_schema where name='database_file_sizes'").fetchone()
        conn.execute("drop trigger interrupt")
    for _ in range(2):
        with TelemetryStore(tmp_path)._connect() as conn:
            records = list(conn.execute("select * from schema_migrations order by version"))
            assert len(records) == 2 and tuple(records[0]) == previous
            assert conn.execute("pragma user_version").fetchone()[0] == 2
            assert store._schema_version(conn) == 4
            assert conn.execute("select value from telemetry_metadata where key='marker'").fetchone()[0] == "original"


@pytest.mark.parametrize("definition", [
    "hour integer not null, domain text not null, primary key(hour,domain)",
    "hour text not null, domain text not null, size_bytes integer not null, primary key(hour,domain)",
    "hour integer not null, domain text not null, size_bytes text not null, primary key(hour,domain)",
    "hour integer not null, domain text not null, size_bytes integer not null",
    "hour integer not null, domain text not null, size_bytes integer not null, primary key(domain,hour)",
    "hour integer not null, domain text not null, size_bytes integer not null, primary key(hour desc,domain)",
    "hour integer not null, domain text collate nocase not null, size_bytes integer not null, primary key(hour,domain)",
])
def test_telemetry_rejects_incompatible_stamped_history_before_bootstrap(tmp_path, definition):
    store = TelemetryStore(tmp_path)
    with store._connect() as conn:
        conn.execute("alter table database_file_sizes rename to saved")
        conn.execute(f"create table database_file_sizes({definition})")
        before = conn.execute("select * from schema_migrations order by version").fetchall()
    with pytest.raises(SchemaMigrationError, match="database_file_sizes"):
        TelemetryStore(tmp_path)
    with store._connect() as conn:
        assert conn.execute("select * from schema_migrations order by version").fetchall() == before


@pytest.mark.parametrize("collation", ["binary", "BINARY"])
def test_history_filters_unknown_domains_with_a_binary_key_on_a_nocase_column(tmp_path, monkeypatch, collation):
    hour = 500000
    with TelemetryStore(tmp_path)._connect() as conn:
        conn.execute("alter table database_file_sizes rename to saved")
        conn.execute("create table database_file_sizes(hour integer not null, domain text collate nocase "
                     f"not null, size_bytes integer not null, primary key(hour,domain collate {collation})) "
                     "without rowid")
        conn.executemany("insert into database_file_sizes values(?,?,?)", [
            (hour - 24, "MAIN", 100), (hour - 24, "TELEMETRY", 200), (hour - 1, "Telemetry", 300),
        ])
    owner = _owner(tmp_path)
    owner.telemetry.record_database_sizes(hour - 24, {"telemetry": 10})
    monkeypatch.setattr(health.time, "time", lambda: hour * 3600)
    files = owner.snapshot()["files"]
    assert "MAIN" not in files
    row = files["telemetry"]
    assert row["status"] == "ready" and row["history_hours"] == 1
    assert row["growth_24h"] == row["bytes"] - 10


def test_explicit_columns_hourly_recording_jitter_and_eight_day_retention(tmp_path, monkeypatch):
    with TelemetryStore(tmp_path)._connect() as conn:
        conn.execute("alter table database_file_sizes rename to saved")
        conn.execute("create table database_file_sizes(size_bytes integer not null, hour integer not null,"
                     " domain text not null, primary key(hour,domain)) without rowid")
    owner = _owner(tmp_path)
    hour = 500000
    for age in (200, 192, 191, 168, 24):
        owner.telemetry.record_database_sizes(hour - age, {"telemetry": age})
    now = hour * 3600
    original = owner.telemetry.record_database_sizes
    record = Mock(wraps=original)
    monkeypatch.setattr(owner.telemetry, "record_database_sizes", record)
    for jitter in (-0.2, -0.1, 0.01, 1, 3599.3):
        owner.sample_sizes(now + jitter)
    assert [call.args[0] for call in record.call_args_list] == [hour - 1, hour]
    reopened = _owner(tmp_path)
    reopened.telemetry.record_database_sizes(hour, {"telemetry": 1})
    with reopened.telemetry._connect() as conn:
        sizes = dict(conn.execute("select hour,size_bytes from database_file_sizes where domain='telemetry'"))
    assert min(sizes) == hour - 191 and len(sizes) == 5
    assert sizes[hour] > 1
    with monkeypatch.context() as clock:
        clock.setattr(health.time, "time", lambda: now + 1)
        row = reopened.snapshot()["files"]["telemetry"]
    assert row["growth_24h"] == row["bytes"] - 24
    assert row["growth_168h"] == row["bytes"] - 168
    assert row["trend"] == "insufficient" and "days_to_full" not in row


@pytest.mark.parametrize("bad_size", [-1, 0.5, "untrusted", b"bad", None, False])
def test_invalid_samples_never_turn_into_growth(tmp_path, monkeypatch, bad_size):
    owner = _owner(tmp_path)
    hour = 500000
    with pytest.raises(ValueError):
        owner.telemetry.record_database_sizes(hour, {"telemetry": bad_size})
    if bad_size is not None and bad_size is not False:
        with owner.telemetry._connect() as conn:
            conn.execute("insert into database_file_sizes values (?, 'telemetry', ?)", (hour - 24, bad_size))
    with monkeypatch.context() as clock:
        clock.setattr(health.time, "time", lambda: hour * 3600 + 20)
        row = owner.snapshot()["files"]["telemetry"]
    assert row["history_hours"] == 0 and row["growth_24h"] is None


def test_monitor_retries_failed_hour_and_refresh_recovers_after_query_interruption(tmp_path, monkeypatch):
    owner = _owner(tmp_path)
    now = 500000 * 3600
    store = MediaExportStore(tmp_path)
    _add_job(store, "deleting", "Cleaning up", "", 123, False)
    with store._connect() as conn:
        conn.execute(
            "with recursive ids(i) as (select 1 union all select i+1 from ids where i<1000) "
            "insert into media_exports(id,kind,camera_id,source,start_epoch,end_epoch,options_json,"
            "created_at,status,size_bytes) select cast(i as text),'recording','test','main',1,2,"
            "'{}','','deleting',1 from ids"
        )
    with monkeypatch.context() as m:
        m.setattr(owner.telemetry, "record_database_sizes", Mock(side_effect=sqlite3.OperationalError("busy")))
        with pytest.raises(sqlite3.OperationalError):
            owner.sample_sizes(now)
    owner.sample_sizes(now + 60)
    with owner.telemetry._connect() as conn:
        assert conn.execute("select count(*) from database_file_sizes where hour=500000").fetchone()[0] == 2
    with monkeypatch.context() as m:
        m.setattr(health, "READ_SECONDS", 0)
        interrupted = owner.snapshot()["files"]["exports"]
        assert interrupted["status"] == "busy" and "pending_bytes" not in interrupted
    owner._expires = 0
    recovered = owner.snapshot()["files"]["exports"]
    assert recovered["status"] == "ready" and recovered["pending_bytes"] == 1123


def test_projection_needs_a_week_of_consistent_growth_and_free_space():
    hour = 500000
    series = {hour - age: 6000 - age for age in range(1, 169)}

    def forecast(samples, free=144, size=6000):
        data = dict(status="ready", bytes=size, free_bytes=free)
        health._growth(data, samples, hour)
        return data

    result = forecast(series)
    assert result["daily_changes"] == [24] * 7
    assert result["days_to_full"] == 6 and result["rapid_growth"]
    assert not forecast(series, 1440)["rapid_growth"]
    assert "days_to_full" not in forecast(series, None)
    assert "days_to_full" not in forecast(series, size=61000)
    assert "days_to_full" not in forecast(series, size=100)
    assert "days_to_full" not in forecast({k: 6000 for k in series})
    del series[hour - 13]
    assert "days_to_full" not in forecast(series)


def test_timing_samples_distinguish_no_wait_and_zero_wait_without_leaking_callers(tmp_path, monkeypatch):
    owner = _owner(tmp_path)
    metrics = {
        "transaction_ms": {"recent": {"count": 2, "p99_ms": 12, "max_ms": 13, "label": "secret"}},
        "write_lock_wait_ms": {"recent": {"count": 0, "p99_ms": 0}},
        "write_lock_hold_ms": {"recent": {"count": 5, "p99_ms": 0}},
        "transactions_failed": 3, "busy_errors": 2,
    }
    monkeypatch.setattr(health, "database_metrics_snapshot", lambda: {"domains": {"telemetry": metrics}})
    row = owner.snapshot()["files"]["telemetry"]
    assert "write_lock_wait_ms" not in row["timing"]
    assert row["timing"]["write_lock_hold_ms"]["p99_ms"] == 0
    assert row["timing"]["transaction_ms"]["max_ms"] == 13
    assert row["transactions_failed"] == 3 and row["busy_errors"] == 2
    assert "secret" not in json.dumps(row)


def test_admin_get_does_not_hold_manager_lock_and_filters_health_data(tmp_path):
    manager = Mock()
    lock = threading.Lock()
    owner = _owner(tmp_path)

    def snapshot():
        assert lock.acquire(blocking=False)
        lock.release()
        return owner.snapshot()

    manager.database_health.snapshot = snapshot
    manager.database_retention.status.return_value = {
        "enabled": True, "running": False, "last_error": "secret",
        "last_run": {
            "duration_seconds": "secret", "path": "secret",
            "steps": {
                "candidate_jobs": {"deleted": 3, "eligible": "secret", "error": "secret"},
                "unknown": {"deleted": "secret"},
            },
        },
    }
    router = create_operations_router(OperationsRouteDependencies(
        get_manager=lambda: manager, manager_lock=lock, log_rows=lambda: (),
        storage_maintenance=Mock(), request_server_restart=Mock(), product_update=Mock(),
    ))
    path = "/api/maintenance/databases"
    assert required_api_scope("GET", path) == required_api_scope("HEAD", path + "/") == "admin"
    route, = [r for r in router.routes if r.path == path]
    assert route.methods == {"GET"}
    report = route.endpoint()
    assert "secret" not in json.dumps(report)
    assert report["retention"]["last_run"]["steps"]["candidate_jobs"]["deleted"] == 3
    assert report["retention"]["error"]


def test_incident_records_file_is_monitored_only_while_they_are_on(tmp_path):
    from survng.app.incident_records.store import RecordStore

    root = tmp_path
    telemetry = TelemetryStore(root)
    off = DatabaseHealth(telemetry, root / "recordings.sqlite3", None)
    assert "records" not in off.snapshot()["files"]
    on = DatabaseHealth(telemetry, root / "recordings.sqlite3", None,
                        optional={"records": root / "incident-records.sqlite3"})
    assert on.snapshot()["files"]["records"]["status"] == "missing"
    RecordStore(root)
    on._expires = 0.0
    files = on.snapshot()["files"]
    assert files["records"]["status"] == "ready" and files["records"]["version"] == files["records"]["target_version"]
