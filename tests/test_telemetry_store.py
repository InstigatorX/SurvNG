import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from survng.app.schema_migrations import SchemaMigrationError
from survng.app.telemetry_contract import TelemetryRetentionPolicy
from survng.app.telemetry_store import (
    CameraTelemetryBucket,
    SystemTelemetryBucket,
    TelemetryStore,
)


def test_store_persists_typed_system_and_camera_buckets(tmp_path) -> None:
    store = TelemetryStore(tmp_path)
    sampled_at = datetime(2026, 8, 15, 12, 0, tzinfo=timezone.utc)

    store.write_buckets(
        SystemTelemetryBucket(
            sampled_at=sampled_at,
            cpu_load_percent=12.5,
            application_rss_bytes=1234,
        ),
        [
            CameraTelemetryBucket(
                sampled_at=sampled_at,
                camera_id="gate",
                available=1.0,
                live_fps=9.8,
                ema_frames_sampled=120,
            )
        ],
    )

    assert store.system_history(
        since=sampled_at - timedelta(minutes=1), resolution_minutes=1
    )[0]["application_rss_bytes"] == 1234
    camera = store.camera_history(
        since=sampled_at - timedelta(minutes=1),
        resolution_minutes=1,
        camera_id="gate",
    )[0]
    assert camera["live_fps"] == 9.8
    assert camera["ema_frames_sampled"] == 120


def test_store_upgrades_pre_expected_camera_schema(tmp_path) -> None:
    path = tmp_path / "telemetry.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute("create table telemetry_metadata(key text primary key,value text not null)")
        conn.execute(
            "create table camera_metric_buckets("
            "sampled_at text not null,camera_id text not null,resolution_minutes integer not null,"
            "available real not null default 0,live_fps real not null default 0,main_fps real not null default 0,"
            "capture_interruptions integer not null default 0,ema_frames_sampled integer not null default 0,"
            "ema_frames_superseded integer not null default 0,ema_credible_episodes integer not null default 0,"
            "object_checks_admitted integer not null default 0,object_checks_completed integer not null default 0,"
            "object_check_failures integer not null default 0,tracking_requested integer not null default 0,"
            "tracking_completed integer not null default 0,tracking_delayed integer not null default 0,"
            "tracking_skipped integer not null default 0,incidents_created integer not null default 0,"
            "primary key(resolution_minutes,camera_id,sampled_at)) without rowid"
        )

    TelemetryStore(tmp_path)

    with sqlite3.connect(path) as conn:
        columns = {row[1] for row in conn.execute("pragma table_info(camera_metric_buckets)")}
    assert "expected" in columns
    assert "tracking_completed" not in columns
    assert "incidents_created" not in columns


def _legacy_buckets(conn, version):
    conn.execute("create table telemetry_metadata(key text primary key, value text not null)")
    conn.execute("insert into telemetry_metadata values('schema_version', ?)", (str(version),))
    conn.execute("insert into telemetry_metadata values('marker', 'original')")
    conn.execute(
        "create table system_metric_buckets("
        "sampled_at text not null, resolution_minutes integer not null,"
        "cpu_load_percent real, memory_used_percent real,"
        "application_rss_bytes integer, worker_rss_bytes integer,"
        "inference_ms real, detector_requests integer, detector_failures integer,"
        "primary key(resolution_minutes,sampled_at)) without rowid"
    )
    conn.execute("insert into system_metric_buckets(sampled_at,resolution_minutes,cpu_load_percent) "
                 "values('sample',1,12.5)")
    if version < 3:
        conn.execute("create table camera_metric_buckets(sampled_at text, camera_id text, "
                     "resolution_minutes integer, available real, "
                     "primary key(resolution_minutes,camera_id,sampled_at)) without rowid")
        conn.execute("insert into camera_metric_buckets values('sample','test',1,0.5)")


