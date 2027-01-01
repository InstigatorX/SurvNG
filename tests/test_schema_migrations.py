"""v2.1 adoption, restart, concurrent startup, and downgrade protection."""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from survng.app.ema_route_cache import EmaRouteCandidateCache
from survng.app.events import EventStore
from survng.app.face_capture.store import FaceCaptureStore
from survng.app.media_exports import MediaExportStore
from survng.app.recording_process.index import RecordingIndexMixin
from survng.app.schema_migrations import (
    MIGRATIONS,
    Migration,
    SchemaMigrationError,
    migrate_schema,
    preflight_schema,
)
from survng.app.semantic_search import SemanticIndex
from survng.app.shadow_run.store import ShadowStore
from survng.app.speech.store import SpeechStore
from survng.app.telemetry_store import TelemetryStore
from survng.app.volume_identity import VolumeIdentityStore


def _history(conn):
    return [tuple(row) for row in conn.execute("select * from schema_migrations order by version")]


def _open_stores(tmp_path):
    EventStore(tmp_path)
    MediaExportStore(tmp_path)
    FaceCaptureStore(tmp_path)
    SpeechStore(tmp_path)
    TelemetryStore(tmp_path)
    recordings = RecordingIndexMixin()
    recordings.index_path = tmp_path / "recordings.sqlite3"
    recordings.recordings_dir = tmp_path / "recordings"
    recordings._init_recording_index()
    ema = EmaRouteCandidateCache(tmp_path / "ema.sqlite3")
    ema.start()
    ema.close()
    VolumeIdentityStore(tmp_path / "volume-identity.sqlite3").get(tmp_path)
    ShadowStore(tmp_path)


def test_each_store_adopts_its_database_once(tmp_path):
    def histories():
        result = {}
        for path in tmp_path.glob("*.sqlite3"):
            with closing(sqlite3.connect(path)) as conn:
                rows = _history(conn)
                database = rows[0][1]
                expected = len(MIGRATIONS[database])
                if database == "speech" and not conn.execute(
                    "select 1 from pragma_module_list where name='fts5'"
                ).fetchone():
                    expected = 1
                assert preflight_schema(conn, database) == expected
                assert conn.execute("pragma user_version").fetchone()[0] == len(rows)
                assert conn.execute("pragma quick_check").fetchone()[0] == "ok"
                assert conn.execute("pragma foreign_key_check").fetchall() == []
                result[database] = rows
        return result

    _open_stores(tmp_path)
    before = histories()
    assert set(before) == set(MIGRATIONS)
    _open_stores(tmp_path)
    assert histories() == before


@pytest.mark.parametrize("database,previous,table", [
    ("main", 5, "semantic_cache_blocks"),
    ("recordings", 1, "recording_total_days"),
])
def test_adopt_cache_markers_without_rewriting_history(tmp_path, monkeypatch, database, previous, table):
    with monkeypatch.context() as setup:
        setup.setitem(MIGRATIONS, database, MIGRATIONS[database][:previous])
        store = EventStore(tmp_path)
        owner = RecordingIndexMixin()
        owner.index_path = tmp_path / "recordings.sqlite3"
        owner.recordings_dir = tmp_path / "recordings"
        owner._init_recording_index()
        store.add_event("gate", "motion", recording_path="a.mp4")
    path = store.db_path if database == "main" else owner.index_path
    with closing(sqlite3.connect(path)) as conn:
        if database == "recordings":
            conn.execute("insert into recordings(path,camera_id,source,name,size_bytes,modified_at,"
                         "start_epoch,duration_seconds,end_epoch) values ('a','a','main','a',5,1,0,1,1)")
        conn.commit()
        history = _history(conn)
        assert len(history) == previous
        # Make DDL fail. The version and history must stay at the deployed state.
        conn.execute(f"create table {table}(bogus text)")
        with pytest.raises((sqlite3.OperationalError, SchemaMigrationError)):
            migrate_schema(conn, database)
        assert _history(conn) == history
        assert conn.execute("pragma user_version").fetchone()[0] == previous
        conn.execute(f"drop table {table}")
        key = "day" if database == "recordings" else "block"
        for declaration in ("text primary key", "integer", "integer primary key desc"):
            conn.execute(f"create table {table}({key} {declaration}, revision blob not null)")
            with pytest.raises(SchemaMigrationError, match=table):
                migrate_schema(conn, database)
            assert _history(conn) == history
            assert conn.execute("pragma user_version").fetchone()[0] == previous
            conn.execute(f"drop table {table}")
        migrate_schema(conn, database)
        assert preflight_schema(conn, database) == len(MIGRATIONS[database])
        assert _history(conn)[:previous] == history
        assert conn.execute(f"select count(*) from {table}").fetchone()[0] == 0
        source = "events" if database == "main" else "recordings"
        assert conn.execute(f"select count(*) from {source}").fetchone()[0] == 1
        assert conn.execute("pragma quick_check").fetchone() == ("ok",)


