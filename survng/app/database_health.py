"""Read-only, time-bounded observations for Admin Storage."""

from __future__ import annotations

import shutil
import sqlite3
import stat
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .database_retention import STEPS
from .main_database import database_metrics_snapshot
from .media_exports import MediaExportStore
from .schema_migrations import MIGRATIONS, SchemaMigrationError, preflight_schema
from .telemetry_store import TelemetryStore

CACHE_SECONDS = 60
READ_SECONDS = 0.075
MAX_QUEUE_ROWS = 10_000
WEEK = 7 * 24
TIMINGS = ("transaction_ms", "statements_ms", "commit_ms", "write_lock_wait_ms", "write_lock_hold_ms")


def _timestamp(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(timezone.utc).isoformat() if parsed.tzinfo else None
    except (ValueError, OverflowError):
        return None


def retention_summary(status: dict[str, Any]) -> dict[str, Any]:
    """Keep paths, exception messages and future diagnostic details private."""
    summary: dict[str, Any] = {
        "enabled": bool(status["enabled"]), "running": bool(status["running"]),
        "error": bool(status.get("last_error")), "last_run": None,
    }
    if run := status.get("last_run"):
        duration = run.get("duration_seconds")
        summary["last_run"] = {
            "started_at": _timestamp(run.get("started_at")),
            "dry_run": bool(run.get("dry_run")),
            "duration_seconds": duration if type(duration) in (int, float) else None,
            "interrupted": bool(run.get("interrupted")),
            "steps": {
                key: {k: step[k] for k in ("eligible", "deleted", "skipped_batches") if type(step.get(k)) is int}
                for key, step in run.get("steps", {}).items() if key in STEPS
            },
        }
    return summary


def _file_size(path: Path) -> int:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise OSError("Not a regular file")
    return info.st_size


def _queue_exists(conn: sqlite3.Connection, table: str, columns: str) -> bool:
    # Queue tables can be created lazily. A missing or unrelated table is
    # different from a verified empty queue. Never read media paths.
    if not conn.execute(
        "select 1 from main.sqlite_schema where type='table' and rootpage>0 and name=?", (table,),
    ).fetchone():
        return False
    fields = columns.split()
    info = list(conn.execute(f"pragma main.table_info({table})"))
    return set(fields) <= {r[1] for r in info} and [r[1] for r in info if r[5]] == [fields[0]]


def _crop_queue(conn: sqlite3.Connection) -> tuple[int | None, int | None]:
    if not _queue_exists(conn, "face_crop_deletions", "crop_path witness attempts"):
        return None, None
    # Only nonnegative attempts can be retried. Negative entries need
    # manual review. Scan each journal row at most once, up to the cap.
    seen, valid, retry = conn.execute(
        "select count(*), count(case when typeof(attempts)='integer' then 1 end), "
        "coalesce(sum(attempts >= 0),0) from (select attempts from main.face_crop_deletions limit ?)",
        (MAX_QUEUE_ROWS + 1,),
    ).fetchone()
    if seen > MAX_QUEUE_ROWS or valid != seen:
        return None, None
    return retry, seen - retry


def _queue_size(conn: sqlite3.Connection, table: str, columns: str, role: str) -> int | None:
    if not _queue_exists(conn, table, columns):
        return None
    # Cap the source before filtering. With mixed claims even a role matching
    # zero rows must not walk a large queue. Never return a truncated total.
    seen, count = conn.execute(
        "select count(*), coalesce(sum(matches),0) from "
        f"(select role=? as matches from main.{table} limit ?)", (role, MAX_QUEUE_ROWS + 1),
    ).fetchone()
    return count if seen <= MAX_QUEUE_ROWS else None


def _inspect(
    name: str, path: Path, hour: int, sizes: dict[str, dict[int, int]],
) -> dict[str, Any]:
    data: dict[str, Any] = {"status": "unavailable", "target_version": len(MIGRATIONS[name])}
    try:
        data["bytes"] = _file_size(path)
    except FileNotFoundError:
        return {**data, "status": "missing"}
    except OSError:
        return data
    try:
        data["wal_bytes"] = _file_size(Path(str(path) + "-wal"))
    except FileNotFoundError:
        data["wal_bytes"] = 0
    except OSError:
        return data
    try:
        space = shutil.disk_usage(path)
        data["free_bytes"] = space.free if space.total else None
        data["low_space"] = space.total > 0 and space.free * 20 < space.total
    except OSError:
        data["free_bytes"] = None

    # No owner constructors, bootstrap, recovery or checkpoint pragmas.
    # Use an ordinary WAL-aware read transaction, including for idle stores.
    deadline = time.monotonic() + READ_SECONDS
    uri = path.absolute().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=0.025)) as conn:
            conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1_000_000)
            conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 500)
            conn.execute("pragma query_only=on")
            conn.execute("pragma trusted_schema=off")
            conn.execute("begin")
            version = preflight_schema(conn, name)
            data["version"] = version
            if not version:
                return {**data, "status": "unversioned"}
            data["history"] = [
                {"version": v, "name": MIGRATIONS[name][v - 1].name, "applied_at": _timestamp(at)}
                for v, at in conn.execute(
                    "select version, applied_at from schema_migrations order by version desc limit 20"
                )
            ]
            if version < len(MIGRATIONS[name]):
                return {**data, "status": "upgrade_required"}
            data["status"] = "ready"
            if name == "main":
                data["snapshot_claims"] = _queue_size(
                    conn, "media_deletion_claims", "path role claimed_at", "snapshot",
                )
                data["motion_deletions"] = _queue_size(
                    conn, "media_deletion_work", "path role created_at", "motion_audit",
                )
            elif name == "face":
                data["crop_deletions"], data["crop_held"] = _crop_queue(conn)
            elif name == "exports":
                count, size = MediaExportStore.pending_deletion_totals(conn)
                data.update(pending_exports=count, pending_bytes=size)
            elif name == "telemetry":
                # The key starts with hour. Bound the range to completed hours
                # and keep only known domains and valid measurements.
                rows = conn.execute(
                    "select domain, hour, size_bytes from database_file_sizes "
                    "where hour >= ? and hour < ? and typeof(hour)='integer' "
                    "and typeof(size_bytes)='integer' and size_bytes>=0 "
                    "and domain collate binary in (" + ",".join("?" for _ in sizes) + ")",
                    (hour - WEEK, hour, *sizes),
                ).fetchall()
                for domain, sample, size in rows:
                    if domain in sizes:
                        sizes[domain][sample] = size
    except SchemaMigrationError:
        data["status"] = "incompatible"
    except sqlite3.Error as exc:
        error = getattr(exc, "sqlite_errorcode", 0) & 0xFF
        if error in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_INTERRUPT):
            data["status"] = "busy"
        elif data["status"] == "ready":
            data["status"] = "partial"
    return data