@pytest.mark.parametrize("name", ["system_metric_buckets_v3", "Camera_Metric_Buckets_V3"])
def test_pre_v3_bucket_migration_rejects_unrelated_scratch_table_before_bootstrap(tmp_path, name):
    path = tmp_path / "telemetry.sqlite3"
    with closing(sqlite3.connect(path)) as conn, conn:
        _legacy_buckets(conn, 2)
        conn.execute(f"create table {name}(unrelated text)")
        conn.execute(f"insert into {name} values('preserve')")
        before = list(conn.iterdump())
        mode = conn.execute("pragma journal_mode").fetchone()
    with pytest.raises(SchemaMigrationError, match="bucket"):
        TelemetryStore(tmp_path)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("pragma journal_mode").fetchone() == mode
        assert conn.execute("pragma user_version").fetchone() == (0,)
        assert list(conn.iterdump()) == before


_ABANDONED_SCRATCH = {
    "system_metric_buckets_v3": (
        "sampled_at text not null, resolution_minutes integer not null, cpu_load_percent real, "
        "primary key(resolution_minutes,sampled_at)) without rowid"
    ),
    "camera_metric_buckets_v3": (
        "sampled_at text not null, camera_id text not null, resolution_minutes integer not null, "
        "available real, primary key(resolution_minutes,camera_id,sampled_at)) without rowid"
    ),
}


@pytest.mark.parametrize("name", _ABANDONED_SCRATCH)
def test_pre_v3_bucket_migration_discards_empty_scratch_left_by_interrupted_upgrade(tmp_path, name):
    path = tmp_path / "telemetry.sqlite3"
    with closing(sqlite3.connect(path)) as conn, conn:
        _legacy_buckets(conn, 2)
        # An older build created this in autocommit, then stopped before the copy committed.
        conn.execute(f"create table {name}({_ABANDONED_SCRATCH[name]}")

    TelemetryStore(tmp_path)

    with closing(sqlite3.connect(path)) as conn:
        tables = {row[0] for row in conn.execute("select name from sqlite_schema where type='table'")}
        assert not tables & set(_ABANDONED_SCRATCH)
        assert conn.execute(
            "select sampled_at, cpu_load_percent from system_metric_buckets"
        ).fetchall() == [("sample", 12.5)]
        assert conn.execute(
            "select sampled_at, camera_id, available from camera_metric_buckets"
        ).fetchall() == [("sample", "test", 0.5)]
        assert conn.execute(
            "select value from telemetry_metadata where key='marker'"
        ).fetchone() == ("original",)


@pytest.mark.parametrize("claim", [
    "insert into camera_metric_buckets_v3 values('sample','test',1,0.5)",
    "create index scratch_time on camera_metric_buckets_v3(sampled_at)",
    "create trigger scratch_audit after insert on camera_metric_buckets_v3 begin select 1; end",
    "create view system_metric_buckets_v3 as select 1 as sampled_at",
    "create table system_metric_buckets_v3(sampled_at text, resolution_minutes integer, "
    "primary key(resolution_minutes,sampled_at))",
    "create table system_metric_buckets_v3(sampled_at text primary key) without rowid",
    "create view scratch_report as select sampled_at from camera_metric_buckets_v3",
    "create view scratch_report as select sampled_at from CAMERA_METRIC_BUCKETS_V3",
    'create view scratch_report as select sampled_at from main."camera_metric_buckets_v3"',
    "create view scratch_report as select sampled_at from 'camera_metric_buckets_v3'",
    "create view scratch_report as select sampled_at from `camera_metric_buckets_v3`",
    "create view scratch_report as select sampled_at from [camera_metric_buckets_v3]",
    "create view scratch_report as select sampled_at -- 'ignored\n from camera_metric_buckets_v3",
    "create table system_metric_buckets_v3(sampled_at text not null, resolution_minutes integer not null, "
    "primary key(sampled_at,resolution_minutes)) without rowid",
    "create trigger scratch_copy after insert on telemetry_metadata begin "
    "insert into camera_metric_buckets_v3 values('sample','test',1,0.5); end",
    f"create table System_Metric_Buckets_V3({_ABANDONED_SCRATCH['system_metric_buckets_v3']}",
    "create table scratch_child(sampled_at text, camera_id text, resolution_minutes integer, foreign key"
    "(resolution_minutes,camera_id,sampled_at) references camera_metric_buckets_v3"
    "(resolution_minutes,camera_id,sampled_at))",
])
def test_pre_v3_bucket_migration_preserves_scratch_name_it_cannot_prove_abandoned(tmp_path, claim):
    path = tmp_path / "telemetry.sqlite3"
    with closing(sqlite3.connect(path)) as conn, conn:
        _legacy_buckets(conn, 2)
        conn.execute(f"create table camera_metric_buckets_v3({_ABANDONED_SCRATCH['camera_metric_buckets_v3']}")
        conn.execute(claim)
        before = list(conn.iterdump())
    with pytest.raises(SchemaMigrationError, match="bucket"):
        TelemetryStore(tmp_path)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("pragma user_version").fetchone() == (0,)
        assert list(conn.iterdump()) == before


