"""Replay one recording cleanup chunk on disposable synthetic files.

All durations are inclusive. The index read context includes the provider,
which includes the injected delay, a separate ingest and a passive WAL check.
The provider's actual unlink, ingest and checkpoint are also timed separately.
No database or media paths are accepted. Run with PYTHONPATH=. from the repo.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
import time
from collections import Counter
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from survng.app import main_database
from survng.app.config import RecordingRetentionConfig
from survng.app.event_store import EventStore
from survng.app.recorder import Recorder


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def replay(latency_ms: int) -> dict:
    elapsed = Counter()
    calls = Counter()

    @contextmanager
    def measure(name):
        start = time.perf_counter()
        yield
        elapsed[name] += (time.perf_counter() - start) * 1000
        calls[name] += 1

    def timed(name, action):
        def run(*args, **kwargs):
            with measure(name):
                return action(*args, **kwargs)
        return run

    with tempfile.TemporaryDirectory(prefix="recording-cleanup-") as folder, ExitStack() as stack:
        root = Path(folder).resolve()
        store = EventStore(root)
        recorder = Recorder(
            "ffmpeg", root, retention_config=RecordingRetentionConfig(main_days=1, cleanup_batch_files=100),
            protected_recording_paths=store.protected_recording_paths,
            protected_recording_subset=store.protected_recording_subset,
        )
        service = recorder.retention
        service._location_usage = lambda: []  # Age only, independent of host capacity.
        start = datetime(2025, 1, 5, tzinfo=timezone.utc)
        files = []
        for i in range(35):  # Two held, 32 removable, one published during cleanup.
            stamp = start + timedelta(seconds=i * 10)
            path = root / "recordings" / "test" / "main" / stamp.strftime("%Y-%m-%d/%H/%Y%m%d-%H%M%S%z.mp4")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(bytes([i]) * 64)
            files.append(path)
        rows = recorder._recording_rows_for_files("test", "main", files)
        require([row["path"] for row in rows] == list(map(str, files)), "unexpected recording identities")
        recorder._store_recording_rows("test", "main", rows[:-1])
        store.add_event("test", "motion", recording_path=str(files[0]))
        token = recorder.acquire_recording_for_playback({"path": str(files[1])})
        require(bool(token), "playback lease unavailable")
        stack.callback(recorder.release_recording_playback, token)
        now = (start + timedelta(days=2)).timestamp()
        with measure("plan"):
            plan = service.plan(now_epoch=now)
        require(plan["reclaim"]["expired_files"] == 32, "incorrect protected prefix")

        # Observe the existing context boundaries without changing transaction
        # handling or moving the storage operation outside the application timer.
        factory = main_database.closing_connection_factory("recording_index")
        close = factory.close
        fetchone = main_database._MeasuredCursor.fetchone

        def in_chunk(db):
            return db.metrics_domain == "recording_index" and (db._transaction_site or "").endswith(" _delete_chunk")

        def close_index(db):
            if not in_chunk(db):
                return close(db)
            phase = "write" if db.total_changes else "read"
            timings, _ = db._transaction_timings()
            elapsed[phase + "_execute"] += timings["statements_ms"]
            elapsed[phase + "_commit"] += timings["commit_ms"]
            with measure(phase + "_close"):
                close(db)
            elapsed[phase + "_context"] += (time.perf_counter() - db._transaction_started) * 1000

        def fetch_identity(cursor):
            if not in_chunk(cursor.connection):
                return fetchone(cursor)
            with measure("identity_fetch"):
                return fetchone(cursor)

        stack.enter_context(patch.object(factory, "close", close_index))
        stack.enter_context(patch.object(main_database._MeasuredCursor, "fetchone", fetch_identity))
        lookup = service.protected_subset_provider
        unlink = service.delete_recording_provider
        removed = []
        wal_frames = 0

        def subset(paths):
            with measure("fresh_protection" if calls["selection"] else "selection_protection"):
                return lookup(paths)

        def remove(path):
            nonlocal wal_frames
            require(path == files[len(removed) + 2], "protected file or ordering mismatch")
            if not removed:
                # Publish an unrelated segment while the first identity
                # connection is open, then check for a pinned WAL reader.
                with measure("independent_ingest"):
                    recorder._store_recording_rows("test", "main", rows[-1:])
                with recorder._index_connection() as db:
                    visible = db.execute("SELECT 1 FROM recordings WHERE path=?", (str(files[-1]),)).fetchone()
                    require(visible is not None, "independent commit was not visible")
                    with measure("passive_checkpoint"):
                        busy, wal_frames, copied = db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                    require(not busy and wal_frames > 0 and copied == wal_frames, "WAL did not progress")
            if latency_ms:
                with measure("injected_delay"):
                    time.sleep(latency_ms / 1000)
            with measure("unlink"):
                require(unlink(path), "unexpected deletion deferral")
            removed.append(path)
            return True

        service.protected_subset_provider = subset
        service._candidates = timed("selection", service._candidates)
        service.volume_verdict = timed("volume_verdict", service.volume_verdict)
        service.unsettled_timings_provider = timed("timing_check", service.unsettled_timings_provider)
        service.delete_recording_provider = timed("provider", remove)
        service._delete_chunk = timed("chunk", service._delete_chunk)
        service._remove_empty_directories = timed("directory_cleanup", service._remove_empty_directories)
        cpu = time.process_time()
        with measure("apply"):
            result = service._apply_plan(
                plan, apply=True, now_epoch=now, planned_reclaim_bytes=plan["reclaim"]["planned_bytes"],
                quota_reclaim_bytes=0, free_reclaim_by_location={},
            )
        elapsed["apply_cpu"] = (time.process_time() - cpu) * 1000
        require(not result["cancelled"] and not result["failed_files"] and not result["batch_saturated"],
                "incomplete cleanup")
        require(removed == files[2:-1] and result["deleted_files"] == 32 and result["deleted_bytes"] == 32 * 64,
                "incorrect cleanup accounting")
        require(calls["read_close"] == calls["write_close"] == calls["fresh_protection"] == 1,
                "unexpected chunk ownership or transaction lifecycle")
        require(calls["identity_fetch"] == 32 and elapsed["read_context"] >= elapsed["provider"],
                "missing identity or provider attribution")
        survivors = {files[0], files[1], files[-1]}
        with recorder._index_connection() as db:
            indexed = {Path(row[0]) for row in db.execute("SELECT path FROM recordings")}
            require(db.execute("PRAGMA quick_check").fetchone()[0] == "ok", "index integrity")
        require(indexed == set(root.rglob("*.mp4")) == survivors, "index or file discrepancy")
        require(store.protected_recording_paths() == {str(files[0])}, "incident ownership discrepancy")
        require(all(files[i].read_bytes() == bytes([i]) * 64 for i in (0, 1, 34)), "changed survivor")
        return {
            "schema": 1, "method": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "latency_ms": latency_ms, "deleted": len(removed), "protected": 2, "ingested": 1,
            "checkpointed_frames": wal_frames, "calls": calls,
            "inclusive_ms": {name: round(ms, 4) for name, ms in elapsed.items()},
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--latency-ms", type=int, default=0, help="extra delay per file, from 0 to 200 ms")
    args = parser.parse_args()
    if not 0 <= args.latency_ms <= 200:
        parser.error("latency must be between 0 and 200 ms")
    print(json.dumps(replay(args.latency_ms), sort_keys=True))


if __name__ == "__main__":
    main()