@pytest.mark.parametrize("missing", ["hint_score", "hint_class", "both", "neither"])
def test_adopt_untracked_v21_and_preserve_partial_classifier_data(tmp_path, missing):
    store = EventStore(tmp_path)
    event = store.add_event("gate", "motion")
    with store._connect() as conn:
        conn.execute("drop table schema_migrations")
        conn.execute("pragma user_version=0")
        conn.execute("drop index object_crop_classes_hint")
        conn.execute(
            "insert into object_crop_classes values "
            "('o1',1,'fedex','t','m','p',0,'s','ups',0.75)"
        )
        for column in ("hint_score", "hint_class"):
            if missing in {column, "both"}:
                conn.execute(f"alter table object_crop_classes drop column {column}")

    reopened = EventStore(tmp_path)
    assert reopened.get(event["id"])["camera_id"] == "gate"
    with reopened._connect() as conn:
        rows = _history(conn)
        assert [row[0] for row in rows] == list(range(1, len(MIGRATIONS["main"]) + 1))
        assert tuple(conn.execute(
            "select class_key, hint_class, hint_score from object_crop_classes"
        ).fetchone()) == (
            "fedex", "" if missing in {"hint_class", "both"} else "ups",
            0 if missing in {"hint_score", "both"} else 0.75,
        )
        assert "object_crop_classes_hint" in {row[1] for row in conn.execute("pragma index_list(object_crop_classes)")}
    with EventStore(tmp_path)._connect() as conn:
        assert _history(conn) == rows


def test_failed_step_rolls_back_ddl_data_and_receipt_then_resumes(monkeypatch):
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("create table volume_identity(root text primary key, token text, external integer)")
        conn.execute("insert into volume_identity values('path', 'original', 1)")
        conn.commit()
        original = MIGRATIONS["volume_identity"]
        update = ("alter table volume_identity add column label text", "update volume_identity set label=token")
        monkeypatch.setitem(MIGRATIONS, "volume_identity", original + (
            Migration("copy token", sql=(*update, "insert into missing values(1)")),
        ))
        with pytest.raises(sqlite3.OperationalError, match="missing"):
            migrate_schema(conn, "volume_identity")
        assert not conn.in_transaction
        assert conn.execute("select * from volume_identity").fetchall() == [("path", "original", 1, 0)]
        baseline = _history(conn)
        assert len(baseline) == len(original)
        assert conn.execute("pragma user_version").fetchone()[0] == len(original)
        monkeypatch.setitem(MIGRATIONS, "volume_identity", original + (Migration("copy token", sql=update),))
        migrate_schema(conn, "volume_identity")
        assert _history(conn)[:len(original)] == baseline
        assert preflight_schema(conn, "volume_identity") == len(original) + 1
        assert conn.execute("select label from volume_identity").fetchone()[0] == "original"


def test_invalid_baseline_and_existing_transaction_are_never_stamped():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("create table volume_identity(root text)")
        conn.execute("insert into volume_identity values('keep')")
        with pytest.raises(SchemaMigrationError, match="idle"):
            migrate_schema(conn, "volume_identity")
        assert conn.in_transaction
        conn.commit()
        with pytest.raises(SchemaMigrationError, match="missing"):
            migrate_schema(conn, "volume_identity")
        assert conn.execute("select * from volume_identity").fetchall() == [("keep",)]
        assert conn.execute("pragma user_version").fetchone()[0] == 0
        assert conn.execute("select 1 from sqlite_master where name='schema_migrations'").fetchone() is None


