import sqlite3
from pathlib import Path

import pytest

from survng.app.main_database import ClosingDatabaseConnection
from survng.app.schema_migrations import MIGRATIONS, SchemaMigrationError
from survng.app.speech.store import SpeechStore


def _chunk(
    store: SpeechStore,
    conversation_id: str,
    index: int,
    *,
    text: str = "",
    status: str = "done",
    final: bool = False,
    interrupted: bool = False,
    camera_id: str = "door",
    offset: int = 0,
) -> int:
    start = 100 + offset + index * 29
    row_id = store.insert_segment(
        camera_id=camera_id, started_at=start, ended_at=start + 30,
        peak_probability=0.9, status=status, conversation_id=conversation_id,
        chunk_index=index, final=final, interrupted=interrupted,
    )
    if text:
        store.set_transcript(
            row_id, status=status, text=text, language="en",
            score=None, model="tiny.en", device="CPU",
        )
    return row_id


def test_conversation_search_returns_whole_group_without_moving_its_cursor(tmp_path: Path) -> None:
    store = SpeechStore(tmp_path)
    first = _chunk(store, "one", 0, text="Bring the Blue box")
    other = _chunk(store, "two", 0, text="Talk later", final=True, camera_id="garage")
    _chunk(store, "one", 1, text="blue box downstairs.", final=True)
    _chunk(store, "filler", 0, text="Thanks for watching!", status="low_confidence", final=True)

    page = store.list_segments(view="conversation", statuses=["done"], limit=1)
    assert [item["id"] for item in page] == [other]
    [conversation] = store.list_segments(view="conversation", before_id=other)
    assert conversation["id"] == first
    assert conversation["text"] == "Bring the Blue box downstairs."
    assert conversation["duration_seconds"] == 59
    assert conversation["chunk_count"] == 2
    assert conversation["conversation_open"] is False
    assert conversation["transcript_gaps"] == []

    for fts_enabled in (store.fts_enabled, False):
        store.fts_enabled = fts_enabled
        assert store.list_segments(view="conversation", query="Bring downstairs") == [conversation]
        assert store.list_segments(view="conversation", query="watching") == []
    assert store.list_segments(view="conversation", query="downstairs", camera_ids=["garage"]) == []


def test_conversation_gaps_keep_partial_text_across_failures_and_retention(tmp_path: Path) -> None:
    store = SpeechStore(tmp_path)
    first = _chunk(store, "one", 0, text="Turn the lights.")
    _chunk(store, "one", 1, status="skipped")
    expired = _chunk(store, "one", 2, text="A private detail.")
    _chunk(store, "one", 3, status="no_text")
    last = _chunk(store, "one", 4, text="the lights off.", final=True, interrupted=True)
    store.expire_content([expired])
    assert not store.set_transcript(
        expired, status="done", text="Another private detail.",
        language="en", score=None, model="tiny.en", device="CPU",
    )
    [partial] = store.list_segments(view="conversation")
    assert partial["text"] == "Turn the lights. […] the lights off."

    store.delete_segments([first])
    [conversation] = store.list_segments(view="conversation")
    assert conversation["status"] == "done"
    assert conversation["text"] == "the lights off."
    assert [gap["reason"] for gap in conversation["transcript_gaps"]] == [
        "missing", "skipped", "expired", "interrupted",
    ]
    assert not conversation["conversation_open"]
    assert not store.list_segments(view="conversation", query="private")

    store.delete_segments([last])
    [conversation] = store.list_segments(view="conversation")
    assert not conversation["conversation_open"]
    assert conversation["transcript_gaps"][-1]["reason"] == "missing"


def test_restart_closes_open_conversations_and_preserves_complete_ones(tmp_path: Path) -> None:
    store = SpeechStore(tmp_path)
    _chunk(store, "closed", 0, text="Already complete.", final=True)
    first = _chunk(store, "open", 0, text="Keep this text.")
    _chunk(store, "open", 1, status="queued")

    [conversation, _] = store.list_segments(view="conversation")
    assert conversation["conversation_open"]
    assert conversation["status"] == "queued"

    store = SpeechStore(tmp_path)
    store.abandon_pending("restart")
    store.close_unfinished_conversations()
    [conversation, closed] = store.list_segments(view="conversation")
    assert conversation["id"] == first
    assert conversation["text"] == "Keep this text."
    assert not conversation["conversation_open"]
    assert [gap["reason"] for gap in conversation["transcript_gaps"]] == ["skipped", "interrupted"]
    assert not closed["transcript_gaps"]


