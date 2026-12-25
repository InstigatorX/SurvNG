"""Exercise the schema the SQLite owners actually see, including restored files."""
from contextlib import closing
import sqlite3

import pytest

from survng.app.events import EventStore
from survng.app.schema_migrations import (
    MIGRATIONS, SchemaMigrationError, migrate_schema, preflight_owner_schema, preflight_schema,
)
from survng.app.semantic_search import SemanticIndex
from survng.app.volume_identity import VolumeIdentityStore, VolumeStoreUnavailable


def history(conn):
    return [tuple(row) for row in conn.execute("select * from schema_migrations order by version")]


@pytest.mark.parametrize("definition", [
    "root text, token text, external integer",
    "root text, token text, external integer, unique(root,token)",
    "root text primary key collate nocase, token text, external integer",
    "root text collate nocase, token text, external integer, unique(root collate binary)",
    "root integer primary key, token text, external integer",
    "root text unique, token blob, external integer",
    "root text unique, token text, external text",
    "root text unique, token text, external integer, history_verified text",
])
def test_ambiguous_volume_schema_never_receives_a_receipt(definition):
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute(f"create table volume_identity({definition})")
        if definition.startswith("root text,"):
            conn.execute("create unique index misleading on volume_identity(root) where external=1")
        with pytest.raises(SchemaMigrationError, match="volume_identity"):
            migrate_schema(conn, "volume_identity")
        assert conn.execute("pragma user_version").fetchone() == (0,)
        assert not conn.execute("select 1 from sqlite_schema where name='schema_migrations'").fetchone()
        assert not conn.in_transaction


@pytest.mark.parametrize("stamped", [False, True])
def test_duplicate_roots_preserved_and_legacy_import_blocked(tmp_path, stamped):
    path = tmp_path / "legacy.sqlite3"
    with closing(sqlite3.connect(path)) as conn:
        if stamped:
            conn.execute("create table volume_identity(root text primary key,token text,external integer)")
            migrate_schema(conn, "volume_identity")
            conn.execute("drop table volume_identity")
        conn.execute("create table volume_identity(root text,token text,external integer,history_verified integer)")
        conn.executemany("insert into volume_identity values(?,?,0,1)",
                         [(str(tmp_path), "a"), (str(tmp_path), "b")])
        conn.commit()
        with pytest.raises(SchemaMigrationError, match="volume_identity"):
            preflight_schema(conn, "volume_identity")
    before = path.read_bytes()
    with pytest.raises(VolumeStoreUnavailable):
        VolumeIdentityStore(path).get(tmp_path)
    active = VolumeIdentityStore(tmp_path / "active.sqlite3")
    active.import_legacy(path, [tmp_path])
    with pytest.raises(VolumeStoreUnavailable):
        active.get(tmp_path)
    assert before == path.read_bytes()


def test_equivalent_unique_key_supports_real_upsert(tmp_path):
    path = tmp_path / "volume.sqlite3"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("create table volume_identity(external INT, token VARCHAR(80), root TEXT)")
        conn.execute('create unique index "root id" on volume_identity("root")')
    store = VolumeIdentityStore(path)
    store._upsert(tmp_path, "original", external=False)
    store._upsert(tmp_path, "replaced", external=True)
    assert store.get(tmp_path).token == "replaced"


@pytest.fixture
def main_v6(tmp_path, monkeypatch):
    # Both review indexes were required until the queue was retired in v7.
    monkeypatch.setitem(MIGRATIONS, "main", MIGRATIONS["main"][:6])
    return EventStore(tmp_path)


@pytest.mark.parametrize("bad", [
    "create index scene_review_decisions on scene_activity_decisions(reason,created_at)",
    "create index scene_review_decisions on scene_activity_decisions(created_at desc,reason)",
    "create unique index scene_review_decisions on scene_activity_decisions(created_at,reason)",
    "create index scene_review_decisions on scene_activity_decisions(created_at,reason collate nocase)",
    "create index scene_review_decisions on scene_activity_decisions(created_at,lower(reason))",
    "create index scene_review_decisions on events(created_at,kind)",
    "create table scene_review_decisions(unrelated text)",
    "create index scene_review_reclaims on scene_analysis_jobs(end_epoch)",
    "create index scene_review_reclaims on scene_analysis_jobs(end_epoch) where attempts>=1",
    "create index scene_review_reclaims on scene_analysis_jobs(end_epoch) where attempts>1 or attempts=0",
    "create index scene_review_reclaims on scene_analysis_jobs(end_epoch) where 'attempts'>1",
    "create index scene_review_reclaims on scene_analysis_jobs(end_epoch) where attempts>0 /* where attempts>1 */",
])
def test_misleading_review_index_blocks_recovery_before_writes(tmp_path, bad, main_v6):
    owner = main_v6
    with owner._connect() as conn:
        for index in ("decisions", "reclaims"):
            conn.execute(f"drop index scene_review_{index}")
        conn.execute(bad)
        conn.execute("create table face_people(id integer)")  # normally retired on main startup
        before = history(conn)
    with pytest.raises(SchemaMigrationError, match="scene_review_"):
        EventStore(tmp_path)
    with owner._connect() as conn:
        assert history(conn) == before
        assert conn.execute("select 1 from sqlite_schema where name='face_people'").fetchone()
        assert conn.execute("select count(*) from sqlite_schema where name glob 'scene_review_*'").fetchone()[0] == 1


