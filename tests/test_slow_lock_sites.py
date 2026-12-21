"""Call-site attribution of slow lock holds and database transactions."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from survng.app import local_observability, main_database
from survng.app.config import AppConfig
from survng.app.local_observability import _database_snapshot, build_runtime_status
from survng.app.main_database import connect_main_database
from survng.app.perf_samples import SlowSiteTable, TimedLock, caller_site


def test_caller_site_names_this_function() -> None:
    site = caller_site(0)

    assert "test_slow_lock_sites.py:" in site
    assert site.endswith(" test_caller_site_names_this_function")


def test_slow_site_table_ignores_fast_operations_and_aggregates_slow_ones() -> None:
    table = SlowSiteTable("probe", 100.0)

    table.record("a.py:1 fast", 99.9)
    table.record("b.py:2 slow", 150.0, write_lock_ms=20.0)
    table.record("b.py:2 slow", 450.0, write_lock_ms=5.0)

    snapshot = table.snapshot()
    assert snapshot["threshold_ms"] == 100.0
    assert [site["site"] for site in snapshot["sites"]] == ["b.py:2 slow"]
    row = snapshot["sites"][0]
    assert row["count"] == 2
    assert row["max_ms"] == 450.0
    assert row["total_ms"] == 600.0
    assert row["last_ms"] == 450.0
    assert row["max_write_lock_ms"] == 20.0
    assert row["last_write_lock_ms"] == 5.0
    assert "last_logged_at" not in row


def test_slow_site_table_is_bounded_and_keeps_the_slowest_sites() -> None:
    table = SlowSiteTable("probe", 0.0, limit=2)

    table.record("one", 10.0)
    table.record("two", 30.0)
    table.record("three", 5.0)   # slower than nothing kept: dropped
    table.record("four", 50.0)   # replaces "one", the smallest maximum

    snapshot = table.snapshot()
    assert [site["site"] for site in snapshot["sites"]] == ["four", "two"]
    assert snapshot["dropped"] == 2


def test_slow_site_warnings_are_rate_limited_per_site(caplog: pytest.LogCaptureFixture) -> None:
    table = SlowSiteTable("probe", 0.0, log_interval_seconds=3600.0)

    with caplog.at_level(logging.WARNING, logger="survng.app.perf_samples"):
        for _ in range(5):
            table.record("hot.py:1 site", 2000.0)
        table.record("other.py:2 site", 2000.0)

    messages = [record.getMessage() for record in caplog.records]
    assert sum("hot.py:1 site" in message for message in messages) == 1
    assert sum("other.py:2 site" in message for message in messages) == 1


def test_slow_sites_without_logging_still_count_the_first_and_repeat_events(
    caplog: pytest.LogCaptureFixture,
) -> None:
    quiet = SlowSiteTable("quiet", 0, log_interval_seconds=None)
    default = SlowSiteTable("default", 0)
    with caplog.at_level(logging.DEBUG, logger="survng.app.perf_samples"):
        for _ in range(2):
            quiet.record("silent.py:1 site", 600)
            default.record("normal.py:2 site", 600)

    assert quiet.snapshot()["sites"][0]["count"] == 2
    assert len(caplog.records) == 1
    assert "normal.py:2 site" in caplog.messages[0]


def _owner_databases():
    manager = SimpleNamespace(
        statuses=lambda: [], detector_status=dict, speech_status=dict,
        recorder=SimpleNamespace(retention_status=dict),
        inference=SimpleNamespace(tracking_limiter=SimpleNamespace(status=dict)),
    )
    return build_runtime_status(
        AppConfig(), manager, instance_id="test", uptime_seconds=1, stopping=False,
    )["databases"]


@pytest.fixture
def isolated_transaction_metrics(monkeypatch):
    monkeypatch.setattr(main_database, "_METRICS", {})
    # Exercise the actual table thresholds, limits and logging settings.
    for table in vars(main_database).values():
        if isinstance(table, SlowSiteTable):
            monkeypatch.setattr(table, "_sites", {})
            monkeypatch.setattr(table, "_dropped", 0)


def test_tracking_writer_feedback_is_scoped_to_this_save(isolated_transaction_metrics):
    from concurrent.futures import ThreadPoolExecutor
    from survng.app.perf_samples import tracking_writer_ms

    def record(ms, site="update_object_tracking", error=None):
        main_database._record_transaction_safely(
            "main", time.perf_counter(), error, f"survng/app/x.py:10 {site}",
            {"write_lock_ms": ms, "write_lock_wait_ms": 750.0},
        )

    barrier = threading.Barrier(2)

    def save(ms):
        token = tracking_writer_ms.set(0.0)
        try:
            record(ms)
            barrier.wait(timeout=3)
            record(900, site="_scene_repair_apply")
            record(500, error=ValueError("failed"))
            return tracking_writer_ms.get()
        finally:
            tracking_writer_ms.reset(token)

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert list(workers.map(save, (35, 180))) == [35, 180]
    record(750)
    assert tracking_writer_ms.get() is None


def test_all_scene_writer_holds_are_counted_on_owner_socket_only(isolated_transaction_metrics, monkeypatch):
    from survng.app.runtime_metrics import LatencyHistogram

    monkeypatch.setattr(main_database, "SCENE_WRITER_HOLDS", {
        name: LatencyHistogram() for name in ("update_object_tracking", "_scene_repair_apply")})
    for site, hold in (("update_object_tracking", 30), ("update_object_tracking", 350),
                       ("_scene_repair_apply", 80), ("other", 444)):
        main_database._record_transaction_safely(
            "main", time.perf_counter(), None, f"survng/app/x.py:10 {site}", {"write_lock_ms": hold},
        )
    assert "scene_writer_holds" not in main_database.database_metrics_snapshot()
    rows = _owner_databases()["scene_writer_holds"]
    assert set(rows) == {"update_object_tracking", "_scene_repair_apply"}
    assert rows["update_object_tracking"]["count"] == 2
    assert rows["update_object_tracking"]["total_ms"] == 380
    assert rows["update_object_tracking"]["max_ms"] == 350
    assert rows["_scene_repair_apply"]["total_ms"] == 80


def test_subsecond_transactions_are_silent_owner_only_and_disjoint_from_slow(
    isolated_transaction_metrics, monkeypatch, caplog,
) -> None:
    durations = iter((0.249999, 0.25, 0.999999, 0.604, 1.0))
    monkeypatch.setattr(main_database, "time", SimpleNamespace(perf_counter=lambda: next(durations)))
    site = "survng/app/x.py:10 run"
    with caplog.at_level(logging.DEBUG, logger="survng.app.perf_samples"):
        for _ in range(3):
            main_database._record_transaction_safely(
                "main", 0, None, site,
                {"write_lock_ms": 12, "commit_ms": 8, "statements_ms": 170, "slowest_statement_ms": 135,
                 "new_samples_count": 16, "context_reused_count": 12, "projected_new_count": 9},
                "survng/app/x.py:12 select_rows",
            )
        main_database._record_transaction_safely(
            "recording_index", 0, ValueError("private error"), site,
        )
        assert not caplog.records
        main_database._record_transaction_safely("main", 0, None, site, {"write_lock_ms": 1000})

    assert [record.levelno for record in caplog.records] == [logging.WARNING]
    assert "subsecond_transactions" not in main_database.database_metrics_snapshot()
    databases = _owner_databases()
    assert databases["domains"]["main"]["transaction_ms"]["count"] == 4
    assert databases["domains"]["recording_index"]["transactions_failed"] == 1
    slow = databases["slow_transactions"]
    assert slow["threshold_ms"] == 1000 and len(slow["sites"]) == 1
    assert slow["sites"][0]["count"] == 1 and slow["sites"][0]["last_ms"] == 1000
    subsecond = databases["subsecond_transactions"]
    assert subsecond["threshold_ms"] == 250
    main, index = subsecond["sites"]
    assert main["site"] == f"main {site}" and main["count"] == 2
    assert main["total_ms"] == 1249.999 and main["last_ms"] == 999.999
    assert main["last_at_epoch_seconds"] > 0
    assert main["last_write_lock_ms"] == 12 and main["last_commit_ms"] == 8
    assert main["last_statements_ms"] == 170 and main["last_slowest_statement_ms"] == 135
    assert main["last_slowest_site"] == "survng/app/x.py:12 select_rows"
    assert main["last_new_samples_count"] == 16
    assert main["max_context_reused_count"] == 12
    assert main["last_projected_new_count"] == 9
    assert index["site"] == f"recording_index {site}" and index["last_ms"] == 604
    assert "private error" not in json.dumps(databases, allow_nan=False)


def test_subsecond_transaction_sites_are_bounded_and_allowlisted(
    isolated_transaction_metrics, monkeypatch,
) -> None:
    monkeypatch.setattr(main_database, "time", SimpleNamespace(perf_counter=lambda: 0.675))
    for line in range(1, 21):
        main_database._record_transaction_safely(
            "main", 0, None, f"survng/app/x.py:{line} run", {"secret_ms": 17}, "bad\nsecret",
        )
    table = _owner_databases()["subsecond_transactions"]
    assert len(table["sites"]) == 16 and table["dropped"] == 4
    assert "secret" not in json.dumps(table, allow_nan=False)


def test_subsecond_owner_response_preserves_existing_fields_near_size_cap(monkeypatch) -> None:
    cap = 4096
    monkeypatch.setattr(local_observability, "MAX_RESPONSE_BYTES", cap)
    databases = {
        "slow_transactions": {"sites": [{"site": "main x.py:1 run"}]},
        "subsecond_transactions": {"sites": [{"site": "x" * 150} for _ in range(16)]},
    }
    status = {"databases": databases, "existing": "x" * 2000}
    server = local_observability.LocalObservabilityServer(lambda: status)
    monkeypatch.setattr(server, "_peer_is_allowed", lambda writer: True)

    def response() -> bytes:
        reader = Mock(readline=AsyncMock(return_value=b'{"version":1,"command":"status"}\n'))
        writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        asyncio.run(server._handle(reader, writer))
        writer.write.assert_called_once()
        return writer.write.call_args.args[0]

    near_cap = response()
    assert len(near_cap) <= cap and near_cap.endswith(b"\n")
    reduced = json.loads(near_cap)["status"]
    assert reduced["databases"] == {"slow_transactions": databases["slow_transactions"]}
    assert reduced["existing"] == status["existing"]
    assert "subsecond_transactions" in databases  # Don't mutate a shared snapshot.
    status["existing"] = ""
    assert json.loads(response())["status"]["databases"] == databases
    status["existing"] = "x" * cap
    assert json.loads(response())["status"]["databases"] == databases


def test_records_that_hold_no_lock_log_at_debug_but_stay_in_status(
    caplog: pytest.LogCaptureFixture,
) -> None:
    table = SlowSiteTable(
        "probe", 0.0,
        warn_when=lambda _duration, extra: extra.get("write_lock_ms", 0.0) >= 1000.0,
    )

    with caplog.at_level(logging.DEBUG, logger="survng.app.perf_samples"):
        table.record("read.py:1 scan", 30000.0, write_lock_ms=0.0)
        table.record("write.py:2 commit", 5000.0, write_lock_ms=4000.0)

    levels = {record.getMessage().split(": ", 1)[1].split(" took")[0]: record.levelno
              for record in caplog.records}
    assert levels == {"read.py:1 scan": logging.DEBUG, "write.py:2 commit": logging.WARNING}
    assert {row["site"] for row in table.snapshot()["sites"]} == {
        "read.py:1 scan", "write.py:2 commit",
    }


def _slow_read(path: Path, write_lock: TimedLock) -> None:
    with connect_main_database(path, timeout=1.0, write_lock=write_lock) as connection:
        connection.execute("select count(*) from t").fetchone()
        time.sleep(0.02)


def test_slow_read_only_transactions_do_not_warn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(main_database, "SLOW_TRANSACTION_MS", 1.0)
    monkeypatch.setattr(main_database, "SLOW_TRANSACTIONS", SlowSiteTable(
        "database transaction", 1.0, warn_when=main_database.held_write_lock_too_long,
    ))
    path = tmp_path / "survng.sqlite3"
    write_lock = TimedLock(threading.RLock())
    with connect_main_database(path, timeout=1.0, write_lock=write_lock) as connection:
        connection.execute("create table t (value integer not null)")

    with caplog.at_level(logging.DEBUG, logger="survng.app.perf_samples"):
        _slow_read(path, write_lock)

    read_records = [r for r in caplog.records if " _slow_read took" in r.getMessage()]
    assert read_records and all(r.levelno == logging.DEBUG for r in read_records)
    sites = main_database.SLOW_TRANSACTIONS.snapshot()["sites"]
    assert any(site["site"].endswith(" _slow_read") for site in sites)

def _hold_for(lock: TimedLock, seconds: float) -> None:
    with lock:
        time.sleep(seconds)


def test_timed_lock_attributes_long_holds_to_the_acquiring_site() -> None:
    lock = TimedLock(threading.Lock(), slow_holds=SlowSiteTable("lock", 20.0))

    _hold_for(lock, 0.04)
    with lock:
        pass

    slow = lock.histograms()["slow_holds"]["sites"]
    assert len(slow) == 1
    assert slow[0]["site"].endswith(" _hold_for")
    assert slow[0]["max_ms"] >= 35.0


def test_timed_lock_without_attribution_reports_no_slow_holds() -> None:
    lock = TimedLock(threading.Lock())

    _hold_for(lock, 0.0)

    assert "slow_holds" not in lock.histograms()


def _slow_write(connect, seconds: float) -> None:
    with connect() as connection:
        connection.execute("insert into t(value) values (1)")
        time.sleep(seconds)


def test_slow_transaction_is_attributed_with_its_write_lock_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    table = SlowSiteTable("database transaction", 20.0)
    monkeypatch.setattr(main_database, "SLOW_TRANSACTIONS", table)
    monkeypatch.setattr(main_database, "SLOW_TRANSACTION_MS", 20.0)
    write_lock = TimedLock(threading.RLock(), slow_holds=SlowSiteTable("write lock", 20.0))
    path = tmp_path / "survng.sqlite3"

    def connect():
        return connect_main_database(path, timeout=1.0, write_lock=write_lock)

    with connect() as connection:
        connection.execute("create table t (value integer not null)")
    _slow_write(connect, 0.05)

    # On a slow machine the setup above can itself exceed the 20 ms threshold and
    # be recorded too (it took 26 ms on a CI runner). Only the deliberately slow
    # write is this test's subject.
    sites = [site for site in table.snapshot()["sites"] if site["site"].endswith(" _slow_write")]
    assert len(sites) == 1
    assert sites[0]["site"].startswith("main ")
    assert sites[0]["max_write_lock_ms"] >= 40.0
    held = write_lock.histograms()["slow_holds"]["sites"]
    # The write lock is attributed to the statement that first wrote.
    assert any(site["site"].endswith(" _slow_write") for site in held)
    assert "slow_transactions" in main_database.database_metrics_snapshot()


def test_status_projection_exposes_sanitized_slow_sites() -> None:
    lock = TimedLock(threading.Lock(), slow_holds=SlowSiteTable("lock", 0.0))
    _hold_for(lock, 0.0)

    class Store:
        def lock_histograms(self):
            return {"events": lock.histograms(), "jobs": TimedLock().histograms()}

    raw = {
        "domains": {},
        "slow_transactions": {
            "threshold_ms": 1000.0,
            "dropped": 0,
            "sites": [
                {"site": "main survng/app/x.py:10 f", "count": 1, "max_ms": 1500.0,
                 "max_write_lock_ms": 3.0, "secret": "nope"},
                {"site": "bad\nsite with newline", "count": 1, "max_ms": 9000.0},
            ],
        },
    }
    snapshot = _database_snapshot(raw, lock, Store())

    transactions = snapshot["slow_transactions"]["sites"]
    assert [row["site"] for row in transactions] == ["main survng/app/x.py:10 f"]
    assert "secret" not in transactions[0]
    assert snapshot["main_write_lock"]["slow_holds"]["sites"][0]["site"].endswith(" _hold_for")
    assert snapshot["event_store_locks"]["events"]["slow_holds"]["sites"]
    assert snapshot["event_store_locks"]["jobs"]["slow_holds"] is None
    json.dumps(snapshot, allow_nan=False)


def _slow_statement(connection) -> None:
    connection.execute("insert into t(value) select pause(0.06)")


def test_slow_transaction_splits_time_between_statements_and_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_lock = TimedLock(threading.RLock())
    path = tmp_path / "survng.sqlite3"
    with connect_main_database(path, timeout=1.0, write_lock=write_lock) as connection:
        connection.execute("create table t (value integer)")

    # A slow schema commit must not compete with the transaction under test.
    table = SlowSiteTable("database transaction", 20.0)
    monkeypatch.setattr(main_database, "SLOW_TRANSACTIONS", table)
    monkeypatch.setattr(main_database, "SLOW_TRANSACTION_MS", 20.0)
    monkeypatch.setattr(main_database, "SLOW_STATEMENT_MS", 20.0)
    with connect_main_database(path, timeout=1.0, write_lock=write_lock) as connection:
        connection.create_function("pause", 1, lambda seconds: time.sleep(seconds) or 1)
        _slow_statement(connection)

    row = table.snapshot()["sites"][0]
    assert row["last_statements_ms"] >= 50.0
    assert row["last_slowest_statement_ms"] >= 50.0
    assert row["last_slowest_statement_ms"] <= row["last_statements_ms"]
    assert row["last_commit_ms"] > 0.0  # the with-block commit is timed
    assert row["last_slowest_site"].endswith(" _slow_statement")
    projected = _database_snapshot({"domains": {}, "slow_transactions": table.snapshot()},
                                   write_lock, None)
    assert projected["slow_transactions"]["sites"][0]["last_slowest_site"].endswith(
        " _slow_statement"
    )


def test_a_record_without_a_slow_statement_clears_the_previous_location() -> None:
    table = SlowSiteTable("database transaction", 0.0)

    table.record("main a.py:1 f", 50.0, slowest_site="a.py:9 g", slowest_statement_ms=40.0)
    table.record("main a.py:1 f", 30.0, slowest_statement_ms=2.0)

    row = table.snapshot()["sites"][0]
    assert "last_slowest_site" not in row
    assert row["last_slowest_statement_ms"] == 2.0


def test_profiled_lookup_counts_calls_and_times_row_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    table = SlowSiteTable("database transaction", 0.0)
    monkeypatch.setattr(main_database, "SLOW_TRANSACTIONS", table)
    monkeypatch.setattr(main_database, "SLOW_TRANSACTION_MS", 0.0)
    lock = TimedLock(threading.RLock())
    with connect_main_database(tmp_path / "probe.db", timeout=1, write_lock=lock) as conn:
        conn.profile_lookup("episode_lookup")
        conn.create_function("pause", 0, lambda: time.sleep(0.02) or 2)
        conn.execute("begin immediate")
        for _ in range(2):
            # The expensive second row is evaluated during fetch.
            assert conn.profiled_fetchall(
                "episode_lookup", "select 1 union all select pause()", (),
            ) == [(1,), (2,)]
        conn.execute("select 1")

    status = _database_snapshot({"slow_transactions": table.snapshot()}, lock)
    row = status["slow_transactions"]["sites"][0]
    assert row["last_statement_calls"] == 4
    assert row["last_episode_lookup_calls"] == 2
    assert row["last_episode_lookup_ms"] >= 35
    assert "episode_lookup_calls=2," in caplog.text


def test_scene_write_phases_report_under_the_original_operations(tmp_path, monkeypatch, caplog):
    from survng.app.events import EventStore

    store = EventStore(tmp_path)
    at = 1800000000
    observation = {"label": "person", "confidence": 0.9, "captured_at_epoch": at}
    store.acquire_scene_sample(sample_id="in-window", camera_id="gate", captured_epoch=at,
                               source="recorded_main", status="complete", observations=[observation])
    store.acquire_scene_sample(sample_id="context", camera_id="gate", captured_epoch=at + 1,
                               source="recorded_main", status="complete", observations=[observation])
    table = SlowSiteTable("database transaction", 0.0)
    monkeypatch.setattr(main_database, "SLOW_TRANSACTION_MS", 0.0)
    monkeypatch.setattr(main_database, "SLOW_TRANSACTIONS", table)
    candidates = store._scene_candidates

    def delayed_candidates(*args):
        time.sleep(0.01)
        return candidates(*args)

    monkeypatch.setattr(store, "_scene_candidates", delayed_candidates)
    event = store.add_event("gate", "motion", created_at="2027-01-15T08:00:00+00:00")
    store.associate_scene_samples(iter(["missing", "context"]))
    store.record_scene_observations(event["id"], [observation])
    store.refine_event_evidence(event["id"], snapshot_path="", recording_path="",
                                objects_json=json.dumps([observation]))

    status = _database_snapshot({"slow_transactions": table.snapshot()}, None)
    rows = {row["site"].split()[-1]: row for row in status["slow_transactions"]["sites"]}
    for operation in ("add_event", "record_scene_observations", "refine_event_evidence"):
        row = rows[operation]
        assert row["last_loaded_samples_count"] >= 1
        assert row["last_scene_ingest_ms"] >= row["last_scene_project_ms"]
        assert row["last_scene_project_ms"] - row["last_scene_project_sql_ms"] >= 9
        assert row["last_sample_load_ms"] >= row["last_sample_load_sql_ms"] > 0
        assert row["last_statement_calls"] > 0
    # Includes the existing in-window context read back during admission.
    assert rows["add_event"]["last_loaded_samples_count"] >= 2
    assert rows["record_scene_observations"]["last_projection_candidates_count"] >= 1
    assoc = rows["associate_scene_samples"]
    assert assoc["last_loaded_samples_count"] == assoc["last_association_lookup_calls"] == 1
    assert assoc["last_scene_ingest_ms"] == 0
    assert "loaded_samples_count=1," in caplog.text


def test_acquisition_timings_on_event_insert_and_sample_replay(tmp_path, monkeypatch, caplog):
    from survng.app.events import EventStore

    store = EventStore(tmp_path)
    table = SlowSiteTable("database transaction", 0.0)
    monkeypatch.setattr(main_database, "SLOW_TRANSACTION_MS", 0.0)
    monkeypatch.setattr(main_database, "SLOW_TRANSACTIONS", table)

    def timings(operation):
        status = _database_snapshot({"slow_transactions": table.snapshot()}, None)
        return next(row for row in status["slow_transactions"]["sites"]
                    if row["site"].endswith(" " + operation))

    register = store._register_acquired_snapshot

    def delayed_registration(conn, path, *args):
        if path:
            time.sleep(0.01)
        return register(conn, path, *args)

    monkeypatch.setattr(store, "_register_acquired_snapshot", delayed_registration)
    observation = {"label": "person", "captured_at_epoch": 1000, "frame_source": "live",
                   "snapshot_path": "snapshots/private-frame.jpg"}
    witness = {"source": "test"}
    store.add_event("gate", "motion", created_at="1970-01-01T00:16:40+00:00",
                    objects_json=json.dumps([{
                        "status": "scene_observations", "observations": [observation],
                        "samples": [{"id": "inline", "captured_epoch": 1000, "source": "live",
                                     "metadata": {"activity_witnesses": [witness]}}],
                    }]))
    row = timings("add_event")
    for phase in ("measurements", "observations", "media", "readback"):
        wall, sql = f"acquire_{phase}_ms", f"acquire_{phase}_sql_ms"
        assert row["last_" + wall] >= row["last_" + sql] > 0
        assert row["max_" + wall] == row["last_" + wall]
        assert row["max_" + sql] == row["last_" + sql]
        assert sql + "=" in caplog.text
    assert row["last_acquire_media_ms"] - row["last_acquire_media_sql_ms"] >= 9
    assert "private-frame" not in caplog.text
    assert row["last_sample_load_ms"] >= sum(
        row[f"last_acquire_{phase}_ms"] for phase in ("measurements", "observations", "media", "readback")
    ) - 0.003  # The snapshot rounds each timing independently.

    args = dict(sample_id="inline", camera_id="gate", captured_epoch=1000,
                source="live", status="complete", observations=[])
    replay = store.acquire_scene_sample(**args)
    assert not replay["created"] and len(replay["observations"]) == 1
    replay_row = timings("acquire_scene_sample")
    assert replay_row["last_acquire_readback_ms"] == 0
    assert replay_row["last_acquire_observations_ms"] == 0

    refreshed = store.acquire_scene_sample(**args, metadata={"activity_witnesses": [{"source": "new"}]})
    assert len(refreshed["metadata"]["activity_witnesses"]) == 2
    refresh_row = timings("acquire_scene_sample")
    assert refresh_row["last_acquire_measurements_sql_ms"] > 0
    assert refresh_row["last_acquire_readback_sql_ms"] > 0