def test_legacy_segment_and_incident_timing_views_stay_distinct(tmp_path: Path) -> None:
    store = SpeechStore(tmp_path)
    legacy = store.insert_segment(
        camera_id="door", started_at=90, ended_at=92, peak_probability=0.9, status="detected",
    )
    utterance = store.insert_segment(
        camera_id="door", started_at=103, ended_at=105, peak_probability=0.9,
        status="detected", transcript_in_conversation=True,
    )
    chunk = _chunk(store, "one", 0, text="Hello there.", final=True)
    assert [row["id"] for row in store.list_segments()] == [utterance, legacy]
    assert [row["id"] for row in store.list_segments(view="transcript", start=102, end=110)] == [chunk]
    assert [row["id"] for row in store.list_segments(view="conversation")] == [chunk, legacy]
    assert store.timing_rows("door", 90, 150) == [
        (legacy, 90.0, 92.0, "detected", False),
        (utterance, 103.0, 105.0, "detected", True),
    ]


def test_schema_migration_preserves_legacy_transcripts(tmp_path: Path) -> None:
    database = sqlite3.connect(tmp_path / "speech.sqlite3")
    try:
        database.executescript(
            """
            create table speech_metadata (key text primary key, value text not null);
            insert into speech_metadata values ('schema_version', '3');
            create table speech_segments (
                id integer primary key autoincrement,
                camera_id text not null,
                started_at real not null,
                ended_at real not null,
                peak_probability real not null default 0,
                status text not null,
                text text collate nocase not null default '',
                language text not null default '',
                score real,
                model text not null default '',
                device text not null default '',
                reason text not null default '',
                created_at real not null,
                updated_at real not null,
                content_expired integer not null default 0,
                voiced_dbfs real,
                noise_dbfs real
            );
            insert into speech_segments
                (camera_id, started_at, ended_at, status, text, created_at, updated_at, voiced_dbfs)
            values ('door', 90, 92, 'done', 'Original transcript', 90, 92, -37);
            """
        )
    finally:
        database.close()
    store = SpeechStore(tmp_path)
    [segment] = store.list_segments(view="conversation")
    assert segment["text"] == "Original transcript"
    assert segment["voiced_dbfs"] == -37
    assert "conversation_id" not in segment
    assert store.get(segment["id"]) == segment

    assert store.list_segments(query="Original") == [segment]
    if store.fts_enabled:
        with store._connect() as conn:
            # Measure a no-op before FTS has pending writes to flush.
            before = conn.total_changes
            conn.execute("update speech_segments set text=text, updated_at=99")
            assert conn.total_changes == before + 1
            # A non-binary source collation may consider different text equal.
            before = conn.total_changes
            conn.execute("update speech_segments set text='ORIGINAL transcript'")
            assert conn.total_changes > before + 1
    assert store.expire_content([segment["id"]]) == 1
    assert store.list_segments(query="Original") == []


@pytest.mark.parametrize("alias", ["id", "rowid", "_rowid_", "oid"])
def test_fts_follows_rowid_changes_before_expiry(tmp_path, alias):
    store = SpeechStore(tmp_path)
    if not store.fts_enabled:
        pytest.skip("Requires FTS5")
    first = _chunk(store, "one", 0, text="Needle", final=True)
    moved = first + 100
    with store._connect() as conn:
        conn.execute(f"update speech_segments set {alias}=? where id=?", (moved, first))
    assert store.list_segments(query="Needle", view="transcript") == [store.get(moved)]
    with store._connect() as conn:
        conn.execute("insert into speech_segments_fts(speech_segments_fts,rank) values('integrity-check',1)")
    assert store.expire_content([moved]) == 1
    assert not store.list_segments(query="Needle", view="transcript")


def _text_only_update_trigger(conn):
    conn.execute("drop trigger speech_segments_au")
    conn.execute(next(
        sql for sql in MIGRATIONS["speech"][1].sql if sql.startswith("create trigger speech_segments_au")
    ))


def _previous_store(tmp_path: Path) -> SpeechStore:
    store = SpeechStore(tmp_path)
    if not store.fts_enabled:
        pytest.skip("Upgrade to FTS5 requires a build with FTS5")
    _chunk(store, "old", 0, text="Existing transcript", final=True)
    with store._connect() as conn:
        # A v1 ledger with triggers but no postings for the external content.
        _text_only_update_trigger(conn)
        conn.execute("delete from schema_migrations where version > 1")
        conn.execute("pragma user_version=1")
        conn.execute("insert into speech_segments_fts(speech_segments_fts) values('delete-all')")
    return store