def test_only_owner_restores_review_indexes_atomically(tmp_path, main_v6):
    owner = main_v6
    with owner._connect() as conn:
        before = history(conn)
        conn.execute("drop index scene_review_decisions")
        conn.execute("drop index scene_review_reclaims")
        with pytest.raises(SchemaMigrationError, match="scene_review_"):
            preflight_schema(conn, "main")
        # The writer normally runs without an authorizer. Keep this one through it.
        conn._authorize_statements = lambda _enabled: None
        conn.set_authorizer(lambda action, name, *_: sqlite3.SQLITE_DENY
                            if action == sqlite3.SQLITE_CREATE_INDEX and name == "scene_review_reclaims"
                            else sqlite3.SQLITE_OK)
        with pytest.raises(sqlite3.DatabaseError, match="authorized"):
            preflight_owner_schema(conn, "main")
        conn.set_authorizer(None)
        assert not conn.in_transaction
        assert not conn.execute("select 1 from sqlite_schema where name glob 'scene_review_*'").fetchone()
    with pytest.raises(SchemaMigrationError, match="scene_review_"):
        SemanticIndex(owner.db_path)
    for _ in range(2):
        with EventStore(tmp_path)._connect() as conn:
            assert history(conn) == before
            for ddl in MIGRATIONS["main"][2].sql:
                name = ddl.split()[5]
                assert conn.execute("select sql from sqlite_schema where name=?", (name,)).fetchone()
            conn.execute("select end_epoch from scene_analysis_jobs indexed by scene_review_reclaims "
                         "where attempts > 1 and end_epoch >= 5").fetchall()


def test_equivalent_quoted_review_index_survives_reopen(tmp_path, main_v6):
    owner = main_v6
    with owner._connect() as conn:
        conn.execute("drop index scene_review_reclaims")
        conn.execute('create index "scene_review_reclaims" on "scene_analysis_jobs" ("end_epoch" ASC) '
                     'WHERE (("attempts" > 1))')
        original = conn.execute("select sql from sqlite_schema where name='scene_review_reclaims'").fetchone()[0]
    with EventStore(tmp_path)._connect() as conn:
        assert conn.execute("select sql from sqlite_schema where name='scene_review_reclaims'").fetchone()[0] == original


def test_wrong_index_cannot_certify_a_new_step(tmp_path, monkeypatch):
    with monkeypatch.context() as previous:
        previous.setitem(MIGRATIONS, "main", MIGRATIONS["main"][:2])
        owner = EventStore(tmp_path)
        with owner._connect() as conn:
            before = history(conn)
            conn.execute("create table scene_analysis_jobs(episode_id text primary key, attempts integer, end_epoch real)")
            conn.execute("create index scene_review_reclaims on scene_analysis_jobs(end_epoch) where attempts>9")
    with owner._connect() as conn:
        with pytest.raises(SchemaMigrationError, match="scene_review_reclaims"):
            migrate_schema(conn, "main")
        assert history(conn) == before
        assert conn.execute("pragma user_version").fetchone()[0] == 2
        assert not conn.execute("select 1 from sqlite_schema where name='scene_review_decisions'").fetchone()