@pytest.mark.parametrize("name, unrelated", [
    ("system_metric_buckets_v3_saved", "create table system_metric_buckets_v3_saved(unrelated text)"),
    ("camera_metric_buckets_v3x", "create index camera_metric_buckets_v3x on telemetry_metadata(value)"),
    ("notes", "create table notes(body text default 'see xcamera_metric_buckets_v3')"),
    ("notes", "create table notes(body text default 'see camera_metric_buckets_v3')"),
    ("notes", "create table notes(body text /* was system_metric_buckets_v3 */)"),
    ("notes", "create table notes(body text) -- was system_metric_buckets_v3"),
    ("notes", "create table notes(body text) /* was system_metric_buckets_v3"),
    ("system_metric_buckets_v3$x", "create table system_metric_buckets_v3$x(unrelated text)"),
    ("\u00e9camera_metric_buckets_v3", "create table \u00e9camera_metric_buckets_v3(unrelated text)"),
    ("camera_metric_buckets_v3-old", 'create table "camera_metric_buckets_v3-old"(unrelated text)'),
    ("system_metric_buckets_v3.bak", "create table [system_metric_buckets_v3.bak](unrelated text)"),
])
def test_pre_v3_bucket_migration_ignores_names_that_only_contain_a_scratch_name(tmp_path, name, unrelated):
    path = tmp_path / "telemetry.sqlite3"
    with closing(sqlite3.connect(path)) as conn, conn:
        _legacy_buckets(conn, 2)
        conn.execute(unrelated)
    TelemetryStore(tmp_path)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("select count(*) from sqlite_schema where name=?", (name,)).fetchone() == (1,)
        assert conn.execute("select cpu_load_percent from system_metric_buckets").fetchall() == [(12.5,)]
        assert conn.execute("pragma table_info(camera_metric_buckets)").fetchall()


def test_bucket_scratch_is_checked_again_under_the_writer(tmp_path, monkeypatch):
    from survng.app import telemetry_store

    path = tmp_path / "telemetry.sqlite3"
    with closing(sqlite3.connect(path)) as conn, conn:
        _legacy_buckets(conn, 2)
        conn.execute(f"create table camera_metric_buckets_v3({_ABANDONED_SCRATCH['camera_metric_buckets_v3']}")
    preflight = telemetry_store.preflight_schema

    def claimed_after_preflight(conn, database):
        result = preflight(conn, database)
        with closing(sqlite3.connect(path)) as other, other:
            other.execute("insert into camera_metric_buckets_v3 values('sample','test',1,0.5)")
            claimed_after_preflight.dump = list(other.iterdump())
        return result

    monkeypatch.setattr(telemetry_store, "preflight_schema", claimed_after_preflight)
    with pytest.raises(SchemaMigrationError, match="bucket"):
        TelemetryStore(tmp_path)
    with closing(sqlite3.connect(path)) as conn:
        assert list(conn.iterdump()) == claimed_after_preflight.dump