def test_fts_repair_and_restart(tmp_path: Path, monkeypatch) -> None:
    old = _previous_store(tmp_path)
    assert old.list_segments(view="conversation", query="Existing") == []
    statements = []
    original = SpeechStore._connect

    def traced_connect(self):
        conn = original(self)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(SpeechStore, "_connect", traced_connect)
    store = SpeechStore(tmp_path)
    [hit] = store.list_segments(view="conversation", query="Existing")
    assert store.fts_enabled
    assert any("'rebuild'" in sql for sql in statements)
    with store._connect() as conn:
        assert conn.execute("pragma user_version").fetchone()[0] == 2
    statements.clear()
    store = SpeechStore(tmp_path)
    assert not any("'rebuild'" in sql for sql in statements)
    assert not any("drop trigger" in sql.lower() for sql in statements)
    assert any("'integrity-check'" in sql for sql in statements)
    assert store.delete_segments([hit["id"]]) == 1
    assert store.list_segments(view="conversation", query="Existing") == []


def test_upgrade_original_v2_update_trigger_preserves_receipt_and_postings(tmp_path, monkeypatch):
    store = SpeechStore(tmp_path)
    if not store.fts_enabled:
        pytest.skip("Requires FTS5")
    first = _chunk(store, "one", 0, text="Needle", final=True)
    with store._connect() as conn:
        history = conn.execute("select * from schema_migrations order by version").fetchall()
        assert history[1][3] == "7550c057812a53600df55797e7eb53175284b425e032498c4b35ddfa957b7a0f"
        _text_only_update_trigger(conn)
    original = ClosingDatabaseConnection.execute

    def no_rebuild(conn, sql, parameters=()):
        assert "'rebuild'" not in sql
        return original(conn, sql, parameters)

    monkeypatch.setattr(ClosingDatabaseConnection, "execute", no_rebuild)
    store = SpeechStore(tmp_path)
    with store._connect() as conn:
        assert conn.execute("select * from schema_migrations order by version").fetchall() == history
        conn.execute("update speech_segments set rowid=rowid+1")
    assert store.list_segments(query="Needle", view="transcript") == [store.get(first + 1)]
    assert store.delete_segments([first + 1]) == 1


@pytest.mark.parametrize("damage", [
    "drop table speech_segments_fts",
    "drop trigger speech_segments_au",
    "insert into speech_segments_fts(speech_segments_fts) values('delete-all')",
])
def test_repair_damaged_fts_after_adoption(tmp_path: Path, damage: str) -> None:
    store = SpeechStore(tmp_path)
    if not store.fts_enabled:
        pytest.skip("Requires FTS5")
    segment = _chunk(store, "one", 0, text="Needle", final=True)
    with store._connect() as conn:
        conn.execute(damage)
    store = SpeechStore(tmp_path)
    assert store.list_segments(query="Needle", view="transcript")[0]["id"] == segment
    with store._connect() as conn:
        conn.execute("update speech_segments set oid=oid+1")
    assert store.list_segments(query="Needle", view="transcript") == [store.get(segment + 1)]
    assert store.expire_content([segment + 1]) == 1
    assert store.list_segments(view="transcript", query="Needle") == []


@pytest.mark.parametrize("fail_after", ["'rebuild'", "when old.id"])
def test_interrupted_fts_rebuild_is_never_stamped(tmp_path: Path, monkeypatch, fail_after) -> None:
    store = _previous_store(tmp_path)
    with store._connect() as conn:
        previous = conn.execute("select sql from sqlite_schema where name='speech_segments_au'").fetchone()[0]
    original = ClosingDatabaseConnection.execute

    def interrupted(conn, sql, parameters=()):
        cursor = original(conn, sql, parameters)
        if fail_after in sql:
            raise sqlite3.OperationalError("interrupted")
        return cursor

    with monkeypatch.context() as patch:
        patch.setattr(ClosingDatabaseConnection, "execute", interrupted)
        with pytest.raises(sqlite3.OperationalError, match="interrupted"):
            SpeechStore(tmp_path)
    with store._connect() as conn:
        assert conn.execute("pragma user_version").fetchone()[0] == 1
        assert conn.execute("select count(*) from schema_migrations").fetchone()[0] == 1
        assert conn.execute("select sql from sqlite_schema where name='speech_segments_au'").fetchone()[0] == previous
    assert store.list_segments(view="conversation", query="Existing") == []
    assert SpeechStore(tmp_path).list_segments(view="conversation", query="Existing")


