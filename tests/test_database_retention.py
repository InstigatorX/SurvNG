"""Database retention removes only unreferenced working data."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from survng.app.config import DatabaseRetentionConfig
from survng.app import database_retention
from survng.app.database_retention import DatabaseRetention
from survng.app.events import EventStore
from survng.app.main_database import MainDatabaseConnection

NOW = 1_800_000_000.0
HOUR = 3600.0
DAY = 86400.0


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


TABLES = (
    "acquired_samples", "acquired_observations", "scene_activity_decisions",
    "scene_activity_measurements", "scene_candidate_jobs", "motion_audits",
)


def _ids(store: EventStore, table: str) -> set:
    with sqlite3.connect(store.db_path) as db:
        ids = {row[0] for row in db.execute(f"select id from {table}")}
    baseline = getattr(store, "test_baseline", {}).get(table, set())
    pruned = baseline - ids
    assert not pruned, f"store-created {table} rows were pruned: {pruned}"
    return ids - baseline


@pytest.fixture()
def store(tmp_path: Path) -> EventStore:
    store = EventStore(tmp_path)
    event_id = store.add_event("gate", "motion", snapshot_path="snapshots/gate/event.jpg")["id"]
    established_id = store.add_event("gate", "motion")["id"]
    # Rows the store itself created for those events are event-linked and
    # must survive; comparisons below cover only the fixture rows.
    store.test_baseline = {table: _ids(store, table) for table in TABLES}
    (tmp_path / "motion_samples" / "gate").mkdir(parents=True)
    for name in ("old.jpg", "shared.jpg", "linked.jpg", "recent.jpg"):
        (tmp_path / "motion_samples" / "gate" / name).write_bytes(b"jpg")

    with sqlite3.connect(store.db_path) as db:  # fixture rows; FK checks off
        def sample(sample_id, age, *, source="live_discovery", observations=()):
            db.execute(
                "insert into acquired_samples values (?,?,?,?,?,?,?,?,?)",
                (sample_id, "gate", NOW - age, source, "complete", "{}", "", "", NOW - age),
            )
            for observation_id in observations:
                db.execute(
                    "insert or ignore into acquired_observations values (?,?,?,?,?,?)",
                    (observation_id, "gate", NOW - age, "{}", "", ""),
                )
                db.execute(
                    "insert into acquired_sample_observations values (?,?)",
                    (sample_id, observation_id),
                )

        def decision(decision_id, verdict, age, samples):
            db.execute(
                "insert into scene_activity_decisions values (?,?,?,?,?,?,?,?,?)",
                (decision_id, "gate", json.dumps(samples), verdict,
                 NOW - age if verdict == "supported" else None, "r", "1", "{}", NOW - age),
            )

        # Empty live-discovery frames.
        sample("empty-old", 2 * DAY)
        decision("pending-old", "pending", 2 * DAY, ["empty-old"])
        db.execute(
            "insert into scene_activity_measurements values (?,?,?,?)",
            ("measure-old", "empty-old", "{}", NOW - 2 * DAY),
        )
        sample("empty-recent", 2 * HOUR)
        decision("pending-recent", "pending", 2 * HOUR, ["empty-recent"])
        sample("empty-event", 2 * DAY)
        db.execute("insert into acquired_sample_events values (?,?)", ("empty-event", event_id))
        decision("pending-established", "pending", 2 * DAY, ["empty-event"])
        db.execute(
            "insert or replace into scene_event_establishment values (?,?)",
            (established_id, "pending-established"),
        )
        # Frames with detections follow the activity schedule.
        sample("seen-10d", 10 * DAY, observations=["obs-10d"])
        decision("unsupported-10d", "unsupported", 10 * DAY, ["seen-10d"])
        sample("seen-40d", 40 * DAY, observations=["obs-40d"])
        decision("unsupported-40d", "unsupported", 40 * DAY, ["seen-40d"])
        sample("supported-40d", 40 * DAY, observations=["obs-supported"])
        decision("supported-40d", "supported", 40 * DAY, ["supported-40d"])
        # A finished, unadmitted candidate job and its seed sample.
        sample("seed-40d", 40 * DAY, source="recorded", observations=["obs-seed"])
        db.execute(
            "insert into scene_candidate_jobs (id,camera_id,start_epoch,end_epoch,"
            "seed_sample_ids_json,deadline_epoch,available_at_epoch,state,created_at,updated_at) "
            "values (?,?,?,?,?,?,?,?,?,?)",
            ("job-40d", "gate", NOW - 40 * DAY, NOW - 40 * DAY, '["seed-40d"]',
             NOW - 40 * DAY, NOW - 40 * DAY, "complete", NOW - 40 * DAY, NOW - 40 * DAY),
        )
        db.execute("insert into scene_candidate_seeds values (?,?)", ("seed-40d", "job-40d"))
        db.execute(
            "insert into scene_candidate_jobs (id,camera_id,start_epoch,end_epoch,"
            "seed_sample_ids_json,deadline_epoch,available_at_epoch,state,created_at,updated_at) "
            "values (?,?,?,?,?,?,?,?,?,?)",
            ("job-open", "gate", NOW - 40 * DAY, NOW - 40 * DAY, "[]",
             NOW + HOUR, NOW, "pending", NOW - 40 * DAY, NOW - 40 * DAY),
        )
        # Observations: one backs an event's scene observation, one is orphaned.
        for observation_id in ("obs-retained", "obs-orphan"):
            db.execute(
                "insert into acquired_observations values (?,?,?,?,?,?)",
                (observation_id, "gate", NOW - 40 * DAY, "{}", "", ""),
            )
        db.execute(
            "insert into scene_observations (id,event_id,episode_id,object_id,camera_id,"
            "captured_epoch,track_key,object_index,payload_json,snapshot_path,recording_path,"
            "source_observation_id) values (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("scene-1", event_id, "episode", "object", "gate", NOW - 40 * DAY, "t", 0, "{}",
             "", "", "obs-retained"),
        )

        def audit(audit_id, age, path, event=None):
            db.execute(
                "insert into motion_audits (id,event_id,camera_id,snapshot_path,created_at,mode,"
                "sensitivity,score,threshold,reason,object_detected,trigger_count,features_json,"
                "decision_id,related_event_id,category) values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (audit_id, event, "gate", path, _iso(NOW - age), "m", 1.0, 0.1, 0.2, "clear",
                 0, 1, "{}", "", None, "visual_backup"),
            )

        audit(1, 40 * DAY, "motion_samples/gate/old.jpg")
        audit(2, 40 * DAY, "motion_samples/gate/shared.jpg")
        audit(3, 5 * DAY, "motion_samples/gate/shared.jpg")
        audit(4, 40 * DAY, "motion_samples/gate/linked.jpg", event=event_id)
        audit(5, 5 * DAY, "motion_samples/gate/recent.jpg")
    return store




def _retention(store: EventStore, **overrides) -> DatabaseRetention:
    config = DatabaseRetentionConfig(**{"dry_run": False, **overrides})
    return DatabaseRetention(store, lambda: config, clock=lambda: NOW, pause_seconds=0)


def test_dry_run_counts_without_deleting(store: EventStore) -> None:
    before = {table: _ids(store, table) for table in (
        "acquired_samples", "scene_activity_decisions", "motion_audits", "scene_candidate_jobs",
    )}

    result = _retention(store, dry_run=True).run_once()

    assert result["dry_run"] is True
    assert result["steps"]["activity_decisions"]["eligible"] == 2
    assert result["steps"]["motion_audits"]["eligible"] == 2
    assert all(step["deleted"] == 0 for step in result["steps"].values())
    assert {table: _ids(store, table) for table in before} == before
    assert (store.storage_dir / "motion_samples" / "gate" / "old.jpg").exists()


def test_prunes_only_unreferenced_rows_in_dependency_order(store: EventStore) -> None:
    result = _retention(store).run_once()

    assert _ids(store, "scene_activity_decisions") == {
        "pending-recent", "pending-established", "unsupported-10d", "supported-40d",
    }
    assert _ids(store, "acquired_samples") == {
        "empty-recent", "empty-event", "seen-10d", "supported-40d",
    }
    assert _ids(store, "scene_candidate_jobs") == {"job-open"}
    assert _ids(store, "acquired_observations") == {"obs-10d", "obs-supported", "obs-retained"}
    assert _ids(store, "scene_activity_measurements") == set()
    assert _ids(store, "motion_audits") == {3, 4, 5}
    assert result["steps"]["acquired_samples"]["deleted"] == 3
    assert not any(step.get("skipped_batches") for step in result["steps"].values())

    samples = store.storage_dir / "motion_samples" / "gate"
    assert not (samples / "old.jpg").exists()
    assert (samples / "shared.jpg").exists()  # still named by a retained audit
    assert (samples / "linked.jpg").exists()
    assert result["motion_sample_files_deleted"] == 1

    # Nothing left to do: a second run is a no-op.
    again = _retention(store).run_once()
    assert all(step["deleted"] == 0 for step in again["steps"].values())


def _measure_dry_run(store, monkeypatch):
    from survng.app.main_database import MainDatabaseConnection

    # Measure the bound queries. One page uses one connection, even when
    # spanning two index ranges. Count all statements on that page.
    work = {"acquired_samples": [], "acquired_observations": [], "motion_audits": []}
    execute = MainDatabaseConnection.execute
    measured = None

    def measure(conn, sql, *args):
        nonlocal measured
        for table, counts in work.items():
            if conn is not measured and f"from {table} " in sql and "order by" in sql:
                measured = conn
                counts.append(0)

                def progress():
                    counts[-1] += 100
                    return 0

                conn.set_progress_handler(progress, 100)
                break
        return execute(conn, sql, *args)

    with monkeypatch.context() as patch:
        patch.setattr(MainDatabaseConnection, "execute", measure)
        result = _retention(store, dry_run=True).run_once()
    return result, work


def test_dry_run_seeks_past_earlier_pages(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    page_size, pages = 64, 32
    monkeypatch.setattr("survng.app.database_retention.SCAN_ROWS", page_size)
    # Triples of identical timestamps straddle page boundaries.
    rows = [(str(i), NOW - 40 * DAY + i // 3) for i in range(page_size * pages)]
    with store._connect() as conn:
        conn.executemany(
            "insert into acquired_samples values (?, 'gate', ?, 'live_discovery', "
            "'complete', '{}', '', '', 0)", rows,
        )
        conn.executemany(
            "insert into acquired_observations values (?, 'gate', ?, '{}', '', '')", rows,
        )
        conn.executemany(
            "insert into motion_audits (camera_id, created_at, mode, sensitivity, score, "
            "threshold, reason) values ('gate', ?, 'm', 'normal', 0, 0, 'clear')",
            [(_iso(epoch),) for _, epoch in rows],
        )

    result, work = _measure_dry_run(store, monkeypatch)
    for table, counts in work.items():
        assert result["steps"][table] == {"eligible": len(rows), "deleted": 0}
        assert len(counts) == pages + 1  # Includes the final empty page.
        # Depending on the index order, a rescan can make either
        # the earliest or the latest page more expensive.
        full = counts[:-1]
        assert 0 < min(full) and max(full) <= 2 * min(full), (table, counts)

    # Resume using the last key even when the preceding page was deleted.
    applied = _retention(store).run_once()
    for table in work:
        assert applied["steps"][table] == {"eligible": len(rows), "deleted": len(rows)}
        assert not _ids(store, table)


def test_motion_audit_cursor_seeks_within_one_large_timestamp(tmp_path, monkeypatch):
    # Keep the original 5,000-row cursor stress test independent of the
    # tighter production reader cap exercised below.
    monkeypatch.setattr("survng.app.database_retention.MOTION_AUDIT_SCAN_ROWS", 5000)
    store = EventStore(tmp_path)
    event_id = store.add_event("gate", "motion")["id"]
    created = _iso(NOW - 40 * DAY)
    with store._connect() as conn:
        conn.executemany(
            "insert into motion_audits (camera_id, created_at, mode, sensitivity, score, "
            "threshold, reason, related_event_id) values (?, ?, 'm', 'normal', 0, 0, 'clear', ?)",
            (("gate" if n % 2 else "yard", created, event_id if n == 40 else None)
             for n in range(20_335)),
        )
    for analyze in (False, True):
        if analyze:
            with store._connect() as conn:
                conn.execute("analyze motion_audits")
        result, work = _measure_dry_run(store, monkeypatch)
        assert result["steps"]["motion_audits"] == {"eligible": 20_334, "deleted": 0}
        counts = work["motion_audits"]
        assert len(counts) == 6
        full, tail, empty = counts[:4], counts[4], counts[5]
        # Four 5,000-row pages, 335 remaining audits, then exhaustion.
        # A timestamp-only seek revisits 20,000 rows on both final probes.
        assert 0 < min(full) and max(full) < 2 * min(full), counts
        assert tail < min(full) // 5 and empty < 5000, counts
    applied = _retention(store).run_once()
    assert applied["steps"]["motion_audits"] == {"eligible": 20_334, "deleted": 20_334}
    assert _ids(store, "motion_audits") == {41}


@pytest.mark.parametrize("analyze", [False, True])
def test_motion_audit_pages_bound_work_across_retained_runs(tmp_path, monkeypatch, analyze):
    store = EventStore(tmp_path)
    linked = store.add_event("gate", "motion")["id"]
    old, later, cutoff = (_iso(NOW - days * DAY) for days in (41, 40, 30))
    # Sparse candidates in a large tie, followed by a fully retained tail.
    # Include nonpositive IDs at a valid timestamp and an exact cutoff.
    eligible = {-13, 0, 17, 8012}
    rows = [
        (i, old if i <= 8000 else later, None if i in eligible else linked)
        for i in range(-8000, 16_000)
    ]
    rows.append((16_000, cutoff, None))
    with store._connect() as conn:
        conn.executemany(
            "insert into motion_audits (id, created_at, related_event_id, camera_id, mode, "
            "sensitivity, score, threshold, reason) values (?, ?, ?, 'gate', 'm', 'normal', 0, 0, 'clear')",
            rows,
        )
        if analyze:
            conn.execute("analyze motion_audits")

    result, work = _measure_dry_run(store, monkeypatch)
    assert result["steps"]["motion_audits"] == {"eligible": len(eligible), "deleted": 0}
    # A limit on matching rows alone leaves this as one 24,000-row scan.
    # Count VM instructions within each reader, including both index ranges.
    assert 0 < max(work["motion_audits"]) < 25_000, work["motion_audits"]

    applied = _retention(store).run_once()
    assert applied["steps"]["motion_audits"] == {"eligible": len(eligible), "deleted": len(eligible)}
    assert _ids(store, "motion_audits") == set(range(-8000, 16_001)) - eligible


def test_motion_audit_sparse_pages_keep_delete_batches_and_recheck_links(tmp_path, monkeypatch):
    from survng.app import database_retention

    monkeypatch.setattr(database_retention, "SCAN_ROWS", 12)
    monkeypatch.setattr(database_retention, "BATCH_ROWS", 4)
    store = EventStore(tmp_path)
    linked = store.add_event("gate", "motion")["id"]
    created = _iso(NOW - 40 * DAY)
    eligible = set(range(1, 100, 11))
    with store._connect() as conn:
        conn.executemany(
            "insert into motion_audits (id, created_at, related_event_id, camera_id, mode, "
            "sensitivity, score, threshold, reason) values (?, ?, ?, 'gate', 'm', 'normal', 0, 0, 'clear')",
            ((i, created, None if i in eligible else linked) for i in range(1, 100)),
        )

    retention = _retention(store)
    batches = []
    write = retention._write

    def attach_before_write(step, operation, **options):
        before = step["deleted"]
        if not batches:
            with store._connect() as conn:
                conn.execute("update motion_audits set event_id=? where id=1", (linked,))
        held = write(step, operation, **options)
        batches.append(step["deleted"] - before)
        return held

    monkeypatch.setattr(retention, "_write", attach_before_write)
    result = retention.run_once()
    assert result["steps"]["motion_audits"] == {"eligible": 9, "deleted": 8}
    assert batches == [3, 4, 1]
    assert _ids(store, "motion_audits") == (set(range(1, 100)) - eligible) | {1}


def test_status_reports_policy_and_last_run(store: EventStore) -> None:
    retention = _retention(store, dry_run=True)
    assert retention.status()["last_run"] is None

    retention.run_once()
    status = retention.status()

    assert status["dry_run"] is True
    assert status["runs"] == 1
    assert status["policy"]["motion_audit_days"] == 30
    assert status["last_run"]["steps"]["motion_audits"]["eligible"] == 2


def test_stop_interrupts_between_batches(store: EventStore) -> None:
    retention = _retention(store)
    retention._stop.set()

    result = retention.run_once()

    assert result["interrupted"] is True
    assert "pending-old" in _ids(store, "scene_activity_decisions")


@pytest.mark.parametrize(("dry_run", "expected"), ((True, 90.0), (False, 30.0)))
def test_motion_effectiveness_range_follows_audit_retention(dry_run: bool, expected: float) -> None:
    import threading
    from types import SimpleNamespace
    from unittest.mock import Mock

    from survng.app.config import AppConfig
    from survng.app.intelligence_routes import IntelligenceService

    config = AppConfig(database_retention=DatabaseRetentionConfig(dry_run=dry_run))
    events = SimpleNamespace(motion_effectiveness=Mock(return_value={}))
    manager = SimpleNamespace(events=events, config=config)
    service = IntelligenceService(SimpleNamespace(
        manager_lock=threading.RLock(), get_manager=lambda: manager,
    ))

    service.motion_effectiveness(days=90.0)

    events.motion_effectiveness.assert_called_once_with(days=expected)

    service.motion_effectiveness(days=90.0, camera_id="side + '&")
    events.motion_effectiveness.assert_called_with(days=expected, camera_id="side + '&")


def test_reschedule_wakes_the_loop_to_run_after_the_startup_delay(store: EventStore) -> None:
    import threading

    holder = {"config": DatabaseRetentionConfig(dry_run=True, interval_hours=24.0)}
    retention = DatabaseRetention(
        store, lambda: holder["config"], pause_seconds=0, startup_delay_seconds=0.2,
    )
    ran = threading.Event()
    retention.run_once = lambda **_: ran.set()  # type: ignore[method-assign]
    retention.start()
    try:
        assert ran.wait(5.0)  # no completed run on record: catch up
        ran.clear()
        assert not ran.wait(0.5)  # next run is the daily run_at
        later = (datetime.now() + timedelta(hours=12)).strftime("%H:%M")
        holder["config"] = holder["config"].model_copy(update={"run_at": later})
        retention.reschedule()
        assert not ran.wait(0.5)  # only run_at changed: no run at a busy time
        holder["config"] = holder["config"].model_copy(update={"dry_run": False})
        retention.reschedule()
        assert ran.wait(5.0)  # policy change: runs after the short delay
    finally:
        retention.stop()
    assert retention._thread is None


def _run_at(store: EventStore, epoch: float) -> dict:
    """A completed dry run that started at ``epoch``."""
    return DatabaseRetention(
        store, lambda: DatabaseRetentionConfig(dry_run=True), clock=lambda: epoch, pause_seconds=0,
    ).run_once()


def _first_due(store: EventStore, now: float, **config) -> float:
    retention = DatabaseRetention(
        store, lambda: DatabaseRetentionConfig(**config), clock=lambda: now,
        startup_delay_seconds=600.0, tz=timezone.utc,
    )
    return retention._first_due()


def test_restart_after_a_recent_run_waits_for_run_at(store: EventStore) -> None:
    now = datetime(2026, 11, 24, 14, 32, tzinfo=timezone.utc).timestamp()
    _run_at(store, now - 11 * HOUR)  # 03:32 today

    due = _first_due(store, now, run_at="03:00")

    assert due == datetime(2026, 11, 25, 3, 0, tzinfo=timezone.utc).timestamp()


def test_restart_after_a_missed_run_catches_up_after_the_startup_delay(store: EventStore) -> None:
    now = datetime(2026, 11, 24, 14, 32, tzinfo=timezone.utc).timestamp()
    _run_at(store, now - 30 * HOUR)

    assert _first_due(store, now, run_at="03:00") == now + 600.0
    # No record at all (first start with this build) also catches up.
    fresh = EventStore(store.storage_dir / "fresh")
    assert _first_due(fresh, now, run_at="03:00") == now + 600.0


def test_catch_up_never_delays_an_earlier_run_at(store: EventStore) -> None:
    now = datetime(2026, 11, 24, 2, 55, tzinfo=timezone.utc).timestamp()

    due = _first_due(store, now, run_at="03:00")

    assert due == datetime(2026, 11, 24, 3, 0, tzinfo=timezone.utc).timestamp()


def test_only_completed_runs_are_recorded(store: EventStore) -> None:
    retention = _retention(store, dry_run=True)
    retention._stop.set()  # every step raises _Stopped
    assert retention.run_once().get("interrupted") is True
    assert retention._last_completed_run() is None

    _run_at(store, NOW)
    assert retention._last_completed_run() == NOW


def test_daily_run_time_follows_local_clock_changes() -> None:
    from zoneinfo import ZoneInfo

    from survng.app.database_retention import next_daily_run

    zone = ZoneInfo("America/New_York")

    def local(*parts: int) -> float:
        return datetime(*parts, tzinfo=zone).timestamp()

    # 03:00 exists on both change days, so it is exactly 03:00 local.
    assert next_daily_run(local(2026, 3, 7, 12, 0), "03:00", zone) == local(2026, 3, 8, 3, 0)
    assert next_daily_run(local(2026, 11, 1, 0, 0), "03:00", zone) == local(2026, 11, 1, 3, 0)
    # 02:30 is skipped in spring and runs at 03:30 EDT instead.
    spring = next_daily_run(local(2026, 3, 8, 0, 0), "02:30", zone)
    assert datetime.fromtimestamp(spring, zone).strftime("%H:%M %Z") == "03:30 EDT"
    # 01:30 repeats in autumn; after the first one the next run is the next day.
    autumn = next_daily_run(local(2026, 11, 1, 0, 0), "01:30", zone)
    assert datetime.fromtimestamp(autumn, zone).strftime("%H:%M %Z") == "01:30 EDT"
    assert next_daily_run(autumn + 600, "01:30", zone) == local(2026, 11, 2, 1, 30)


@pytest.mark.parametrize("value", ("3:00", "24:00", "03:60", "03:00:00", ""))
def test_run_at_must_be_a_24_hour_time(value: str) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        DatabaseRetentionConfig(run_at=value)
    assert DatabaseRetentionConfig().run_at == "03:00"


@pytest.mark.parametrize("parent", (
    "scene_candidate_jobs", "scene_activity_decisions", "acquired_samples", "acquired_observations",
))
def test_foreign_keys_into_pruned_tables_are_indexed(tmp_path: Path, parent: str) -> None:
    # Each pruned parent row makes SQLite check every child foreign key; an
    # unindexed child column turns each delete into a full scan of that table.
    store = EventStore(tmp_path)
    unindexed = []
    with sqlite3.connect(store.db_path) as db:
        tables = [row[0] for row in db.execute("select name from sqlite_master where type='table'")]
        for table in tables:
            for fk in db.execute(f"pragma foreign_key_list('{table}')").fetchall():
                if fk[2] != parent:
                    continue
                leading = {
                    db.execute(f"pragma index_info('{index[1]}')").fetchone()[2]
                    for index in db.execute(f"pragma index_list('{table}')").fetchall()
                }
                if fk[3] not in leading:
                    unindexed.append(f"{table}.{fk[3]}")
    assert not unindexed, f"unindexed foreign keys into {parent}: {unindexed}"


def test_audit_snapshot_images_are_removed_only_when_nothing_names_them(tmp_path: Path) -> None:
    # Most audits keep their image in the snapshot directory, often shared
    # with an event or incident under another spelling of the same path.
    store = EventStore(tmp_path)
    snapshots = tmp_path / "snapshots" / "gate"
    snapshots.mkdir(parents=True)
    for name in ("orphan.jpg", "event.jpg", "incident.jpg"):
        (snapshots / name).write_bytes(b"jpg")
    store.add_event("gate", "motion", snapshot_path=str(snapshots / "event.jpg"))
    with sqlite3.connect(store.db_path) as db:
        db.execute("create table if not exists incident_observations (snapshot_path text)")
        db.execute(
            "insert into incident_observations values (?)",
            (str(snapshots / "incident.jpg"),),
        )
        for audit_id, name in enumerate(("orphan.jpg", "event.jpg", "incident.jpg"), start=101):
            db.execute(
                "insert into motion_audits (id,event_id,camera_id,snapshot_path,created_at,mode,"
                "sensitivity,score,threshold,reason,object_detected,trigger_count,features_json,"
                "decision_id,related_event_id,category) values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (audit_id, None, "gate", f"snapshots/gate/{name}", _iso(NOW - 40 * DAY), "m",
                 1.0, 0.1, 0.2, "clear", 0, 1, "{}", "", None, "visual_backup"),
            )

    result = _retention(store).run_once()

    assert result["steps"]["motion_audits"]["deleted"] == 3
    assert not (snapshots / "orphan.jpg").exists()
    assert (snapshots / "event.jpg").exists()  # event names it by absolute path
    assert (snapshots / "incident.jpg").exists()  # incident observation names it
    assert result["motion_sample_files_deleted"] == 1
    assert result["motion_sample_files_failed"] == 0
    with sqlite3.connect(store.db_path) as db:
        assert db.execute(
            "select count(*) from media_deletion_work where role = 'motion_audit'"
        ).fetchone()[0] == 0
        assert db.execute(
            "select count(*) from media_deletion_claims where role = 'motion_audit'"
        ).fetchone()[0] == 0


def test_restart_finishes_motion_deletion_work_recorded_before_unlink(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    image = tmp_path / "snapshots" / "gate" / "left.jpg"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"jpg")
    raw = "snapshots/gate/left.jpg"
    with sqlite3.connect(store.db_path) as db:
        db.execute(
            "create table if not exists media_deletion_work ("
            "path text primary key, role text not null, created_at text not null)"
        )
        db.execute(
            "insert into media_deletion_work values (?, 'motion_audit', ?)",
            (raw, _iso(NOW)),
        )
        db.execute(
            "insert into media_deletion_claims (path, role, claimed_at) values (?, 'motion_audit', ?)",
            (raw, _iso(NOW)),
        )
    result = _retention(store).run_once()
    assert not image.exists()
    assert result["motion_sample_files_deleted"] == 1
    with sqlite3.connect(store.db_path) as db:
        assert db.execute("select count(*) from media_deletion_claims where path = ?", (raw,)).fetchone()[0] == 0


def test_sample_kept_when_a_decision_survives_the_reference_snapshot(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    event_id = store.add_event("gate", "motion")["id"]
    with sqlite3.connect(store.db_path) as db:
        db.execute("pragma foreign_keys=off")
        db.execute(
            "insert into acquired_samples values (?,?,?,?,?,?,?,?,?)",
            ("late-sample", "gate", NOW - 40 * DAY, "recorded", "complete", "{}", "", "", NOW - 40 * DAY),
        )
        db.execute(
            "insert into scene_activity_decisions values (?,?,?,?,?,?,?,?,?)",
            ("late-decision", "gate", '["late-sample"]', "unsupported",
             None, "r", "1", "{}", NOW - 40 * DAY),
        )
        db.execute(
            "insert or replace into scene_event_establishment values (?,?)",
            (event_id, "late-decision"),
        )
    retention = _retention(store)
    retention._referenced_decisions = lambda: set()
    retention.run_once()
    assert "late-sample" in _ids(store, "acquired_samples")
    assert "late-decision" in _ids(store, "scene_activity_decisions")


def test_upgrade_indexes_candidate_recheck_in_retention_delete(store, monkeypatch):
    with store._connect() as conn:
        conn.execute("drop index scene_candidate_job_decision")
    store = EventStore(store.storage_dir)
    connect = store._connect
    deletes = []

    def capture(sql):
        if sql.lower().startswith("delete from scene_activity_decisions "):
            deletes.append(sql)

    def traced_connect():
        conn = connect()
        conn.set_trace_callback(capture)
        return conn

    monkeypatch.setattr(store, "_connect", traced_connect)
    _retention(store).run_once()
    assert deletes
    with connect() as conn:
        plan = [row[3] for row in conn.execute("explain query plan " + deletes[0])]
    assert any("SEARCH" in step and "scene_candidate_job_decision" in step for step in plan), plan


def test_candidate_finishes_between_reference_scan_and_decision_delete(store, monkeypatch):
    with store._connect() as conn:
        conn.execute(
            "update scene_candidate_jobs set available_at_epoch=0,deadline_epoch=?,"
            "seed_sample_ids_json=? where id='job-open'",
            (time.time() + HOUR, json.dumps(["seen-40d"])),
        )
        conn.execute("insert into scene_candidate_seeds values (?,?)", ("seen-40d", "job-open"))
    job = store.claim_scene_candidate("gate", lease_owner="worker")
    assert job["id"] == "job-open"
    retention = _retention(store)
    read_references = retention._referenced_decisions

    def finish_after_scan():
        references = read_references()
        assert "unsupported-40d" not in references
        assert store.finish_scene_candidate(
            job["id"], lease_owner="worker", lease_token=job["lease_token"], decision_id="unsupported-40d",
        )
        return references

    monkeypatch.setattr(retention, "_referenced_decisions", finish_after_scan)
    result = retention.run_once()
    with store._connect() as conn:
        linked = conn.execute(
            "select j.state,d.id from scene_candidate_jobs j "
            "join scene_activity_decisions d on d.id=j.decision_id where j.id='job-open'",
        ).fetchone()
        assert linked is not None and tuple(linked) == ("complete", "unsupported-40d")
    assert "pending-old" not in _ids(store, "scene_activity_decisions")
    assert result["steps"]["activity_decisions"]["deleted"] == 1


def _queue_motion_work(store: EventStore, *raws: str) -> None:
    with sqlite3.connect(store.db_path) as db:
        db.execute(
            "create table if not exists media_deletion_work ("
            "path text primary key, role text not null, created_at text not null)"
        )
        for raw in raws:
            db.execute("insert into media_deletion_work values (?, 'motion_audit', ?)", (raw, _iso(NOW)))
            db.execute(
                "insert into media_deletion_claims (path, role, claimed_at) values (?, 'motion_audit', ?)",
                (raw, _iso(NOW)),
            )


def _queued_motion_work(store: EventStore) -> tuple[int, int]:
    with sqlite3.connect(store.db_path) as db:
        return (
            db.execute("select count(*) from media_deletion_work where role = 'motion_audit'").fetchone()[0],
            db.execute("select count(*) from media_deletion_claims where role = 'motion_audit'").fetchone()[0],
        )


def test_reference_checks_cover_a_group_of_queued_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Several owner columns have no index; checking file by file scanned them
    # twice per queued file. Groups share one check before and one after the
    # volume checks, and the group is unlinked before any release transaction
    # so no database work sits between the recheck and an unlink.
    store = EventStore(tmp_path)
    samples = tmp_path / "motion_samples" / "gate"
    samples.mkdir(parents=True)
    raws = []
    for index in range(250):
        (samples / f"{index}.jpg").write_bytes(b"jpg")
        raws.append(f"motion_samples/gate/{index}.jpg")
    _queue_motion_work(store, *raws)
    retention = _retention(store)
    calls: list[str] = []
    lookups: list[int] = []
    lookup, release, unlink = retention._named_image_paths, retention._release_motion_work, Path.unlink

    def counted_lookup(values: set[str]) -> set[str]:
        calls.append("lookup")
        lookups.append(len(values))
        return lookup(values)

    retention._named_image_paths = counted_lookup
    retention._release_motion_work = lambda raw: calls.append("release") or release(raw)
    monkeypatch.setattr(Path, "unlink", lambda self, *a, **k: calls.append("unlink") or unlink(self, *a, **k))

    result = retention.run_once()

    assert result["motion_sample_files_deleted"] == 250
    assert not any(samples.iterdir())
    assert max(lookups) <= 500  # one IN list per owner table
    assert calls == [
        step
        for size in (100, 100, 50)  # three groups, each checked twice
        for step in ["lookup", "lookup", *["unlink"] * size, *["release"] * size]
    ]
    assert _queued_motion_work(store) == (0, 0)


def test_named_file_is_released_without_volume_checks(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    samples = tmp_path / "motion_samples" / "gate"
    samples.mkdir(parents=True)
    (samples / "named.jpg").write_bytes(b"jpg")
    _queue_motion_work(store, "motion_samples/gate/named.jpg")
    with sqlite3.connect(store.db_path) as db:
        db.execute("create table if not exists incident_observations (snapshot_path text)")
        db.execute("insert into incident_observations values (?)", (str(samples / "named.jpg"),))
    retention = _retention(store)
    verdicts: list[Path] = []
    retention._motion_verdict = lambda path: verdicts.append(path) or "present"

    result = retention.run_once()

    assert verdicts == []
    assert (samples / "named.jpg").exists()
    assert result["motion_sample_files_deleted"] == 0
    assert _queued_motion_work(store) == (0, 0)


def test_image_path_owner_lookup_seeks_within_untagged_embeddings(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    with store._connect() as db:
        db.execute("create table semantic_embeddings(observation_id text, image_path text)")
        db.execute(
            "create index idx_semantic_observation on semantic_embeddings(observation_id, image_path)"
        )
        db.executemany(
            "insert into semantic_embeddings values ('', ?)",
            ((f"other-{i}",) for i in range(12_000)),
        )
        db.executemany(
            "insert into semantic_embeddings values (?, ?)",
            (("", "cover"), ("obs", "linked"), (None, "legacy"), ("obs", "linked")),
        )

    steps = 0
    original = store._connect

    def progress():
        nonlocal steps
        steps += 100

    def counted():
        db = original()
        db.set_progress_handler(progress, 100)
        return db

    monkeypatch.setattr(store, "_connect", counted)
    values = {"cover", "linked", "legacy", "orphan"}
    assert _retention(store)._named_image_paths(values) == values - {"orphan"}
    # Scanning the whole observation index takes over 100,000 VM steps.
    assert 0 < steps < 15_000
    with original() as db:
        db.execute("drop index idx_semantic_observation")
        db.execute("alter table semantic_embeddings drop column observation_id")
    assert _retention(store)._named_image_paths(values) == values - {"orphan"}


def test_image_reference_moving_between_owners_survives_the_final_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = EventStore(tmp_path)
    event = store.add_event("gate", "motion")["id"]
    raw = "motion_samples/gate/moving.jpg"
    target = tmp_path / raw
    target.parent.mkdir(parents=True)
    target.write_bytes(b"jpg")
    _queue_motion_work(store, raw)
    with sqlite3.connect(store.db_path) as db:
        assert db.execute("pragma journal_mode").fetchone()[0] == "wal"
        db.execute("create table if not exists incident_observations (snapshot_path text)")
    retention = _retention(store)
    original_verdict = retention._motion_verdict
    original_connect = store._connect
    changes = []

    def adopt(path):
        if not changes:
            with sqlite3.connect(store.db_path) as writer:
                writer.execute("insert into incident_observations values (?)", (raw,))
            changes.append("adopted")
        return original_verdict(path)

    def move(sql):
        if changes != ["adopted"] or "from incident_observations " not in sql.lower():
            return
        # The reader has already visited events. Move the reference in one
        # WAL commit so there is never a point at which the file is unowned.
        with sqlite3.connect(store.db_path) as writer:
            writer.execute("update events set snapshot_path=? where id=?", (raw, event))
            writer.execute("delete from incident_observations where snapshot_path=?", (raw,))
        changes.append("moved")

    def traced():
        db = original_connect()
        db.set_trace_callback(move)
        return db

    monkeypatch.setattr(store, "_connect", traced)
    monkeypatch.setattr(retention, "_motion_verdict", adopt)
    result = retention.run_once()
    assert changes == ["adopted", "moved"]
    with original_connect() as reader:
        assert reader.execute("select snapshot_path from events where id=?", (event,)).fetchone()[0] == raw
    assert target.exists()
    assert result["motion_sample_files_deleted"] == 0
    assert _queued_motion_work(store) == (0, 0)


def test_file_named_during_the_volume_checks_is_kept(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    samples = tmp_path / "motion_samples" / "gate"
    samples.mkdir(parents=True)
    for name in ("adopted.jpg", "orphan.jpg"):
        (samples / name).write_bytes(b"jpg")
    _queue_motion_work(store, "motion_samples/gate/adopted.jpg", "motion_samples/gate/orphan.jpg")
    retention = _retention(store)
    verdict = retention._motion_verdict

    def adopt_then_verdict(path: Path) -> str:
        # EventStore writers honour the deletion claim; this one does not, so
        # only the recheck before unlinking can keep the file.
        if path.name == "adopted.jpg":
            with sqlite3.connect(store.db_path) as db:
                db.execute("create table if not exists incident_observations (snapshot_path text)")
                db.execute("insert into incident_observations values (?)", (str(path),))
        return verdict(path)

    retention._motion_verdict = adopt_then_verdict

    result = retention.run_once()

    assert (samples / "adopted.jpg").exists()
    assert not (samples / "orphan.jpg").exists()
    assert result["motion_sample_files_deleted"] == 1
    assert result["motion_sample_files_failed"] == 0
    assert _queued_motion_work(store) == (0, 0)  # the adopted file's work is released


def test_failed_file_is_counted_and_logged_once_per_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from survng.app import database_retention

    # One audit per batch, so the queue is drained after each of three batches.
    monkeypatch.setattr(database_retention, "BATCH_ROWS", 1)
    store = EventStore(tmp_path)
    outside = tmp_path / "recordings" / "gate" / "kept.jpg"
    outside.parent.mkdir(parents=True)
    outside.write_bytes(b"jpg")
    raw = "recordings/gate/kept.jpg"
    _queue_motion_work(store, raw)
    with sqlite3.connect(store.db_path) as db:
        for audit_id in (201, 202, 203):
            db.execute(
                "insert into motion_audits (id,event_id,camera_id,snapshot_path,created_at,mode,"
                "sensitivity,score,threshold,reason,object_detected,trigger_count,features_json,"
                "decision_id,related_event_id,category) values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (audit_id, None, "gate", "", _iso(NOW - 40 * DAY), "m",
                 1.0, 0.1, 0.2, "clear", 0, 1, "{}", "", None, "visual_backup"),
            )
    retention = _retention(store)

    with caplog.at_level("WARNING", logger="survng.app.database_retention"):
        result = retention.run_once()

    assert result["steps"]["motion_audits"]["deleted"] == 3
    assert result["motion_sample_files_failed"] == 1
    assert result["motion_sample_file_failures"] == {"outside_audit_location": 1}
    warnings = [record.getMessage() for record in caplog.records if record.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "outside_audit_location=1" in warnings[0] and raw in warnings[0]
    assert outside.exists()
    assert _queued_motion_work(store) == (1, 1)  # retried by the next run

    again = retention.run_once()
    assert again["motion_sample_files_failed"] == 1


def test_volume_verdict_failures_are_reported_by_reason(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    samples = tmp_path / "motion_samples" / "gate"
    samples.mkdir(parents=True)
    for name in ("offline.jpg", "unsure.jpg"):
        (samples / name).write_bytes(b"jpg")
    _queue_motion_work(store, "motion_samples/gate/offline.jpg", "motion_samples/gate/unsure.jpg")
    retention = _retention(store)
    retention._motion_verdict = lambda path: "unavailable" if path.name == "offline.jpg" else "unknown"

    result = retention.run_once()

    assert result["motion_sample_file_failures"] == {"volume_unavailable": 1, "volume_unknown": 1}
    assert (samples / "offline.jpg").exists() and (samples / "unsure.jpg").exists()
    assert _queued_motion_work(store) == (2, 2)


def test_file_that_vanishes_before_unlink_needs_a_confirmed_absence(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    samples = tmp_path / "motion_samples" / "gate"
    samples.mkdir(parents=True)
    for name in ("gone.jpg", "unsure.jpg"):
        (samples / name).write_bytes(b"jpg")
    _queue_motion_work(store, "motion_samples/gate/gone.jpg", "motion_samples/gate/unsure.jpg")
    retention = _retention(store)
    seen: dict[str, int] = {}

    def verdict(path: Path) -> str:
        seen[path.name] = seen.get(path.name, 0) + 1
        if seen[path.name] == 2:
            path.unlink()  # removed by something else after the final volume check
        if seen[path.name] <= 2:
            return "present"
        return "confirmed_absent" if path.name == "gone.jpg" else "unknown"

    retention._motion_verdict = verdict

    result = retention.run_once()

    assert seen == {"gone.jpg": 3, "unsure.jpg": 3}
    assert result["motion_sample_files_missing"] == 1
    assert result["motion_sample_files_deleted"] == 0
    assert result["motion_sample_file_failures"] == {"absent_unconfirmed": 1}
    assert _queued_motion_work(store) == (1, 1)  # only the unconfirmed one stays queued


def test_already_missing_file_is_released_once_its_volume_confirms_the_absence(
    tmp_path: Path,
) -> None:
    # Work left queued after its file is gone (a crash between unlink and
    # release, or another remover) is cleared when the volume confirms the
    # absence, and kept while the volume cannot answer.
    store = EventStore(tmp_path)
    (tmp_path / "motion_samples" / "gate").mkdir(parents=True)
    _queue_motion_work(store, "motion_samples/gate/missing.jpg")
    retention = _retention(store)
    verdict = retention._motion_verdict
    retention._motion_verdict = lambda path: "unavailable"

    offline = retention.run_once()

    assert offline["motion_sample_file_failures"] == {"volume_unavailable": 1}
    assert _queued_motion_work(store) == (1, 1)

    retention._motion_verdict = verdict  # the real volume gate
    online = retention.run_once()

    assert online["motion_sample_files_missing"] == 1
    assert online["motion_sample_files_failed"] == 0
    assert _queued_motion_work(store) == (0, 0)


def test_volume_is_checked_again_immediately_before_each_unlink(tmp_path: Path) -> None:
    # A different volume mounted at the same path after the first check must
    # not lose its same-named file. The final check follows the reference
    # recheck, so nothing but other unlinks sits between it and the unlink.
    store = EventStore(tmp_path)
    samples = tmp_path / "motion_samples" / "gate"
    samples.mkdir(parents=True)
    names = ("swapped.jpg", "unsure.jpg", "gone.jpg", "steady.jpg")
    for name in names:
        (samples / name).write_bytes(b"jpg")
    _queue_motion_work(store, *(f"motion_samples/gate/{name}" for name in names))
    retention = _retention(store)
    verdict, lookup = retention._motion_verdict, retention._named_image_paths
    order: list[str] = []
    final = {"swapped.jpg": "unavailable", "unsure.jpg": "unknown", "gone.jpg": "confirmed_absent"}

    def changing_volume(path: Path) -> str:
        order.append(path.name)
        if order.count(path.name) == 2 and path.name in final:
            if path.name == "gone.jpg":
                path.unlink()  # removed elsewhere between the two checks
            return final[path.name]
        return verdict(path)

    def counted_lookup(values: set[str]) -> set[str]:
        order.append("lookup")
        return lookup(values)

    retention._motion_verdict = changing_volume
    retention._named_image_paths = counted_lookup

    result = retention.run_once()

    assert order == ["lookup", *names, "lookup", *names]
    assert (samples / "swapped.jpg").exists() and (samples / "unsure.jpg").exists()
    assert not (samples / "steady.jpg").exists()
    assert result["motion_sample_files_deleted"] == 1
    assert result["motion_sample_files_missing"] == 1  # gone.jpg, released without unlinking
    assert result["motion_sample_file_failures"] == {"volume_unavailable": 1, "volume_unknown": 1}
    assert _queued_motion_work(store) == (2, 2)



def test_sample_batch_reports_recheck_iteration_and_delete_times(store, monkeypatch, caplog):
    from survng.app import main_database
    from survng.app.local_observability import _slow_sites_snapshot
    from survng.app.perf_samples import SlowSiteTable

    table = SlowSiteTable("database transaction", 0.0)
    monkeypatch.setattr(main_database, "SLOW_TRANSACTION_MS", 0.0)
    monkeypatch.setattr(main_database, "SLOW_TRANSACTIONS", table)
    execute = main_database.MainDatabaseConnection.execute

    def delayed_iteration(cursor):
        time.sleep(0.02)
        yield from cursor

    def instrument(conn, sql, *args):
        cursor = execute(conn, sql, *args)
        if sql.startswith("select s.id from acquired_samples s where s.id in"):
            return delayed_iteration(cursor)
        return cursor

    monkeypatch.setattr(main_database.MainDatabaseConnection, "execute", instrument)
    result = _retention(store).run_once()
    assert result["steps"]["acquired_samples"]["deleted"] == 3
    sites = _slow_sites_snapshot(table.snapshot())["sites"]
    sample = next(row for row in sites if row["site"].endswith(" delete_sample_batch"))
    assert sample["last_sample_recheck_ms"] >= 19
    for field in ("delete_measurements_ms", "delete_sample_observations_ms", "delete_samples_ms"):
        assert sample[f"last_{field}"] > 0
    assert "sample_recheck_ms=" in caplog.text


def test_protected_acquisition_pages_skip_later_reference_probes(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    ids = [f"s{i:04d}" for i in range(1001)]
    old = NOW - 40 * DAY
    with store._connect() as conn:
        conn.executemany(
            "insert into acquired_samples values (?, 'retired', ?, 'live_discovery', "
            "'complete', '{}', '', '', 0)", [(key, old) for key in ids],
        )
        conn.executemany(
            "insert into acquired_observations values (?, 'retired', ?, '{}', '', '')",
            [(key, old) for key in ids],
        )
        conn.executemany(
            "insert into acquired_sample_observations values (?, ?)", [(key, key) for key in ids],
        )
        conn.execute(
            "insert into scene_activity_decisions values "
            "('kept', 'retired', ?, 'supported', ?, 'ok', '1', '{}', ?)",
            (json.dumps(ids), old, old),
        )
    kept, protected_work = _measure_dry_run(store, monkeypatch)
    with store._connect() as conn:
        conn.execute("delete from scene_activity_decisions where id='kept'")
        conn.execute("delete from acquired_sample_observations")
    due, unlinked_work = _measure_dry_run(store, monkeypatch)
    for table in ("acquired_samples", "acquired_observations"):
        assert kept["steps"][table]["eligible"] == 0
        assert due["steps"][table]["eligible"] == len(ids)
        # Read at most 1000 rows at once, including fully retained pages.
        assert len(protected_work[table]) == len(unlinked_work[table]) == 3
        # Use the same page, cursor and indexes for both measurements. A
        # protected row should avoid the remaining dependency lookups.
        assert protected_work[table][0] < 0.9 * unlinked_work[table][0]


def test_sample_batches_bound_writer_work_and_recheck_new_links(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    ids = [f"s{i:04d}" for i in range(500)]
    old = NOW - 40 * DAY
    with store._connect() as conn:
        conn.executemany(
            "insert into acquired_samples values (?, 'retired', ?, 'live_discovery', "
            "'complete', '{}', '', '', 0)", [(key, old) for key in ids],
        )
    retention = _retention(store)
    write = retention._write
    sizes = []

    def interleave(step, operation, **options):
        # A new link after the page scan must survive the in-transaction check.
        if not sizes:
            with store._connect() as conn:
                conn.execute("insert into acquired_sample_events values (?, 1)", (ids[-1],))
        before = step["deleted"]
        held = write(step, operation, **options)
        sizes.append(step["deleted"] - before)
        return held

    monkeypatch.setattr(retention, "_write", interleave)
    result = retention.run_once()
    assert result["steps"]["acquired_samples"] == {"eligible": 500, "deleted": 499}
    assert _ids(store, "acquired_samples") == {ids[-1]}
    assert max(sizes) <= 250


def test_acquisition_cursors_include_retired_cameras_and_preserve_cutoffs(tmp_path):
    store = EventStore(tmp_path)
    samples = [
        ("retired-old", "previous", 31, "recorded", "failed"),
        ("activity-boundary", "previous", 30, "recorded", "complete"),
        ("empty-old", "", 2, "live_discovery", "complete"),
        ("empty-boundary", "", 1, "live_discovery", "complete"),
        ("recent-failed", "another", 2, "live_discovery", "failed"),
        ("recent-recorded", "another", 2, "recorded", "complete"),
    ]
    with store._connect() as conn:
        conn.executemany(
            "insert into acquired_samples values (?, ?, ?, ?, ?, '{}', '', '', 0)",
            [(key, cam, NOW - age * DAY, source, status) for key, cam, age, source, status in samples],
        )
        conn.executemany(
            "insert into acquired_observations values (?, ?, ?, '{}', '', '')",
            [("old", "removed", NOW - 31 * DAY), ("boundary", "previous", NOW - 30 * DAY)],
        )
    _retention(store).run_once()
    assert _ids(store, "acquired_samples") == {
        "activity-boundary", "empty-boundary", "recent-failed", "recent-recorded",
    }
    assert _ids(store, "acquired_observations") == {"boundary"}


def test_deleting_batches_shrink_while_they_hold_the_writer_long_and_grow_back(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    retention = _retention(store)
    holds = iter([0.6, 0.6, 0.3, 0.12, 0.01, 0.2, 0.01, 0.01, 0.01, 0.01, 0.01])
    sizes = []

    def scripted(step, operation, **_options):
        rows = []

        class Recorder:
            def execute(self, _sql, batch):
                rows.extend(batch)
                return type("Cursor", (), {"rowcount": len(batch)})()

        step["deleted"] += operation(Recorder())
        sizes.append(len(rows))
        return next(holds)

    monkeypatch.setattr(retention, "_write", scripted)
    retention._batch_rows["activity_decisions"] = 500
    step = {"eligible": 0, "deleted": 0}
    ids = list(range(2000))
    retention._write_batches("activity_decisions", step, ids, 500,
                             lambda conn, batch: conn.execute("delete", batch).rowcount)
    # Halved after each long hold, doubled back while well under the target,
    # and kept while close to it.
    assert sizes[:7] == [500, 250, 125, 62, 124, 248, 248]
    assert sum(sizes) == len(ids) == step["deleted"]
    # The next run of this stage starts from the size it reached.
    assert retention._batch_rows["activity_decisions"] <= 500


def test_deleting_batches_never_shrink_below_the_floor(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    retention = _retention(store)
    sizes = []

    def slow(step, operation, **_options):
        class Recorder:
            def execute(self, _sql, batch):
                sizes.append(len(batch))
                return type("Cursor", (), {"rowcount": len(batch)})()

        operation(Recorder())
        return 5.0

    monkeypatch.setattr(retention, "_write", slow)
    retention._write_batches("acquired_samples", {"eligible": 0, "deleted": 0}, list(range(2000)), 250,
                             lambda conn, batch: conn.execute("delete", batch).rowcount)
    # Only the last, partial batch may be smaller.
    assert min(sizes[:-1]) == database_retention.MIN_BATCH_ROWS == sizes[-2]
    assert sum(sizes) == 2000


def test_the_job_yields_the_writer_at_least_as_long_as_it_held_it(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    retention = _retention(store)
    retention._pause_seconds = 0.05
    waits = []
    monkeypatch.setattr(retention._stop, "wait", lambda seconds: waits.append(seconds))
    held = retention._write({"eligible": 0, "deleted": 0}, lambda conn: time.sleep(0.2) or 0)
    assert held >= 0.2
    assert waits == [held]
    # A very long hold yields for a bounded time.
    waits.clear()
    long = retention._write({"eligible": 0, "deleted": 0}, lambda conn: time.sleep(0.7) or 0)
    assert long >= 0.7 and waits == [database_retention.MAX_YIELD_SECONDS]
    # A quick batch still pauses for the configured minimum.
    waits.clear()
    quick = retention._write({"eligible": 0, "deleted": 0}, lambda conn: 0)
    assert quick < 0.05 and waits == [0.05]


def test_unlinked_rows_delete_in_small_first_batches_without_a_disk_sync(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    with store._connect() as conn:
        conn.executemany(
            "insert into scene_activity_decisions values(?,'gate','[]','unsupported',null,'r','1','{}',?)",
            [(f"d{index}", NOW - 90 * DAY) for index in range(120)],
        )
    retention = _retention(store)
    batches = []
    commit = store._connect().__class__.__exit__

    def record(conn, *error):
        if conn.in_transaction:
            batches.append((conn.execute("pragma synchronous").fetchone()[0], conn.total_changes))
        return commit(conn, *error)

    monkeypatch.setattr(MainDatabaseConnection, "__exit__", record)
    step = {"eligible": 0, "deleted": 0}
    retention._activity_decisions(step, {"empty": NOW, "activity": NOW}, set(), False)
    assert step["deleted"] == 120
    assert batches[0] == (1, database_retention.FIRST_BATCH_ROWS)
    assert {synchronous for synchronous, _changes in batches} == {1}

    batches.clear()
    # A transaction that decides whether a file goes keeps its disk sync.
    retention._write(step, lambda conn: conn.execute(
        "insert into media_deletion_claims values('snapshots/a.jpg','snapshot','now')").rowcount)
    assert batches == [(2, 1)]


def test_retention_waits_for_checkpoint_without_either_lock_and_stop_interrupts(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    requested, done = threading.Event(), threading.Event()

    def request():
        requested.set()
        return done

    monkeypatch.setattr(database_retention, "CHECKPOINT_CHANGES", 4)
    monkeypatch.setattr(database_retention, "FIRST_BATCH_ROWS", 1)
    monkeypatch.setattr(database_retention, "SAMPLE_BATCH_ROWS", 1)
    monkeypatch.setattr(database_retention, "CHECKPOINT_WAIT_SECONDS", 10)
    with store._connect() as conn:
        for i in range(3):
            conn.execute("insert into acquired_samples values (?,'gate',1,'live_discovery','complete','{}','','',1)", (i,))
            conn.execute("insert into scene_activity_measurements values (?,?,'{}',1)", (i, i))
    retention = DatabaseRetention(store, DatabaseRetentionConfig, pause_seconds=0, request_checkpoint=request)
    with ThreadPoolExecutor(1) as pool:
        run = pool.submit(retention.run_once, dry_run=False)
        try:
            assert requested.wait(5)
            current = retention.status()["current_checkpoint_timing"]
            assert current["stages"]["acquired_samples"]["batches"] == 2
            assert store._lock.acquire(False)
            try:
                assert store._database_write_lock.acquire(False)
                try:
                    with store._connect() as conn:
                        conn.execute("begin immediate")
                        # Two committed batches, including each sample's measurement.
                        assert conn.execute("select count(*) from acquired_samples").fetchone()[0] == 1
                finally:
                    store._database_write_lock.release()
            finally:
                store._lock.release()
            retention.stop()
            result = run.result(timeout=2)
            assert result["interrupted"]
            assert result["steps"]["acquired_samples"]["deleted"] == 2
            metrics = result["checkpoint_timing"]
            assert metrics["requests"] == metrics["interrupted_waits"] == 1
            assert metrics["wait_timeouts"] == 0
            assert retention.status()["current_checkpoint_timing"] is None
        finally:
            done.set()


def test_retention_retries_declined_request_and_bounds_stalled_checkpoint(tmp_path, monkeypatch):
    from survng.app.local_observability import _database_retention_snapshot

    store = EventStore(tmp_path)
    done = threading.Event()
    requests = []

    def request():
        requests.append(True)
        if len(requests) == 1:
            return None
        timing.start_pass()
        return done

    monkeypatch.setattr(database_retention, "CHECKPOINT_CHANGES", 2)
    monkeypatch.setattr(database_retention, "BATCH_ROWS", 1)
    monkeypatch.setattr(database_retention, "CHECKPOINT_WAIT_SECONDS", 0.05)
    with store._connect() as conn:
        conn.executemany(
            "insert into scene_activity_decisions values (?,'gate','[]','unsupported',null,'r','1','{}',1)",
            [('a',), ('b',), ('c',)],
        )
    timing = database_retention.DatabaseRetentionTiming()
    retention = DatabaseRetention(
        store, DatabaseRetentionConfig, pause_seconds=0, request_checkpoint=request, checkpoint_timing=timing,
    )
    with ThreadPoolExecutor(1) as pool:
        run = pool.submit(retention.run_once, dry_run=False)
        try:
            result = run.result(timeout=5)
            assert result["steps"]["activity_decisions"]["deleted"] == 3
            assert len(requests) == 2
            metrics = result["checkpoint_timing"]
            assert metrics["requests"] == 2 and metrics["declined"] == 1
            assert metrics["wait_timeouts"] == 1 and metrics["max_wait_ms"] >= 45
            assert metrics["last_timeout_at_epoch_seconds"] > 0
            assert metrics["stages"]["activity_decisions"]["batches"] == 3
            assert retention.status()["late_checkpoint"] is None
            timing.end_pass(done, (300, 275))
            timing.start_pass()
            timing.end_pass(None, (300, 300))
            observed = _database_retention_snapshot(retention)
            assert observed["late_checkpoint"]["backlog_frames"] == 25
            assert observed["last_run"]["checkpoint_timing"]["passes"] == 0
            retention.run_once(dry_run=True)
            assert retention.status()["late_checkpoint"] is None
        finally:
            done.set()


def test_retention_keeps_peak_commit_with_checkpoint_context(store, monkeypatch):
    from survng.app.local_observability import _database_retention_snapshot
    from survng.app.main_database import MainDatabaseCheckpointer

    worker = MainDatabaseCheckpointer(store.db_path, interval=60)
    retention = DatabaseRetention(
        store, DatabaseRetentionConfig, pause_seconds=0, clock=lambda: NOW,
        request_checkpoint=worker.request_checkpoint, checkpoint_timing=worker.retention_timing,
    )
    monkeypatch.setattr(database_retention, "CHECKPOINT_CHANGES", 1)
    worker.start()
    try:
        deadline = time.monotonic() + 5
        while worker.request_checkpoint() is None:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        result = retention.run_once(dry_run=False)
        metrics = result["checkpoint_timing"]
        assert metrics["requested_passes"] >= 1
        assert metrics["failed_passes"] == metrics["wait_timeouts"] == 0
        assert metrics["slowest_pass"]["duration_ms"] > 0
        assert metrics["max_backlog_frames"] == 0
        peak = metrics["stages"]["acquired_samples"]["peak_commit"]
        assert peak["commit_ms"] > 0 and peak["changes"] > 0
        assert peak["writer_hold_ms"] >= peak["commit_ms"]
        assert peak["last_pass"]["requested"] == 1
        assert peak["next_pass"]["logged_frames"] > 0
        assert peak["next_pass"]["backlog_frames"] == 0
        snapshot = _database_retention_snapshot(retention)["last_run"]["checkpoint_timing"]
        assert snapshot["stages"]["acquired_samples"]["peak_commit"] == peak
        empty = retention.run_once(dry_run=True)["checkpoint_timing"]
        assert empty["requests"] == 0 and not empty["stages"]
        assert metrics["requests"] > 0
    finally:
        worker.stop()


def test_checkpoint_context_preserves_matching_samples_and_unknown_backlog():
    timing = database_retention.DatabaseRetentionTiming()
    timing.start_run()
    timing.start_pass()
    timing.end_pass(None, (-1, -1))
    assert timing.snapshot()["max_backlog_frames"] is None
    timing.start_pass()
    timing.batch("activity_decisions", 30, 300, 1500, 1600, 80, 1000)
    timing.end_pass(threading.Event(), (5000, 2800))
    timing.batch("activity_decisions", 60, 360, 10, 2000, 1850, 1000)
    timing.start_pass()
    timing.end_pass(threading.Event(), (5200, 5200))
    result = timing.snapshot(finish=True)
    assert result["unknown_passes"] == 1 and result["incomplete_passes"] == 1
    assert result["max_backlog_frames"] == 2200
    stage = result["stages"]["activity_decisions"]
    assert stage["slow_holds"] == 2 and stage["max_hold_ms"] == 2000
    peak = stage["peak_commit"]
    assert peak["changes_since_request"] == 300 and peak["commit_ms"] == 1500
    assert peak["worker_active"] == 1 and peak["last_pass"]["backlog_frames"] is None
    assert peak["next_pass"]["backlog_frames"] == 2200