@pytest.mark.parametrize("sql, reason", [
    ("update schema_migrations set checksum='bad'", "checksum"),
    ("update schema_migrations set database_name='face'", "belongs"),
    ("delete from schema_migrations where version=1", "non-contiguous"),
    ("delete from schema_migrations where version=(select max(version) from schema_migrations)", "user_version"),
    ("drop table schema_migrations", "missing"),
    ("pragma user_version=99", "newer"),
    (f"insert into schema_migrations values({len(MIGRATIONS['main']) + 1},'main','new','new','t',0)", "newer"),
])
def test_invalid_history_stops_main_and_projection_writes_before_bootstrap(tmp_path, sql, reason):
    store = EventStore(tmp_path)
    with store._connect() as conn:
        conn.execute("create table face_people(id integer primary key)")  # v2.1 startup normally drops this
        conn.execute(sql)
    with pytest.raises(SchemaMigrationError, match=reason):
        EventStore(tmp_path)
    with pytest.raises(SchemaMigrationError, match=reason):
        SemanticIndex(store.db_path)
    with store._connect() as conn:
        tables = {r[0] for r in conn.execute("select name from sqlite_master where type='table'")}
        assert "face_people" in tables
        assert "semantic_embeddings" not in tables


@pytest.mark.parametrize("factory, name", [(SpeechStore, "speech"), (TelemetryStore, "telemetry")])
def test_newer_legacy_metadata_is_not_overwritten(tmp_path, factory, name):
    with closing(sqlite3.connect(tmp_path / f"{name}.sqlite3")) as conn:
        conn.execute(f"create table {name}_metadata(key text primary key, value text)")
        conn.execute(f"insert into {name}_metadata values ('schema_version', '99')")
        conn.commit()
        with pytest.raises(SchemaMigrationError, match="newer"):
            factory(tmp_path)
        assert conn.execute(f"select value from {name}_metadata").fetchone()[0] == "99"
        assert conn.execute("pragma user_version").fetchone()[0] == 0


def test_concurrent_openers_apply_each_step_once(tmp_path, monkeypatch):
    path = tmp_path / "test.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("create table sample(id integer)")
    monkeypatch.setitem(MIGRATIONS, "test", (
        Migration("baseline", required=(("sample", "id"),)),
        Migration("add a row", sql=("insert into sample values(1)",)),
    ))
    start = threading.Barrier(4, timeout=10)

    def initialize():
        with closing(sqlite3.connect(path)) as conn:
            start.wait()
            migrate_schema(conn, "test")
            return _history(conn)

    with ThreadPoolExecutor(max_workers=4) as workers:
        calls = [workers.submit(initialize) for _ in range(4)]
        results = [call.result(timeout=10) for call in calls]
    assert all(rows == results[0] for rows in results)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("select * from sample").fetchall() == [(1,)]


def test_wrong_file_is_rejected_before_adoption(tmp_path):
    with closing(sqlite3.connect(tmp_path / "exports.sqlite3")) as conn:
        conn.execute("create table events(id integer primary key)")
        with pytest.raises(SchemaMigrationError, match="unrecognized"):
            MediaExportStore(tmp_path)
        assert conn.execute("select name from sqlite_master").fetchall() == [("events",)]
        assert conn.execute("pragma user_version").fetchone()[0] == 0


def test_newer_export_schema_blocks_restart_recovery(tmp_path):
    store = MediaExportStore(tmp_path)
    job = store.create(dict(kind="recording", camera_id="yard", source="main", start_epoch=1, end_epoch=2))
    store.update(job["id"], status="running")
    with store._connect() as conn:
        conn.execute("pragma user_version=99")
    with pytest.raises(SchemaMigrationError, match="newer"):
        MediaExportStore(tmp_path)
    assert store.get(job["id"])["status"] == "running"


