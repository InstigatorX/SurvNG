#!/usr/bin/env python3
"""Exercise SurvNG on fresh private fixtures. Run with PYTHONPATH=. from the revision under test.

The only checkpoint calls are on the synthetic WAL fixture. No operator data,
database paths, host clock changes, network streams or actual video required.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sqlite3
import statistics
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from survng.app import recording_retention
from survng.app.config import RecordingRetentionConfig
from survng.app.event_store import EventStore
from survng.app.recorder import Recorder


def require(condition: bool, msg: str) -> None:
    if not condition:
        raise RuntimeError(msg)


def elapsed(start: float) -> float:
    return round(1000 * (time.perf_counter() - start), 3)


def recording(root: Path, count: int, seed: int) -> dict:
    store = EventStore(root)
    cfg = RecordingRetentionConfig(main_days=1, cleanup_batch_files=100)
    recorder = Recorder(
        "ffmpeg", root, retention_config=cfg,
        protected_recording_paths=store.protected_recording_paths,
        protected_recording_subset=store.protected_recording_subset,
    )
    service = recorder.retention
    # Do not let available capacity on the machine select the test policy.
    service._location_usage = lambda: []
    base = datetime(2025, 1, 5, tzinfo=timezone.utc)
    rng = random.Random(seed)
    files: list[Path] = []
    for i in range(count):
        stamp = base + timedelta(seconds=10 * i)
        path = root / "recordings" / "test" / stamp.strftime("%Y-%m-%d/%H/%Y%m%d-%H%M%S%z.mp4")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(rng.randbytes(64))
        files.append(path)

    def indexed() -> set[str]:
        with recorder._index_connection() as db:
            return {row[0] for row in db.execute("select path from recordings")}

    def ingest(group: list[Path]) -> None:
        rows = recorder._recording_rows_for_files("test", "main", group)
        recorder._store_recording_rows("test", "main", rows)

    def choose(now: float, quota: int = 0) -> list[str]:
        return [row["path"] for row in service._candidates(
            service.plan(now_epoch=now), now_epoch=now,
            quota_reclaim_bytes=quota, free_reclaim_by_location={},
        )]

    started = time.perf_counter()
    ingest(files[:count // 2])
    backlog = count - len(indexed())
    require(backlog == count - count // 2, "missing backlog")
    # Redeliver earlier entries too, as after an interrupted discovery pass.
    ingest(files)
    expected = set(map(str, files))
    require(indexed() == expected, "backlog was not recovered")
    ingestion_ms = elapsed(started)
    early = base.timestamp() + 10 * count + 3600
    late = early + 86400
    require(not choose(early), "premature expiry")
    pressure = choose(early, 128)
    require(pressure == list(map(str, files[:2])), "quota ordering")
    with store._connect() as db:
        db.execute("insert into events(camera_id,kind,recording_path,created_at) "
                   "values ('test','motion',?,'2025-01-01T00:00:00+00:00')", (str(files[0]),))
    token = recorder.acquire_recording_for_playback({"path": str(files[1])})
    require(bool(token), "playback acquisition")
    require(choose(late)[0] == str(files[2]), "protected prefix")
    recorder.release_recording_playback(token)
    with store._connect() as db:
        db.execute("update events set recording_path=?", (str(files[2]),))
    require(choose(late)[0] == str(files[0]), "reference move or lease release")
    # Change only the time source seen by retention. Keep its real duration budget.
    with patch.object(recording_retention, "time", wraps=time) as clock:
        clock.time.return_value = late
        with patch.object(service, "_candidates", wraps=service._candidates) as discover:
            dry = service.run_once(apply=False)
            require(dry["plan"]["reclaim"]["expired_files"] == count - 1, "dry plan")
            require(discover.call_count == 0, "dry-run semantics changed")
            require(indexed() == expected and all(p.is_file() for p in files), "dry-run changed fixture")
        # Force a transient volume error and interrupt after one successful unlink.
        verdict = service.volume_verdict
        delete = service.delete_recording_provider

        def offline(path: Path) -> str:
            return "unavailable" if path == files[0] else verdict(path)

        def interrupt(path: Path) -> bool:
            ok = delete(path)
            if ok:
                service._stop.set()
            return ok

        with patch.object(service, "volume_verdict", offline), patch.object(
            service, "delete_recording_provider", interrupt,
        ):
            partial = service.run_once(apply=True)["result"]
        require(partial["cancelled"] and partial["failed_files"] == 1, "interrupted batch")
        require(files[0].exists() and not files[1].exists(), "interruption state")
        require(str(files[1]) not in indexed(), "partial index cleanup")
        service._stop.clear()
        require(str(files[0]) not in choose(late), "retry suppression")
        clock.monotonic.side_effect = lambda: time.monotonic() + 30
        require(choose(late)[0] == str(files[0]), "retry release")
        start = time.perf_counter()
        passes = 0
        remaining = len(indexed())
        while remaining > 1:
            result = service.run_once(apply=True)["result"]
            current = len(indexed())
            require(remaining > current and result["deleted_files"] > 0, "no cleanup progress")
            remaining = current
            passes += 1
        cleanup_ms = elapsed(start)
    require(indexed() == {str(files[2])} and [p for p in files if p.exists()] == [files[2]], "incident lost")
    return dict(ingested=count, backlog=backlog, recovered=backlog, expired=count-1,
                ingestion_ms=ingestion_ms, cleanup_ms=cleanup_ms, passes=passes,
                dry_candidates=0, pressure_selected=len(pressure), retained=1, retries=1)


def wal(root: Path, count: int, seed: int) -> dict:
    store = EventStore(root)
    path = Path(store.db_path).resolve(strict=True)
    require(path.is_relative_to(root.resolve()) and path.stat().st_nlink == 1, "fixture isolation")
    insert = "insert into acquired_observations values (?, 'test', 1, '{}', '', '')"
    query = "select count(*) from acquired_observations"
    rng = random.Random(seed)
    ids = [(f"{i}-{rng.getrandbits(48)}",) for i in range(count)]
    ready = threading.Event()
    times: list[float] = []

    def waiting_writer() -> dict:
        with store._connect() as db:
            original = db._write_lock
            waits = []

            class ObservedLock:
                def acquire(self, blocking=True):
                    stamp = time.perf_counter()
                    if original.acquire(blocking=False):
                        original.release()
                        ready.set()
                        raise RuntimeError("writer lock was not held")
                    if not blocking:
                        return False
                    ready.set()
                    require(original.acquire(timeout=5), "writer lock release timeout")
                    waits.append(elapsed(stamp))
                    return True

                def release(self):
                    original.release()

            db.set_write_lock(ObservedLock())
            start = time.perf_counter()
            db.execute("begin immediate")
            begin = elapsed(start)
            statement = time.perf_counter()
            db.execute(insert, ids[-1])
            insert_ms = elapsed(statement)
            commit = time.perf_counter()
            db.commit()
            commit_ms = elapsed(commit)
            require(len(waits) == 1, "unexpected writer lock acquisitions")
            return dict(wait_and_begin_ms=begin, wait_ms=waits[0], insert_ms=insert_ms, commit_ms=commit_ms,
                        held_ms=round(db._transaction_timings()[0]["write_lock_ms"], 3),
                        total_ms=elapsed(start))

    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as control, store._connect() as reader:
        require(control.execute("pragma journal_mode").fetchone()[0] == "wal", "WAL unavailable")
        reader.execute("begin")
        require(reader.execute(query).fetchone()[0] == 0, "dirty start")
        with ThreadPoolExecutor(max_workers=1) as workers:
            with store._connect() as owner:
                owner.execute(insert, ids[0])
                pending = workers.submit(waiting_writer)
                require(ready.wait(5), "writer start timeout")
                time.sleep(0.03)
                require(not pending.done(), "writer passed a held lock")
            blocked = pending.result(timeout=10)
        for i in range(1, count - 1, 16):
            t = time.perf_counter()
            with store._connect() as writer:
                writer.executemany(insert, ids[i:min(i+16, count-1)])
            times.append(elapsed(t))
        require(reader.execute(query).fetchone()[0] == 0, "reader lost WAL snapshot")
        require(control.execute(query).fetchone()[0] == count, "unexpected writer results")
        _, log_frames, done = control.execute("pragma wal_checkpoint(passive)").fetchone()
        require(log_frames > done, "reader did not pin frames")
        wal_bytes = Path(str(path) + "-wal").stat().st_size
        reader.rollback()
        busy, after, copied = control.execute("pragma wal_checkpoint(passive)").fetchone()
        require(not busy and after == copied, "reader release failed to unblock checkpoint")
        require(control.execute("pragma quick_check").fetchone()[0] == "ok", "fixture integrity")
        retained_bytes = Path(str(path) + "-wal").stat().st_size
    return dict(rows=count, before_frames=log_frames, before_copied=done, after_frames=after,
                after_copied=copied, allocated_before=wal_bytes, allocated_after=retained_bytes,
                contention=blocked, transaction_median_ms=round(statistics.median(times),3),
                transaction_max_ms=max(times), transactions=len(times))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=["recording", "wal", "all"], default="all")
    parser.add_argument("--seed", type=int, default=42601)
    parser.add_argument("--rows", type=int, default=256)
    args = parser.parse_args()
    if not 128 <= args.rows <= 4096:
        parser.error("rows must be between 128 and 4096")
    result = {"schema": 1, "seed": args.seed, "rows": args.rows,
              "method": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    for fn in (recording, wal):
        if args.case in (fn.__name__, "all"):
            with tempfile.TemporaryDirectory(prefix="retention-replay-") as folder:
                result[fn.__name__] = fn(Path(folder).resolve(), args.rows, args.seed)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
