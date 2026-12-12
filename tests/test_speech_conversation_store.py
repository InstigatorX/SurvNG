import sqlite3
from pathlib import Path

import pytest

from survng.app.main_database import ClosingDatabaseConnection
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
                text text not null default '',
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
    assert store.expire_content([segment["id"]]) == 1
    assert store.list_segments(query="Original") == []


def _previous_store(tmp_path: Path) -> SpeechStore:
    store = SpeechStore(tmp_path)
    if not store.fts_enabled:
        pytest.skip("Upgrade to FTS5 requires a build with FTS5")
    _chunk(store, "old", 0, text="Existing transcript", final=True)
    with store._connect() as conn:
        # A v1 ledger with triggers but no postings for the external content.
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
    assert store.delete_segments([hit["id"]]) == 1
    assert store.list_segments(view="conversation", query="Existing") == []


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
    assert store.expire_content([segment]) == 1
    assert store.list_segments(view="transcript", query="Needle") == []


def test_interrupted_fts_rebuild_is_never_stamped(tmp_path: Path, monkeypatch) -> None:
    store = _previous_store(tmp_path)
    original = ClosingDatabaseConnection.execute

    def interrupted(conn, sql, parameters=()):
        cursor = original(conn, sql, parameters)
        if "'rebuild'" in sql:
            raise sqlite3.OperationalError("interrupted")
        return cursor

    with monkeypatch.context() as patch:
        patch.setattr(ClosingDatabaseConnection, "execute", interrupted)
        with pytest.raises(sqlite3.OperationalError, match="interrupted"):
            SpeechStore(tmp_path)
    with store._connect() as conn:
        assert conn.execute("pragma user_version").fetchone()[0] == 1
        assert conn.execute("select count(*) from schema_migrations").fetchone()[0] == 1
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
        segment = _chunk(store, "new", 0, text="Fallback transcript", final=True)
        with store._connect() as conn:
            assert conn.execute("pragma user_version").fetchone()[0] == (2 if adopted else 1)
            assert not conn.execute(
                "select name from sqlite_master where type='trigger' and tbl_name='speech_segments'"
            ).fetchall()
    store = SpeechStore(tmp_path)
    assert store.fts_enabled
    assert store.list_segments(view="transcript", query="Existing") == []
    assert store.list_segments(view="transcript", query="Fallback")[0]["id"] == segment
    assert store.delete_segments([segment]) == 1