@pytest.mark.parametrize("factory, name, definition", [
    (EventStore, "survng", "events(id integer primary key)"),
    (MediaExportStore, "exports", "media_exports(id text primary key, status text, "
     "output_path text, protected integer, size_bytes integer)"),
])
def test_similarly_named_legacy_table_is_rejected_without_modifying_file(tmp_path, factory, name, definition):
    path = tmp_path / f"{name}.sqlite3"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(f"create table {definition}")
        conn.execute(f"insert into {definition.split('(')[0]}(id) values (1)")
        conn.commit()
    before = path.read_bytes()
    with pytest.raises(SchemaMigrationError, match="missing"):
        factory(tmp_path)
    assert path.read_bytes() == before
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("pragma user_version").fetchone()[0] == 0
        assert conn.execute("select 1 from sqlite_master where name='schema_migrations'").fetchone() is None


def test_projection_can_use_partial_events_without_adopting_the_file():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("create table events(id integer primary key)")
        assert preflight_schema(conn, "main", projection=True) == 0
        with pytest.raises(SchemaMigrationError, match="events"):
            migrate_schema(conn, "main")
        assert conn.execute("pragma user_version").fetchone()[0] == 0
        conn.execute("pragma user_version=99")
        with pytest.raises(SchemaMigrationError, match="newer"):
            preflight_schema(conn, "main", projection=True)


def test_v21_event_bootstrap_owns_additive_columns(tmp_path):
    with closing(sqlite3.connect(tmp_path / "survng.sqlite3")) as conn:
        conn.execute(
            "create table events(id integer primary key autoincrement, camera_id text not null, "
            "kind text not null, topic text, message text, snapshot_path text, "
            "snapshot_size_bytes integer not null default 0, recording_path text, "
            "objects_json text not null default '[]', created_at text not null)"
        )
        conn.execute(
            "insert into events(camera_id,kind,created_at) values('gate','motion','2026-11-01T12:00:00Z')"
        )
        conn.commit()
    with EventStore(tmp_path)._connect() as conn:
        assert tuple(conn.execute(
            "select camera_id, detection_intent_id, evidence_revision, scene_media_revision from events"
        ).fetchone()) == ("gate", None, 0, 0)
        assert preflight_schema(conn, "main") == len(MIGRATIONS["main"])


def test_adopted_export_schema_is_checked_before_restart_recovery(tmp_path):
    store = MediaExportStore(tmp_path)
    job = store.create(dict(kind="recording", camera_id="yard", source="main", start_epoch=1, end_epoch=2))
    store.update(job["id"], status="running")
    with store._connect() as conn:
        conn.execute("alter table media_exports drop column origin")
        before = _history(conn)
    with pytest.raises(SchemaMigrationError, match="origin"):
        MediaExportStore(tmp_path)
    with store._connect() as conn:
        assert _history(conn) == before
        assert conn.execute("select status from media_exports where id=?", (job["id"],)).fetchone()[0] == "running"


@pytest.mark.parametrize("damage, missing", [
    ("alter table events drop column evidence_revision", "evidence_revision"),
    ("alter table media_deletion_claims drop column claimed_at", "claimed_at"),
    ("drop table survng_metadata", "survng_metadata"),
    ("drop table recording_attachment_issues", "recording_attachment_issues"),
    ("alter table scene_incidents rename to lost", "scene_incidents"),
    ("alter table schema_migrations drop column duration_ms", "duration_ms"),
])
def test_adopted_main_and_projections_require_physical_schema_before_writes(tmp_path, damage, missing):
    store = EventStore(tmp_path)
    with store._connect() as conn:
        conn.execute("create table face_people(id integer primary key)")
        conn.execute("alter table object_crop_classes drop column hint_score")
        conn.execute(damage)
    with pytest.raises(SchemaMigrationError, match=missing):
        SemanticIndex(store.db_path)
    with pytest.raises(SchemaMigrationError, match=missing):
        EventStore(tmp_path)
    with store._connect() as conn:
        tables = {row[0] for row in conn.execute("select name from sqlite_master where type='table'")}
        assert "face_people" in tables
        assert "semantic_embeddings" not in tables
        assert "hint_score" not in {r[1] for r in conn.execute("pragma table_info(object_crop_classes)")}


