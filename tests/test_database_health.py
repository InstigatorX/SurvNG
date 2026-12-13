import sqlite3
import threading
import time
from contextlib import closing
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from survng.app import database_health
from survng.app.database_health import DatabaseHealth
from survng.app.media_exports import MediaExportStore
from survng.app.operations_routes import OperationsRouteDependencies, create_operations_router
from survng.app.schema_migrations import SchemaMigrationError
from survng.app.security import required_api_scope
from survng.app.telemetry_store import TelemetryStore


def _health(tmp_path):
    return DatabaseHealth(TelemetryStore(tmp_path), tmp_path / "elsewhere" / "recordings.sqlite3", None)


def test_admin_status_is_cached_read_only_and_does_not_create_missing_stores(tmp_path, monkeypatch):
    health = _health(tmp_path)
    exports = MediaExportStore(tmp_path)
    for state in ("deleting", "failed", "cancelled", "completed"):
        job = exports.create(dict(kind="recording", camera_id="yard", source="main", start_epoch=1, end_epoch=2))
        exports.update(job["id"], status=state, output_path="private-name", size_bytes=512)
    monkeypatch.setattr(database_health, "ROW_LIMIT", 3)
    with closing(sqlite3.connect(exports.path)) as writer:
        writer.execute("pragma wal_autocheckpoint=0")
        writer.execute("update media_exports set size_bytes=1000")
        writer.commit()
        result = health.snapshot()
        row = result["files"]["exports"]
        assert row["rows"]["media_exports"] == {"count": 3, "more": True}
        assert row["pending_bytes"] == 3000 and row["pending_exports"] == 3
        assert row["history"][0]["version"] == row["version"] == 1
        assert row["wal_bytes"] > 0
        if sqlite3.sqlite_version_info >= (3, 53, 0):
            assert row["pending_frames"] > 0
            assert writer.execute("pragma wal_checkpoint(noop)").fetchone()[2] == 0
        assert result["files"]["volume_identity"]["status"] == "unconfigured"
        assert result["files"]["recordings"]["status"] == "missing"
        assert not health.paths["recordings"].exists()
        assert "private-name" not in str(result) and str(tmp_path) not in str(result)
        assert health.snapshot() is result


def test_adopted_telemetry_rejects_incomplete_growth_history(tmp_path):
    store = TelemetryStore(tmp_path)
    with store._connect() as c:
        c.execute("alter table database_file_sizes drop column size_bytes")
        before = c.execute("select * from schema_migrations order by version").fetchall()
    with pytest.raises(SchemaMigrationError, match="size_bytes"):
        TelemetryStore(tmp_path)
    with store._connect() as c:
        assert c.execute("select * from schema_migrations order by version").fetchall() == before
        assert c.execute("pragma user_version").fetchone()[0] == 2


def test_growth_survives_upgrade_restart_and_remains_bounded(tmp_path):
    store = TelemetryStore(tmp_path)
    with store._connect() as c:
        c.execute("drop table database_file_sizes")
        c.execute("delete from schema_migrations where version=2")
        c.execute("pragma user_version=1")
        c.execute("insert into telemetry_metadata values('marker','original')")
    health = _health(tmp_path)
    now = time.time()
    hour = int(now // 3600)
    for age in (200, 168, 24):
        health.telemetry.record_database_sizes(hour - age, {"telemetry": age})
    health.sample_sizes(now)
    health.sample_sizes(now + 0.001)
    reopened = _health(tmp_path)
    row = reopened.snapshot()["files"]["telemetry"]
    assert row["growth_24h"] == row["bytes"] - 24
    assert row["growth_168h"] == row["bytes"] - 168
    assert row["version"] == 2
    with reopened.telemetry._connect() as c:
        assert c.execute("select min(hour) from database_file_sizes").fetchone()[0] == hour - 168
        assert c.execute("select value from telemetry_metadata where key='marker'").fetchone()[0] == "original"


def test_diagnostics_permission_check_and_bounded_manual_action(tmp_path):
    manager = Mock()
    manager.database_health = _health(tmp_path)
    manager.database_retention.status.return_value = {
        "enabled": True, "running": False, "last_error": "private path",
        "last_run": {"steps": {"samples": {"deleted": 3}}, "private": "private path"},
    }
    router = create_operations_router(OperationsRouteDependencies(
        get_manager=lambda: manager, manager_lock=threading.RLock(), log_rows=lambda: (),
        storage_maintenance=Mock(), request_server_restart=Mock(), product_update=Mock(),
    ))
    base = "/api/maintenance/databases"
    assert required_api_scope("GET", base) == "admin"
    assert required_api_scope("POST", base + "/main/check") == "admin"
    routes = {r.path: r.endpoint for r in router.routes}
    read, check = routes[base], routes[base + "/{domain}/check"]
    assert "private path" not in str(read())
    with pytest.raises(HTTPException) as exc:
        check("../unknown")
    assert exc.value.status_code == 404
    result = check("telemetry")
    assert result["status"] == "ok"
    assert read()["files"]["telemetry"]["last_check"] == result
    with pytest.raises(HTTPException) as exc:
        check("telemetry")
    assert exc.value.status_code == 429


def test_unreadable_file_does_not_hide_other_domains(tmp_path):
    health = _health(tmp_path)
    health.paths["main"].write_bytes(b"unrecognized file" * 40)
    data = health.snapshot()["files"]
    assert data["main"]["status"] == "unavailable"
    assert data["telemetry"]["status"] == "ready"
    assert health.check("main")["status"] != "ok"


def test_absent_telemetry_is_never_recreated_by_admin_get(tmp_path):
    health = _health(tmp_path)
    health.telemetry.path.rename(tmp_path / "telemetry.backup")
    assert health.snapshot()["files"]["telemetry"]["status"] == "missing"
    assert not health.telemetry.path.exists()