@pytest.mark.parametrize("adopted", [False, True])
def test_fts_unavailable_keeps_writes_safe_until_next_upgrade(tmp_path: Path, monkeypatch, adopted: bool) -> None:
    if adopted:
        store = SpeechStore(tmp_path)
        if not store.fts_enabled:
            pytest.skip("Requires FTS5 to exercise the transition")
        _chunk(store, "old", 0, text="Existing transcript", final=True)
    else:
        store = _previous_store(tmp_path)
    original = ClosingDatabaseConnection.execute

    def without_fts(conn, sql, parameters=()):
        if "speech_segments_fts" in sql and ("insert into" in sql or "create virtual table" in sql):
            raise sqlite3.OperationalError("no such module: fts5")
        return original(conn, sql, parameters)

    with monkeypatch.context() as patch:
        patch.setattr(ClosingDatabaseConnection, "execute", without_fts)
        store = SpeechStore(tmp_path)
        assert not store.fts_enabled
        [old] = store.list_segments(view="transcript", query="Existing")
        assert store.expire_content([old["id"]]) == 1
        discard = _chunk(store, "discard", 0, text="Temporary", final=True)
        assert store.delete_segments([discard]) == 1
        segment = _chunk(store, "new", 0, text="Fallback synthetic transcript", final=True)
        expected = store.list_segments(view="transcript", query="transcript fallback")
        assert [row["id"] for row in expected] == [segment]
        with store._connect() as conn:
            assert conn.execute("pragma user_version").fetchone()[0] == (2 if adopted else 1)
            assert not conn.execute(
                "select name from sqlite_master where type='trigger' and tbl_name='speech_segments'"
            ).fetchall()
    store = SpeechStore(tmp_path)
    assert store.fts_enabled
    assert store.list_segments(view="transcript", query="transcript fallback") == expected
    assert not store.list_segments(view="transcript", query="Temporary")
    assert store.list_segments(view="transcript", query="Existing") == []
    assert store.list_segments(view="transcript", query="Fallback")[0]["id"] == segment
    assert store.delete_segments([segment]) == 1


@pytest.mark.parametrize("name, event, body", [
    ("speech_segments_ai", "insert", "begin select 1; end"),
    ("speech_segments_ad", "delete", "begin select null; end"),
    ("speech_segments_au", "update of text", "when 0 begin "
     "insert into speech_segments_fts(rowid, text) values (new.id, new.text); end"),
])
def test_repairs_inert_triggers_even_when_postings_current(tmp_path, name, event, body):
    store = SpeechStore(tmp_path)
    if not store.fts_enabled:
        pytest.skip("Requires FTS5")
    first = _chunk(store, "one", 0, text="Original")
    with store._connect() as conn:
        conn.execute(f"drop trigger {name}")
        conn.execute(f"create trigger {name} after {event} on speech_segments {body}")
        history = conn.execute("select * from schema_migrations").fetchall()

    store = SpeechStore(tmp_path)
    tail = _chunk(store, "one", 1, text="Ending", final=True)
    assert store.set_transcript(
        first, status="done", text="Changed", language="en", score=None, model="tiny", device="cpu",
    )
    assert not store.list_segments(query="Original", view="conversation")
    [conversation] = store.list_segments(query="Changed Ending", view="conversation")
    assert conversation["id"] == first and not conversation["conversation_open"]
    assert store.delete_segments([tail]) == 1
    assert not store.list_segments(query="Ending", view="conversation")
    with store._connect() as conn:
        conn.execute("insert into speech_segments_fts(speech_segments_fts,rank) values('integrity-check',1)")
        assert conn.execute("select * from schema_migrations").fetchall() == history
    [reopened] = SpeechStore(tmp_path).list_segments(query="Changed", view="conversation")
    assert reopened["transcript_gaps"][-1]["reason"] == "missing"


def test_stale_postings_with_intact_trigger_definitions_and_row_count(tmp_path):
    store = SpeechStore(tmp_path)
    if not store.fts_enabled:
        pytest.skip("Requires FTS5")
    first = _chunk(store, "one", 0, text="Before", final=True)
    with store._connect() as conn:
        trigger = conn.execute("select sql from sqlite_schema where name='speech_segments_au'").fetchone()[0]
        conn.execute("drop trigger speech_segments_au")
        conn.execute("update speech_segments set text='After' where id=?", (first,))
        conn.execute(trigger)
        assert conn.execute("select count(*) from speech_segments_fts").fetchone()[0] == 1
    assert not store.list_segments(query="After", view="transcript")
    repaired = SpeechStore(tmp_path)
    assert not repaired.list_segments(query="Before", view="transcript")
    assert repaired.list_segments(query="After", view="transcript") == [store.get(first)]