def test_adopted_domains_reject_a_missing_table_even_if_a_view_exposes_all_columns(tmp_path):
    _open_stores(tmp_path)
    tables = {
        "main": "object_crop_classes",
        "jobs": "motion_trigger_jobs",
        "recordings": "recording_index_metadata",
        "exports": "media_exports",
        "face": "face_capture_events",
        "speech": "speech_segments",
        "telemetry": "system_metric_buckets",
        "ema": "ema_route_candidates",
        "volume_identity": "volume_identity",
        "shadow": "shadow_stretches",
    }
    for path in tmp_path.glob("*.sqlite3"):
        with closing(sqlite3.connect(path)) as conn:
            database = _history(conn)[0][1]
            table = tables.pop(database)
            conn.execute(f"alter table {table} rename to saved_table")
            conn.execute(f"create view {table} as select * from saved_table")
            with pytest.raises(SchemaMigrationError, match=table):
                preflight_schema(conn, database)
    assert not tables


@pytest.mark.parametrize("factory, name", [(SpeechStore, "speech"), (TelemetryStore, "telemetry")])
def test_adopted_legacy_metadata_cannot_restart_bootstrap(tmp_path, factory, name):
    factory(tmp_path)
    with closing(sqlite3.connect(tmp_path / f"{name}.sqlite3")) as conn:
        conn.execute(f"delete from {name}_metadata where key='schema_version'")
        conn.commit()
        with pytest.raises(SchemaMigrationError, match="legacy schema version"):
            factory(tmp_path)
        assert conn.execute(f"select value from {name}_metadata where key='schema_version'").fetchone() is None


def test_only_applied_steps_are_required_and_only_owner_can_repair_hints(tmp_path):
    store = EventStore(tmp_path)
    with store._connect() as conn:
        conn.execute("alter table object_crop_classes drop column hint_score")
        before = _history(conn)
    with pytest.raises(SchemaMigrationError, match="hint_score"):
        SemanticIndex(store.db_path)
    with EventStore(tmp_path)._connect() as conn:
        assert _history(conn) == before
        assert preflight_schema(conn, "main") == len(MIGRATIONS["main"])
        conn.execute("alter table object_crop_classes drop column hint_score")
        conn.execute("delete from schema_migrations where version>=2")
        conn.execute("pragma user_version=1")
        assert preflight_schema(conn, "main") == 1
    with EventStore(tmp_path)._connect() as conn:
        assert preflight_schema(conn, "main") == len(MIGRATIONS["main"])
        assert _history(conn)[0] == before[0]


def test_system_review_upgrade_uses_recent_ranges_and_retries_atomically(tmp_path, monkeypatch):
    from survng.app.system_review import collect_stored_signals

    original = MIGRATIONS["main"]
    monkeypatch.setitem(MIGRATIONS, "main", original[:2])
    store = EventStore(tmp_path)
    with store._connect() as conn:
        conn.execute("""
            insert into scene_activity_decisions values
            ('old','gate','[]','unsupported',null,'noise','1','{}',9),
            ('new','gate','[]','unsupported',null,'filtered','1','{}',10)
        """)
        before = _history(conn)
        expected = collect_stored_signals(conn, 10)
        assert expected["establishment_reasons"] == {"filtered": 1}
    step = original[2]
    monkeypatch.setitem(MIGRATIONS, "main", original[:2] + (
        Migration("interrupted", sql=step.sql + ("select * from missing_test_table",)),
    ))
    with pytest.raises(sqlite3.OperationalError, match="missing_test_table"):
        EventStore(tmp_path)
    with store._connect() as conn:
        assert _history(conn) == before
        assert not conn.execute("select 1 from sqlite_master where name like 'scene_review_%'").fetchone()

    monkeypatch.setitem(MIGRATIONS, "main", original)
    with EventStore(tmp_path)._connect() as conn:
        assert _history(conn)[:2] == before
        queries = []
        conn.set_trace_callback(queries.append)
        assert collect_stored_signals(conn, 10) == expected
        conn.set_trace_callback(None)
        plans = [row[3] for sql in queries for row in conn.execute("explain query plan " + sql)]
        assert any("SEARCH" in p and "COVERING INDEX scene_review_decisions" in p for p in plans)


