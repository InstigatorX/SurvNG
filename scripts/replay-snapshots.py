#!/usr/bin/env python3
"""Replay snapshot expiry and paged WAL reads on disposable synthetic fixtures.

Run with PYTHONPATH=. python -B scripts/replay-snapshots.py --case all --rows 2048
Each row is one background path with two competing references. Only the cleanup case creates tiny test images.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from survng.app.event_store import EventStore

BOUNDARY = "1970-01-01T00:00:00+00:00"
NEXT_YEAR = "1971-01-01T00:00:00+00:00"
EVENT = ("insert into events(camera_id,kind,snapshot_path,created_at,snapshot_size_bytes) "
         "values ('e','motion',?,?,?)")
ASSET = ("insert into scene_snapshot_assets(snapshot_path,camera_id,created_at,snapshot_size_bytes) "
         "values (?,'a',?,?)")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def timed(action):
    start, cpu = time.perf_counter(), time.process_time()
    value = action()
    return value, {"wall_ms": round((time.perf_counter() - start) * 1000, 3),
                   "cpu_ms": round((time.process_time() - cpu) * 1000, 3)}


def fixture(root: Path, count: int) -> tuple[EventStore, list[str]]:
    store = EventStore(root)
    path = store.db_path.resolve(strict=True)
    require(path == root / "survng.sqlite3" and path.stat().st_nlink == 1, "fixture isolation")
    names = [f"snapshots/item-{i:05d}.jpg" for i in range(count)]
    # Events win ties on even keys. On odd keys the newer asset wins.
    with store._connect() as db:
        db.executemany(EVENT, ((p, BOUNDARY, 7) for p in names))
        db.executemany(ASSET, ((p, NEXT_YEAR if i % 2 else BOUNDARY, 9) for i, p in enumerate(names)))
    return store, names


def cleanup(store: EventStore, names: list[str]) -> dict:
    root = store.storage_dir
    images = root / "snapshots"
    images.mkdir(exist_ok=True)
    cover, claim, current = "snapshots/cover.jpg", "snapshots/claim.jpg", "snapshots/current.jpg"
    retained = [cover, claim, current]
    stale = []
    with store._connect() as db:
        for name in retained:
            (root / name).write_bytes(b"keep")
            event = db.execute(EVENT, (name, "1967", 4)).lastrowid
            alternate = str(root / name)
            if name == cover:
                db.execute(
                    "insert into event_cover_requirements "
                    "(event_id,state,deadline_epoch,available_at_epoch,payload_json,created_at,updated_at) "
                    "values (?,'pending',unixepoch()+300,0,json_object('snapshot_path',?),0,0)",
                    (event, alternate),
                )
            elif name == claim:
                db.execute("insert into media_deletion_claims values (?,'snapshot','9999')", (alternate,))
            else:
                db.execute(ASSET, (alternate, BOUNDARY, 4))
        for i in range(50):
            name = f"snapshots/old-{i:02d}.jpg"
            alternate = str(root / name)
            db.execute(EVENT, (name, "1968" if i % 2 else "1969", 7))
            db.execute(ASSET, (alternate, "1969", 9))
            winner = (alternate, 9) if i % 2 else (name, 7)
            stale.append(winner)
            (root / name).write_bytes(b"x" * winner[1])

    def select(cutoff: str, expected: list[tuple[str, int]]) -> dict:
        rows, metrics = timed(lambda: store._snapshot_retention_candidates(cutoff, 2000))
        require([tuple(row) for row in rows] == expected[:2000], "expiry winners, sizes or order")
        return dict(metrics, selected=len(rows), eligible=len(expected))

    # Different spellings of the same image may compete, but must never
    # consume two slots. Order by winning timestamp then by winning name.
    oldest = sorted(stale)
    boundary = [(str(root / current), 4)] + [(p, 7) for p in names[::2]]
    sparse = select(BOUNDARY, oldest)
    dense = select("1972", oldest + boundary + [(p, 9) for p in names[1::2]])
    result, cost = timed(lambda: store.apply_snapshot_retention(0, 100))
    require(result["selected_files"] == result["deleted_files"] == len(stale), "unlink count")
    require(result["deleted_bytes"] == sum(size for _, size in stale), "unlink bytes")
    require(not result["missing_files"] and not result["failed_files"], "cleanup failure")
    require({p: p.read_bytes() for p in images.iterdir()} == {root / p: b"keep" for p in retained},
            "protected or expired file mismatch")
    with store._connect() as db:
        kept = db.execute("select snapshot_path from events where snapshot_path!='' and created_at<?", (BOUNDARY,))
        require({row[0] for row in kept} == set(retained), "protected event references")
        require(not db.execute("select 1 from scene_snapshot_assets where created_at<?", (BOUNDARY,)).fetchone(),
                "dangling asset alias")
        claims = [row[0] for row in db.execute("select path from media_deletion_claims")]
        require(claims == [str(root / claim)], "lease ownership")
        require(db.execute("select count(*) from event_evidence_outbox").fetchone()[0] == len(stale),
                "expiry notification count")
    return dict(sparse=sparse, dense=dense, applied=dict(result, **cost), protected=len(retained))


def wal(store: EventStore, names: list[str]) -> dict:
    def expected(committed: int) -> dict:
        events = (len(names) + 1) // 2 + committed
        assets = len(names) // 2 + committed
        return dict(file_count=events + assets, bytes=7 * events + 9 * assets, unindexed_files=0,
                    expired_files=events + committed, expired_bytes=7 * events + 9 * committed,
                    per_camera=[dict(camera_id="a", file_count=assets, bytes=9 * assets),
                                dict(camera_id="e", file_count=events, bytes=7 * events)])

    connect = store._connect
    pages = {"events": 0, "assets": 0}
    readers = []
    metrics = {}

    def commit():
        with writer:
            writer.execute(EVENT, ("snapshots/z-event.jpg", "1969", 7))
            writer.execute(ASSET, ("snapshots/z-asset.jpg", "1969", 9))

    def checkpoint():
        row, cost = timed(lambda: writer.execute("pragma wal_checkpoint(passive)").fetchone())
        busy, frames, copied = row
        require(not busy and 0 <= copied <= frames, "passive checkpoint failed")
        return dict(cost, frames=frames, copied=copied)

    @contextmanager
    def observed():
        start = time.perf_counter()
        with connect() as reader:
            execute = reader.execute

            def intercept(sql, *args):
                if "group_concat" in sql:
                    source = "events" if "from events" in sql else "assets"
                    pages[source] += 1
                    if source == "events" and pages[source] == 2:
                        # Both inserts would be visible to subsequent pages
                        # if the reader lost its original transaction.
                        _, metrics["commit"] = timed(commit)
                        metrics["during"] = checkpoint()
                return execute(sql, *args)

            with patch.object(reader, "execute", intercept):
                yield reader
        readers.append(round((time.perf_counter() - start) * 1000, 3))

    with closing(sqlite3.connect(store.db_path.as_uri() + "?mode=rw", uri=True)) as writer:
        require(writer.execute("pragma journal_mode").fetchone()[0] == "wal", "WAL unavailable")
        with patch.object(store, "_connect", observed):
            before, metrics["interleaved"] = timed(lambda: store.snapshot_retention_plan(365 * 86400))
        require(len(readers) == 1 and min(pages.values()) >= 2, "expected one paged reader")
        require(before == expected(0), "mixed rollup generations")
        during = metrics["during"]
        require(during["frames"] > during["copied"], "reader did not retain WAL frames")
        released = metrics["released"] = checkpoint()
        require(released["frames"] == released["copied"] > during["copied"],
                "reader release did not unblock checkpoint")
        after, metrics["fresh"] = timed(lambda: store.snapshot_retention_plan(365 * 86400))
        require(after == expected(1), "fresh reader missed committed rows")
        require(writer.execute("pragma quick_check").fetchone()[0] == "ok", "fixture integrity")
    return dict(metrics, page_queries=pages, reader_ms=readers[0],
                before_files=before["file_count"], after_files=after["file_count"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=("all", "cleanup", "wal"), default="all")
    parser.add_argument("--rows", type=int, default=2048)
    args = parser.parse_args()
    if not 1025 <= args.rows <= 16384:
        parser.error("rows must be between 1025 and 16384 to exercise multiple bounded pages")
    result = {"schema": 1, "rows": args.rows, "method": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    for scenario in (cleanup, wal):
        if args.case in ("all", scenario.__name__):
            with tempfile.TemporaryDirectory(prefix="snapshot-replay-") as folder:
                result[scenario.__name__] = scenario(*fixture(Path(folder).resolve(), args.rows))
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