@pytest.mark.parametrize("domain,table", [
    ("main", "media_deletion_claims"),
    ("jobs", "detection_jobs"),
    ("recordings", "recording_index_metadata"),
    ("speech", "speech_metadata"),
    ("telemetry", "telemetry_metadata"),
    ("exports", "media_exports"),
    ("face", "face_capture_events"),
    ("ema", "ema_route_candidates"),
    ("volume_identity", "volume_identity"),
    ("shadow", "shadow_stretches"),
])
def test_restoring_columns_without_keys_cannot_reuse_receipts(tmp_path, domain, table):
    from tests.test_schema_migrations import _open_stores

    _open_stores(tmp_path)
    for path in tmp_path.glob("*.sqlite3"):
        with closing(sqlite3.connect(path)) as conn:
            if history(conn)[0][1] != domain:
                continue
            before = history(conn)
            conn.execute(f"alter table {table} rename to original")
            conn.execute(f"create table {table} as select * from original")
            with pytest.raises(SchemaMigrationError, match=table):
                preflight_schema(conn, domain)
            assert before == history(conn)
            return
    pytest.fail(f"missing store {domain}")


def test_legacy_motion_occurrence_index_preserves_jobs_and_idempotency(tmp_path):
    store = EventStore(tmp_path)
    payload = {"topic": "motion", "episode_id": "original"}
    assert store.enqueue_motion_trigger(job_id="old", camera_id="one", payload=payload)
    assert store.claim_motion_trigger("one", "old", lease_owner="worker")
    with store._connect_jobs() as conn:
        conn.execute("alter table motion_trigger_jobs add column occurrence_id text")
        conn.execute("create unique index idx_motion_trigger_occurrence on motion_trigger_jobs(occurrence_id) "
                     "where occurrence_id is not null")
        conn.execute("update motion_trigger_jobs set occurrence_id='saved' where id='old'")
        before = history(conn)

    reopened = EventStore(tmp_path)
    assert not reopened.enqueue_motion_trigger(job_id="old", camera_id="one", payload=payload)
    with pytest.raises(RuntimeError, match="different occurrence"):
        reopened.enqueue_motion_trigger(job_id="old", camera_id="one", payload={"episode_id": "conflict"})
    for job_id in ("first", "second"):
        assert reopened.enqueue_motion_trigger(job_id=job_id, camera_id="one", payload={"episode_id": job_id})

    with reopened._connect_jobs() as conn:
        assert before == history(conn)
        assert list(map(tuple, conn.execute(
            "select id, state, lease_owner, occurrence_id from motion_trigger_jobs order by id"
        ))) == [
            ("first", "queued", "", None),
            ("old", "running", "worker", "saved"),
            ("second", "queued", "", None),
        ]
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("update motion_trigger_jobs set occurrence_id='saved' where id='first'")


@pytest.mark.parametrize("column, key, predicate", [
    ("text not null", "occurrence_id", "occurrence_id is not null"),
    ("text check(occurrence_id is not null)", "occurrence_id", "occurrence_id is not null"),
    ("text default 'shared'", "occurrence_id", "occurrence_id is not null"),
    ("text generated always as (camera_id) virtual", "occurrence_id", "occurrence_id is not null"),
    ("text", "camera_id", "occurrence_id is not null"),
    ("text", "occurrence_id collate nocase", "occurrence_id is not null"),
    ("text", "occurrence_id", "occurrence_id is null"),
])
def test_incompatible_motion_occurrence_indexes_still_block_startup(tmp_path, column, key, predicate):
    store = EventStore(tmp_path)
    with store._connect_jobs() as conn:
        before = history(conn)
        conn.execute(f"alter table motion_trigger_jobs add column occurrence_id {column}")
        conn.execute(f"create unique index idx_motion_trigger_occurrence on motion_trigger_jobs({key}) "
                     f"where {predicate}")
        with pytest.raises(SchemaMigrationError, match="motion_trigger_jobs unique key"):
            preflight_schema(conn, "jobs")
        assert history(conn) == before


@pytest.mark.parametrize("extra", [
    "create unique index wrong_owner on motion_trigger_jobs(camera_id)",
    "create trigger fill_occurrence after insert on motion_trigger_jobs begin "
    "update motion_trigger_jobs set occurrence_id=new.camera_id where id=new.id; end",
])
def test_legacy_motion_index_cannot_hide_competing_ownership(tmp_path, extra):
    store = EventStore(tmp_path)
    with store._connect_jobs() as conn:
        conn.execute("alter table motion_trigger_jobs add column occurrence_id text")
        conn.execute(extra)
        conn.execute("create unique index idx_motion_trigger_occurrence on motion_trigger_jobs(occurrence_id) "
                     "where occurrence_id is not null")
        with pytest.raises(SchemaMigrationError, match="motion_trigger_jobs unique key"):
            preflight_schema(conn, "jobs")