def test_upgrade_existing_quarantine_preserves_attempts_and_recovers_from_failed_ddl(tmp_path, monkeypatch):
    original = MIGRATIONS["main"]
    monkeypatch.setitem(MIGRATIONS, "main", original[:3])
    store = EventStore(tmp_path)
    event = store.add_event("gate", "motion")
    with store._connect() as conn:
        conn.execute("insert into semantic_media_failures values(?, 'm', 'p', 45, 'missing', 10, 910)",
                     (event["id"],))
        before = _history(conn)
    with pytest.raises(SchemaMigrationError, match="event store"):
        SemanticIndex(store.db_path)
    step = original[3]
    monkeypatch.setitem(MIGRATIONS, "main", original[:3] + (
        Migration("interrupt", additions=step.additions, sql=("select * from missing_test_table",)),
    ))
    with pytest.raises(sqlite3.OperationalError, match="missing_test_table"):
        EventStore(tmp_path)
    with store._connect() as conn:
        assert _history(conn) == before
        assert "evidence_key" not in {r[1] for r in conn.execute("pragma table_info(semantic_media_failures)")}
        assert not conn.execute("select 1 from sqlite_master where name='semantic_embeddings'").fetchone()
    monkeypatch.setitem(MIGRATIONS, "main", original)
    with EventStore(tmp_path)._connect() as conn:
        assert _history(conn)[:3] == before
        assert tuple(conn.execute(
            "select failure_count, next_attempt_at, evidence_key from semantic_media_failures"
        ).fetchone()) == (45, 910, "")
    SemanticIndex(store.db_path)


def test_main_reopens_and_repairs_indexes_without_retired_analysis(tmp_path):
    store = EventStore(tmp_path)
    with store._connect() as conn:
        before = _history(conn)
        assert not conn.execute(
            "select 1 from sqlite_schema where name in ('scene_analysis_jobs','scene_review_reclaims')"
        ).fetchone()
        assert not conn.execute("select 1 from survng_metadata where key='scene_analysis_retired'").fetchone()
        conn.execute("drop index scene_review_decisions")
    with pytest.raises(SchemaMigrationError, match="scene_review_decisions"):
        SemanticIndex(store.db_path)
    with EventStore(tmp_path)._connect() as conn:
        assert preflight_schema(conn, "main", projection=True) == len(MIGRATIONS["main"])
        assert _history(conn) == before
        assert not conn.execute("select 1 from sqlite_schema where name='scene_analysis_jobs'").fetchone()