@pytest.mark.parametrize("version", [2, 3])
def test_interrupted_bucket_upgrade_rolls_back_bootstrap_and_preserves_rows(tmp_path, version):
    path = tmp_path / "telemetry.sqlite3"
    with closing(sqlite3.connect(path)) as conn, conn:
        _legacy_buckets(conn, version)
        conn.execute("create trigger interrupt before insert on telemetry_metadata "
                     "when new.key='schema_version' begin select raise(abort,'interrupted'); end")
        before = list(conn.iterdump())
    with pytest.raises(sqlite3.DatabaseError, match="interrupted"):
        TelemetryStore(tmp_path)
    with closing(sqlite3.connect(path)) as conn, conn:
        assert list(conn.iterdump()) == before
        assert conn.execute("pragma user_version").fetchone() == (0,)
        conn.execute("drop trigger interrupt")
    for _ in range(2):
        TelemetryStore(tmp_path)
        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute("pragma user_version").fetchone() == (2,)
            assert dict(conn.execute("select * from telemetry_metadata")) == {
                "marker": "original", "schema_version": "4",
            }
            assert conn.execute("select cpu_load_percent,detection_fps from system_metric_buckets").fetchall() == [
                (12.5, None),
            ]
            if version < 3:
                assert conn.execute("select expected,available from camera_metric_buckets").fetchall() == [(1, 0.5)]


def test_v3_system_buckets_gain_detection_fps_without_rewriting_rows(tmp_path) -> None:
    path = tmp_path / "telemetry.sqlite3"
    sampled_at = "2026-09-30T14:00:00+00:00"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "create table telemetry_metadata(key text primary key, value text not null)"
        )
        conn.execute(
            "insert into telemetry_metadata(key, value) values ('schema_version', '3')"
        )
        conn.execute(
            "create table system_metric_buckets("
            "sampled_at text not null, resolution_minutes integer not null,"
            "cpu_load_percent real, memory_used_percent real,"
            "application_rss_bytes integer, worker_rss_bytes integer,"
            "inference_ms real, detector_requests integer, detector_failures integer,"
            "primary key(resolution_minutes, sampled_at)) without rowid"
        )
        conn.execute(
            "insert into system_metric_buckets("
            "sampled_at, resolution_minutes, cpu_load_percent, inference_ms) "
            "values (?, 1, 12.5, 70.0)",
            (sampled_at,),
        )
        conn.execute(
            "create table camera_metric_buckets("
            "sampled_at text not null, camera_id text not null,"
            "resolution_minutes integer not null, expected real not null default 0,"
            "available real not null default 0, live_fps real not null default 0,"
            "main_fps real not null default 0, capture_interruptions integer not null default 0,"
            "ema_frames_sampled integer not null default 0,"
            "ema_frames_superseded integer not null default 0,"
            "ema_credible_episodes integer not null default 0,"
            "object_checks_admitted integer not null default 0,"
            "object_checks_completed integer not null default 0,"
            "object_check_failures integer not null default 0,"
            "tracking_requested integer not null default 0,"
            "tracking_delayed integer not null default 0,"
            "tracking_skipped integer not null default 0,"
            "primary key(resolution_minutes, camera_id, sampled_at)) without rowid"
        )

    store = TelemetryStore(tmp_path)
    store.write_buckets(
        SystemTelemetryBucket(
            sampled_at=datetime(2026, 9, 30, 14, 1, tzinfo=timezone.utc),
            detection_fps=1.5,
        ),
        [],
    )

    with sqlite3.connect(path) as conn:
        version = conn.execute(
            "select value from telemetry_metadata where key = 'schema_version'"
        ).fetchone()[0]
        columns = [row[1] for row in conn.execute("pragma table_info(system_metric_buckets)")]
        preserved = conn.execute(
            "select cpu_load_percent, inference_ms, detection_fps "
            "from system_metric_buckets where sampled_at = ?",
            (sampled_at,),
        ).fetchone()
        camera_columns = {
            row[1] for row in conn.execute("pragma table_info(camera_metric_buckets)")
        }

    assert version == "4"
    assert "detection_fps" in columns
    assert "detection_fps" not in camera_columns
    assert preserved == (12.5, 70.0, None)
    written = store.system_history(
        since=datetime(2026, 9, 30, 14, 1, tzinfo=timezone.utc),
        resolution_minutes=1,
    )[0]
    assert written["detection_fps"] == 1.5


