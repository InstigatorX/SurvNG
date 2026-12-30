"""Exercise the real, multi-connection store constructors on a new database."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from survng.app.events import EventStore
from survng.app.schema_bootstrap import schema_bootstrap
from survng.app.schema_migrations import MIGRATIONS, preflight_schema
from survng.app.speech.store import SpeechStore
from survng.app.volume_identity import VolumeIdentityStore


@pytest.mark.parametrize("factory, domain", [(EventStore, "main"), (SpeechStore, "speech")])
def test_concurrent_first_start(tmp_path, factory, domain):
    start = Barrier(4, timeout=10)

    def open_store():
        start.wait()
        store = factory(tmp_path)
        with store._connect() as conn:
            version = preflight_schema(conn, domain)
            if domain == "speech" and not store.fts_enabled:
                assert not conn.execute("select 1 from pragma_module_list where name='fts5'").fetchone()
                return version == 1
            return version == len(MIGRATIONS[domain])

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(open_store) for _ in range(4)]
        assert all(f.result(timeout=15) for f in futures)


def test_guard_releases_after_failure(tmp_path):
    path = tmp_path / "test.sqlite3"
    with pytest.raises(TimeoutError):
        with schema_bootstrap(path):
            with schema_bootstrap(path, timeout=0):
                pytest.fail("second opener raced the first")
    with schema_bootstrap(path, timeout=0):
        assert not path.exists()


def test_identity_adoption_keeps_token_and_closes_connection(tmp_path):
    import sqlite3
    path = tmp_path / "volume-identity.sqlite3"
    with sqlite3.connect(path) as old:
        old.execute("create table volume_identity(root text primary key, token text, external integer)")
        old.execute("insert into volume_identity values(?, 'original', 1)", (str(tmp_path),))
    old.close()
    for _ in range(2):
        store = VolumeIdentityStore(path)
        assert store.get(tmp_path).token == "original"
        with store._connect() as conn:
            assert preflight_schema(conn, "volume_identity") == len(MIGRATIONS["volume_identity"])
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("select 1")