def test_retire_analysis_rolls_back_with_receipt_and_retries(tmp_path, monkeypatch):
    with monkeypatch.context() as previous:
        previous.setitem(MIGRATIONS, "main", MIGRATIONS["main"][:6])
        store = EventStore(tmp_path)
    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.execute("pragma foreign_keys=on")
        before = _history(conn)
        conn.execute("insert into events(id,camera_id,kind,created_at) values(17,'gate','motion','t')")
        conn.execute("insert into scene_incidents(id,start_epoch,end_epoch) values('i',1,2)")
        conn.execute("insert into scene_episodes(id,incident_id,camera_id,start_epoch,end_epoch,"
                     "last_activity_epoch,coverage_json) values('e','i','gate',1,2,2,json_object('reason','active'))")
        conn.execute("insert into scene_analysis_jobs(episode_id,event_id,camera_id,event_epoch,start_epoch,end_epoch) "
                     "values('e',17,'gate',1,1,2)")
        # v3.0 also cached tracking context and invalidated it from a table
        # that remains in use after the queue goes away.
        conn.execute("create table scene_tracking_context (episode_id text primary key "
                     "references scene_analysis_jobs(episode_id) on delete cascade, sample_ids text not null)")
        conn.execute("insert into scene_tracking_context values('e','[]')")
        conn.execute("create trigger scene_tracking_context_finished after update of state on scene_analysis_jobs "
                     "when new.state in ('complete','deferred') begin "
                     "delete from scene_tracking_context where episode_id=new.episode_id; end")
        for name, action in (("unlink", "delete"), ("relink", "update")):
            conn.execute(f"create trigger scene_tracking_{name} after {action} on acquired_sample_episodes "
                         "begin delete from scene_tracking_context where episode_id=old.episode_id; end")
        tracking_objects = "select count(*) from sqlite_schema where name glob 'scene_tracking_*'"
        conn.execute("insert or replace into survng_metadata values('scene_analysis_retired','1')")
        conn.commit()
        conn.set_authorizer(lambda action, name, *_: sqlite3.SQLITE_DENY
                            if action == sqlite3.SQLITE_INSERT and name == "schema_migrations"
                            else sqlite3.SQLITE_OK)
        with pytest.raises(sqlite3.DatabaseError, match="authorized"):
            migrate_schema(conn, "main")
        conn.set_authorizer(None)
        assert not conn.in_transaction
        assert preflight_schema(conn, "main") == 6
        assert _history(conn) == before
        assert conn.execute("select event_id from scene_analysis_jobs").fetchone() == (17,)
        assert conn.execute("select episode_id from scene_tracking_context").fetchone() == ("e",)
        assert conn.execute(tracking_objects).fetchone() == (4,)
        assert conn.execute("select revision from scene_incidents").fetchone() == (0,)
        reason = "select json_extract(coverage_json,'$.reason') from scene_episodes"
        assert conn.execute(reason).fetchone() == ("active",)
        migrate_schema(conn, "main")
        assert _history(conn)[:6] == before
        assert preflight_schema(conn, "main") == len(MIGRATIONS["main"])
        assert conn.execute(reason).fetchone() == ("recorded analysis discontinued",)
        assert conn.execute("select revision from scene_incidents").fetchone() == (1,)
        assert not conn.execute("select 1 from survng_metadata where key='scene_analysis_retired'").fetchone()
        assert not conn.execute("select 1 from sqlite_schema where name='scene_analysis_jobs'").fetchone()
        assert conn.execute(tracking_objects).fetchone() == (0,)
        conn.execute("delete from acquired_sample_episodes where 0")
        conn.execute("update acquired_sample_episodes set episode_id=episode_id where 0")
        assert not conn.execute("pragma foreign_key_check").fetchall()


def _populated_main_v4(tmp_path, monkeypatch):
    with monkeypatch.context() as previous:
        previous.setitem(MIGRATIONS, "main", MIGRATIONS["main"][:4])
        store = EventStore(tmp_path)
    with store._connect() as conn:
        assert preflight_schema(conn, "main") == 4
        assert not conn.execute("select 1 from sqlite_master where name='recording_attachment_issues'").fetchone()
        conn.execute(
            "insert into events(id,camera_id,kind,recording_path,created_at) "
            "values(17,'gate','motion','recordings/legacy.mp4','2026-11-01T12:00:00Z')"
        )
        return store, _history(conn)


def test_recording_issues_clean_install_enforces_owner_and_cascades(tmp_path):
    store = EventStore(tmp_path)
    event = store.add_event("gate", "motion")
    with store._connect() as conn:
        assert preflight_schema(conn, "main") == len(MIGRATIONS["main"])
        assert {tuple(row[2:5]) + (row[6],) for row in conn.execute(
            "pragma foreign_key_list(recording_attachment_issues)"
        )} == {
            ("events", "event_id", "id", "CASCADE"),
            ("acquired_observations", "acquired_id", "id", "CASCADE"),
            ("scene_observations", "scene_id", "id", "CASCADE"),
        }
        conn.execute("insert into acquired_observations values('obs','gate',1,'{}','','')")
        insert = "insert into recording_attachment_issues values(?,?,?,'recordings/old.mp4','busy')"
        for invalid in ((None, None, None), (event["id"], "obs", None)):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                conn.execute(insert, invalid)
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            conn.execute(insert, (None, None, "missing"))
        conn.execute(insert, (event["id"], None, None))
        conn.execute(insert, (None, "obs", None))
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            conn.execute(insert, (event["id"], None, None))
        conn.execute("delete from events where id=?", (event["id"],))
        assert conn.execute("select acquired_id from recording_attachment_issues").fetchone()[0] == "obs"
        conn.execute("delete from acquired_observations where id='obs'")
        assert not conn.execute("select 1 from recording_attachment_issues").fetchone()