def test_lifecycle_events_are_durable_bounded_and_validated(tmp_path) -> None:
    store = TelemetryStore(tmp_path)
    now = datetime(2026, 8, 15, 12, 0, tzinfo=timezone.utc)
    store.record_lifecycle_event(
        "stale", "startup_started", occurred_at=now - timedelta(days=31)
    )
    store.record_lifecycle_event(
        "current", "startup_started", occurred_at=now - timedelta(minutes=1)
    )
    store.record_lifecycle_event(
        "current", "startup_ready", occurred_at=now, details={"cameras": 13}
    )

    events = TelemetryStore(tmp_path).lifecycle_events(hours=1, now=now)
    assert [event["kind"] for event in events] == ["startup_started", "startup_ready"]
    assert events[-1]["details"] == {"cameras": 13}

    with pytest.raises(ValueError, match="unsupported lifecycle event"):
        store.record_lifecycle_event("current", "restarting")


def test_store_is_independent_and_retention_is_resolution_aware(tmp_path) -> None:
    policy = TelemetryRetentionPolicy(raw_days=2, quarter_hour_days=30, hourly_days=365)
    store = TelemetryStore(tmp_path, retention=policy)
    now = datetime(2026, 8, 15, 12, 0, tzinfo=timezone.utc)
    old = now - timedelta(days=3)

    for resolution in (1, 15, 60):
        store.write_buckets(
            SystemTelemetryBucket(sampled_at=old, resolution_minutes=resolution),
            [CameraTelemetryBucket(sampled_at=old, camera_id="gate", resolution_minutes=resolution)],
        )
    store.enforce_retention(now=now)

    assert not store.system_history(
        since=now - timedelta(days=10), resolution_minutes=1
    )
    assert store.system_history(
        since=now - timedelta(days=10), resolution_minutes=15
    )
    assert store.system_history(
        since=now - timedelta(days=10), resolution_minutes=60
    )
    assert store.path.name == "telemetry.sqlite3"


def test_operational_event_details_are_compact_and_database_is_measurable(tmp_path) -> None:
    store = TelemetryStore(tmp_path)
    store.record_operational_event(
        occurred_at=datetime.now(timezone.utc),
        kind="camera_unavailable",
        scope="camera",
        camera_id="gate",
        summary="Gate stream unavailable",
        details={"attempt": 2},
    )

    assert store.database_bytes() > 0


def test_rollups_average_gauges_and_sum_interval_counters(tmp_path) -> None:
    store = TelemetryStore(tmp_path)
    start = datetime(2026, 8, 15, 12, 0, tzinfo=timezone.utc)
    for minute, fps, interruptions in ((0, 10.0, 1), (1, 20.0, 2)):
        sampled_at = start + timedelta(minutes=minute)
        store.write_buckets(
            SystemTelemetryBucket(sampled_at=sampled_at, cpu_load_percent=fps),
            [
                CameraTelemetryBucket(
                    sampled_at=sampled_at,
                    camera_id="gate",
                    available=1.0,
                    live_fps=fps,
                    capture_interruptions=interruptions,
                )
            ],
        )
    store.refresh_rollups(sampled_at=start + timedelta(minutes=1))

    system = store.system_history(since=start, resolution_minutes=15)[0]
    camera = store.camera_history(
        since=start, resolution_minutes=15, camera_id="gate"
    )[0]
    assert system["cpu_load_percent"] == 15.0
    assert camera["live_fps"] == 15.0
    assert camera["capture_interruptions"] == 3


