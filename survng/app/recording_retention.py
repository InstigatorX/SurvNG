from __future__ import annotations

import copy
import hashlib
import heapq
import logging
import os
import re
import shutil
import sqlite3
import struct
import sys
import threading
import time
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Any
from threading import Thread

from .config import CameraConfig, RecordingRetentionConfig
from .media_storage import MediaStorageRegistry, path_presence
from .recording_totals import RecordingTotals
from .retention_metrics import RetentionSample, RetentionTiming

if TYPE_CHECKING:
    from .recording_ownership import RecordingLocks


LOGGER = logging.getLogger(__name__)
GIB = 1024**3
TIB = 1024**4
SECONDS_PER_DAY = 24 * 60 * 60
RECENT_RECORDING_PROTECTION_SECONDS = 5 * 60
_GENERATED_SUFFIX = re.compile(r"-([0-9a-f]{32})-[0-9]{9,10}\.mp4$")
RETENTION_PLAN_INTERVAL_SECONDS = SECONDS_PER_DAY
RETENTION_CLEANUP_INTERVAL_SECONDS = 15 * 60
RETENTION_RETRY_SECONDS = 10
RETENTION_INITIAL_DELAY_SECONDS = 5
RETENTION_ADMISSION_DEADLINE_SECONDS = 60
RETENTION_BATCH_TIME_BUDGET_SECONDS = 10.0
RETENTION_FAILURE_RETRY_MAX_SECONDS = 15 * 60
RETENTION_PRESSURE_IDLE_RETRY_SECONDS = 60
_PROTECTION_PAGE_SIZE = 128
_DELETION_CHUNK_SIZE = 32
_IDENTITY_COLUMNS = (
    "path", "size_bytes", "start_epoch", "location_id", "end_epoch", "rowid",
    "modified_at", "camera_id", "source", "duration_seconds",
)
_SAME_RECORDING = " AND ".join(f"{column} = ?" for column in _IDENTITY_COLUMNS)
_MAX_PROTECTION_PAGE_SIZE = 1024
_SMALL_EXPIRY_LIMIT = 4096
# Cap the temporary path set (including its SQLite rows and aliases).
_MAX_EXPIRY_PROBES = 150_000
_EXPIRY_PATH_STRIDE = 512
# In addition to the sparse-row cap, bound retained strings for long paths.
_EXPIRY_PATH_BYTES = 32 * 1024**2
_ExpiryDays = dict[int, tuple[bytes | None, dict[int, str]]]
# Match storage repair: a low-space, full, or read-only location can still prove
# a file is gone. Offline, unmounted, or unavailable locations cannot. Low space
# is the state that triggers pressure cleanup, so it must not block deletion.
_HEALTHY_RECORDING_LOCATION_STATES = frozenset({"online", "low_space", "full", "read_only"})


def _is_progress_interrupt(error: BaseException) -> bool:
    """The error SQLite raises when a progress handler aborts a statement."""
    return isinstance(error, sqlite3.OperationalError) and "interrupted" in str(error)

# Covering index the retention planner reads its per-group totals from. The
# recording index creates it; without table statistics SQLite would pick a
# narrower non-covering index, hence the INDEXED BY hint.
RETENTION_TOTALS_INDEX = "recordings_retention_totals"
_TOTALS_INDEX_WARNED = False
GROUP_TOTALS_SQL = """
    SELECT r.camera_id, r.source, count(*) AS file_count,
           coalesce(sum(r.size_bytes), 0) AS bytes,
           min(r.start_epoch) AS oldest, max(r.end_epoch) AS newest
    FROM recordings AS r {hint}
    GROUP BY r.camera_id, r.source
    ORDER BY r.camera_id, r.source
"""
# Seek to the expired prefix of each stream. Only the small-expiry protection
# check needs the path from the table; totals stay on the covering index.
EXPIRED_TOTALS_SQL = """
    SELECT policy.camera_id, policy.source, count(*) AS file_count,
           coalesce(sum(r.size_bytes), 0) AS bytes
    FROM retention_policy AS policy
    CROSS JOIN recordings AS r {hint}
    WHERE r.camera_id = policy.camera_id AND r.source = policy.source
      AND r.end_epoch < policy.cutoff {protection}
    GROUP BY policy.camera_id, policy.source
"""
# CROSS JOIN keeps the protected set as the outer loop: one primary-key
# lookup per protected path instead of one per segment.
PROTECTED_EXPIRED_SQL = """
    SELECT r.camera_id, r.source, count(*) AS file_count,
           coalesce(sum(r.size_bytes), 0) AS bytes
    FROM retention_protected AS protected
    CROSS JOIN recordings AS r ON r.path = protected.path
    JOIN retention_policy AS policy
      ON policy.camera_id = r.camera_id AND policy.source = r.source
    WHERE r.end_epoch < policy.cutoff
    GROUP BY r.camera_id, r.source
"""


class _SelectionChanged(Exception):
    """An ordered recording prefix changed between protection checks."""


class _OrderedPrefix:
    """Constant-space witness of the index keys read for a single stream."""

    def __init__(self, query: str, params: tuple[Any, ...]) -> None:
        self.query = query
        self.params = params
        self.digest = hashlib.sha256()
        self.count = 0
        self.exhausted = False

    @staticmethod
    def _key(row: sqlite3.Row) -> bytes:
        return struct.pack("!ddq", row["start_epoch"], row["end_epoch"], row["rowid"])

    def record(self, page: list[sqlite3.Row], limit: int) -> None:
        for row in page:
            self.digest.update(self._key(row))
        self.count += len(page)
        self.exhausted = len(page) < limit

    def matches(self, connection: sqlite3.Connection, stopped: Callable[[], bool]) -> bool:
        current = hashlib.sha256()
        # The range and location indexes cover the order keys. Avoid
        # visiting table pages or probing incident references a second time.
        rows = connection.execute(
            f"SELECT start_epoch, end_epoch, rowid {self.query} "
            "ORDER BY start_epoch, end_epoch, rowid LIMIT ?",
            (*self.params, self.count + int(self.exhausted)),
        )
        for i, row in enumerate(rows):
            if i % _PROTECTION_PAGE_SIZE == 0 and stopped():
                return False
            current.update(self._key(row))
        return current.digest() == self.digest.digest()


class _SelectionReads:
    """Share one recording snapshot per raw merge page across all streams."""

    def __init__(self) -> None:
        self.prefixes: list[_OrderedPrefix] = []
        self.connection: sqlite3.Connection | None = None
        self.pages = 0


