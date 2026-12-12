"""Bounded admin diagnostics. Never open missing files or force a WAL checkpoint."""
from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

from .main_database import database_metrics_snapshot
from .schema_migrations import preflight_schema

# Only application-owned tables are exposed. Optional files can legitimately be absent.
TABLES = {
    "main": ("events", "scene_incidents", "scene_observations", "motion_audits",
             "acquired_samples", "media_deletion_work"),
    "jobs": ("detection_jobs", "motion_trigger_jobs"),
    "recordings": ("recordings",),
    "exports": ("media_exports",),
    "face": ("face_captures",),
    "speech": ("speech_segments",),
    "telemetry": ("system_metric_buckets", "camera_metric_buckets"),
    "ema": ("ema_route_candidates",),
    "volume_identity": ("volume_identity",),
}
ROW_LIMIT = 100_000
CACHE_SECONDS = 60
CHECK_SECONDS = 5


def _reader(path: Path, seconds: float) -> sqlite3.Connection:
    conn = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.025)
    deadline = time.monotonic() + seconds
    conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
    return conn


def _inspect(name: str, path: Path) -> dict:
    data = {"status": "unavailable", "rows": {}}
    try:
        data["bytes"] = path.stat().st_size
        try:
            data["wal_bytes"] = Path(str(path) + "-wal").stat().st_size
        except FileNotFoundError:
            data["wal_bytes"] = 0
    except FileNotFoundError:
        return {"status": "missing"}
    except OSError:
        return data
    try:
        with closing(_reader(path, 0.075)) as conn:
            data["journal"] = conn.execute("pragma journal_mode").fetchone()[0]
            # Older SQLite interprets unknown modes as PASSIVE. Never run those.
            if data["journal"] == "wal" and sqlite3.sqlite_version_info >= (3, 53, 0):
                busy, total, done = conn.execute("pragma wal_checkpoint(noop)").fetchone()
                if not busy and total >= done >= 0:
                    data["pending_frames"] = total - done
            conn.execute("begin")
            version = preflight_schema(conn, name)
            data["version"] = version
            if not version:
                return {**data, "status": "unversioned"}
            data["history"] = [
                {"version": v, "name": label, "applied_at": str(at)[:40]}
                for v, label, at in conn.execute(
                    "select version, name, applied_at from schema_migrations order by version desc limit 20"
                )
            ]
            data["status"] = "ready"
            if name == "exports":
                count, size = conn.execute(
                    "select count(*), coalesce(sum(size_bytes),0) from media_exports where status='deleting' "
                    "or (status in ('failed','cancelled') and output_path!='')"
                ).fetchone()
                data.update(pending_exports=count, pending_bytes=size)
            tables = {r[0] for r in conn.execute("select name from sqlite_master where type='table'")}
            for table in TABLES[name]:
                if table in tables:
                    count = conn.execute(
                        f"select count(*) from (select 1 from {table} limit ?)", (ROW_LIMIT + 1,)
                    ).fetchone()[0]
                    data["rows"][table] = {"count": min(count, ROW_LIMIT), "more": count > ROW_LIMIT}
    except sqlite3.Error as error:
        if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
            data["status"] = "partial"
        else:
            data["status"] = "unavailable"
    return data


class DatabaseHealth:
    def __init__(self, telemetry, recordings: Path, identity: Path | None):
        self.telemetry = telemetry
        root = telemetry.path.parent
        self.paths = {
            "main": root / "survng.sqlite3", "jobs": root / "detection-jobs.sqlite3",
            "recordings": recordings, "exports": root / "exports.sqlite3",
            "face": root / "face-captures.sqlite3", "speech": root / "speech.sqlite3",
            "telemetry": telemetry.path, "ema": root / "ema-route-cache.sqlite3",
            "volume_identity": identity,
        }
        self._sample_hour = None
        self._lock = threading.Lock()
        self._expires = 0.0
        self._snapshot: dict = {}
        self._checks: dict = {}
        self._check_lock = threading.Lock()
        self._check_after = 0.0

    def sample_sizes(self, now: float) -> None:
        """Called by the existing telemetry worker. No SQL on the observed files."""
        hour = int(now // 3600)
        if hour == self._sample_hour:
            return
        sizes = {}
        for name, path in self.paths.items():
            if path is not None:
                try:
                    sizes[name] = path.stat().st_size
                except OSError:
                    continue  # Missing/offline is unknown, never zero.
        self.telemetry.record_database_sizes(hour, sizes)
        self._sample_hour = hour

    def snapshot(self) -> dict:
        with self._lock:
            if time.monotonic() < self._expires:
                return self._snapshot
            now = time.time()
            files = {
                name: _inspect(name, path) if path is not None else {"status": "unconfigured"}
                for name, path in self.paths.items()
            }
            metrics = database_metrics_snapshot()["domains"]
            try:
                hour = int(now // 3600)
                with closing(_reader(self.telemetry.path, 0.05)) as conn:
                    history = {
                        (row[0], hour - row[1]): row[2]
                        for row in conn.execute(
                            "select domain, hour, size_bytes from database_file_sizes where hour in (?, ?)",
                            (hour - 24, hour - 168),
                        )
                    }
            except sqlite3.Error:
                history = {}
            for name, data in files.items():
                domain = metrics.get("recording_index" if name == "recordings" else name, {})
                data["timing"] = {
                    key: {p: value.get("recent", {}).get(p) for p in ("p95_ms", "p99_ms")}
                    for key, value in domain.items() if key in (
                        "transaction_ms", "statements_ms", "commit_ms", "write_lock_wait_ms"
                    )
                }
                for counter in ("busy_errors", "transactions_failed"):
                    data[counter] = domain.get(counter)
                for hours in (24, 168):
                    previous = history.get((name, hours))
                    if previous is not None and "bytes" in data:
                        data[f"growth_{hours}h"] = data["bytes"] - previous
                data["last_check"] = self._checks.get(name)
            self._snapshot = {"sampled_at": now, "files": files}
            self._expires = time.monotonic() + CACHE_SECONDS
            return self._snapshot

    def check(self, name: str) -> dict:
        """Explicit operator request only. No schema setup, writes or repair."""
        path = self.paths.get(name)
        if path is None:
            raise KeyError(name)
        if not self._check_lock.acquire(blocking=False):
            raise RuntimeError("Check in progress")
        try:
            if time.monotonic() < self._check_after:
                raise RuntimeError("Wait before retrying")
            self._check_after = time.monotonic() + 10
            try:
                with closing(_reader(path, CHECK_SECONDS)) as conn:
                    result = conn.execute("pragma quick_check(1)").fetchone()
                    state = "ok" if result == ("ok",) else "failed"
            except sqlite3.Error as exc:
                state = "timeout" if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT else "unavailable"
            check = {"at": time.time(), "status": state}
            with self._lock:
                self._checks[name] = check
                self._expires = 0.0
            return check
        finally:
            self._check_lock.release()