def test_operational_history_combines_camera_and_system_metrics(tmp_path) -> None:
    store = TelemetryStore(tmp_path)
    sampled_at = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    store.write_buckets(
        SystemTelemetryBucket(
            sampled_at=sampled_at,
            cpu_load_percent=25.0,
            inference_ms=18.0,
            detector_requests=4,
            detector_failures=1,
        ),
        [
            CameraTelemetryBucket(
                sampled_at=sampled_at,
                camera_id="gate",
                available=1.0,
                ema_frames_sampled=98,
                ema_frames_superseded=2,
                ema_credible_episodes=2,
                object_checks_admitted=1,
                object_checks_completed=1,
                tracking_requested=2,
                tracking_delayed=1,
            )
        ],
    )

    row = store.operational_history(
        hours=2, bucket_minutes=1, camera_id="gate", now=sampled_at
    )[0]
    assert row["camera_availability_percent"] == 100.0
    assert row["analysis_coverage_percent"] == 98.0
    assert row["cpu_load_percent"] == 25.0
    assert row["ema_credible_episodes"] == 2
    assert row["detector_requests"] == 4
    assert row["detector_failures"] == 1
    assert row["tracking_requested"] == 2
    assert row["tracking_delayed"] == 1
    assert store.sample_times(hours=2, now=sampled_at) == [sampled_at.isoformat()]


def test_disabled_camera_is_not_counted_as_available_or_expected(tmp_path) -> None:
    store = TelemetryStore(tmp_path)
    sampled_at = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    store.write_buckets(
        SystemTelemetryBucket(sampled_at=sampled_at),
        [
            CameraTelemetryBucket(
                sampled_at=sampled_at,
                camera_id="gate",
                expected=1.0,
                available=1.0,
            ),
            CameraTelemetryBucket(
                sampled_at=sampled_at,
                camera_id="foyer",
                expected=0.0,
                available=1.0,
            ),
        ],
    )

    global_row = store.operational_history(
        hours=1, bucket_minutes=1, now=sampled_at
    )[0]
    disabled_row = store.operational_history(
        hours=1, bucket_minutes=1, camera_id="foyer", now=sampled_at
    )[0]
    assert global_row["expected_cameras"] == 1
    assert global_row["camera_availability_percent"] == 100.0
    assert disabled_row["camera_availability_percent"] is None


def test_rollup_availability_excludes_disabled_intervals(tmp_path) -> None:
    store = TelemetryStore(tmp_path)
    start = datetime(2026, 8, 15, 12, 0, tzinfo=timezone.utc)
    store.write_buckets(
        SystemTelemetryBucket(sampled_at=start),
        [
            CameraTelemetryBucket(
                sampled_at=start,
                camera_id="foyer",
                expected=0.0,
                available=0.0,
            )
        ],
    )
    store.write_buckets(
        SystemTelemetryBucket(sampled_at=start + timedelta(minutes=1)),
        [
            CameraTelemetryBucket(
                sampled_at=start + timedelta(minutes=1),
                camera_id="foyer",
                expected=1.0,
                available=1.0,
            )
        ],
    )
    store.refresh_rollups(sampled_at=start + timedelta(minutes=1))

    row = store.operational_history(
        hours=1,
        bucket_minutes=15,
        camera_id="foyer",
        now=start + timedelta(minutes=2),
    )[0]
    assert row["expected_cameras"] == 0.5
    assert row["camera_availability_percent"] == 100.0