def test_damaged_receipt_key_cannot_certify_an_upgrade():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("create table volume_identity(root text primary key, token text, external integer)")
        migrate_schema(conn, "volume_identity")
        conn.execute("alter table schema_migrations rename to saved")
        conn.execute("create table schema_migrations as select * from saved")
        with pytest.raises(SchemaMigrationError, match="schema_migrations"):
            migrate_schema(conn, "volume_identity")


def test_synthetic_coordinated_restore_and_newer_version_boundary(tmp_path):
    """Back up ten stopped stores and a matching clip. Detect a mismatched restore."""
    import hashlib
    import shutil

    from tests.test_schema_migrations import _open_stores

    source, restore = tmp_path / "source", tmp_path / "restored"
    source.mkdir()
    restore.mkdir()
    _open_stores(source)
    clip = source / "recordings" / "clip.mp4"
    clip.parent.mkdir(exist_ok=True)
    clip.write_bytes(b"synthetic original")
    checksum = hashlib.sha256(clip.read_bytes()).digest()
    with closing(sqlite3.connect(source / "recordings.sqlite3")) as index:
        index.execute("insert into recordings(path,camera_id,source,name,size_bytes,modified_at,"
                      "start_epoch,duration_seconds,end_epoch) values (?,?,?,?,?,1,0,1,1)",
                      ("clip.mp4", "test", "main", clip.name, clip.stat().st_size))
        index.commit()
    VolumeIdentityStore(source / "volume-identity.sqlite3")._upsert(clip.parent, "test-token", external=False)
    versions = {}
    for path in source.glob("*.sqlite3"):
        with closing(sqlite3.connect(path)) as old, closing(sqlite3.connect(restore / path.name)) as new:
            old.backup(new)
            domain = history(old)[0][1]
            versions[domain] = history(old)
            assert history(new) == versions[domain]
            expected = len(MIGRATIONS[domain])
            if domain == "speech" and not new.execute(
                "select 1 from pragma_module_list where name='fts5'"
            ).fetchone():
                expected = 1
            assert preflight_schema(new, domain) == expected
            assert new.execute("pragma quick_check").fetchall() == [("ok",)]
            assert not new.execute("pragma foreign_key_check").fetchall()
            old.execute("pragma user_version=999")
            with pytest.raises(SchemaMigrationError, match="newer"):
                migrate_schema(old, domain)
            assert history(old) == versions[domain]
    assert set(versions) == set(MIGRATIONS)
    restored = restore / "recordings" / clip.name
    assert not restored.exists()
    restored.parent.mkdir(exist_ok=True)
    restored.write_bytes(b"synthetic modified")
    assert hashlib.sha256(restored.read_bytes()).digest() != checksum
    shutil.copyfile(clip, restored)
    for _ in range(2):
        _open_stores(restore)
        with closing(sqlite3.connect(restore / "recordings.sqlite3")) as index:
            name, size = index.execute("select path,size_bytes from recordings").fetchone()
            assert restored == restore / "recordings" / name
            assert size == restored.stat().st_size
        assert hashlib.sha256(restored.read_bytes()).digest() == checksum
        assert VolumeIdentityStore(restore / "volume-identity.sqlite3").get(clip.parent).token == "test-token"
        for path in restore.glob("*.sqlite3"):
            with closing(sqlite3.connect(path)) as conn:
                rows = history(conn)
                assert rows == versions[rows[0][1]]


@pytest.mark.parametrize("alteration", ["without rowid", "shadow", "unrelated unique", "inert trigger"])
def test_recording_revisions_depend_on_the_actual_row_identity(tmp_path, alteration):
    from survng.app.recording_process.index import RecordingIndexMixin

    owner = RecordingIndexMixin()
    owner.index_path = tmp_path / "recordings.sqlite3"
    owner.recordings_dir = tmp_path / "recordings"
    owner._init_recording_index()
    with closing(sqlite3.connect(owner.index_path)) as conn:
        before = history(conn)
        if alteration == "without rowid":
            # Keep the actual migration triggers. An absent trigger alone also fails.
            schema = conn.execute(
                "select type,sql from sqlite_schema where tbl_name='recordings' and type in ('table','trigger') "
                "order by type"
            ).fetchall()
            conn.execute("drop table recordings")
            for kind, sql in schema:
                conn.execute(sql + (" without rowid" if kind == "table" else ""))
        elif alteration == "shadow":
            conn.execute("alter table recordings add column rowid integer")
        elif alteration == "unrelated unique":
            conn.execute("create unique index other_recording on recordings(name)")
        else:
            conn.execute("drop trigger retention_days_delete")
            conn.execute("create trigger retention_days_delete before delete on recordings begin select 1; end")
        with pytest.raises(SchemaMigrationError, match="recordings"):
            preflight_schema(conn, "recordings")
        assert before == history(conn)


