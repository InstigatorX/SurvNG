"""Differential checks of the public semantic search against its exact scan."""
import sqlite3
from contextlib import closing
from unittest.mock import patch

import numpy as np
import pytest

from survng.app.events import EventStore
from survng.app.schema_migrations import MIGRATIONS, preflight_schema
from survng.app.semantic_search import SemanticEvidence, SemanticIndex, SemanticModelIdentity


MODEL = SemanticModelIdentity("test", "gen", "prep", 3)
OTHER = SemanticModelIdentity("test", "other", "prep", 3)


def _corpus(tmp_path, domain="standalone"):
    if domain == "standalone":
        path = tmp_path / "projection.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.executescript("create table events(id integer primary key);insert into events values(1),(2),(3);")
    else:
        with patch.dict(MIGRATIONS, main=MIGRATIONS["main"][:domain]):
            store = EventStore(tmp_path)
        path = store.db_path
        with store._connect() as db:
            db.executemany("insert into events(id,camera_id,kind,created_at,snapshot_path) "
                           "values(?,'test','motion','2026-01-01T00:00:00','synthetic')", [(1,), (2,), (3,)])
    index = SemanticIndex(path)
    records = [SemanticEvidence(i, "test", "2026-01-01T00:00:00", "full_frame", "frame", "synthetic")
               for i in (1, 2)]
    index.upsert(records, [[1, 0, 0], [0, 1, 0]], MODEL)
    index.upsert(records[:1], [[0, 0, 1]], OTHER)
    return index


def _scores(index, identity=MODEL):
    return [(h.event_id, h.score) for h in index.search([1, 0, 0], identity)]


def _check(index, identity=MODEL):
    first = _scores(index, identity)
    with patch.object(index, "_vector_cache_locked", return_value=None):
        assert first == _scores(index, identity)
    return first


@pytest.mark.parametrize("domain", ["standalone", 5, 6])
def test_same_id_external_rewrite_and_cascade_use_current_snapshot(tmp_path, domain):
    index = _corpus(tmp_path, domain)
    assert _check(index) == [(1, 1.0), (2, 0.0)]
    with closing(sqlite3.connect(index.database_path)) as writer:
        writer.execute("pragma foreign_keys=on")
        writer.execute("update semantic_embeddings set embedding_blob=? where id=1",
                       (np.array([-1, 0, 0], np.float16).tobytes(),))
        writer.commit()
        assert _check(index) == [(2, 0.0), (1, -1.0)]
        assert _check(index, OTHER) == [(1, 0.0)]
        assert _check(index) == [(2, 0.0), (1, -1.0)]
        writer.execute("delete from events where id=2")
        writer.commit()
        assert _check(index) == [(1, -1.0)]
        if domain == "standalone":
            assert writer.execute("pragma user_version").fetchone() == (0,)
            assert not writer.execute("select 1 from sqlite_schema where name='schema_migrations'").fetchone()
        else:
            assert preflight_schema(writer, "main") == domain
            if domain < 6:
                assert not writer.execute("select 1 from sqlite_schema where name='semantic_cache_blocks'").fetchone()


@pytest.mark.parametrize("alias", ["rowid", "oid", "_rowid_", "id"])
def test_cross_block_replacement_preserves_count_and_maximum(tmp_path, alias):
    index = _corpus(tmp_path)
    with closing(sqlite3.connect(index.database_path)) as writer:
        writer.execute("pragma recursive_triggers=off")
        writer.execute("update semantic_embeddings set id=id*512")
        writer.commit()
        assert _check(index) == [(1, 1.0), (2, 0.0)]
        writer.execute(f"update or replace semantic_embeddings set {alias}=512, model_fingerprint='gen' "
                       "where id=1536")
        writer.commit()
        assert sorted(_check(index)) == [(1, 0.0), (2, 0.0)]
        assert not _check(index, OTHER)


def test_cache_reuse_requires_live_triggers_and_no_new_changes(tmp_path):
    index = _corpus(tmp_path, 6)
    index.warm_search_cache(MODEL)
    with patch.object(index, "_generation_signature", wraps=index._generation_signature) as scan:
        assert _scores(index) == [(1, 1.0), (2, 0.0)]
        scan.assert_not_called()
    with closing(sqlite3.connect(index.database_path)) as writer:
        writer.execute("drop trigger semantic_stamp_update")
        writer.execute("create trigger semantic_stamp_update after update on semantic_embeddings begin select 1; end")
        writer.execute("update semantic_embeddings set embedding_blob=? where id=1",
                       (np.array([-1, 0, 0], np.float16).tobytes(),))
        writer.commit()
        assert _check(index) == [(2, 0.0), (1, -1.0)]
        assert index.search_cache_status()["state"] == "fallback"
        with pytest.raises(sqlite3.DatabaseError, match="incompatible semantic"):
            SemanticIndex(index.database_path)
        writer.execute("drop trigger semantic_stamp_update")
    assert _check(SemanticIndex(index.database_path)) == [(2, 0.0), (1, -1.0)]


def test_cache_key_distinguishes_colons_in_standalone_fingerprints(tmp_path):
    index = _corpus(tmp_path)
    first = SemanticModelIdentity("test", "one:two", "three", 3)
    second = SemanticModelIdentity("test", "one", "two:three", 3)
    assert first.generation == second.generation  # The display label is not a database key.
    items = [SemanticEvidence(i, "test", "2026-01-01T00:00:00", "full_frame", "frame", "synthetic")
             for i in (1, 2)]
    index.upsert(items, [[1, 0, 0], [0, 1, 0]], first)
    index.upsert(items[:1], [[0, 1, 0]], second)
    index.warm_search_cache(first)
    assert _check(index, first) == [(1, 1.0), (2, 0.0)]
    assert _check(index, second) == [(1, 0.0)]
    assert index.search_cache_status(second)["generation"] == second.generation
    assert _check(index, first) == [(1, 1.0), (2, 0.0)]


def test_interrupted_direct_scan_releases_snapshot_while_traceback_survives(tmp_path):
    index = _corpus(tmp_path, 5)  # Direct scan regardless of the wall clock.
    index.VECTOR_LOAD_BATCH_ROWS = 1
    with closing(sqlite3.connect(index.database_path)) as writer:
        writer.execute("update semantic_embeddings set embedding_size='bad' where model_fingerprint='gen'")
        writer.commit()
        writer.execute("pragma wal_checkpoint(passive)").fetchone()
        with pytest.raises(ValueError) as error:
            index.search([1, 0, 0], MODEL, end_at="2026-01-02")
        writer.execute("update semantic_embeddings set embedding_size=3 where model_fingerprint='gen'")
        writer.commit()
        busy, committed, copied = writer.execute("pragma wal_checkpoint(passive)").fetchone()
        assert error.traceback and not busy and committed == copied > 0
    assert _check(index) == [(1, 1.0), (2, 0.0)]