def test_diagnostic_sessions_expire_and_export_bounded_samples(tmp_path) -> None:
    store = TelemetryStore(tmp_path)
    started = datetime(2026, 8, 15, 12, 0, tzinfo=timezone.utc)
    session = store.create_diagnostic_session(
        scope="camera", camera_id="gate", duration_seconds=900, started_at=started
    )
    store.write_diagnostic_samples(
        [session["id"]], sampled_at=started, payload={"cameras": {"gate": {"fps": 10}}}
    )

    exported = store.diagnostic_export(session["id"])
    assert exported is not None
    assert exported["samples"][0]["payload"]["cameras"]["gate"]["fps"] == 10
    assert store.diagnostic_sessions(active_only=True, now=started)

    store.enforce_retention(now=started + timedelta(days=8))
    assert store.diagnostic_export(session["id"]) is None


def test_diagnostic_stream_is_valid_and_stopped_session_rejects_late_sample(
    tmp_path,
) -> None:
    store = TelemetryStore(tmp_path)
    started = datetime(2026, 8, 15, 12, 0, tzinfo=timezone.utc)
    session = store.create_diagnostic_session(
        scope="system", duration_seconds=900, started_at=started
    )
    assert store.write_diagnostic_samples(
        [session["id"]], sampled_at=started, payload={"value": 1}
    ) == 1
    assert store.stop_diagnostic_session(
        session["id"], stopped_at=started + timedelta(seconds=1)
    )
    assert store.write_diagnostic_samples(
        [session["id"]],
        sampled_at=started + timedelta(seconds=2),
        payload={"value": 2},
    ) == 0

    chunks = store.diagnostic_export_chunks(session["id"])
    assert chunks is not None
    report = json.loads(b"".join(chunks))
    assert [sample["payload"]["value"] for sample in report["samples"]] == [1]


def test_diagnostic_payload_budget_removes_oldest_samples(tmp_path) -> None:
    store = TelemetryStore(
        tmp_path,
        retention=TelemetryRetentionPolicy(diagnostic_budget_bytes=40),
    )
    started = datetime(2026, 8, 15, 12, 0, tzinfo=timezone.utc)
    session = store.create_diagnostic_session(
        scope="system", duration_seconds=900, started_at=started
    )
    for second in range(3):
        store.write_diagnostic_samples(
            [session["id"]],
            sampled_at=started + timedelta(seconds=second),
            payload={"detail": "x" * 30},
        )

    assert store.enforce_diagnostic_budget() > 0
    exported = store.diagnostic_export(session["id"])
    assert exported is not None
    assert sum(len(str(row["payload"])) for row in exported["samples"]) <= 40


@pytest.mark.parametrize("legacy", [False, True])
def test_diagnostic_budget_counts_encoded_bytes_across_prune_batches(tmp_path, monkeypatch, legacy) -> None:
    if legacy:
        monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 42, 0))
    # Imported JSON may contain literal Unicode rather than ASCII escape sequences.
    payload = json.dumps({"label": "東京"}, ensure_ascii=False)
    size = len(payload.encode())
    store = TelemetryStore(tmp_path, retention=TelemetryRetentionPolicy(diagnostic_budget_bytes=size))
    start = datetime(2026, 8, 15, 12, 0, tzinfo=timezone.utc)
    session = store.create_diagnostic_session(scope="system", duration_seconds=1200, started_at=start)
    with store._connect() as conn:
        conn.executemany(
            "insert into diagnostic_samples(session_id,sampled_at,payload_json) values(?,?,?)",
            [(session["id"], (start + timedelta(seconds=i)).isoformat(), payload) for i in range(1001)],
        )

    assert store.enforce_diagnostic_budget() == 1000
    assert store.enforce_diagnostic_budget() == 0
    with store._connect() as conn:
        row = conn.execute("select sampled_at from diagnostic_samples").fetchone()
        assert row[0] == (start + timedelta(seconds=1000)).isoformat()

    store.retention = TelemetryRetentionPolicy(diagnostic_budget_bytes=size - 1)
    assert store.enforce_diagnostic_budget() == 1