def test_equivalent_recording_ddl_preserves_revision_behavior(tmp_path):
    from survng.app.recording_process.index import RecordingIndexMixin
    from survng.app.schema_migrations import RECORDING_DAY_TRIGGERS

    owner = RecordingIndexMixin()
    owner.index_path = tmp_path / "recordings.sqlite3"
    owner.recordings_dir = tmp_path / "recordings"
    owner._init_recording_index()
    with closing(sqlite3.connect(owner.index_path)) as conn:
        before = history(conn)
        conn.execute("drop trigger retention_days_delete")
        conn.execute(RECORDING_DAY_TRIGGERS[-1].replace("before delete", "BEFORE /* owned */ DELETE"))
        conn.execute("drop table recording_total_days")
        conn.execute('create table recording_total_days ("day" INTEGER PRIMARY KEY, revision BLOB NOT NULL)')
        assert preflight_schema(conn, "recordings") == 2
        conn.execute("insert into recordings(path,camera_id,source,name,size_bytes,modified_at,start_epoch,"
                     "duration_seconds,end_epoch) values ('a','test','main','a',5,1,0,1,1)")
        stamp = conn.execute("select revision from recording_total_days where day=0").fetchone()
        conn.execute("delete from recordings")
        assert stamp and stamp != conn.execute("select revision from recording_total_days where day=0").fetchone()
        assert before == history(conn)



@pytest.mark.parametrize("definition", [
    "root text primary key, token text, external integer unique on conflict replace",
    "root text primary key, token text, external integer, unique(token, external)",
])
def test_competing_volume_key_cannot_replace_another_owner(tmp_path, definition):
    path = tmp_path / "legacy.sqlite3"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(f"create table volume_identity({definition})")
        conn.execute("insert into volume_identity values('one','original',0)")
        conn.commit()
    with pytest.raises(VolumeStoreUnavailable):
        VolumeIdentityStore(path)._upsert(tmp_path / "two", "new", external=False)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("select * from volume_identity").fetchall() == [("one", "original", 0)]
        assert conn.execute("pragma user_version").fetchone() == (0,)


def test_binary_recording_index_does_not_override_column_collation(tmp_path):
    from survng.app.recording_process.index import RecordingIndexMixin

    owner = RecordingIndexMixin()
    owner.index_path = tmp_path / "recordings.sqlite3"
    owner.recordings_dir = tmp_path / "recordings"
    owner._init_recording_index()
    with closing(sqlite3.connect(owner.index_path)) as conn:
        schema = conn.execute(
            "select type,sql from sqlite_schema where tbl_name='recordings' and type in ('table','trigger') "
            "order by type"
        ).fetchall()
        conn.execute("drop table recordings")
        for kind, sql in schema:
            if kind == "table":
                sql = sql.replace("path TEXT PRIMARY KEY", "path TEXT COLLATE NOCASE").rstrip()[:-1]
                sql += ",unique(path collate binary))"
            conn.execute(sql)
        conn.executemany("insert into recordings(path,camera_id,source,name,size_bytes,modified_at,start_epoch,"
                         "duration_seconds,end_epoch) values (?,'test','main','a',5,1,0,1,1)", [("a",), ("A",)])
        conn.commit()
    with pytest.raises(SchemaMigrationError, match="recordings"):
        owner._init_recording_index()
    with closing(sqlite3.connect(owner.index_path)) as conn:
        assert conn.execute("select count(*) from recordings").fetchone() == (2,)