def _growth(data: dict[str, Any], sizes: dict[int, int], hour: int) -> None:
    """Compare the current file with the same UTC hour on preceding days."""
    if data.get("status") != "ready":
        return
    points = [sizes.get(hour - age) for age in range(WEEK, 0, -24)] + [data["bytes"]]
    changes = [b - a if a is not None and b is not None else None for a, b in zip(points, points[1:])]
    data["daily_changes"] = changes
    data["history_hours"] = len(sizes)
    data["growth_24h"] = changes[-1]
    data["growth_168h"] = data["bytes"] - points[0] if points[0] is not None else None
    # A single import or compaction is a poor forecast. Require a full week,
    # growth on most days and no decline or single dominant jump.
    daily = [change for change in changes if change is not None]
    if len(sizes) != WEEK or len(daily) != 7:
        data["trend"] = "insufficient"
    elif min(daily) < 0 or sum(v > 0 for v in daily) < 4 or max(daily) * 2 > sum(daily):
        data["trend"] = "no_consistent_growth"
    elif data.get("free_bytes") is None:
        data["trend"] = "unavailable"
    else:
        data["trend"] = "growing"
        days = 7 * data["free_bytes"] / sum(daily)
        data["days_to_full"] = round(days, 1)
        data["rapid_growth"] = days <= 7


def _timings(domain: dict[str, Any], lock: Any = None) -> dict[str, Any]:
    # Support installations with just the existing shared writer histogram.
    measures = {key: domain.get(key, {}) for key in TIMINGS}
    if not measures["write_lock_wait_ms"] and callable(getattr(lock, "histograms", None)):
        histograms = lock.histograms()
        measures["write_lock_wait_ms"] = histograms["wait"]
        measures["write_lock_hold_ms"] = histograms["hold"]
    return {
        name: {field: recent.get(field) for field in ("count", "p95_ms", "p99_ms", "max_ms")}
        for name, metric in measures.items()
        if (recent := metric.get("recent", {})).get("count")
    }


class DatabaseHealth:
    def __init__(
        self, telemetry: TelemetryStore, recordings: Path, identity: Path | None, write_lock: Any = None,
        *, optional: dict[str, Path] | None = None,
    ) -> None:
        self.telemetry = telemetry
        self._write_lock = write_lock
        root = telemetry.path.parent
        self.paths: dict[str, Path | None] = {
            "main": root / "survng.sqlite3", "jobs": root / "detection-jobs.sqlite3",
            "recordings": recordings, "exports": root / "exports.sqlite3",
            "face": root / "face-captures.sqlite3", "speech": root / "speech.sqlite3",
            "telemetry": telemetry.path, "ema": root / "ema-route-cache.sqlite3",
            "volume_identity": identity,
            # Stores that exist only while their feature is on (the shadow run,
            # incident records).
            **{name: path for name, path in (optional or {}).items() if name in MIGRATIONS},
        }
        self._sample_hour: int | None = None
        self._lock = threading.Lock()
        self._expires = 0.0
        self._snapshot: dict[str, Any] = {}

    def sample_sizes(self, now: float) -> None:
        """Only the runtime monitor writes. GET never records a sample."""
        hour = int(now // 3600)
        if hour == self._sample_hour:
            return
        sizes = {}
        for name, path in self.paths.items():
            if path is not None:
                try:
                    sizes[name] = _file_size(path)
                except OSError:
                    continue  # Offline or missing. Preserve the gap.
        if "telemetry" in sizes:
            self.telemetry.record_database_sizes(hour, sizes)
            self._sample_hour = hour

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            if time.monotonic() < self._expires:
                return self._snapshot
            now = time.time()
            hour = int(now // 3600)
            sizes: dict[str, dict[int, int]] = {name: {} for name in self.paths}
            files: dict[str, dict[str, Any]] = {
                name: _inspect(name, path, hour, sizes) if path is not None
                else {"status": "unconfigured", "target_version": len(MIGRATIONS[name])}
                for name, path in self.paths.items()
            }
            metrics = database_metrics_snapshot()["domains"]
            for name, file in files.items():
                if files["telemetry"]["status"] == "ready":
                    _growth(file, sizes[name], hour)
                else:
                    file["trend"] = "unavailable"
                domain = metrics.get("recording_index" if name == "recordings" else name, {})
                file["timing"] = _timings(domain, self._write_lock if name == "main" else None)
                for counter in ("busy_errors", "transactions_failed"):
                    file[counter] = domain.get(counter)
            self._snapshot = {"sampled_at": now, "files": files}
            self._expires = time.monotonic() + CACHE_SECONDS
            return self._snapshot