@pytest.mark.parametrize("replacement", [
    "drop table speech_segments_fts; create table speech_segments_fts(text)",
    "drop table speech_segments_fts; create view speech_segments_fts as select * from speech_segments",
    "drop table speech_segments_fts; create virtual table speech_segments_fts using fts5(text)",
    "drop table speech_segments_fts; create virtual table speech_segments_fts "
    "using fts5(text, content='other', content_rowid='id')",
    "drop trigger speech_segments_ai; create trigger speech_segments_ai after insert on other begin select 1; end",
    "drop trigger speech_segments_ad; create trigger speech_segments_ad after delete on speech_segments "
    "begin insert into other(text) values(old.text); end",
])
def test_colliding_fts_objects_rejected_before_repair(tmp_path, replacement):
    store = _previous_store(tmp_path)
    with store._connect() as conn:
        conn.execute("create table other(id integer primary key, text text)")
        conn.executescript(replacement)
        schema = conn.execute("select * from sqlite_schema").fetchall()
        source = conn.execute("select * from speech_segments").fetchall()
    with pytest.raises(SchemaMigrationError, match="speech_segments_"):
        SpeechStore(tmp_path)
    with store._connect() as conn:
        assert conn.execute("select * from sqlite_schema").fetchall() == schema
        assert conn.execute("select * from speech_segments").fetchall() == source
        assert conn.execute("pragma user_version").fetchone()[0] == 1


def test_reject_incompatible_content_rowid_after_restore(tmp_path):
    store = SpeechStore(tmp_path)
    with store._connect() as conn:
        conn.execute("alter table speech_segments rename to saved")
        conn.execute("create table speech_segments as select * from saved")
    with pytest.raises(SchemaMigrationError, match="speech_segments.id"):
        SpeechStore(tmp_path)


def test_first_open_without_fts_still_adopts_source_and_supports_retention(tmp_path, monkeypatch):
    original = ClosingDatabaseConnection.execute

    def no_module(conn, sql, parameters=()):
        if "create virtual table" in sql:
            raise sqlite3.OperationalError("no such module: fts5")
        return original(conn, sql, parameters)

    with monkeypatch.context() as patch:
        patch.setattr(ClosingDatabaseConnection, "execute", no_module)
        store = SpeechStore(tmp_path)
        assert not store.fts_enabled
        prefix = _chunk(store, "one", 0, text="First")
        tail = _chunk(store, "one", 1, text="Second", final=True)
        kept = _chunk(store, "two", 0, text="Kept", final=True)
        assert store.expire_content([prefix]) == 1
        assert store.delete_segments([tail]) == 1
        assert store.list_segments(query="Kept", view="transcript") == [store.get(kept)]
        with store._connect() as conn:
            assert conn.execute("pragma user_version").fetchone()[0] == 1
            assert not conn.execute("select 1 from sqlite_schema where name='speech_segments_fts'").fetchone()
            available = conn.execute("select 1 from pragma_module_list where name='fts5'").fetchone()

    restored = SpeechStore(tmp_path)
    assert restored.fts_enabled == bool(available)
    assert restored.list_segments(query="Kept", view="transcript") == [store.get(kept)]
    assert not restored.list_segments(query="First", view="transcript")
    assert not restored.list_segments(query="Second", view="transcript")


def test_interrupted_post_restore_repair_rolls_back_ddl_and_retries(tmp_path, monkeypatch):
    store = SpeechStore(tmp_path)
    if not store.fts_enabled:
        pytest.skip("Requires FTS5")
    segment = _chunk(store, "test", 0, text="Retained", final=True)
    with store._connect() as conn:
        conn.execute("drop trigger speech_segments_au")
        history = conn.execute("select * from schema_migrations").fetchall()
    original = ClosingDatabaseConnection.execute

    def interrupted(conn, sql, parameters=()):
        if "'integrity-check'" in sql:
            raise sqlite3.OperationalError("disk I/O error")
        return original(conn, sql, parameters)

    with monkeypatch.context() as patch:
        patch.setattr(ClosingDatabaseConnection, "execute", interrupted)
        with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
            SpeechStore(tmp_path)
    with store._connect() as conn:
        assert conn.execute("select * from schema_migrations").fetchall() == history
        assert not conn.execute("select 1 from sqlite_schema where name='speech_segments_au'").fetchone()
    restored = SpeechStore(tmp_path)
    assert restored.list_segments(query="Retained", view="transcript") == [store.get(segment)]
    assert restored.expire_content([segment]) == 1
    assert not restored.list_segments(query="Retained", view="transcript")