def test_recording_issues_upgrade_retries_atomically_without_changing_old_events(tmp_path, monkeypatch):
    store, before = _populated_main_v4(tmp_path, monkeypatch)
    original = MIGRATIONS["main"]
    step = original[4]
    with monkeypatch.context() as interrupted:
        interrupted.setitem(MIGRATIONS, "main", original[:4] + (
            Migration("interrupt", required=step.required, sql=step.sql + ("select * from missing_test_table",)),
        ))
        with pytest.raises(sqlite3.OperationalError, match="missing_test_table"):
            EventStore(tmp_path)
    with store._connect() as conn:
        assert preflight_schema(conn, "main") == 4
        assert _history(conn) == before
        assert not conn.execute("select 1 from sqlite_master where name='recording_attachment_issues'").fetchone()
    with EventStore(tmp_path)._connect() as conn:
        after = _history(conn)
        assert after[:4] == before
        assert after[4][3] == step.checksum("main", 5)
        assert conn.execute("select recording_path from events where id=17").fetchone()[0] == "recordings/legacy.mp4"
        assert not conn.execute("select 1 from recording_attachment_issues").fetchone()
    with EventStore(tmp_path)._connect() as conn:
        assert _history(conn) == after


def test_recording_issues_partial_install_rejects_orphans_and_preserves_valid_rows(tmp_path, monkeypatch):
    store, before = _populated_main_v4(tmp_path, monkeypatch)
    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.execute("pragma foreign_keys=off")
        conn.execute(MIGRATIONS["main"][4].sql[0])
        conn.executemany("insert into recording_attachment_issues(event_id,attempted_path,reason) "
                         "values(?,'recordings/new.mp4','busy')", [(17,), (99,)])
        conn.commit()
        with pytest.raises(SchemaMigrationError, match="orphaned recording_attachment_issues"):
            migrate_schema(conn, "main")
        assert _history(conn) == before and preflight_schema(conn, "main") == 4
        conn.execute("delete from recording_attachment_issues where event_id=99")
        conn.commit()
    with EventStore(tmp_path)._connect() as conn:
        assert _history(conn)[:4] == before
        assert tuple(conn.execute("select event_id,attempted_path,reason from recording_attachment_issues").fetchone()) == (
            17, "recordings/new.mp4", "busy",
        )


@pytest.mark.parametrize("version, original, replacement", [
    (4, "INTEGER UNIQUE", "INTEGER"),
    (4, "ON DELETE CASCADE", ""),
    (5, "reason TEXT NOT NULL", "reason TEXT"),
    (5, "= 1)", "<= 1)"),
])
def test_recording_issues_wrong_shape_rejected_before_bootstrap(tmp_path, monkeypatch, version, original, replacement):
    if version == 4:
        store, _ = _populated_main_v4(tmp_path, monkeypatch)
    else:
        store = EventStore(tmp_path)
    with store._connect() as conn:
        conn.execute("drop table if exists recording_attachment_issues")
        conn.execute(MIGRATIONS["main"][4].sql[0].replace(original, replacement, 1))
        conn.execute("create table face_people(id integer primary key)")
        before = _history(conn)
    with pytest.raises(SchemaMigrationError, match="recording_attachment_issues"):
        EventStore(tmp_path)
    with pytest.raises(SchemaMigrationError, match="recording_attachment_issues"):
        SemanticIndex(store.db_path)
    with store._connect() as conn:
        assert _history(conn) == before
        assert conn.execute("select 1 from sqlite_master where name='face_people'").fetchone()