class RecordingRetentionService:
    """Index-driven continuous-recording retention with bounded NFS work."""

    def __init__(
        self,
        storage_dir: Path,
        recordings_dir: Path,
        connection_factory: Callable[[], sqlite3.Connection],
        config: RecordingRetentionConfig,
        protected_paths_provider: Callable[[], set[str]] | None = None,
        snapshot_plan_provider: Callable[[float], Mapping[str, Any]] | None = None,
        snapshot_cleanup_provider: Callable[[float, int], Mapping[str, Any]] | None = None,
        media_storage: MediaStorageRegistry | None = None,
        delete_recording_provider: Callable[[Path], bool] | None = None,
        volume_verdict: Callable[[Path], str] | None = None,
        protected_subset_provider: Callable[[set[str]], set[str] | None] | None = None,
        unsettled_timings_provider: Callable[[list[sqlite3.Row]], dict[str, str]] | None = None,
        recording_locks: RecordingLocks | None = None,
        initial_plan_ready: Callable[[], bool] | None = None,
    ) -> None:
        if protected_subset_provider is not None and protected_paths_provider is None:
            raise ValueError("subset lookup requires a full protection provider")
        self.storage_dir = storage_dir.resolve()
        self.recordings_dir = recordings_dir.resolve()
        self.connection_factory = connection_factory
        self._totals = RecordingTotals()
        self.cleanup_timing = RetentionTiming()
        self._expiry_paths: tuple[str | None, _ExpiryDays] = (None, {})
        self.config = config
        self.protected_paths_provider = protected_paths_provider if protected_paths_provider is not None else set
        self.protected_subset_provider = protected_subset_provider
        self.unsettled_timings_provider = unsettled_timings_provider
        self.recording_locks = recording_locks
        # Full paths for individual probes, stale rows or busy owners, UUIDs
        # only for an unsettled generation. Neither grants permission.
        self._deferred_timings: set[str] = set()
        self.snapshot_plan_provider = snapshot_plan_provider
        self.snapshot_cleanup_provider = snapshot_cleanup_provider
        self.media_storage = media_storage
        self.delete_recording_provider = delete_recording_provider
        self.volume_verdict = volume_verdict
        self._cameras: dict[str, CameraConfig] = {}
        self._initial_plan_ready = initial_plan_ready
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Thread | None = None
        self._state_lock = threading.Lock()
        self._run_lock = threading.Lock()
        self._requested_apply = False
        self._cleanup_active = False
        self._manual_cleanup_active = False
        self._force_plan = True
        self._last_plan_monotonic = 0.0
        self._pressure_pending = False
        self._next_pressure_plan_monotonic = 0.0
        self._pressure_idle_cycles = 0
        self._quota_reclaim_remaining = 0
        self._free_reclaim_remaining: dict[str, int] = {}
        self._planned_reclaim_remaining = 0
        self._cleanup_started_epoch: float | None = None
        self._cleanup_initial_bytes = 0
        self._cleanup_reclaimed_bytes = 0
        self._cleanup_batches_completed = 0
        self._delete_failure_attempts: dict[str, int] = {}
        self._delete_retry_after: dict[str, float] = {}
        self._status: dict[str, Any] = {
            "state": "starting",
            "enabled": config.enabled,
            "automatic_cleanup": config.automatic_cleanup,
            "last_plan_at": None,
            "last_run_at": None,
            "plan_interval_seconds": RETENTION_PLAN_INTERVAL_SECONDS,
            "cleanup_interval_seconds": RETENTION_CLEANUP_INTERVAL_SECONDS,
            "cleanup_retry_seconds": RETENTION_RETRY_SECONDS,
            "error": "",
            "plan": None,
            "last_run": None,
        }

        if self.media_storage is not None:
            self.media_storage.set_pressure_callback(self.notify_storage_pressure)

    def notify_storage_pressure(self) -> None:
        """Queue automatic retention; never perform storage work on a writer."""
        with self._state_lock:
            now = time.monotonic()
            if (
                not self.config.enabled or not self.config.automatic_cleanup
                or self._pressure_pending or self._cleanup_active
                or self._status["state"] in {"planning", "cleaning", "waiting", "error"}
                or now < self._next_pressure_plan_monotonic
            ):
                return
            self._pressure_pending = True
            self._next_pressure_plan_monotonic = now + RETENTION_RETRY_SECONDS
            self._force_plan = True
            self._status = {**self._status, "state": "queued"}
        self._wake.set()

    def _wait_for_cycle(self, wait_seconds: float) -> None:
        # Long-lived ffmpeg processes do not select another storage destination
        # per segment. Sample capacity while idle without scanning the index.
        deadline = time.monotonic() + wait_seconds
        while not self._stop.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            if self._wake.wait(min(remaining, RETENTION_RETRY_SECONDS)):
                self._wake.clear()
                return
            if time.monotonic() >= deadline:
                return
            with self._state_lock:
                probe_pressure = (
                    self.config.enabled and self.config.automatic_cleanup
                    and not self._cleanup_active
                    and time.monotonic() >= self._next_pressure_plan_monotonic
                )
            if probe_pressure:
                try:
                    if self._storage_below_minimum():
                        self.notify_storage_pressure()
                    else:
                        with self._state_lock:
                            self._pressure_idle_cycles = 0
                except OSError:
                    LOGGER.warning("could not sample media capacity for retention", exc_info=True)

    def start(self, cameras: Sequence[CameraConfig]) -> None:
        with self._state_lock:
            self._cameras = {camera.id: camera for camera in cameras}
            self._force_plan = True
            self._next_pressure_plan_monotonic = 0.0
            self._pressure_idle_cycles = 0
            self._status = {**self._status, "state": "queued", "error": ""}
        self._stop.clear()
        if self._thread is not None and self._thread.is_alive():
            self._wake.set()
            return
        self._thread = Thread(
            target=self._loop,
            name="recording-retention",
            daemon=True,
        )
        self._thread.start()

    def reconfigure(
        self,
        config: RecordingRetentionConfig,
        cameras: Sequence[CameraConfig],
    ) -> None:
        """Apply policy changes without interrupting recorders or cameras."""
        with self._state_lock:
            self.config = config
            self._cameras = {camera.id: camera for camera in cameras}
            self._status = {
                **self._status,
                "state": "queued",
                "enabled": config.enabled,
                "automatic_cleanup": config.automatic_cleanup,
                "error": "",
            }
            self._force_plan = True
        self._wake.set()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is None:
            return
        thread.join(timeout=timeout)
        if thread.is_alive():
            LOGGER.error("Recording retention worker did not stop")
        else:
            self._thread = None

    def request_run(self, *, apply: bool = False) -> dict[str, Any]:
        with self._state_lock:
            self._force_plan = True
            if apply:
                self._requested_apply = True
                self._cleanup_active = True
            self._status = {**self._status, "state": "queued", "error": ""}
        self._wake.set()
        return self.status()

    def status(self) -> dict[str, Any]:
        with self._state_lock:
            payload = _copy_payload(self._status)
            if self._cleanup_started_epoch is not None:
                payload["progress"] = self._cleanup_progress(time.time())
            return payload

    def _start_cleanup_progress(self, *, planned_bytes: int, now_epoch: float) -> None:
        self._cleanup_started_epoch = float(now_epoch)
        self._cleanup_initial_bytes = max(0, int(planned_bytes))
        self._cleanup_reclaimed_bytes = 0
        self._cleanup_batches_completed = 0

    def _cleanup_progress(self, now_epoch: float) -> dict[str, Any]:
        started = self._cleanup_started_epoch
        initial = max(0, int(self._cleanup_initial_bytes))
        reclaimed = max(0, min(initial, int(self._cleanup_reclaimed_bytes)))
        remaining = max(0, initial - reclaimed)
        elapsed = max(0.0, float(now_epoch) - started) if started is not None else 0.0
        rate = reclaimed / elapsed if elapsed > 0 and reclaimed > 0 else 0.0
        eta = remaining / rate if rate > 0 and remaining > 0 else None
        percent = 100.0 if initial == 0 else reclaimed / initial * 100.0
        return {
            "active": bool(self._cleanup_active or self._status.get("state") in {"planning", "cleaning", "waiting", "queued"}),
            "started_at": _iso_time(started),
            "elapsed_seconds": round(elapsed, 1),
            "percent": round(min(100.0, percent), 2),
            "initial_bytes": initial,
            "reclaimed_bytes": reclaimed,
            "remaining_bytes": remaining,
            "average_bytes_per_second": round(rate),
            "eta_seconds": round(eta) if eta is not None else None,
            "batches_completed": self._cleanup_batches_completed,
        }

    @staticmethod
    def _group_totals(connection: sqlite3.Connection) -> tuple[list[sqlite3.Row], str]:
        """Seek past duplicate stream keys on the caller's read snapshot."""
        hint = f"INDEXED BY {RETENTION_TOTALS_INDEX}"
        first = f"SELECT camera_id, source FROM recordings {hint}"
        order = " ORDER BY camera_id, source LIMIT 1"
        try:
            stream = connection.execute(first + order).fetchone()
            groups: list[sqlite3.Row] = []
            while stream is not None:
                # Only size needs a full pass. Both timestamp extrema are
                # endpoints, but in different indexes (overlapping segments).
                camera, source = stream
                groups.append(connection.execute(
                    f"""
                    SELECT :cam AS camera_id, :src AS source, count(*) AS file_count,
                           coalesce(sum(size_bytes), 0) AS bytes,
                           (SELECT min(start_epoch) FROM recordings INDEXED BY recordings_range
                            WHERE camera_id=:cam AND source=:src) AS oldest,
                           (SELECT max(end_epoch) FROM recordings {hint}
                            WHERE camera_id=:cam AND source=:src) AS newest
                    FROM recordings {hint} WHERE camera_id=:cam AND source=:src
                    """,
                    {"cam": camera, "src": source},
                ).fetchone())
                stream = connection.execute(
                    first + " WHERE camera_id=? AND source>?" + order, (camera, source),
                ).fetchone()
                if stream is None:
                    stream = connection.execute(
                        first + " WHERE camera_id>?" + order, (camera,),
                    ).fetchone()
            return groups, hint
        except sqlite3.OperationalError as error:
            if "no such index: recordings_range" in str(error):
                return connection.execute(GROUP_TOTALS_SQL.format(hint=hint)).fetchall(), hint
            if "no such index" not in str(error):
                raise
            global _TOTALS_INDEX_WARNED
            if not _TOTALS_INDEX_WARNED:
                _TOTALS_INDEX_WARNED = True
                LOGGER.warning(
                    "Recording index lacks %s; retention planning reads table rows",
                    RETENTION_TOTALS_INDEX,
                )
            return connection.execute(GROUP_TOTALS_SQL.format(hint="")).fetchall(), ""

    @staticmethod
    def _expiry_counts(
        connection: sqlite3.Connection, sql: str,
    ) -> dict[tuple[str, str], tuple[int, int]]:
        return {
            (row["camera_id"], row["source"]): (row["file_count"], row["bytes"])
            for row in connection.execute(sql)
        }

    @staticmethod
    def _count_protected_rows(
        rows: Iterable[sqlite3.Row | tuple[str, str, str, int]], paths: set[str],
    ) -> dict[tuple[str, str], tuple[int, int]]:
        counts: dict[tuple[str, str], tuple[int, int]] = {}
        for path, camera, source, size in rows:
            if path in paths:
                key = (camera, source)
                count, total = counts.get(key, (0, 0))
                counts[key] = count + 1, total + size
        return counts

    @staticmethod
    def _expired_by_rowid(connection: sqlite3.Connection, hint: str) -> sqlite3.Cursor:
        # Sort narrow rowids before reading interleaved streams' table pages.
        return connection.execute(
            "SELECT r.path, r.camera_id, r.source, r.size_bytes "
            "FROM recordings AS r NOT INDEXED WHERE r.rowid IN ("
            "SELECT e.rowid FROM retention_policy AS p "
            f"CROSS JOIN recordings AS e {hint} "
            "WHERE e.camera_id=p.camera_id AND e.source=p.source AND e.end_epoch<p.cutoff)"
        )

    def _check_plan_cancelled(self) -> None:
        # Many short queries can each finish below the progress interval.
        if self._stop.is_set():
            raise sqlite3.OperationalError("interrupted")

    def _expired_path_rows(
        self, connection: sqlite3.Connection, hint: str, index_identity: str | None,
    ) -> list[tuple[str, str, str, int]]:
        """Read the exact expired rows using the two narrow covering indexes.

        The totals index supplies membership, group and size. Sample paths
        from each stream in time order so clustered runs can read the primary
        key index sequentially. A name never determines eligibility: only a
        rowid in the same read snapshot can supply a path.
        """
        # The daily triggers cover rowid, path and day changes, including
        # conflicts displaced by REPLACE. They intentionally ignore a retime
        # within a day, so always read current membership and sizes below.
        old_identity, old_days = self._expiry_paths
        if index_identity is None or index_identity != old_identity:
            old_days = {}
        days: _ExpiryDays = {}
        reusable: dict[int, dict[int, str]] = {}
        remaining = _EXPIRY_PATH_BYTES
        output: list[tuple[str, str, str, int]] = []
        pending: dict[int, tuple[str, str, int, int]] = {}

        def add(rowid: int, path: str, camera: str, source: str, size: int, day: int) -> None:
            nonlocal remaining
            output.append((path, camera, source, size))
            if index_identity is not None and remaining > 0 and isinstance(path, str):
                remaining -= sys.getsizeof(path)
                if remaining >= 0:
                    days[day][1][rowid] = path

        def previous(day: int) -> dict[int, str]:
            if day not in reusable:
                reusable[day] = {}
                if index_identity is not None:
                    row = connection.execute(
                        "SELECT revision FROM recording_total_days WHERE day=?", (day,),
                    ).fetchone()
                    revision = row[0] if row else None
                    days[day] = (revision, {})
                    old = old_days.get(day)
                    if old is not None and old[0] == revision:
                        reusable[day] = old[1]
            return reusable[day]

        streams: list[list[int]] = []
        for camera, source, cutoff in connection.execute(
            "SELECT camera_id, source, cutoff FROM retention_policy"
        ):
            self._check_plan_cancelled()
            anchors = []
            last = None
            misses = 0
            for rowid, size, day in connection.execute(
                "SELECT rowid, size_bytes, cast(end_epoch / 86400 as integer) "
                f"FROM recordings {hint} "
                "WHERE camera_id=? AND source=? AND end_epoch<? ORDER BY end_epoch",
                (camera, source, cutoff),
            ):
                path = previous(day).get(rowid)
                if path is not None:
                    add(rowid, path, camera, source, size, day)
                    continue
                if misses % _EXPIRY_PATH_STRIDE == 0:
                    anchors.append(rowid)
                misses += 1
                pending[rowid] = camera, source, size, day
                last = rowid
            if last is not None and len(anchors) >= 2:
                if last != anchors[-1]:
                    anchors.append(last)
                streams.append(anchors)

        def paths(ids: list[int]) -> Iterator[tuple[int, str]]:
            ids.sort()
            for offset in range(0, len(ids), _EXPIRY_PATH_STRIDE):
                self._check_plan_cancelled()
                page = ids[offset:offset + _EXPIRY_PATH_STRIDE]
                args = ",".join("?" for _ in page)
                yield from connection.execute(
                    f"SELECT rowid, path FROM recordings WHERE rowid IN ({args})", page,
                )

        samples = dict(paths([rowid for anchors in streams for rowid in anchors]))
        for rowid, path in samples.items():
            add(rowid, path, *pending.pop(rowid))
        for anchors in streams:
            misses = 0
            for first, last_id in zip(anchors, anchors[1:]):
                self._check_plan_cancelled()
                lower, upper = samples[first], samples[last_id]
                if not isinstance(lower, str) or not isinstance(upper, str) or lower >= upper:
                    continue
                found = 0
                try:
                    for rowid, path in connection.execute(
                        "SELECT rowid, path FROM recordings WHERE path > ? AND path < ? "
                        "ORDER BY path LIMIT ?", (lower, upper, _EXPIRY_PATH_STRIDE * 2),
                    ):
                        item = pending.pop(rowid, None)
                        if item is not None:
                            add(rowid, path, *item)
                            found += 1
                except sqlite3.OperationalError as error:
                    # A range can touch malformed TEXT on an unrelated row.
                    # Retry outstanding rowids exactly. A damaged expired
                    # path still fails there, as it would without the scan.
                    if not str(error).startswith("Could not decode to UTF-8 column 'path'"):
                        raise
                    break
                # A run may start in a mixed directory or cross a rename.
                # Abandon only persistently unproductive streams.
                misses = misses + 1 if found < _EXPIRY_PATH_STRIDE // 2 else 0
                if misses >= 4:
                    break
        for rowid, path in paths(list(pending)):
            add(rowid, path, *pending.pop(rowid))
        if pending:
            raise RuntimeError("incomplete path lookup in recording retention snapshot")
        # Publish a complete, private result. Concurrent planners can use
        # either version only after checking stamps on their own snapshot.
        self._expiry_paths = (index_identity, days)
        return output

    def _protected_expired(
        self, connection: sqlite3.Connection, hint: str, expired_count: int,
    ) -> dict[tuple[str, str], tuple[int, int]]:
        """Stream a large backlog against the complete reference set."""
        if not expired_count:
            return {}
        paths = self._normalized_protected_paths()
        if not paths:
            return {}
        if expired_count <= len(paths):
            if hint and expired_count > _SMALL_EXPIRY_LIMIT:
                return self._count_protected_rows(self._expired_by_rowid(connection, hint), paths)
            self._register_protection_function(connection, paths)
            sql = EXPIRED_TOTALS_SQL.format(
                hint=hint, protection="AND survng_path_protected(r.path) = 1",
            )
        else:
            # For a large backlog, avoid fetching every expired segment's table row.
            connection.execute(
                "CREATE TEMP TABLE retention_protected (path TEXT PRIMARY KEY) WITHOUT ROWID"
            )
            connection.executemany(
                "INSERT INTO retention_protected(path) VALUES (?)", ((path,) for path in paths),
            )
            sql = PROTECTED_EXPIRED_SQL
        return self._expiry_counts(connection, sql)

    def plan(self, *, now_epoch: float | None = None) -> dict[str, Any]:
        now = time.time() if now_epoch is None else float(now_epoch)
        with self._state_lock:
            config = self.config.model_copy(deep=True)
            cameras = dict(self._cameras)
        snapshot_cutoff = now - config.snapshot_days * SECONDS_PER_DAY
        snapshot_plan = (
            dict(self.snapshot_plan_provider(snapshot_cutoff))
            if self.snapshot_plan_provider is not None
            else {
                "file_count": 0,
                "bytes": 0,
                "unindexed_files": 0,
                "expired_files": 0,
                "expired_bytes": 0,
                "per_camera": [],
            }
        )
        location_usage = self._location_usage()
        capacity_groups = self._capacity_groups(location_usage)
        total_bytes = sum(item["total_bytes"] for item in capacity_groups)
        free_bytes = sum(item["free_bytes"] for item in capacity_groups)
        used_bytes = max(0, total_bytes - free_bytes)
        prepared = self._totals.prepare(self.connection_factory, self._stop.is_set)
        with self.connection_factory() as connection:
            connection.set_progress_handler(lambda: int(self._stop.is_set()), 10_000)
            # SELECT alone does not open a transaction in sqlite3's legacy mode.
            # Keep totals and both expiry queries on the same recording snapshot.
            if not connection.in_transaction:
                connection.execute("BEGIN")
            cached = self._totals.finish(connection, prepared)
            groups: Sequence[Any]
            if cached is None:
                groups, hint = self._group_totals(connection)
            else:
                groups, hint = cached, f"INDEXED BY {RETENTION_TOTALS_INDEX}"
            # Only streams with a known retention policy may enter cleanup.
            groups = [row for row in groups if row["source"] in ("main", "live")]
            connection.execute(
                "CREATE TEMP TABLE retention_policy ("
                "camera_id TEXT NOT NULL, source TEXT NOT NULL, cutoff REAL NOT NULL, "
                "PRIMARY KEY (camera_id, source)) WITHOUT ROWID"
            )
            policy_rows: list[tuple[str, str, float]] = []
            retention_days_by_group: dict[tuple[str, str], int] = {}
            for key in groups:
                camera_id = str(key["camera_id"])
                source = str(key["source"])
                camera = cameras.get(camera_id)
                override = None
                if camera is not None:
                    override = (
                        camera.retention.main_days
                        if source == "main"
                        else camera.retention.live_days
                    )
                days = int(
                    override
                    or (config.main_days if source == "main" else config.live_days)
                )
                retention_days_by_group[(camera_id, source)] = days
                policy_rows.append((camera_id, source, now - days * SECONDS_PER_DAY))
            connection.executemany(
                "INSERT INTO retention_policy(camera_id, source, cutoff) VALUES (?, ?, ?)",
                policy_rows,
            )
            expired = self._expiry_counts(
                connection, EXPIRED_TOTALS_SQL.format(hint=hint, protection=""),
            )
            due = sum(count for count, _ in expired.values())
            lookup = self.protected_subset_provider
            prefix: Sequence[sqlite3.Row | tuple[str, str, str, int]] | None = None
            # When only a small fraction of the archive is expired, indexed
            # membership probes avoid reading the rest of the incident history.
            sparse = due * 4 <= sum(row["file_count"] for row in groups)
            if lookup is not None and due and (due <= _SMALL_EXPIRY_LIMIT or (
                hint and sparse and due <= _MAX_EXPIRY_PROBES
            )):
                if due > _SMALL_EXPIRY_LIMIT and [
                    col[1] for col in connection.execute("PRAGMA table_info(recordings)") if col[5]
                ] == ["path"]:
                    # finish validated the database identity and day triggers
                    # on this transaction. A fallback must not reuse paths.
                    identity = prepared[0] if prepared is not None and cached is not None else None
                    prefix = self._expired_path_rows(connection, hint, identity)
                else:
                    prefix = self._expired_by_rowid(connection, hint).fetchall()
            else:
                protected = self._protected_expired(connection, hint, due)

        if prefix is not None:
            # All recording values now come from the same materialized
            # snapshot. Release its WAL reader before opening the main one.
            # The provider must see the whole set in one call: a reference
            # can move between pages. A declined lookup requires full history.
            assert lookup is not None
            self._check_plan_cancelled()
            matches = lookup({row[0] for row in prefix})
            self._check_plan_cancelled()
            protected = self._count_protected_rows(
                prefix, self._normalized_protected_paths() if matches is None else matches,
            )

        totals: dict[str, int | float | None] = {
            "file_count": 0,
            "bytes": 0,
            "oldest": None,
            "newest": None,
        }
        per_camera: list[dict[str, Any]] = []
        expired_count = 0
        expired_bytes = 0
        protected_expired_count = 0
        protected_expired_bytes = 0
        for row in groups:
            camera_id = str(row["camera_id"])
            source = str(row["source"])
            key = (camera_id, source)
            retention_days = retention_days_by_group[key]
            group_protected_expired_files, group_protected_expired_bytes = protected.get(key, (0, 0))
            group_expired_files, group_expired_bytes = expired.get(key, (0, 0))
            eligible_expired_files = group_expired_files - group_protected_expired_files
            eligible_expired_bytes = group_expired_bytes - group_protected_expired_bytes
            group_bytes = int(row["bytes"] or 0)
            oldest = _optional_float(row["oldest"])
            newest = _optional_float(row["newest"])
            totals["file_count"] = int(totals["file_count"] or 0) + int(
                row["file_count"] or 0
            )
            totals["bytes"] = int(totals["bytes"] or 0) + group_bytes
            totals["oldest"] = (
                oldest
                if totals["oldest"] is None
                else min(float(totals["oldest"]), oldest or float(totals["oldest"]))
            )
            totals["newest"] = (
                newest
                if totals["newest"] is None
                else max(float(totals["newest"]), newest or float(totals["newest"]))
            )
            span = max(1.0, (newest or now) - (oldest or now))
            bytes_per_day = group_bytes / span * SECONDS_PER_DAY
            item = {
                "camera_id": camera_id,
                "source": source,
                "file_count": int(row["file_count"] or 0),
                "bytes": group_bytes,
                "bytes_per_day": round(bytes_per_day),
                "retention_days": retention_days,
                "projected_bytes": round(bytes_per_day * retention_days),
                "expired_files": eligible_expired_files,
                "expired_bytes": eligible_expired_bytes,
                "protected_expired_files": group_protected_expired_files,
                "protected_expired_bytes": group_protected_expired_bytes,
            }
            expired_count += item["expired_files"]
            expired_bytes += item["expired_bytes"]
            protected_expired_count += item["protected_expired_files"]
            protected_expired_bytes += item["protected_expired_bytes"]
            per_camera.append(item)

        indexed_bytes = int(totals["bytes"] or 0)
        storage_limit_bytes = round(config.storage_limit_tb * TIB)
        quota_reclaim = max(0, indexed_bytes - storage_limit_bytes)
        free_percent = free_bytes / total_bytes * 100 if total_bytes else 0.0
        pressured_locations: list[str] = []
        pressure_location_ids: dict[str, list[str]] = {}
        free_reclaim_by_location: dict[str, int] = {}
        free_reclaim = 0
        locations_by_id = {str(item["id"]): item for item in location_usage}
        for item in capacity_groups:
            minimum_percent = max(
                float(config.minimum_free_percent),
                float(item.get("reserve_percent") or 0.0),
            )
            target_percent = max(
                float(config.target_free_percent),
                min(100.0, float(item.get("reserve_percent") or 0.0) + 1.0),
            )
            for location_id in item["location_ids"]:
                location = locations_by_id[location_id]
                location["effective_minimum_free_percent"] = minimum_percent
                location["effective_target_free_percent"] = target_percent
            if item["state"] in {"low_space", "full"} or item["free_percent"] <= minimum_percent:
                pressured_locations.extend(item["location_ids"])
                target_free = round(item["total_bytes"] * target_percent / 100)
                item["reclaim_bytes"] = max(0, target_free - item["free_bytes"])
                pressure_key = str(item["id"])
                pressure_location_ids[pressure_key] = list(item["location_ids"])
                free_reclaim_by_location[pressure_key] = int(item["reclaim_bytes"])
                for location_id in item["location_ids"]:
                    locations_by_id[location_id]["reclaim_bytes"] = int(
                        item["reclaim_bytes"]
                    )
                free_reclaim += int(item["reclaim_bytes"])
        snapshot_expired_bytes = int(snapshot_plan.get("expired_bytes") or 0)
        # Policies may target disjoint files and filesystems. The executor
        # de-duplicates candidates; the planner must not collapse their budgets.
        planned_reclaim = max(expired_bytes, quota_reclaim, free_reclaim) + snapshot_expired_bytes
        total_span = max(
            1.0,
            (_optional_float(totals["newest"]) or now)
            - (_optional_float(totals["oldest"]) or now),
        )
        bytes_per_day = indexed_bytes / total_span * SECONDS_PER_DAY
        days_to_minimum = None
        minimum_free_bytes = round(total_bytes * config.minimum_free_percent / 100)
        if bytes_per_day > 0:
            days_to_minimum = max(0.0, (free_bytes - minimum_free_bytes) / bytes_per_day)

        reasons: list[str] = []
        if expired_bytes:
            reasons.append("age")
        if snapshot_expired_bytes:
            reasons.append("snapshot_age")
        if quota_reclaim:
            reasons.append("quota")
        if free_reclaim:
            reasons.append("free_space")
        return {
            "generated_at": _iso_time(now),
                "enabled": config.enabled,
                "automatic_cleanup": config.automatic_cleanup,
            "storage": {
                "total_bytes": total_bytes,
                "used_bytes": used_bytes,
                "free_bytes": free_bytes,
                "free_percent": round(free_percent, 1),
                "minimum_free_percent": config.minimum_free_percent,
                "target_free_percent": config.target_free_percent,
                "emergency_free_percent": config.emergency_free_percent,
                "emergency": any(
                    int(item["total_bytes"]) > 0
                    and item["free_percent"] < config.emergency_free_percent
                    for item in location_usage
                ),
                "degraded": any(
                    item["state"] not in {"online", "low_space", "full"}
                    for item in location_usage
                ),
                "locations": location_usage,
            },
            "indexed": {
                "file_count": int(totals["file_count"] or 0),
                "bytes": indexed_bytes,
                "oldest_at": _iso_time(_optional_float(totals["oldest"])),
                "newest_at": _iso_time(_optional_float(totals["newest"])),
                "bytes_per_day": round(bytes_per_day),
                "days_to_minimum_free": round(days_to_minimum, 1) if days_to_minimum is not None else None,
            },
            "policy": {
                "storage_limit_bytes": storage_limit_bytes,
                "main_days": config.main_days,
                "live_days": config.live_days,
                "snapshot_days": config.snapshot_days,
                "cleanup_batch_files": config.cleanup_batch_files,
                "protected_recent_seconds": RECENT_RECORDING_PROTECTION_SECONDS,
            },
            "reclaim": {
                "expired_files": expired_count,
                "expired_bytes": expired_bytes,
                "snapshot_expired_files": int(snapshot_plan.get("expired_files") or 0),
                "snapshot_expired_bytes": snapshot_expired_bytes,
                "protected_expired_files": protected_expired_count,
                "protected_expired_bytes": protected_expired_bytes,
                "quota_bytes": quota_reclaim,
                "free_space_bytes": free_reclaim,
                "free_space_by_location": free_reclaim_by_location,
                "pressure_location_ids": pressure_location_ids,
                "pressured_location_ids": pressured_locations,
                "planned_bytes": planned_reclaim,
                "reasons": reasons,
            },
            "snapshots": snapshot_plan,
            "per_camera": per_camera,
            "per_camera_storage": self._per_camera_storage(per_camera, snapshot_plan),
        }

    def run_once(self, *, apply: bool) -> dict[str, Any]:
        if not self._run_lock.acquire(blocking=False):
            raise RuntimeError("recording retention is already running")
        started = time.time()
        try:
            before = self.plan(now_epoch=started)
            result = self._apply_plan(
                before,
                apply=apply,
                now_epoch=started,
                quota_reclaim_bytes=int(before["reclaim"]["quota_bytes"]),
                free_reclaim_by_location=dict(
                    before["reclaim"].get("free_space_by_location") or {}
                ),
                planned_reclaim_bytes=int(before["reclaim"]["planned_bytes"]),
            )
            return {"plan": before, "result": result}
        finally:
            self._run_lock.release()

    def _deletion_done(self, deadline: float, result: dict[str, Any]) -> bool:
        if self._stop.is_set():
            result["cancelled"] = True
        elif time.monotonic() >= deadline:
            result["batch_saturated"] = True
        return bool(result["cancelled"] or result["batch_saturated"])

    def _defer_deletion(self, path: str, result: dict[str, Any]) -> None:
        # A reader of the oldest file must not consume the pressure budget
        # on every pass. This is just a skip, never authority to remove it.
        result["protected_files"] += 1
        result["selected_files"] -= 1
        self._deferred_timings.add(path)

    def _probe_deletions(
        self, candidates: list[sqlite3.Row], deadline: float, result: dict[str, Any],
    ) -> Iterator[tuple[sqlite3.Row, Path, str]]:
        """Resolve names and sample volume health before taking ownership."""
        for offset in range(0, len(candidates), _PROTECTION_PAGE_SIZE):
            if self._deletion_done(deadline, result):
                return
            page = candidates[offset:offset + _PROTECTION_PAGE_SIZE]
            unsettled = self.unsettled_timings_provider(page) if self.unsettled_timings_provider else {}
            for row in page:
                if self._deletion_done(deadline, result):
                    return
                raw_path = str(row["path"])
                if raw_path in unsettled:
                    self._defer_deletion(unsettled[raw_path], result)
                    continue
                try:
                    path = self._safe_recording_path(raw_path)
                except ValueError:
                    result["failed_files"] += 1
                    LOGGER.error("Retention rejected recording path outside storage: %s", raw_path)
                    continue
                if (self.unsettled_timings_provider is not None and str(path) != raw_path
                        and _GENERATED_SUFFIX.search(path.name)):
                    # The index page checked the published path, never a
                    # symlink's target under another generation or volume.
                    self._defer_deletion(raw_path, result)
                    continue
                verdict = self._deletion_verdict(path)
                if verdict not in {"present", "confirmed_absent"}:
                    result["failed_files"] += 1
                    self._record_delete_failure(raw_path)
                    LOGGER.warning(
                        "Retention skipped %s because its storage location cannot confirm the file is present",
                        path,
                    )
                    continue
                yield row, path, verdict

    def _delete_chunk(
        self,
        chunk: list[tuple[sqlite3.Row, Path, str]],
        deadline: float,
        result: dict[str, Any],
        empty_directory_candidates: set[Path],
        timing: RetentionSample,
    ) -> None:
        """Keep exclusive ownership until conditional index cleanup commits."""
        if self._deletion_done(deadline, result):
            return
        keys = {str(path) for _, path, _ in chunk}
        with ExitStack() as owners:
            if self.recording_locks is not None:
                with timing.stage("ownership_ms"):
                    lease, held = self.recording_locks.exclusive_available(keys)
                    if lease is None:
                        held = set()
                    else:
                        owners.callback(lease.close)
            else:
                held = keys
            requested: set[str] = set()
            for row, path, _ in chunk:
                if str(path) in held:
                    requested.update((str(row["path"]), str(path)))
                else:
                    self._defer_deletion(str(row["path"]), result)
            if self._deletion_done(deadline, result) or not requested:
                return
            # A producer may have committed while we were probing the volume.
            # Never share the selection snapshot or its fallback across locks.
            with timing.stage("recheck_ms"):
                lookup = self.protected_subset_provider
                protected = lookup(requested.copy()) if lookup is not None else None
                fallback = protected is None
                if protected is None:
                    if self._deletion_done(deadline, result):
                        return
                    protected = self._normalized_protected_paths().intersection(requested)
            if self._deletion_done(deadline, result):
                return
            removed: list[tuple[Any, ...]] = []
            try:
                with self.connection_factory() as connection:
                    for row, path, verdict in chunk:
                        raw_path = str(row["path"])
                        if str(path) not in held:
                            continue
                        if self._deletion_done(deadline, result):
                            break
                        if raw_path in protected or str(path) in protected:
                            self._defer_deletion(raw_path, result)
                            continue
                        identity = tuple(row[column] for column in _IDENTITY_COLUMNS)
                        # Autocommit reads, one primary-key lookup just before
                        # unlink. A different row now owns a reused path.
                        with timing.stage("identity_ms"):
                            if not connection.execute(
                                "SELECT 1 FROM recordings WHERE " + _SAME_RECORDING, identity,
                            ).fetchone():
                                self._defer_deletion(raw_path, result)
                                continue
                        if self._deletion_done(deadline, result):
                            break
                        if self._delete_recording(row, path, verdict, result, empty_directory_candidates, timing):
                            removed.append(identity)
            finally:
                # Even when a later callback fails, commit completed removals
                # before releasing the lease. The writer never does media I/O.
                if removed:
                    # Include the entire conditional delete transaction through commit and close.
                    with timing.stage("index_commit_ms"), self.connection_factory() as writer:
                        writer.executemany("DELETE FROM recordings WHERE " + _SAME_RECORDING, removed)
            # A legacy spelling can force a full history scan. Limit that
            # cost to one guarded chunk per pass. Never reuse its snapshot.
            if fallback and self.recording_locks is not None and len(chunk) == _DELETION_CHUNK_SIZE:
                result["batch_saturated"] = True

    def _delete_recording(
        self,
        row: sqlite3.Row,
        path: Path,
        verdict: str,
        result: dict[str, Any],
        empty_directory_candidates: set[Path],
        timing: RetentionSample,
    ) -> bool:
        """Return whether to conditionally remove this exact index row.

        probe_ms includes the initial probe iterator and either volume confirmation.
        media_ms only covers the fenced delete callback or direct unlink.
        """
        raw_path = str(row["path"])
        try:
            if verdict == "confirmed_absent":
                # The file could have reappeared between the first probe
                # and acquiring the lock. Never unlink a newly present file.
                with timing.stage("probe_ms"):
                    confirmation = self._deletion_verdict(path)
                if confirmation != "confirmed_absent":
                    self._defer_deletion(raw_path, result)
                    return False
                result["missing_files"] += 1
            else:
                with timing.stage("media_ms"):
                    if self.delete_recording_provider is not None:
                        if not self.delete_recording_provider(path):
                            self._defer_deletion(raw_path, result)
                            return False
                    else:
                        path.unlink()
                result["deleted_files"] += 1
                result["deleted_bytes"] += int(row["size_bytes"] or 0)
                location_id = str(row["location_id"] or "default")
                deleted_by_location = result["recording_deleted_bytes_by_location"]
                deleted_by_location[location_id] = (
                    int(deleted_by_location.get(location_id) or 0)
                    + int(row["size_bytes"] or 0)
                )
                empty_directory_candidates.add(path.parent)
        except FileNotFoundError:
            # An unmount between the earlier verdict and unlink must not
            # drop the index row.
            with timing.stage("probe_ms"):
                confirmation = self._deletion_verdict(path)
            if confirmation != "confirmed_absent":
                result["failed_files"] += 1
                self._record_delete_failure(raw_path)
                LOGGER.warning("Retention kept index row for %s because its storage location is offline", path)
                return False
            result["missing_files"] += 1
        except OSError as error:
            result["failed_files"] += 1
            self._record_delete_failure(raw_path)
            LOGGER.warning("Retention could not delete %s: %s", path, error)
            return False
        self._clear_delete_failure(raw_path)
        return True

    def _apply_plan(
        self,
        plan: Mapping[str, Any],
        *,
        apply: bool,
        now_epoch: float,
        planned_reclaim_bytes: int,
        quota_reclaim_bytes: int,
        free_reclaim_by_location: Mapping[str, int],
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "started_at": _iso_time(now_epoch),
            "finished_at": None,
            "apply": apply,
            "selected_files": 0,
            "deleted_files": 0,
            "missing_files": 0,
            "deleted_bytes": 0,
            "failed_files": 0,
            "protected_files": 0,
            "recording_deleted_files": 0,
            "recording_deleted_bytes": 0,
            "recording_deleted_bytes_by_location": {},
            "snapshot_selected_files": 0,
            "snapshot_deleted_files": 0,
            "snapshot_missing_files": 0,
            "snapshot_deleted_bytes": 0,
            "snapshot_failed_files": 0,
            "batch_saturated": False,
            "cancelled": False,
            "remaining_planned_bytes": max(0, int(planned_reclaim_bytes)),
        }
        if not apply:
            result["finished_at"] = _iso_time(time.time())
            return result

        def cancelled(error: BaseException | None) -> bool:
            if error is None:
                return bool(result["cancelled"])
            return self._stop.is_set() and _is_progress_interrupt(error)

        with self.cleanup_timing.run(cancelled) as timing:
            try:
                with timing.stage("selection_ms"):
                    candidates = self._candidates(
                        plan,
                        now_epoch=now_epoch,
                        quota_reclaim_bytes=quota_reclaim_bytes,
                        free_reclaim_by_location=free_reclaim_by_location,
                    )
            finally:
                # Forget the previous skips even on an empty or interrupted
                # selection. Every retry still needs fresh positive evidence.
                previous = self._deferred_timings
                self._deferred_timings = set()
            result["cancelled"] = self._stop.is_set()
            # Selection on a large index (including legacy storage-path checks)
            # can exceed the deletion budget. Start that budget only once work
            # is ready, or every pass can expire before removing its first file.
            batch_deadline = time.monotonic() + RETENTION_BATCH_TIME_BUDGET_SECONDS
            result["selected_files"] = len(candidates)
            empty_directory_candidates: set[Path] = set()
            probes = self._probe_deletions(candidates, batch_deadline, result)
            while True:
                # The generator does the media probes only when consumed.
                with timing.stage("probe_ms"):
                    chunk = list(islice(probes, _DELETION_CHUNK_SIZE))
                if not chunk:
                    break
                self._delete_chunk(chunk, batch_deadline, result, empty_directory_candidates, timing)
                if result["cancelled"] or result["batch_saturated"]:
                    break
            # A stuck journal must not consume the oldest slot or the entire
            # pressure budget every time. Accumulate skips until a clean pass,
            # bounded by one maximum-size batch of paths and generation IDs.
            if (self._deferred_timings and not result["cancelled"]
                    and len(previous) + len(self._deferred_timings) <= 10_000):
                self._deferred_timings.update(previous)
            with timing.stage("directories_ms"):
                self._remove_empty_directories(empty_directory_candidates)
            result["recording_deleted_files"] = int(result["deleted_files"])
            result["recording_deleted_bytes"] = int(result["deleted_bytes"])
            if self.snapshot_cleanup_provider is not None and not self._stop.is_set():
                remaining_slots = max(
                    0,
                    min(
                        250,
                        int(plan.get("policy", {}).get("cleanup_batch_files") or 100)
                        - int(result["selected_files"]),
                    ),
                )
                snapshot_cutoff = now_epoch - int(
                    plan.get("policy", {}).get("snapshot_days") or 1095
                ) * SECONDS_PER_DAY
                snapshot_result = {}
                if remaining_slots > 0:
                    with timing.stage("snapshot_cleanup_ms"):
                        snapshot_result = dict(self.snapshot_cleanup_provider(snapshot_cutoff, remaining_slots))
                result["snapshot_selected_files"] = int(
                    snapshot_result.get("selected_files") or 0
                )
                result["snapshot_deleted_files"] = int(
                    snapshot_result.get("deleted_files") or 0
                )
                result["snapshot_missing_files"] = int(
                    snapshot_result.get("missing_files") or 0
                )
                result["snapshot_deleted_bytes"] = int(
                    snapshot_result.get("deleted_bytes") or 0
                )
                result["snapshot_failed_files"] = int(
                    snapshot_result.get("failed_files") or 0
                )
                result["selected_files"] += result["snapshot_selected_files"]
                result["deleted_files"] += result["snapshot_deleted_files"]
                result["missing_files"] += result["snapshot_missing_files"]
                result["deleted_bytes"] += result["snapshot_deleted_bytes"]
                result["failed_files"] += result["snapshot_failed_files"]
                result["batch_saturated"] = bool(
                    result["batch_saturated"]
                    or snapshot_result.get("batch_saturated")
                )
            result["remaining_planned_bytes"] = max(
                0,
                int(planned_reclaim_bytes) - int(result["deleted_bytes"]),
            )
        result["finished_at"] = _iso_time(time.time())
        return result

    def _wait_for_first_plan(self) -> None:
        """Give cameras priority over the first automatic scan on healthy volumes."""
        deadline = time.monotonic() + RETENTION_ADMISSION_DEADLINE_SECONDS
        delay = float(RETENTION_INITIAL_DELAY_SECONDS)
        while not self._stop.is_set():
            # Manual requests, configuration changes and pressure must wake
            # this worker immediately, including during the initial delay.
            if self._wake.wait(delay):
                self._wake.clear()
                return
            if (self._stop.is_set() or self._initial_plan_ready is None
                    or not self.config.enabled or not self.config.automatic_cleanup
                    or time.monotonic() >= deadline):
                return
            try:
                if self._initial_plan_ready():
                    return
                locations = self._location_usage()
                if not locations or any(
                    item["state"] != "online" or item["total_bytes"] <= 0
                    or self._location_below_minimum(item) for item in locations
                ):
                    return
            except Exception:
                LOGGER.warning("Could not confirm startup capacity and admission, proceeding with retention",
                               exc_info=True)
                return
            delay = min(RETENTION_RETRY_SECONDS, deadline - time.monotonic())
            if delay <= 0:
                return

    def _loop(self) -> None:
        wait_seconds = None
        while not self._stop.is_set():
            if wait_seconds is None:
                self._wait_for_first_plan()
            else:
                self._wait_for_cycle(wait_seconds)
            if self._stop.is_set():
                return
            with self._state_lock:
                pressure_cycle = self._pressure_pending
                self._pressure_pending = False
                requested_apply = self._requested_apply
                self._requested_apply = False
                cleanup_active = self._cleanup_active
                manual_cleanup_active = self._manual_cleanup_active
                force_plan = self._force_plan
                self._force_plan = False
                cached_plan = copy.deepcopy(self._status.get("plan"))
            automatic_apply = self.config.enabled and self.config.automatic_cleanup
            apply = requested_apply or automatic_apply or (
                cleanup_active and manual_cleanup_active
            )
            sampled_monotonic = time.monotonic()
            plan_due = bool(
                force_plan
                or not isinstance(cached_plan, dict)
                or sampled_monotonic - self._last_plan_monotonic
                >= RETENTION_PLAN_INTERVAL_SECONDS
            )
            if not plan_due and not cleanup_active and self._storage_below_minimum():
                # Scheduled dry-run cycles must still project new disk pressure;
                # active bounded batches keep their existing cached plan.
                plan_due = True
            if not plan_due and not apply:
                with self._state_lock:
                    self._status = {**self._status, "state": "idle", "error": ""}
                wait_seconds = RETENTION_CLEANUP_INTERVAL_SECONDS
                continue
            with self._state_lock:
                self._status = {
                    **self._status,
                    "state": "planning" if plan_due else "cleaning",
                    "error": "",
                }
            try:
                if plan_due:
                    plan = self.plan()
                    self._last_plan_monotonic = sampled_monotonic
                    self._set_reclaim_budgets(plan)
                    self._planned_reclaim_remaining = int(
                        plan["reclaim"]["planned_bytes"]
                    )
                    if apply and (
                        self._cleanup_started_epoch is None
                        or requested_apply
                        or not cleanup_active
                    ):
                        self._start_cleanup_progress(
                            planned_bytes=self._planned_reclaim_remaining,
                            now_epoch=time.time(),
                        )
                else:
                    plan = cached_plan
                with self._state_lock:
                    self._status = {
                        **self._status,
                        "state": "cleaning" if apply else "idle",
                        "plan": plan,
                        "last_plan_at": (
                            plan["generated_at"]
                            if plan_due
                            else self._status.get("last_plan_at")
                        ),
                    }
                result = self._run_cached_plan(plan, apply=apply)
                if apply and self._cleanup_started_epoch is not None:
                    self._cleanup_reclaimed_bytes += int(result["deleted_bytes"])
                    self._cleanup_batches_completed += 1
                if (
                    apply
                    and int(result["selected_files"]) == 0
                    and int(result["remaining_planned_bytes"]) > 0
                ):
                    # The local recording index can change between the daily plan
                    # and a cleanup pass. Refresh immediately rather than leaving
                    # already-pruned rows advertised as reclaimable for a day.
                    plan = self.plan()
                    self._last_plan_monotonic = time.monotonic()
                    self._set_reclaim_budgets(plan)
                    self._planned_reclaim_remaining = int(
                        plan["reclaim"]["planned_bytes"]
                    )
                    result["remaining_planned_bytes"] = self._planned_reclaim_remaining
                    result["plan_refreshed"] = True
                    result["refreshed_at"] = plan["generated_at"]
                should_continue = bool(
                    apply
                    and (
                        int(result["selected_files"])
                        >= int(plan.get("policy", {}).get("cleanup_batch_files") or 100)
                        or bool(result.get("batch_saturated"))
                    )
                    and (result["deleted_files"] or result["missing_files"])
                )
                if (
                    apply
                    and not should_continue
                    and (result["deleted_files"] or result["missing_files"])
                ):
                    # The plan shown to operators is otherwise the pre-cleanup
                    # snapshot for up to a day. Rebuild it once, after the final
                    # bounded batch, so free space, indexed usage, and eligible
                    # bytes all describe the completed cleanup.
                    plan = self.plan()
                    self._last_plan_monotonic = time.monotonic()
                    self._set_reclaim_budgets(plan)
                    self._planned_reclaim_remaining = int(
                        plan["reclaim"]["planned_bytes"]
                    )
                    result["remaining_planned_bytes"] = self._planned_reclaim_remaining
                    result["plan_refreshed"] = True
                    result["refreshed_at"] = plan["generated_at"]
                with self._state_lock:
                    self._cleanup_active = should_continue
                    self._manual_cleanup_active = should_continue and (
                        requested_apply or manual_cleanup_active
                    )
                    if result["deleted_files"] or result["missing_files"]:
                        self._pressure_idle_cycles = 0
                        self._next_pressure_plan_monotonic = time.monotonic() + RETENTION_RETRY_SECONDS
                    elif pressure_cycle:
                        self._pressure_idle_cycles = min(5, self._pressure_idle_cycles + 1)
                        self._next_pressure_plan_monotonic = time.monotonic() + min(
                            RETENTION_FAILURE_RETRY_MAX_SECONDS,
                            RETENTION_PRESSURE_IDLE_RETRY_SECONDS * 2 ** (self._pressure_idle_cycles - 1),
                        )
                    progress = (
                        self._cleanup_progress(time.time())
                        if self._cleanup_started_epoch is not None
                        else None
                    )
                    if progress is not None and not should_continue:
                        progress["active"] = False
                        self._cleanup_started_epoch = None
                    self._status = {
                        **self._status,
                        "state": "waiting" if should_continue else "idle",
                        "enabled": self.config.enabled,
                        "automatic_cleanup": self.config.automatic_cleanup,
                        "last_run_at": result["finished_at"] if apply else self._status.get("last_run_at"),
                        "last_plan_at": (
                            plan["generated_at"]
                            if result.get("plan_refreshed")
                            else self._status.get("last_plan_at")
                        ),
                        "error": "",
                        "plan": plan,
                        "last_run": result if apply else self._status.get("last_run"),
                        "progress": progress,
                    }
                wait_seconds = (
                    RETENTION_RETRY_SECONDS
                    if should_continue
                    else RETENTION_CLEANUP_INTERVAL_SECONDS
                )
            except Exception as error:
                if self._stop.is_set() and _is_progress_interrupt(error):
                    # stop() aborts an in-flight scan through the progress
                    # handler; that is a cancellation (for example a settings
                    # reload replacing this worker), not a failure.
                    LOGGER.info("Recording retention cycle cancelled: worker stopping")
                    with self._state_lock:
                        self._cleanup_active = False
                        self._cleanup_started_epoch = None
                        self._status = {**self._status, "state": "stopped", "progress": None}
                    return
                LOGGER.exception("Recording retention cycle failed")
                with self._state_lock:
                    self._cleanup_active = False
                    self._force_plan = True
                    self._status = {**self._status, "state": "error", "error": str(error)}
                wait_seconds = RETENTION_CLEANUP_INTERVAL_SECONDS

    def _run_cached_plan(
        self,
        plan: Mapping[str, Any],
        *,
        apply: bool,
    ) -> dict[str, Any]:
        if not self._run_lock.acquire(blocking=False):
            raise RuntimeError("recording retention is already running")
        try:
            result = self._apply_plan(
                plan,
                apply=apply,
                now_epoch=time.time(),
                quota_reclaim_bytes=self._quota_reclaim_remaining,
                free_reclaim_by_location=self._free_reclaim_remaining,
                planned_reclaim_bytes=self._planned_reclaim_remaining,
            )
            recording_deleted = int(result["recording_deleted_bytes"])
            self._quota_reclaim_remaining = max(
                0,
                self._quota_reclaim_remaining - recording_deleted,
            )
            for location_id, deleted_bytes in dict(
                result.get("recording_deleted_bytes_by_location") or {}
            ).items():
                for pressure_key, member_ids in dict(
                    plan.get("reclaim", {}).get("pressure_location_ids") or {}
                ).items():
                    if str(location_id) in member_ids:
                        self._free_reclaim_remaining[str(pressure_key)] = max(
                            0,
                            int(self._free_reclaim_remaining.get(str(pressure_key), 0))
                            - int(deleted_bytes),
                        )
            self._planned_reclaim_remaining = int(
                result["remaining_planned_bytes"]
            )
            if isinstance(plan, dict):
                reclaim = dict(plan.get("reclaim") or {})
                reclaim["planned_bytes"] = self._planned_reclaim_remaining
                reclaim["quota_bytes"] = max(
                    0,
                    int(reclaim.get("quota_bytes") or 0)
                    - recording_deleted,
                )
                reclaim["free_space_by_location"] = dict(self._free_reclaim_remaining)
                reclaim["free_space_bytes"] = sum(self._free_reclaim_remaining.values())
                plan["reclaim"] = reclaim
            return result
        finally:
            self._run_lock.release()

    def _location_below_minimum(self, item: Mapping[str, Any]) -> bool:
        return int(item["total_bytes"]) > 0 and (
            item["state"] in {"low_space", "full"}
            or item["free_percent"] <= max(
                float(self.config.minimum_free_percent), float(item.get("reserve_percent") or 0.0)
            )
        )

    def _storage_below_minimum(self) -> bool:
        return any(self._location_below_minimum(item) for item in self._location_usage())

    def _set_reclaim_budgets(self, plan: Mapping[str, Any]) -> None:
        reclaim = plan.get("reclaim") or {}
        self._quota_reclaim_remaining = max(0, int(reclaim.get("quota_bytes") or 0))
        self._free_reclaim_remaining = {
            str(location_id): max(0, int(value or 0))
            for location_id, value in dict(
                reclaim.get("free_space_by_location") or {}
            ).items()
        }

    def _record_delete_failure(self, path: str) -> None:
        if path not in self._delete_failure_attempts and len(
            self._delete_failure_attempts
        ) >= 5_000:
            oldest = next(iter(self._delete_failure_attempts))
            self._clear_delete_failure(oldest)
        attempts = min(10, self._delete_failure_attempts.get(path, 0) + 1)
        self._delete_failure_attempts[path] = attempts
        self._delete_retry_after[path] = time.monotonic() + min(
            RETENTION_FAILURE_RETRY_MAX_SECONDS,
            5 * (2 ** (attempts - 1)),
        )

    def _clear_delete_failure(self, path: str) -> None:
        self._delete_failure_attempts.pop(path, None)
        self._delete_retry_after.pop(path, None)

    def _candidate_retry_ready(self, path: str) -> bool:
        return self._delete_retry_after.get(path, 0.0) <= time.monotonic()

    def _location_usage(self) -> list[dict[str, Any]]:
        if self.media_storage is None:
            try:
                usage = shutil.disk_usage(self.storage_dir)
            except OSError:
                return []
            return [{
                "id": "default",
                "name": "Primary media",
                "path": str(self.storage_dir),
                "state": "online",
                "total_bytes": usage.total,
                "free_bytes": usage.free,
                "free_percent": round(usage.free / usage.total * 100, 1) if usage.total else 0.0,
                "reserve_percent": 0.0,
                "reclaim_bytes": 0,
            }]
        payload: list[dict[str, Any]] = []
        for status in self.media_storage.statuses():
            if "recordings" not in status.roles:
                continue
            payload.append({
                "id": status.id,
                "name": status.name,
                "path": str(status.path),
                "state": status.state,
                "total_bytes": status.total_bytes,
                "free_bytes": status.free_bytes,
                "free_percent": (
                    round(status.free_bytes / status.total_bytes * 100, 1)
                    if status.total_bytes > 0
                    else 0.0
                ),
                "reserve_percent": status.reserve_percent,
                "filesystem_id": status.filesystem_id,
                "error": status.error,
                "reclaim_bytes": 0,
            })
        return payload

    @staticmethod
    def _capacity_groups(
        location_usage: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        """Collapse logical roots that share one physical filesystem."""
        grouped: dict[str, dict[str, Any]] = {}
        for location in location_usage:
            if int(location.get("total_bytes") or 0) <= 0:
                continue
            filesystem_id = str(location.get("filesystem_id") or "")
            key = filesystem_id or str(location["id"])
            item = grouped.get(key)
            if item is None:
                grouped[key] = {
                    "id": key,
                    "location_ids": [str(location["id"])],
                    "state": str(location.get("state") or "unavailable"),
                    "total_bytes": int(location.get("total_bytes") or 0),
                    "free_bytes": int(location.get("free_bytes") or 0),
                    "free_percent": float(location.get("free_percent") or 0.0),
                    "reserve_percent": float(location.get("reserve_percent") or 0.0),
                    "reclaim_bytes": 0,
                }
                continue
            item["location_ids"].append(str(location["id"]))
            item["reserve_percent"] = max(
                float(item["reserve_percent"]),
                float(location.get("reserve_percent") or 0.0),
            )
            if str(location.get("state")) == "full":
                item["state"] = "full"
            elif str(location.get("state")) == "low_space" and item["state"] != "full":
                item["state"] = "low_space"
        return list(grouped.values())

    def _normalized_protected_paths(self) -> set[str]:
        """Normalize protection keys once without touching the media filesystem."""
        normalized: set[str] = set()
        root = str(self.storage_dir)
        for raw_path in self.protected_paths_provider():
            value = str(raw_path or "")
            if not value:
                continue
            if not os.path.isabs(value):
                value = os.path.join(root, value)
            normalized.add(os.path.normpath(value))
        return normalized

    @classmethod
    def _register_protection_function(
        cls,
        connection: sqlite3.Connection,
        protected_paths: set[str],
    ) -> None:
        connection.create_function(
            "survng_path_protected",
            1,
            lambda raw_path: int(str(raw_path or "") in protected_paths),
            deterministic=True,
        )

    def _selection_protection(self) -> Callable[[set[str]], set[str]]:
        """Share a fallback snapshot across pages, never across the final check."""
        lookup = self.protected_subset_provider
        if lookup is None:
            return self._normalized_protected_paths().intersection
        protected: set[str] | None = None

        def excluded(paths: set[str]) -> set[str]:
            nonlocal protected
            if protected is None:
                # A provider can filter its input in place before declining.
                subset = lookup(paths.copy())
                if subset is not None:
                    return subset
                if self._stop.is_set():
                    return paths
                protected = self._normalized_protected_paths()
            return protected.intersection(paths)

        return excluded

    def _eligible_rows(
        self,
        reads: _SelectionReads,
        streams: Sequence[Iterator[sqlite3.Row]],
        limit_per_group: int,
        excluded: Callable[[set[str]], set[str]],
    ) -> Generator[sqlite3.Row, None, None]:
        remaining = [limit_per_group] * len(streams)

        def tagged(group: int, rows: Iterator[sqlite3.Row]) -> Iterator[tuple[int, sqlite3.Row]]:
            for row in rows:
                if not remaining[group]:
                    return
                yield group, row

        # Merge raw rows first. Asking each stream for its first eligible row
        # could scan an entire protected stream newer than the whole batch.
        heads = [tagged(group, rows) for group, rows in enumerate(streams)]
        page_size = _PROTECTION_PAGE_SIZE
        with closing(heapq.merge(*heads, key=lambda item: float(item[1]["start_epoch"] or 0))) as merged:
            exhausted = False
            while not exhausted and not self._stop.is_set():
                with self.connection_factory() as connection:
                    if not connection.in_transaction:
                        connection.execute("BEGIN")
                    reads.pages += 1
                    reads.connection = connection
                    try:
                        page = list(islice(merged, page_size))
                    finally:
                        reads.connection = None
                exhausted = len(page) < page_size
                if not page or self._stop.is_set():
                    return
                if self._deferred_timings:
                    # Apply timing vetoes after merging. Filtering a cursor
                    # first can drain a newer generation just to find its head.
                    page = [
                        (group, row) for group, row in page
                        if row["path"] not in self._deferred_timings
                        and self._timing_generation(row["path"]) not in self._deferred_timings
                    ]
                    if not page:
                        page_size = min(page_size * 2, _MAX_PROTECTION_PAGE_SIZE)
                        continue
                protected = excluded({row["path"] for _, row in page})
                if self._stop.is_set():
                    return
                # A long protected prefix otherwise opens a main database
                # connection per small page. Bound read-ahead and stop latency.
                if all(row["path"] in protected for _, row in page):
                    page_size = min(page_size * 2, _MAX_PROTECTION_PAGE_SIZE)
                    continue
                page_size = _PROTECTION_PAGE_SIZE
                for group, row in page:
                    # Count eligible rows before retry filtering, as in the
                    # original per-stream limit. A page can span this limit.
                    if remaining[group] and row["path"] not in protected:
                        remaining[group] -= 1
                        yield row

    @staticmethod
    def _timing_generation(path: str) -> str:
        match = _GENERATED_SUFFIX.search(path)
        return match.group(1) if match else path

    def _oldest_member_rows(
        self,
        bounds: tuple[int, int],
        reads: _SelectionReads,
        camera: str,
        source: str,
        cutoff: float,
        location: str | None,
    ) -> Iterator[sqlite3.Row]:
        """Release the index snapshot before merging or checking references."""
        index = "recordings_location_retention" if location is not None else "recordings_range"
        clause = "AND location_id = ?" if location is not None else ""
        params = (camera, source, cutoff, cutoff, *bounds)
        if location is not None:
            params += (location,)
        prefix = _OrderedPrefix(
            f"FROM recordings INDEXED BY {index} "
            "WHERE camera_id = ? AND source = ? AND start_epoch < ? AND end_epoch < ? "
            f"AND rowid BETWEEN ? AND ? {clause} ", params,
        )
        reads.prefixes.append(prefix)
        # A moved row may reappear later. Bound even an all-protected scan
        # by the original rowid span without counting the entire archive.
        available = bounds[1] - bounds[0] + 1
        fetched = 0
        after: tuple[float, float, int] | None = None
        while fetched < available and not self._stop.is_set():
            # Start small for younger streams, then grow during long prefixes.
            size = min(max(8, fetched), _PROTECTION_PAGE_SIZE, available - fetched)
            seek = "AND (start_epoch, end_epoch, rowid) > (?, ?, ?)" if after else ""
            assert reads.connection is not None
            page = reads.connection.execute(
                f"""
                SELECT {", ".join(_IDENTITY_COLUMNS)}
                {prefix.query} {seek}
                ORDER BY start_epoch, end_epoch, rowid LIMIT ?
                """,
                (*params, *(after or ()), size),
            ).fetchall()
            prefix.record(page, size)
            yield from page
            if len(page) < size:
                return
            fetched += len(page)
            last = page[-1]
            after = last["start_epoch"], last["end_epoch"], last["rowid"]

    @contextmanager
    def _oldest_group_rows(
        self,
        bounds: tuple[int, int],
        groups: Sequence[Mapping[str, Any]],
        *,
        excluded: Callable[[set[str]], set[str]],
        protected_cutoff: float,
        limit_per_group: int,
        age_limited: bool,
        now_epoch: float,
        location_ids: Sequence[str] = (),
    ) -> Iterator[Iterator[sqlite3.Row]]:
        """Merge oldest-first streams, seeking only the requested pressure locations."""
        # An IN over several volumes can sort the whole backlog. Use one
        # ordered seek per member, merging before the shared per-stream limit.
        reads = _SelectionReads()
        with ExitStack() as stack:
            streams: list[Iterator[sqlite3.Row]] = []
            for group in groups:
                if self._stop.is_set():
                    break
                cutoff = protected_cutoff
                if age_limited:
                    cutoff = min(
                        cutoff,
                        now_epoch - int(group["retention_days"]) * SECONDS_PER_DAY,
                    )
                members = []
                for location in location_ids or (None,):
                    rows = self._oldest_member_rows(
                        bounds, reads, group["camera_id"], group["source"], cutoff, location,
                    )
                    members.append(stack.enter_context(closing(rows)))
                ordered = heapq.merge(
                    *members, key=lambda row: (row["start_epoch"], row["end_epoch"], row["rowid"]),
                )
                streams.append(stack.enter_context(closing(ordered)))
            with closing(self._eligible_rows(reads, streams, limit_per_group, excluded)) as rows:
                yield rows
        if self._stop.is_set() or reads.pages <= 1:
            return
        # A correction can move an unseen older clip behind a page cursor,
        # or move a seen clip forward and consume the tail of the batch.
        with self.connection_factory() as connection:
            if not connection.in_transaction:
                connection.execute("BEGIN")
            for prefix in reads.prefixes:
                if self._stop.is_set():
                    return
                if not prefix.matches(connection, self._stop.is_set):
                    break
            else:
                return
        # A successful read can report a changed order. Retry outside the
        # transaction so a normal correction is not a database failure.
        if not self._stop.is_set():
            raise _SelectionChanged

    @staticmethod
    def _per_camera_storage(
        recording_rows: Sequence[Mapping[str, Any]],
        snapshot_plan: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        by_camera: dict[str, dict[str, Any]] = {}
        for row in recording_rows:
            camera_id = str(row.get("camera_id") or "")
            item = by_camera.setdefault(
                camera_id,
                {
                    "camera_id": camera_id,
                    "recording_bytes": 0,
                    "recording_files": 0,
                    "snapshot_bytes": 0,
                    "snapshot_files": 0,
                },
            )
            item["recording_bytes"] += int(row.get("bytes") or 0)
            item["recording_files"] += int(row.get("file_count") or 0)
        for row in snapshot_plan.get("per_camera", []):
            if not isinstance(row, Mapping):
                continue
            camera_id = str(row.get("camera_id") or "")
            item = by_camera.setdefault(
                camera_id,
                {
                    "camera_id": camera_id,
                    "recording_bytes": 0,
                    "recording_files": 0,
                    "snapshot_bytes": 0,
                    "snapshot_files": 0,
                },
            )
            item["snapshot_bytes"] += int(row.get("bytes") or 0)
            item["snapshot_files"] += int(row.get("file_count") or 0)
        return [by_camera[camera_id] for camera_id in sorted(by_camera)]

    def _has_expired_recordings(
        self, groups: Sequence[Mapping[str, Any]], now_epoch: float,
    ) -> bool:
        """Probe the current index before loading incident history for an age-only batch."""
        with self.connection_factory() as connection:
            for group in groups:
                if self._stop.is_set():
                    return False
                cutoff = now_epoch - int(group["retention_days"]) * SECONDS_PER_DAY
                if connection.execute(
                    "SELECT 1 FROM recordings WHERE camera_id = ? AND source = ? "
                    "AND start_epoch < ? AND end_epoch < ? LIMIT 1",
                    (group["camera_id"], group["source"], cutoff, cutoff),
                ).fetchone():
                    return True
        return False

    def _candidates(
        self,
        plan: Mapping[str, Any],
        *,
        now_epoch: float,
        quota_reclaim_bytes: int,
        free_reclaim_by_location: Mapping[str, int],
    ) -> list[sqlite3.Row]:
        if self._stop.is_set():
            return []
        groups = plan.get("per_camera", [])
        # Only probe for an idle age-only pass. A stale daily plan can suggest
        # work but cannot rule it out, and pressure can select unexpired files.
        if (
            not quota_reclaim_bytes
            and not any(free_reclaim_by_location.values())
            and not any(g.get("expired_files") or g.get("protected_expired_files") for g in groups)
            and not self._has_expired_recordings(groups, now_epoch)
        ):
            return []
        with self.connection_factory() as connection:
            # Two independent seeks. Leave backfilled rows for the next pass.
            first, last = connection.execute(
                "SELECT (SELECT min(rowid) FROM recordings), (SELECT max(rowid) FROM recordings)"
            ).fetchone()
        if first is None:
            return []
        for _ in range(2):
            try:
                return self._select_candidates(
                    plan, bounds=(first, last), now_epoch=now_epoch, quota_reclaim_bytes=quota_reclaim_bytes,
                    free_reclaim_by_location=free_reclaim_by_location,
                )
            except _SelectionChanged:
                # Rebuild from scratch once. During sustained retiming,
                # defer cleanup rather than dropping a possibly newer clip.
                continue
        LOGGER.debug("Recording order changed during both retention selection attempts")
        return []

    def _select_candidates(
        self,
        plan: Mapping[str, Any],
        *,
        bounds: tuple[int, int],
        now_epoch: float,
        quota_reclaim_bytes: int,
        free_reclaim_by_location: Mapping[str, int],
    ) -> list[sqlite3.Row]:
        groups = plan.get("per_camera", [])
        limit = max(1, int(plan.get("policy", {}).get("cleanup_batch_files") or 100))
        protected_cutoff = now_epoch - RECENT_RECORDING_PROTECTION_SECONDS
        excluded = self._selection_protection()
        candidates: dict[str, sqlite3.Row] = {}
        if not self._stop.is_set():
            expiring_groups = list(groups)
            if expiring_groups:
                with self._oldest_group_rows(
                    bounds,
                    expiring_groups,
                    excluded=excluded,
                    protected_cutoff=protected_cutoff,
                    limit_per_group=limit * 4,
                    age_limited=True,
                    now_epoch=now_epoch,
                ) as rows:
                    for row in rows:
                        path_key = str(row["path"])
                        if not self._candidate_retry_ready(path_key):
                            continue
                        candidates[path_key] = row
                        if len(candidates) >= limit:
                            break
            quota_remaining = max(0, int(quota_reclaim_bytes or 0))
            location_budgets = {
                str(key): max(0, int(value or 0))
                for key, value in dict(free_reclaim_by_location).items()
            }
            selected_bytes = sum(int(row["size_bytes"] or 0) for row in candidates.values())
            selected_by_location: dict[str, int] = {}
            for row in candidates.values():
                location_id = str(row["location_id"] or "default")
                selected_by_location[location_id] = (
                    selected_by_location.get(location_id, 0)
                    + int(row["size_bytes"] or 0)
                )

            pressure_members = dict(
                plan.get("reclaim", {}).get("pressure_location_ids") or {}
            )
            for location_id, budget in location_budgets.items():
                if budget <= selected_by_location.get(location_id, 0) or len(candidates) >= limit:
                    continue
                member_ids = [
                    str(value)
                    for value in pressure_members.get(location_id, [location_id])
                ]
                already_selected = sum(
                    selected_by_location.get(member_id, 0) for member_id in member_ids
                )
                if budget <= already_selected:
                    continue
                with self._oldest_group_rows(
                    bounds,
                    expiring_groups,
                    excluded=excluded,
                    protected_cutoff=protected_cutoff,
                    limit_per_group=limit * 2,
                    age_limited=False,
                    now_epoch=now_epoch,
                    location_ids=tuple(dict.fromkeys(member_ids)),
                ) as rows:
                    for row in rows:
                        path_key = str(row["path"])
                        row_location = str(row["location_id"] or "default")
                        if (
                            path_key not in candidates
                            and self._candidate_retry_ready(path_key)
                        ):
                            candidates[path_key] = row
                            row_bytes = int(row["size_bytes"] or 0)
                            selected_bytes += row_bytes
                            selected_by_location[row_location] = (
                                selected_by_location.get(row_location, 0) + row_bytes
                            )
                        group_selected = sum(
                            selected_by_location.get(member_id, 0)
                            for member_id in member_ids
                        )
                        if len(candidates) >= limit or group_selected >= budget:
                            break
            if quota_remaining > selected_bytes and len(candidates) < limit:
                with self._oldest_group_rows(
                    bounds,
                    expiring_groups,
                    excluded=excluded,
                    protected_cutoff=protected_cutoff,
                    limit_per_group=limit * 2,
                    age_limited=False,
                    now_epoch=now_epoch,
                ) as rows:
                    for row in rows:
                        path_key = str(row["path"])
                        if (
                            path_key not in candidates
                            and self._candidate_retry_ready(path_key)
                        ):
                            candidates[path_key] = row
                            selected_bytes += int(row["size_bytes"] or 0)
                        if len(candidates) >= limit or selected_bytes >= quota_remaining:
                            break
        if not candidates or self._stop.is_set():
            return []
        # Page reads can see different commits. Recheck the entire bounded
        # batch against one incident snapshot after releasing the index reader.
        # Don't refill from unchecked rows. Playback is checked again at unlink.
        del excluded  # Release any large cached fallback before reading again.
        recheck = self._selection_protection()
        protected = recheck(set(candidates))
        if self._stop.is_set():
            return []
        return sorted(
            (row for path, row in candidates.items() if path not in protected),
            key=lambda row: float(row["start_epoch"] or 0),
        )[:limit]

    def _deletion_verdict(self, path: Path) -> str:
        if self.volume_verdict is not None:
            return self.volume_verdict(path)
        if self._recording_location_unreliable(path):
            return "unavailable"
        presence = path_presence(path)
        if presence == "present":
            return "present"
        if presence == "missing":
            return "confirmed_absent"
        return "unknown"

    def _recording_location_unreliable(self, path: Path) -> bool:
        """Return whether this location can prove a recording file is gone.

        A missing path on an unmounted or unreachable disk is not evidence the
        segment was deleted. Dropping the index row in that state hides footage
        that reappears when the location returns, and the incremental indexer
        does not rediscover historical segments.
        """
        if self.media_storage is None:
            return False
        location_id = self.media_storage.location_id_for(path, "recordings")
        if location_id is None:
            return True
        try:
            status = self.media_storage.status(location_id)
        except (KeyError, OSError):
            return True
        return status.state not in _HEALTHY_RECORDING_LOCATION_STATES

    def _safe_recording_path(self, raw_path: str) -> Path:
        path = Path(raw_path).resolve(strict=False)
        if self.media_storage is not None:
            if not self.media_storage.contains(path, "recordings"):
                raise ValueError("recording is outside configured media storage")
        else:
            path.relative_to(self.recordings_dir)
        if path.suffix.lower() != ".mp4":
            raise ValueError("retention only removes MP4 recordings")
        return path

    def _remove_empty_directories(self, directories: set[Path]) -> None:
        roots = (
            {
                root.resolve(strict=False)
                for root in self.media_storage.configured_roots_for("recordings")
            }
            if self.media_storage is not None
            else {self.recordings_dir}
        )
        for directory in directories:
            current = directory
            while current not in roots:
                try:
                    current.rmdir()
                except OSError:
                    break
                current = current.parent


def _optional_float(value: object) -> float | None:
    return float(value) if value is not None else None


def _iso_time(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def _copy_payload(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _copy_payload(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy_payload(item) for item in value]
    return value