@pytest.mark.parametrize("damage", ["missing", "insert", "update", "foreign key", "reordered", "control"])
def test_restored_decision_links_protect_retained_samples(tmp_path, damage):
    from survng.app.config import DatabaseRetentionConfig
    from survng.app.database_retention import DatabaseRetention

    now = 1_800_000_000
    past = now - 40 * 86400
    owner = EventStore(tmp_path)
    with owner._connect() as conn:
        conn.execute("insert into acquired_samples values ('s','test',?,'recorded','complete','{}','','',?)",
                     (past, past))
        conn.execute("""insert into scene_activity_decisions values
                     ('d','test','["s"]','supported',?,'r','1','{}',?)""", (past, past))
        if damage in ("missing", "foreign key", "reordered"):
            conn.execute("drop table scene_decision_samples")
            if damage == "foreign key":
                conn.execute("create table scene_decision_samples(decision_id text not null, sample_id text not null, "
                             "primary key(decision_id,sample_id))")
            if damage == "reordered":
                conn.execute("create table scene_decision_samples(sample_id text not null, decision_id text not null "
                             "references scene_activity_decisions(id) on delete cascade, primary key(decision_id,sample_id))")
        elif damage != "control":
            conn.execute(f"drop trigger scene_decision_samples_{damage}")
            conn.execute(f"create trigger scene_decision_samples_{damage} after {damage} on scene_activity_decisions "
                         "begin select 1; end")
        before = history(conn)
    if damage == "control":
        reopened = EventStore(tmp_path)
        DatabaseRetention(reopened, lambda: DatabaseRetentionConfig(dry_run=False), clock=lambda: now,
                          pause_seconds=0).run_once()
    else:
        with pytest.raises(SchemaMigrationError, match="scene_decision_samples"):
            EventStore(tmp_path)
    with owner._connect() as conn:
        assert history(conn) == before
        assert conn.execute("select id from acquired_samples where id='s'").fetchone()
        assert conn.execute("select id from scene_activity_decisions where id='d'").fetchone()


def test_replacement_constraint_cannot_discard_transcripts(tmp_path):
    from survng.app.speech.store import SpeechStore

    store = SpeechStore(tmp_path)
    with store._connect() as conn:
        conn.execute("create unique index wrong on speech_segments(camera_id)")
        before = history(conn)
    with pytest.raises(SchemaMigrationError, match="speech_segments"):
        SpeechStore(tmp_path)
    with store._connect() as conn:
        assert history(conn) == before


@pytest.mark.parametrize("table", [
    "acquired_sample_events", "acquired_sample_episodes", "scene_candidate_seeds",
    "scene_candidate_admissions", "scene_activity_admissions", "scene_event_establishment", "scene_candidate_jobs",
])
def test_missing_retention_links_cannot_be_recreated_empty_on_restore(tmp_path, table):
    owner = EventStore(tmp_path)
    with owner._connect() as conn:
        conn.execute("insert into acquired_samples values('s','test',1,'recorded','complete','{}','','',1)")
        conn.execute("""insert into scene_candidate_jobs
                     (id,camera_id,start_epoch,end_epoch,seed_sample_ids_json,deadline_epoch,
                      available_at_epoch,state,created_at,updated_at)
                     values('j','test',1,1,'["s"]',9,1,'pending',1,1)""")
        if table != "scene_candidate_jobs":
            conn.execute("insert into scene_candidate_seeds values('s','j')")
        conn.execute(f"drop table {table}")
        before = history(conn)
    with pytest.raises(SchemaMigrationError, match=table):
        EventStore(tmp_path)
    with owner._connect() as conn:
        assert not conn.execute("select 1 from sqlite_schema where name=?", (table,)).fetchone()
        assert history(conn) == before
        assert conn.execute("select id from acquired_samples where id='s'").fetchone()


@pytest.mark.parametrize("definition", [
    "event_id integer not null, sample_id text not null references acquired_samples(id), primary key(sample_id,event_id)",
    "sample_id text not null, event_id integer not null, primary key(sample_id,event_id)",
    "sample_id text not null references acquired_samples(id), event_id integer not null, primary key(event_id,sample_id)",
])
def test_invalid_positional_sample_link_is_never_accepted(tmp_path, definition):
    owner = EventStore(tmp_path)
    with owner._connect() as conn:
        conn.execute("drop table acquired_sample_events")
        conn.execute(f"create table acquired_sample_events({definition})")
        with pytest.raises(SchemaMigrationError, match="acquired_sample_events"):
            preflight_schema(conn, "main")


def test_retention_decisions_need_an_implicit_rowid(tmp_path):
    owner = EventStore(tmp_path)
    with owner._connect() as conn:
        conn.execute("alter table scene_activity_decisions add column rowid integer")
        with pytest.raises(SchemaMigrationError, match="scene_activity_decisions"):
            preflight_schema(conn, "main")


def test_redundant_binary_unique_key_does_not_change_volume_ownership():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("create table volume_identity(root text primary key,token text,external integer,"
                     "history_verified integer,unique(root,token))")
        migrate_schema(conn, "volume_identity")
        assert preflight_schema(conn, "volume_identity") == len(MIGRATIONS["volume_identity"])
