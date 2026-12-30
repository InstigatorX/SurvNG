"""Snapshot reference probes must use indexes.

``EventStore._delete_snapshot_if_unreferenced`` runs these probes while
holding the event-store lock that every camera's event writes share. On a
large production database a full scan of ``events`` held that lock for 5-10 s per replaced snapshot.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from survng.app.event_store import EventStore
from survng.app.event_store.store import SNAPSHOT_REFERENCE_SQL
from survng.app.main_database import MainDatabaseConnection


def _plan(db_path: Path, sql: str, parameters: tuple[str, ...]) -> list[str]:
    connection = sqlite3.connect(db_path)
    try:
        return [row[3] for row in connection.execute("explain query plan " + sql, parameters)]
    finally:
        connection.close()


def test_snapshot_reference_probes_search_indexes(tmp_path: Path) -> None:
    store = EventStore(tmp_path)

    steps = _plan(store.db_path, SNAPSHOT_REFERENCE_SQL, ("snapshots/gate/a.jpg",) * 7)

    # "SCAN CONSTANT ROW" is the table-less outer select of the exists() chain.
    table_scans = [
        step for step in steps
        if step.startswith("SCAN ") and step != "SCAN CONSTANT ROW"
    ]
    assert table_scans == []
    assert any("events USING" in step and "snapshot_path" in step for step in steps)


def test_replaced_snapshot_is_kept_while_referenced_and_deleted_after(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    snapshot = tmp_path / "snapshots" / "gate" / "cover.jpg"
    snapshot.parent.mkdir(parents=True)
    snapshot.write_bytes(b"jpeg")
    event = store.add_event("gate", "motion", snapshot_path=str(snapshot))

    store._delete_snapshot_if_unreferenced(str(snapshot))
    assert snapshot.exists()

    with sqlite3.connect(store.db_path) as connection:
        connection.execute("update events set snapshot_path = '' where id = ?", (event["id"],))
    store._delete_snapshot_if_unreferenced(str(snapshot))
    assert not snapshot.exists()


def test_reference_check_takes_the_writer_only_to_claim_and_decides_there(tmp_path: Path, monkeypatch) -> None:
    store = EventStore(tmp_path)
    kept, adopted = (tmp_path / "snapshots" / "gate" / name for name in ("kept.jpg", "adopted.jpg"))
    kept.parent.mkdir(parents=True)
    kept.write_bytes(b"jpeg")
    adopted.write_bytes(b"jpeg")
    store.add_event("gate", "motion", snapshot_path=str(kept))
    writers = []
    acquire = MainDatabaseConnection._acquire_writer

    def before_writer(conn):
        if not writers:
            writers.append(conn)
            # Another event takes the image between the look and the claim.
            store_event()
        acquire(conn)

    def store_event():
        with sqlite3.connect(store.db_path) as connection:
            connection.execute("update events set snapshot_path='snapshots/gate/adopted.jpg'")

    monkeypatch.setattr(MainDatabaseConnection, "_acquire_writer", before_writer)
    store._delete_snapshot_if_unreferenced(str(kept))
    assert kept.exists() and not writers
    store._delete_snapshot_if_unreferenced(str(adopted))
    assert writers and adopted.exists()