def test_operational_events_coalesce_within_window(tmp_path) -> None:
    store = TelemetryStore(tmp_path)
    now = datetime(2026, 8, 15, 12, 0, tzinfo=timezone.utc)
    first = store.record_or_coalesce_operational_event(
        occurred_at=now,
        kind="camera_unavailable",
        scope="camera",
        camera_id="gate",
        summary="Gate unavailable",
    )
    second = store.record_or_coalesce_operational_event(
        occurred_at=now + timedelta(minutes=1),
        kind="camera_unavailable",
        scope="camera",
        camera_id="gate",
        summary="Gate still unavailable",
    )

    assert first["id"] == second["id"]
    assert second == {"id": first["id"], "count": 2, "coalesced": True}
    assert store.operational_event_history(hours=2, now=now + timedelta(minutes=1))[0]["count"] == 2


def test_operational_budget_prunes_fine_grained_history_first(tmp_path) -> None:
    store = TelemetryStore(
        tmp_path,
        retention=TelemetryRetentionPolicy(operational_budget_bytes=3 * 256),
    )
    start = datetime(2026, 8, 15, 12, 0, tzinfo=timezone.utc)
    for minute in range(4):
        sampled_at = start + timedelta(minutes=minute)
        store.write_buckets(
            SystemTelemetryBucket(sampled_at=sampled_at),
            [CameraTelemetryBucket(sampled_at=sampled_at, camera_id="gate")],
        )

    assert store.enforce_operational_budget() > 0
    remaining = len(store.system_history(since=start, resolution_minutes=1)) + len(
        store.camera_history(since=start, resolution_minutes=1)
    )
    assert remaining <= 3


def test_camera_availability_returns_hourly_slots_per_camera(tmp_path) -> None:
    store = TelemetryStore(tmp_path)
    now = datetime(2026, 11, 21, 12, 30, tzinfo=timezone.utc)
    current_hour = now.replace(minute=0)
    previous_hour = current_hour - timedelta(hours=1)
    store.write_bucket_batch(
        [],
        [
            # Gate: fully available last hour, half available this hour.
            CameraTelemetryBucket(sampled_at=previous_hour + timedelta(minutes=5), camera_id="gate", available=1.0),
            CameraTelemetryBucket(sampled_at=current_hour + timedelta(minutes=1), camera_id="gate", available=1.0),
            CameraTelemetryBucket(
                sampled_at=current_hour + timedelta(minutes=2),
                camera_id="gate",
                available=0.0,
                capture_interruptions=3,
            ),
            # Foyer is disabled (not expected): no outage is reported.
            CameraTelemetryBucket(sampled_at=current_hour + timedelta(minutes=1), camera_id="foyer", expected=0.0),
            # Outside the window.
            CameraTelemetryBucket(sampled_at=now - timedelta(hours=5), camera_id="gate", available=0.0),
            # Coarser rollups are ignored so samples are not double counted.
            CameraTelemetryBucket(
                sampled_at=current_hour, camera_id="gate", resolution_minutes=15, available=0.0
            ),
        ],
    )

    result = store.camera_availability(hours=3, now=now)

    assert sorted(result) == ["foyer", "gate"]
    gate = result["gate"]
    assert [slot["started_at"] for slot in gate] == [
        (current_hour - timedelta(hours=2)).isoformat(),
        previous_hour.isoformat(),
        current_hour.isoformat(),
    ]
    assert [slot["availability_percent"] for slot in gate] == [None, 100.0, 50.0]
    assert gate[2]["capture_interruptions"] == 3
    assert [slot["availability_percent"] for slot in result["foyer"]] == [None, None, None]


def test_camera_availability_clamps_the_window(tmp_path) -> None:
    store = TelemetryStore(tmp_path)
    now = datetime(2026, 11, 21, 12, 30, tzinfo=timezone.utc)
    store.write_bucket_batch(
        [], [CameraTelemetryBucket(sampled_at=now, camera_id="gate", available=1.0)]
    )

    assert len(store.camera_availability(hours=0, now=now)["gate"]) == 1
    assert len(store.camera_availability(hours=10_000, now=now)["gate"]) == 168
