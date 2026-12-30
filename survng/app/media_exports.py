from __future__ import annotations

import itertools
import json
import logging
import math
import os
import queue
import re
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import BinaryIO, Callable, Iterator, Sequence

from .main_database import connect_database
from .schema_bootstrap import schema_bootstrap
from .schema_migrations import migrate_schema, preflight_schema
from .recording_media import concatenated_clip_timing, recording_concat_input_args, recording_concat_timing, recording_video_lead
from .recorder import Recorder
from .recording_names import untrusted_recording_path
from .media_storage import MediaStorageRegistry
from .media_sessions import (
    MediaResourceClass,
    MediaSessionKind,
    MediaSessionManager,
    MediaSessionRequest,
)


LOGGER = logging.getLogger(__name__)

# Source codecs with a named QSV decoder that the full-GPU export selects.
_QSV_DECODE_CODECS = frozenset({"h264", "hevc"})

# A keyframe-only timelapse needs its sample interval to be at least this many
# keyframe spacings, so snapping samples to keyframes moves each by at most a
# tenth of the interval.
_KEYFRAME_TIMELAPSE_MIN_INTERVALS = 10
ACTIVE_STATUSES = {"queued", "running", "cancelling"}
DELETION_BATCH_SIZE = 250
_ROLLBACK = (
    "status IN ('failed', 'cancelled') AND protected = 0 "
    "AND (output_path != '' OR phase IN ('Rollback pending', 'Rolling back', 'Interrupted by restart'))"
)
_PENDING_DELETION = f"(status = 'deleting' OR ({_ROLLBACK}))"
_PENDING_INDEX = f"media_exports_pending ON media_exports(id, size_bytes) WHERE {_PENDING_DELETION}"


def _index_terms(sql: str) -> list[str]:
    # Compare the fixed worker expression independently of identifier quotes,
    # keyword case and spacing. Preserve grouping and exact string literals.
    tokens = re.findall(r"""'(?:''|[^'])*'|\w+|!=|<>|[^\s"`\[\]]""", sql)
    return [t if t.startswith("'") else t.lower().replace("<>", "!=") for t in tokens]


class ExportDeletionConflict(RuntimeError):
    """The job has already committed to removing its artifacts."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_component(value: str) -> str:
    safe = "".join(character if character.isalnum() or character in {"-", "_"} else "-" for character in value)
    return safe.strip("-") or "camera"


class MediaExportStore:
    def __init__(self, database_dir: Path) -> None:
        database_dir.mkdir(parents=True, exist_ok=True)
        self.path = database_dir / "exports.sqlite3"
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        return connect_database(self.path, "exports")

    def _initialize(self) -> None:
        with schema_bootstrap(self.path), self._connect() as connection:
            preflight_schema(connection, "exports")
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS media_exports (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    camera_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    start_epoch REAL NOT NULL,
                    end_epoch REAL NOT NULL,
                    options_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    phase TEXT NOT NULL DEFAULT '',
                    progress REAL NOT NULL DEFAULT 0,
                    output_path TEXT NOT NULL DEFAULT '',
                    output_name TEXT NOT NULL DEFAULT '',
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    started_at TEXT NOT NULL DEFAULT '',
                    finished_at TEXT NOT NULL DEFAULT '',
                    expires_at TEXT NOT NULL DEFAULT '',
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    protected INTEGER NOT NULL DEFAULT 0,
                    label TEXT NOT NULL DEFAULT '',
                    origin TEXT NOT NULL DEFAULT 'manual'
                )
                """
            )
            migrate_schema(connection, "exports")
            # The worker pages by ID. The dashboard reads only this same queue,
            # including claimed bytes, without scanning completed exports.
            connection.execute(f"CREATE INDEX IF NOT EXISTS {_PENDING_INDEX}")
            connection.execute(
                "UPDATE media_exports SET status = 'failed', phase = 'Interrupted by restart', "
                "error = 'export interrupted by server restart', finished_at = ? "
                "WHERE status IN ('running', 'cancelling')",
                (_utc_now(),),
            )

    def create(self, payload: dict[str, object]) -> dict[str, object]:
        job_id = uuid.uuid4().hex
        created_at = _utc_now()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO media_exports (
                    id, kind, camera_id, source, start_epoch, end_epoch,
                    options_json, status, phase, progress, created_at, label, origin
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', 'Queued', 0, ?, ?, ?)
                """,
                (
                    job_id,
                    payload["kind"],
                    payload["camera_id"],
                    payload["source"],
                    payload["start_epoch"],
                    payload["end_epoch"],
                    json.dumps(payload.get("options") or {}, separators=(",", ":")),
                    created_at,
                    str(payload.get("label") or "")[:120],
                    str(payload.get("origin") or "manual")[:32],
                ),
            )
        return self.get(job_id) or {}

    def get(self, job_id: str) -> dict[str, object] | None:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM media_exports WHERE id = ?", (job_id,)).fetchone()
        return self._row(row) if row else None

    def list(
        self,
        limit: int = 50,
        *,
        offset: int = 0,
        camera_id: str = "",
        kind: str = "",
        status: str = "",
        protected: bool | None = None,
    ) -> list[dict[str, object]]:
        where, parameters = self._filters(
            camera_id=camera_id,
            kind=kind,
            status=status,
            protected=protected,
        )
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM media_exports{where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (*parameters, max(1, min(int(limit), 1000)), max(0, int(offset))),
            ).fetchall()
        return [self._row(row) for row in rows]

    def count(
        self,
        *,
        camera_id: str = "",
        kind: str = "",
        status: str = "",
        protected: bool | None = None,
    ) -> int:
        where, parameters = self._filters(
            camera_id=camera_id,
            kind=kind,
            status=status,
            protected=protected,
        )
        with self._connect() as connection:
            row = connection.execute(
                f"SELECT COUNT(*) FROM media_exports{where}", parameters
            ).fetchone()
        return int(row[0] if row else 0)

    @staticmethod
    def _filters(
        *,
        camera_id: str = "",
        kind: str = "",
        status: str = "",
        protected: bool | None = None,
    ) -> tuple[str, tuple[object, ...]]:
        clauses: list[str] = []
        parameters: list[object] = []
        if camera_id:
            clauses.append("camera_id = ?")
            parameters.append(camera_id)
        if kind:
            clauses.append("kind = ?")
            parameters.append(kind)
        if status:
            if status == "active":
                clauses.append("status IN ('queued', 'running', 'cancelling')")
            elif status == "terminal":
                clauses.append("status IN ('completed', 'failed', 'cancelled', 'deleting')")
            else:
                clauses.append("status = ?")
                parameters.append(status)
        if protected is not None:
            clauses.append("protected = ?")
            parameters.append(1 if protected else 0)
        return (f" WHERE {' AND '.join(clauses)}" if clauses else "", tuple(parameters))

    def queued_ids(self) -> list[str]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id FROM media_exports WHERE status = 'queued' ORDER BY created_at"
            ).fetchall()
        return [str(row["id"]) for row in rows]

    def update(self, job_id: str, **values: object) -> None:
        allowed = {
            "status", "phase", "progress", "output_path", "output_name", "size_bytes",
            "error", "started_at", "finished_at", "expires_at", "cancel_requested",
            "protected", "label",
        }
        updates = {key: value for key, value in values.items() if key in allowed}
        if not updates:
            return
        assignments = ", ".join(f"{key} = ?" for key in updates)
        with self._connect() as connection:
            connection.execute(
                f"UPDATE media_exports SET {assignments} WHERE id = ?",
                (*updates.values(), job_id),
            )

    def request_cancel(self, job_id: str) -> bool:
        """A stale request must not overwrite a completed or deleting export."""
        with self._connect() as connection:
            return bool(connection.execute(
                "UPDATE media_exports SET cancel_requested = 1, status = 'cancelling', phase = 'Cancelling' "
                "WHERE id = ? AND status IN ('queued', 'running', 'cancelling')",
                (job_id,),
            ).rowcount)

    def delete(self, job_id: str) -> None:
        with self._connect() as connection:
            connection.execute("DELETE FROM media_exports WHERE id = ?", (job_id,))

    def delete_rolled_back(
        self, job_id: str, *, force: bool = False, expired_before: str | None = None,
    ) -> bool:
        """Retire only the outcome. Successful rollback relinquished all paths."""
        with self._connect() as connection:
            return bool(connection.execute(
                """
                DELETE FROM media_exports
                WHERE id = ? AND status IN ('failed', 'cancelled')
                  AND phase = 'Rolled back' AND output_path = '' AND size_bytes = 0
                  AND (protected = 0 OR ?)
                  AND (? IS NULL OR (expires_at != '' AND expires_at < ?))
                """,
                (job_id, force, expired_before, expired_before),
            ).rowcount)

    def expired(self, now_iso: str, *, limit: int = 250) -> list[dict[str, object]]:
        with self._connect() as connection:
            rows = connection.execute(
                # Failed publication owns its rollback until the verified files
                # are gone. Expiry must not replace its outcome or original error.
                "SELECT * FROM media_exports WHERE (status = 'completed' OR "
                "(status IN ('failed', 'cancelled') AND output_path = '' "
                "AND phase NOT IN ('Rollback pending', 'Rolling back', 'Interrupted by restart'))) "
                "AND protected = 0 AND expires_at != '' AND expires_at < ? "
                "ORDER BY expires_at LIMIT ?",
                (now_iso, max(1, int(limit))),
            ).fetchall()
        return [self._row(row) for row in rows]

    def completed_oldest_first(self, *, limit: int = 250) -> list[dict[str, object]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM media_exports WHERE status = 'completed' "
                "AND protected = 0 ORDER BY created_at LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [self._row(row) for row in rows]

    def completed_size_bytes(self, *, include_pending: bool = True) -> int:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COALESCE(SUM(size_bytes), 0) FROM media_exports "
                "WHERE status = 'completed' OR (? AND status IN ('deleting', 'failed', 'cancelled'))",
                (include_pending,),
            ).fetchone()
        return int(row[0] if row else 0)

    def summary(self) -> dict[str, int]:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed,
                    SUM(CASE WHEN status IN ('queued', 'running', 'cancelling') THEN 1 ELSE 0 END) AS active,
                    SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
                    SUM(CASE WHEN protected = 1 THEN 1 ELSE 0 END) AS protected,
                    COALESCE(SUM(CASE WHEN status IN ('completed', 'deleting', 'failed', 'cancelled') THEN size_bytes ELSE 0 END), 0) AS bytes,
                    COALESCE(SUM(CASE WHEN status = 'completed' AND protected = 1 THEN size_bytes ELSE 0 END), 0) AS protected_bytes
                FROM media_exports
                """
            ).fetchone()
        if row is None:
            return {
                "total": 0, "completed": 0, "active": 0, "failed": 0,
                "protected": 0, "bytes": 0, "protected_bytes": 0,
            }
        return {key: int(row[key] or 0) for key in row.keys()}

    def terminal_without_expiry(self) -> list[dict[str, object]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM media_exports WHERE status IN ('completed', 'failed', 'cancelled') "
                "AND protected = 0 AND expires_at = ''"
            ).fetchall()
        return [self._row(row) for row in rows]

    def interrupted_cleanup_ids(self) -> list[str]:
        """Return jobs whose interrupted finalization may have left artifacts."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id FROM media_exports WHERE phase = 'Interrupted by restart' AND output_path = '' AND protected = 0"
            ).fetchall()
        return [str(row["id"]) for row in rows]

    def pending_deletion_ids(self, after: str) -> list[str]:
        """Resume committed claims, including a crash between unlink and row removal."""
        with self._connect() as connection:
            return [str(row[0]) for row in connection.execute(
                f"SELECT id FROM media_exports WHERE {_PENDING_DELETION} AND id > ? ORDER BY id LIMIT ?",
                (after, DELETION_BATCH_SIZE),
            )]

    @staticmethod
    def pending_deletion_totals(connection: sqlite3.Connection) -> tuple[int, int | None]:
        """All worker pages in one read snapshot. A corrupt size makes the sum unknown."""
        count = total = 0
        valid = True
        # SQLite can rewrite quoting when a table is renamed. Check the
        # physical index and predicate independently of the CREATE prefix.
        index = connection.execute(
            "SELECT s.sql FROM main.sqlite_schema s JOIN pragma_index_list('media_exports', 'main') i "
            "ON s.name=i.name WHERE s.type='index' AND i.name='media_exports_pending' COLLATE NOCASE AND i.partial"
        ).fetchone()
        terms = _index_terms(index[0]) if index and index[0] else []
        # INDEXED BY can still admit a full or a wider partial index that
        # would walk completed exports. Require the exact worker terms.
        if "where" not in terms or terms[terms.index("where") + 1:] != _index_terms(_PENDING_DELETION):
            raise sqlite3.DatabaseError("Pending export index unavailable")
        keys = connection.execute("pragma main.index_xinfo(media_exports_pending)")
        fields = [(str(r[2]).lower(), str(r[4]).upper()) for r in keys if r[5]]
        if fields != [("id", "BINARY"), ("size_bytes", "BINARY")]:
            raise sqlite3.DatabaseError("Unexpected pending export index keys")
        # Check each value before summing to avoid SQLite silently coercing
        # invalid bytes to zero or overflowing an integer.
        for (size,) in connection.execute(
            "SELECT CASE WHEN typeof(size_bytes) = 'integer' AND size_bytes >= 0 THEN size_bytes END "
            "FROM media_exports INDEXED BY media_exports_pending "
            f"WHERE {_PENDING_DELETION} AND id > ''"
        ):
            count += 1
            if size is None:
                valid = False
            else:
                total += size
        return count, total if valid else None

    def claim_rollback(self, job_id: str) -> dict[str, object] | None:
        """Commit the decision before any unlink, preserving the original outcome."""
        with self._connect() as connection:
            claimed = connection.execute(
                "UPDATE media_exports SET phase = 'Rolling back' "
                f"WHERE id = ? AND {_ROLLBACK}",
                (job_id,),
            )
            if not claimed.rowcount:
                return None
            row = connection.execute("SELECT * FROM media_exports WHERE id = ?", (job_id,)).fetchone()
        return self._row(row)

    def claim_unprotected_cleanup(
        self, job_id: str, *, force: bool = False, expired_before: str | None = None,
    ) -> dict[str, object] | None:
        """Claim a terminal export before removing it from disk.

        The claim linearizes cleanup with a user protecting an export: either
        protection wins and this returns ``None``, or cleanup wins and later
        protection requests see an in-progress deletion rather than reporting
        success for a file that is about to disappear.
        """
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE media_exports
                SET status = 'deleting', protected = 0,
                    phase = CASE WHEN ? IS NOT NULL AND status IN ('failed', 'cancelled')
                                 THEN 'Expiring ' || status ELSE 'Cleaning up' END
                WHERE id = ?
                  AND status IN ('completed', 'failed', 'cancelled')
                  AND phase != 'Rolled back'
                  AND (protected = 0 OR ?)
                  AND (? IS NULL OR (expires_at != '' AND expires_at < ?))
                """,
                (expired_before, job_id, force, expired_before, expired_before),
            )
            if not cursor.rowcount:
                return None
            row = connection.execute(
                "SELECT * FROM media_exports WHERE id = ?", (job_id,)
            ).fetchone()
        return self._row(row) if row else None

    def set_protected_if_not_deleting(
        self, job_id: str, *, protected: bool, expires_at: str
    ) -> bool:
        """Atomically update protection unless cleanup has already claimed the job."""
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE media_exports
                SET protected = ?, expires_at = ?
                WHERE id = ? AND status != 'deleting'
                  AND phase NOT IN ('Rolling back', 'Rolled back')
                """,
                (1 if protected else 0, expires_at, job_id),
            )
        return bool(cursor.rowcount)

    @staticmethod
    def _row(row: sqlite3.Row) -> dict[str, object]:
        payload = dict(row)
        try:
            payload["options"] = json.loads(str(payload.pop("options_json") or "{}"))
        except (TypeError, json.JSONDecodeError):
            payload["options"] = {}
        payload["cancel_requested"] = bool(payload.get("cancel_requested"))
        payload["protected"] = bool(payload.get("protected"))
        return payload


class MediaExportManager:
    """Persistent, bounded recording export and timelapse worker."""

    def __init__(
        self,
        storage_dir: Path,
        database_dir: Path,
        recorder: Callable[[], Recorder],
        ffmpeg_path: Callable[[], str],
        hardware_backend: Callable[[], str],
        *,
        hardware_device: Callable[[str], str] | None = None,
        retention_hours: int = 24,
        max_storage_bytes: int = 20 * 1024 * 1024 * 1024,
        media_storage: MediaStorageRegistry | None = None,
        media_sessions: MediaSessionManager | None = None,
        owner_generation: str | int | None = None,
    ) -> None:
        self.storage_dir = storage_dir.resolve()
        self.database_dir = database_dir.resolve()
        self.media_storage = media_storage
        if media_storage is not None:
            # Standalone managers must check this store for historical paths
            # before startup recovery or a placement can enroll a replacement.
            media_storage.volume_gate(self.database_dir)
        # Reading existing exports must work even when every destination is
        # full or offline. Select writable storage per job.
        self.export_roots = (
            media_storage.configured_roots_for("exports")
            if media_storage is not None
            else [self.storage_dir / "exports"]
        )
        if not self.export_roots:
            raise ValueError("at least one media location must support exports")
        self.exports_dir = self.export_roots[0]
        self.recording_dir = self.exports_dir / "recording"
        self.timelapse_dir = self.exports_dir / "timelapse"
        self.manifest_dir = self.exports_dir / "manifests"
        self.work_dir = self.database_dir / "export-work"
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self._recorder = recorder
        self._ffmpeg_path = ffmpeg_path
        self._hardware_backend = hardware_backend
        self._hardware_device = hardware_device or (lambda _backend: "")
        self.retention_hours = max(1, min(int(retention_hours), 720))
        self.max_storage_bytes = max(1024 * 1024, int(max_storage_bytes))
        self.media_sessions = media_sessions
        self.owner_generation = owner_generation
        self.store = MediaExportStore(self.database_dir)
        default_expiry = (datetime.now(timezone.utc) + timedelta(hours=self.retention_hours)).isoformat()
        for job in self.store.terminal_without_expiry():
            self.store.update(str(job["id"]), expires_at=default_expiry)
        self._deletion_lock = threading.Lock()
        self._pending_delete_after = ""
        self._cleanup_interrupted_artifacts()
        self._queue: queue.Queue[str | None] = queue.Queue(maxsize=100)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._active_lock = threading.Lock()
        self._active_job_id = ""
        self._active_cancel: threading.Event | None = None
        self._active_process: subprocess.Popen | None = None
        self._next_storage_error_log = 0.0

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        # A stopped worker can leave its shutdown sentinel and stale job IDs in
        # memory. SQLite is authoritative when a manager is started again.
        self._queue = queue.Queue(maxsize=100)
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="media-export-worker", daemon=False)
        self._thread.start()
        for job_id in self.store.queued_ids():
            self._enqueue(job_id)
        self._cleanup_safely()

    def is_running(self) -> bool:
        return bool(self._thread is not None and self._thread.is_alive())

    def stop(self, timeout: float = 10.0) -> bool:
        self._stop.set()
        with self._active_lock:
            cancel = self._active_cancel
            process = self._active_process
        if cancel is not None:
            cancel.set()
        if process is not None and process.poll() is None:
            self._terminate_process(process)
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        thread = self._thread
        if thread is None:
            return True
        thread.join(timeout=max(0.0, timeout))
        return not thread.is_alive()

    def create(self, payload: dict[str, object]) -> dict[str, object]:
        job = self.store.create(payload)
        self._enqueue(str(job["id"]))
        return self.public_job(job)

    def list(
        self,
        limit: int = 50,
        *,
        offset: int = 0,
        camera_id: str = "",
        kind: str = "",
        status: str = "",
        protected: bool | None = None,
    ) -> list[dict[str, object]]:
        return [
            self.public_job(job)
            for job in self.store.list(
                limit,
                offset=offset,
                camera_id=camera_id,
                kind=kind,
                status=status,
                protected=protected,
            )
        ]

    def count(
        self,
        *,
        camera_id: str = "",
        kind: str = "",
        status: str = "",
        protected: bool | None = None,
    ) -> int:
        return self.store.count(
            camera_id=camera_id,
            kind=kind,
            status=status,
            protected=protected,
        )

    def active_jobs(self) -> list[dict[str, object]]:
        # The bounded queue can hold 100 jobs in addition to the active worker.
        # Query by status so lifecycle guards cannot miss the oldest running job.
        return self.list(1000, status="active")

    def get(self, job_id: str) -> dict[str, object] | None:
        job = self.store.get(job_id)
        return self.public_job(job) if job else None

    def cancel_or_delete(self, job_id: str, *, force: bool = False) -> dict[str, object]:
        job = self.store.get(job_id)
        if job is None:
            raise KeyError(job_id)
        status = str(job["status"])
        if status in ACTIVE_STATUSES:
            if not self.store.request_cancel(job_id):
                return self.get(job_id) or {"id": job_id, "deleted": True}
            with self._active_lock:
                if self._active_job_id == job_id and self._active_cancel is not None:
                    self._active_cancel.set()
                    if self._active_process is not None:
                        self._terminate_process(self._active_process)
            return self.get(job_id) or {}
        with self._deletion_lock:
            claimed = self.store.claim_unprotected_cleanup(job_id, force=force)
            if claimed is None:
                claimed = self.store.get(job_id)
                if claimed is None:
                    raise KeyError(job_id)
                if claimed["phase"] == "Rolled back" and self.store.delete_rolled_back(job_id, force=force):
                    return {"id": job_id, "deleted": True}
                if claimed["protected"]:
                    raise PermissionError(job_id)
                if claimed["status"] != "deleting":
                    return self.public_job(claimed)
            if self._finish_deletion(claimed):
                return {"id": job_id, "deleted": True}
            return self.get(job_id) or {"id": job_id, "deleted": True}

    def set_protected(self, job_id: str, protected: bool) -> dict[str, object]:
        job = self.store.get(job_id)
        if job is None:
            raise KeyError(job_id)
        if str(job.get("status") or "") == "deleting":
            raise ExportDeletionConflict("export is currently being deleted")
        expires_at = ""
        if not protected and str(job.get("status") or "") not in ACTIVE_STATUSES:
            expires_at = (
                datetime.now(timezone.utc) + timedelta(hours=self.retention_hours)
            ).isoformat()
        if not self.store.set_protected_if_not_deleting(
            job_id, protected=protected, expires_at=expires_at
        ):
            latest = self.store.get(job_id)
            if latest is None:
                raise KeyError(job_id)
            raise ExportDeletionConflict("export cleanup has already started")
        return self.get(job_id) or {}

    def set_label(self, job_id: str, label: str) -> dict[str, object]:
        if self.store.get(job_id) is None:
            raise KeyError(job_id)
        self.store.update(job_id, label=str(label or "").strip()[:120])
        return self.get(job_id) or {}

    def batch(self, job_ids: list[str], action: str) -> dict[str, object]:
        results: list[dict[str, object]] = []
        errors: list[dict[str, str]] = []
        for job_id in dict.fromkeys(str(value) for value in job_ids):
            try:
                if action == "protect":
                    results.append(self.set_protected(job_id, True))
                elif action == "unprotect":
                    results.append(self.set_protected(job_id, False))
                elif action == "delete":
                    result = self.cancel_or_delete(job_id, force=True)
                    if result.get("status") == "deleting":
                        errors.append({"id": job_id, "error": str(result["error"])})
                    else:
                        results.append(result)
                else:
                    raise ValueError(f"unsupported batch action: {action}")
            except KeyError:
                errors.append({"id": job_id, "error": "export not found"})
            except RuntimeError as exc:
                errors.append({"id": job_id, "error": str(exc)[:200]})
        return {"action": action, "results": results, "errors": errors}

    def summary(self) -> dict[str, object]:
        payload: dict[str, object] = self.store.summary()
        payload.update({
            "retention_hours": self.retention_hours,
            "max_storage_bytes": self.max_storage_bytes,
        })
        try:
            usage = shutil.disk_usage(self.exports_dir)
            payload.update({
                "filesystem_total_bytes": usage.total,
                "filesystem_used_bytes": usage.used,
                "filesystem_free_bytes": usage.free,
            })
        except OSError:
            payload.update({
                "filesystem_total_bytes": 0,
                "filesystem_used_bytes": 0,
                "filesystem_free_bytes": 0,
            })
        return payload

    def output_path(self, job_id: str) -> tuple[Path, str]:
        job = self.store.get(job_id)
        if job is None or job.get("status") != "completed":
            raise FileNotFoundError(job_id)
        raw = str(job.get("output_path") or "")
        path = Path(raw).resolve(strict=True)
        if self.media_storage is not None:
            if (
                Path(raw) != path
                or not self.media_storage.contains(path, "exports")
                or self.media_storage.volume_gate().verdict(path) != "present"
            ):
                raise FileNotFoundError(job_id)
        else:
            path.relative_to(self.exports_dir)
        if not path.is_file():
            raise FileNotFoundError(job_id)
        return path, str(job.get("output_name") or path.name)

    def public_job(self, job: dict[str, object]) -> dict[str, object]:
        payload = {key: value for key, value in job.items() if key != "output_path"}
        payload["download_url"] = f"/api/exports/{job['id']}/download" if job.get("status") == "completed" else ""
        payload["media_url"] = f"/api/exports/{job['id']}/media" if job.get("status") == "completed" else ""
        return payload

    def _finish_deletion(self, job: dict[str, object]) -> bool:
        """Keep the claim, path and budget until output and manifest are gone."""
        job_id = str(job["id"])
        try:
            self._delete_job_files(job)
        except (OSError, ValueError, RuntimeError) as exc:
            # Show the failure without exposing filesystem paths via the API.
            error = f"Export cleanup pending ({type(exc).__name__}). Will retry."
            # A pathless terminal job may still own an interrupted artifact.
            # The claim records the outcome even across a crash before unlink.
            if job["phase"] in {"Expiring failed", "Expiring cancelled"}:
                self.store.update(job_id, status=str(job["phase"]).split()[1], phase="Rolling back")
            elif job["phase"] != "Cleanup pending":
                LOGGER.warning("Export %s cleanup deferred: %s", job_id, exc)
                self.store.update(job_id, phase="Cleanup pending", error=job["error"] or error)
            return False
        self.store.delete(job_id)
        return True

    def _rollback_publication(self, job: dict[str, object]) -> None:
        job_id = str(job["id"])
        claimed = self.store.claim_rollback(job_id)
        if claimed is None:
            return
        try:
            self._delete_job_files(claimed)
        except (OSError, ValueError, RuntimeError) as exc:
            if job["phase"] != "Rolling back":
                LOGGER.warning("Export %s rollback deferred: %s", job_id, exc)
            return
        # Keep the decision visible until normal expiry. A Protect request
        # may have read the row before we claimed it and only now reach SQLite.
        self.store.update(job_id, output_path="", size_bytes=0, phase="Rolled back")

    def cleanup(self) -> None:
        # Cycle through a bounded page even when the first volume stays offline.
        pending = self.store.pending_deletion_ids(self._pending_delete_after)
        self._pending_delete_after = pending[-1] if len(pending) == DELETION_BATCH_SIZE else ""
        for job_id in pending:
            with self._deletion_lock:
                job = self.store.get(job_id)
                if job and job["status"] == "deleting":
                    self._finish_deletion(job)
                elif job:
                    self._rollback_publication(job)

        now = _utc_now()
        for job in self.store.expired(now):
            with self._deletion_lock:
                if job["phase"] == "Rolled back":
                    self.store.delete_rolled_back(str(job["id"]), expired_before=now)
                    continue
                claimed = self.store.claim_unprotected_cleanup(str(job["id"]), expired_before=now)
                if claimed is not None:
                    self._finish_deletion(claimed)
        # Report pending bytes until removal, but count their durable claims
        # toward planned reclamation. Otherwise a single offline volume can
        # cause every new export to be marked for deletion on every pass.
        with self._deletion_lock:
            projected = self.store.completed_size_bytes(include_pending=False)
            if projected > self.max_storage_bytes:
                for job in self.store.completed_oldest_first():
                    claimed = self.store.claim_unprotected_cleanup(str(job["id"]))
                    if claimed is None:
                        continue
                    self._finish_deletion(claimed)
                    projected -= int(claimed["size_bytes"] or 0)
                    if projected <= self.max_storage_bytes:
                        break
        cutoff = time.time() - 3600
        partials = itertools.chain.from_iterable(
            root.rglob("*.partial") for root in self.export_roots
        )
        for path in itertools.islice(partials, 250):
            try:
                if path.stat().st_mtime < cutoff:
                    # A stale partial can belong to a protected export or to
                    # an interrupted rename. Only sweep genuine orphans.
                    owner = path.name.split("-", 1)[0].removesuffix(".json.partial")
                    if self.store.get(owner) is None:
                        self._remove_artifact(path)
            except (OSError, ValueError, RuntimeError):
                continue
        for directory in self.work_dir.iterdir():
            try:
                if directory.is_dir() and directory.stat().st_mtime < cutoff:
                    shutil.rmtree(directory, ignore_errors=True)
            except OSError:
                continue

    def _enqueue(self, job_id: str) -> None:
        try:
            self._queue.put_nowait(job_id)
        except queue.Full as exc:
            self.store.update(
                job_id,
                status="failed",
                phase="Queue full",
                error="export queue is full",
                finished_at=_utc_now(),
                expires_at=(
                    datetime.now(timezone.utc) + timedelta(hours=self.retention_hours)
                ).isoformat(),
            )
            raise RuntimeError("export queue is full") from exc

    def _log_storage_failure(self) -> None:
        now = time.monotonic()
        if now >= self._next_storage_error_log:
            self._next_storage_error_log = now + 30.0
            LOGGER.exception("export storage operation failed; worker will retry")

    def _retry_bookkeeping(self, operation: Callable):
        # Keep the dequeued job owned by this worker. Retrying only bookkeeping
        # avoids duplicate transcodes when terminal-state persistence fails.
        # Attempt once even during shutdown so a healthy store records the
        # terminal state. The stop event prevents retries after a failed write.
        while True:
            try:
                return operation()
            except (sqlite3.Error, OSError):
                self._log_storage_failure()
                if self._stop.wait(1.0):
                    break
        return None

    def _cleanup_safely(self) -> None:
        try:
            self.cleanup()
        except Exception:
            # Maintenance is retried on the next cycle, independently of jobs.
            self._log_storage_failure()

    def _run(self) -> None:
        next_cleanup = time.monotonic() + 60.0
        while not self._stop.is_set():
            try:
                job_id = self._queue.get(timeout=1.0)
            except queue.Empty:
                if time.monotonic() >= next_cleanup:
                    self._cleanup_safely()
                    next_cleanup = time.monotonic() + 60.0
                continue
            if job_id is None:
                return
            job = self._retry_bookkeeping(lambda: self.store.get(job_id))
            if job is None or job.get("status") not in {"queued", "cancelling"}:
                continue
            if job.get("cancel_requested"):
                self._retry_bookkeeping(lambda: self._finish_cancelled(job_id))
                continue
            cancel = threading.Event()
            with self._active_lock:
                self._active_job_id = job_id
                self._active_cancel = cancel
            try:
                if self.media_sessions is None:
                    self._execute(job, cancel)
                else:
                    with self.media_sessions.acquire(
                        MediaSessionRequest(
                            MediaSessionKind.MEDIA_EXPORT,
                            camera_id=str(job.get("camera_id") or "") or None,
                            source=str(job.get("source") or "") or None,
                            resources={
                                MediaResourceClass.EXPORT_WORKER: 1,
                                MediaResourceClass.TRANSCODE_PROCESS: 1,
                            },
                            owner_generation=self.owner_generation,
                            correlation_id=job_id,
                        ),
                        timeout=30.0,
                    ) as session:
                        session.cancellation.add_callback(
                            lambda _reason: cancel.set()
                        )
                        self._execute(job, cancel)
            except InterruptedError:
                self._retry_bookkeeping(lambda: self._finish_cancelled(job_id))
            except BaseException as exc:
                LOGGER.exception("media export %s failed", job_id)
                error_message = str(exc)[:500]
                self._retry_bookkeeping(lambda: self.store.update(
                    job_id,
                    status="failed",
                    phase="Failed",
                    error=error_message,
                    finished_at=_utc_now(),
                    expires_at=(datetime.now(timezone.utc) + timedelta(hours=self.retention_hours)).isoformat(),
                ))
            finally:
                with self._active_lock:
                    self._active_job_id = ""
                    self._active_cancel = None
                    self._active_process = None
                # All tracked publication rollback runs here after the terminal
                # write, through the same durable claim as a restart or retry.
                self._cleanup_safely()
                next_cleanup = time.monotonic() + 60.0

    def _execute(self, job: dict[str, object], cancel: threading.Event) -> None:
        job_id = str(job["id"])
        self.store.update(job_id, status="running", phase="Reading recording index", progress=3, started_at=_utc_now())
        exports_dir = self._prepare_output_directory()
        recorder = self._recorder()
        rows = recorder.recording_rows_between(
            str(job["camera_id"]),
            float(job["start_epoch"]),
            float(job["end_epoch"]),
            str(job["source"]),
            discover_missing=False,
        )
        rows = [row for row in rows if Path(str(row.get("path") or "")).is_file()]
        if not rows:
            raise RuntimeError("no indexed recordings exist in the selected range")
        lease_seconds = max(600.0, min(21600.0, float(job["end_epoch"]) - float(job["start_epoch"]) + 600.0))
        leased = recorder.lease_recordings_for_playback(rows, ttl_seconds=lease_seconds, require_all=True)
        if len(leased) != len(rows):
            raise RuntimeError("Recording segments are busy or unavailable. Retry the export.")
        if cancel.is_set() or self._stop.is_set():
            raise InterruptedError
        work = Path(tempfile.mkdtemp(prefix=f"{job_id}-", dir=self.work_dir))
        try:
            if job["kind"] == "recording":
                output, gaps = self._build_recording(job, rows, work, cancel)
            else:
                output, gaps = self._build_timelapse(job, rows, work, cancel)
            if cancel.is_set() or self._stop.is_set():
                raise InterruptedError
            self.store.update(job_id, phase="Finalizing", progress=92)
            self._verify_recording_clocks(rows)
            final_path, output_name = self._publish(job, output, cancel, exports_dir=exports_dir, rows=rows)
            if cancel.is_set() or self._stop.is_set():
                raise InterruptedError
            manifest = {
                "job_id": job_id,
                "kind": job["kind"],
                "camera_id": job["camera_id"],
                "source": job["source"],
                "start_epoch": job["start_epoch"],
                "end_epoch": job["end_epoch"],
                "options": job.get("options") or {},
                "gaps": gaps,
                "generated_at": _utc_now(),
                "output_name": output_name,
            }
            self._write_manifest(job_id, manifest, exports_dir=exports_dir)
            if cancel.is_set() or self._stop.is_set():
                raise InterruptedError
            expires = datetime.now(timezone.utc) + timedelta(hours=self.retention_hours)
            self.store.update(
                job_id,
                status="completed",
                phase="Ready",
                progress=100,
                output_path=str(final_path),
                output_name=output_name,
                size_bytes=final_path.stat().st_size,
                finished_at=_utc_now(),
                expires_at=expires.isoformat(),
            )
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _build_recording(
        self,
        job: dict[str, object],
        rows: list[dict],
        work: Path,
        cancel: threading.Event,
    ) -> tuple[Path, list[dict[str, float]]]:
        groups, gaps = self._continuous_groups(
            rows, float(job["start_epoch"]), float(job["end_epoch"]), include_edges=True,
        )
        if not groups:
            raise RuntimeError("no continuous recording spans exist in the selected range")
        profiles = [self._probe_source(Path(str(group[0]["path"]))) for group in groups]
        options = dict(job.get("options") or {})
        target_width, target_height = self._target_dimensions(
            profiles[0], int(options.get("height") or 0)
        )
        target_fps = max(1.0, min(float(profiles[0]["fps"]), 60.0))
        include_audio = all(bool(profile["has_audio"]) for profile in profiles)
        backend = self._hardware_backend()
        parts: list[Path] = []
        for index, group in enumerate(groups, start=1):
            if cancel.is_set() or self._stop.is_set():
                raise InterruptedError
            leased = self._recorder().lease_recordings_for_playback(group, ttl_seconds=900, require_all=True)
            if len(leased) != len(group):
                raise RuntimeError("Recording segments are busy or unavailable. Retry the export.")
            local_start, duration = concatenated_clip_timing(
                group,
                max(float(job["start_epoch"]), float(group[0]["start_epoch"])),
                min(float(job["end_epoch"]), float(group[-1]["end_epoch"])),
            )
            concat = self._write_concat(group, work / f"part-{index}.ffconcat", cancel=cancel)
            output = work / f"part-{index:02d}.mp4"
            filters = (
                f"scale={target_width}:{target_height}:force_original_aspect_ratio=decrease,"
                f"pad={target_width}:{target_height}:(ow-iw)/2:(oh-ih)/2,setsar=1,"
                f"fps={target_fps:.6f},settb=AVTB,setpts=N/({target_fps:.6f}*TB)"
            )
            profile = profiles[index - 1]
            gpu_filters = self._gpu_filter_chain(
                backend,
                profile,
                (target_width, target_height),
                before=[f"fps={target_fps:.6f}"],
                after=["setsar=1", "settb=AVTB", f"setpts=N/({target_fps:.6f}*TB)"],
            ) if self._uniform_stream(group) else None
            commands = self._recording_commands(
                backend, concat, output, filters, local_start, duration, include_audio,
                gpu_filters=gpu_filters,
                source_codec=str(profile.get("codec") or ""),
                timing_args=recording_concat_input_args(group),
            )
            last_error = "recording export failed"
            encoded = False
            for backend_name, command in commands:
                output.unlink(missing_ok=True)
                try:
                    self.store.update(
                        str(job["id"]),
                        phase=f"Rendering clip {index} of {len(groups)} ({backend_name})",
                        progress=8 + (72 * (index - 1) / len(groups)),
                    )
                    self._run_process(
                        command,
                        cancel,
                        timeout=max(300.0, min(3600.0, duration * 2.0)),
                        process_name="survng-export",
                    )
                except RuntimeError as exc:
                    last_error = str(exc)
                    if backend_name != "cpu":
                        LOGGER.warning("%s recording export failed; trying fallback: %s", backend_name, last_error)
                        continue
                    raise
                if self._valid_video_output(output) and (
                    not backend_name.endswith("-gpu")
                    or self._has_frames(output, duration * target_fps * 0.9)
                ):
                    encoded = True
                    break
                last_error = f"{backend_name} recording export produced no playable video"
                if backend_name != "cpu":
                    LOGGER.warning("%s; trying fallback", last_error)
                    continue
                raise RuntimeError(last_error)
            if not encoded:
                raise RuntimeError(last_error)
            self._verify_recording_clocks(group)
            parts.append(output)
            self.store.update(
                str(job["id"]),
                phase=f"Rendered clip {index} of {len(groups)}",
                progress=8 + (72 * index / len(groups)),
            )
        if len(parts) == 1:
            return parts[0], gaps
        self.store.update(str(job["id"]), phase="Joining compatible clips", progress=84)
        concat = self._write_concat(
            [{"path": str(part)} for part in parts], work / "recording-final.ffconcat", cancel=cancel,
        )
        output = work / "recording.mp4"
        command = [
            self._ffmpeg_path(), "-hide_banner", "-loglevel", "warning",
            "-f", "concat", "-safe", "0", "-i", str(concat),
            "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
            "-movflags", "+faststart", "-y", str(output),
        ]
        self._run_process(
            command,
            cancel,
            timeout=max(120.0, sum(
                max(0.0, float(group[-1]["end_epoch"]) - float(group[0]["start_epoch"]))
                for group in groups
            ) * 0.25),
            process_name="survng-export",
        )
        if not self._valid_video_output(output):
            raise RuntimeError("recording export could not join its compatible video spans")
        return output, gaps

    def _recording_commands(
        self,
        backend: str,
        concat: Path,
        output: Path,
        filters: str,
        local_start: float,
        duration: float,
        include_audio: bool,
        *,
        gpu_filters: str | None = None,
        source_codec: str = "",
        timing_args: Sequence[str] = (),
    ) -> list[tuple[str, list[str]]]:
        """Ordered attempts: GPU decode+scale+encode, GPU encode only, software.

        ``gpu_filters`` is a filter chain that keeps frames on the GPU. That
        attempt is tried first; any failure falls back to the software-filter
        hardware-encode command and then to software.
        """
        device_args: list[str] = []
        input_args = [
            *timing_args, "-f", "concat", "-safe", "0", "-i", str(concat),
            "-ss", f"{local_start:.6f}", "-t", f"{duration:.6f}",
            "-map", "0:v:0",
        ]
        audio_args = [
            "-map", "0:a:0", "-af", "asetpts=PTS-STARTPTS",
            "-c:a", "aac", "-b:a", "128k",
        ] if include_audio else ["-an"]
        suffix = [*audio_args, "-movflags", "+faststart", "-y", str(output)]
        commands: list[tuple[str, list[str]]] = []
        if backend == "qsv":
            device = self._hardware_device("qsv")
            device_args = ["-qsv_device", device] if device else []
            if gpu_filters and source_codec in _QSV_DECODE_CODECS:
                commands.append(("qsv-gpu", [
                    self._ffmpeg_path(), "-hide_banner", "-loglevel", "warning", *device_args,
                    "-hwaccel", "qsv", "-hwaccel_output_format", "qsv",
                    "-c:v", f"{source_codec}_qsv",
                    *input_args, "-vf", gpu_filters, "-fps_mode", "cfr",
                    "-c:v", "h264_qsv", "-preset", "veryfast", "-global_quality", "23",
                    *suffix,
                ]))
            commands.append(("qsv", [
                self._ffmpeg_path(), "-hide_banner", "-loglevel", "warning", *device_args,
                *input_args, "-vf", filters, "-fps_mode", "cfr",
                "-c:v", "h264_qsv", "-preset", "veryfast", "-global_quality", "23",
                "-pix_fmt", "nv12", *suffix,
            ]))
        elif backend == "vaapi":
            device = self._hardware_device("vaapi") or "/dev/dri/renderD128"
            if gpu_filters:
                commands.append(("vaapi-gpu", [
                    self._ffmpeg_path(), "-hide_banner", "-loglevel", "warning",
                    "-vaapi_device", device,
                    "-hwaccel", "vaapi", "-hwaccel_output_format", "vaapi",
                    *input_args, "-vf", gpu_filters, "-fps_mode", "cfr",
                    "-c:v", "h264_vaapi", "-qp", "23", *suffix,
                ]))
            commands.append(("vaapi", [
                self._ffmpeg_path(), "-hide_banner", "-loglevel", "warning",
                "-vaapi_device", device, *input_args,
                "-vf", f"{filters},format=nv12,hwupload", "-fps_mode", "cfr",
                "-c:v", "h264_vaapi", "-qp", "23", *suffix,
            ]))
        commands.append(("cpu", [
            self._ffmpeg_path(), "-hide_banner", "-loglevel", "warning", *input_args,
            "-vf", filters, "-fps_mode", "cfr",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-pix_fmt", "yuv420p", *suffix,
        ]))
        return commands

    def _ffprobe_path(self) -> str:
        ffmpeg = Path(self._ffmpeg_path())
        sibling = ffmpeg.with_name("ffprobe")
        return str(sibling) if ffmpeg.name == "ffmpeg" and sibling.is_file() else "ffprobe"

    def _probe_source(self, path: Path) -> dict[str, object]:
        ffprobe = self._ffprobe_path()
        try:
            probe = subprocess.run(
                [
                    ffprobe, "-v", "error", "-show_entries",
                    "stream=codec_type,codec_name,width,height,avg_frame_rate,r_frame_rate",
                    "-of", "json", str(path),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=15,
            )
            payload = json.loads(probe.stdout or "{}") if probe.returncode == 0 else {}
            streams = list(payload.get("streams") or [])
            video = next((stream for stream in streams if stream.get("codec_type") == "video"), None)
            if not video:
                raise RuntimeError("source recording contains no video stream")
            frame_rate = str(video.get("avg_frame_rate") or video.get("r_frame_rate") or "0")
            numerator, separator, denominator = frame_rate.partition("/")
            fps = float(numerator) / float(denominator) if separator and float(denominator) else float(numerator)
            if fps <= 0:
                fps = 30.0
            width = int(video.get("width") or 0)
            height = int(video.get("height") or 0)
            if width <= 0 or height <= 0:
                raise RuntimeError("source recording has invalid video dimensions")
            return {
                "width": width,
                "height": height,
                "fps": fps,
                "has_audio": any(stream.get("codec_type") == "audio" for stream in streams),
                "codec": str(video.get("codec_name") or "").lower(),
            }
        except (OSError, ValueError, TypeError, json.JSONDecodeError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"unable to inspect source recording: {exc}") from exc

    def _keyframe_interval(self, path: Path) -> float | None:
        """Longest keyframe spacing in the first minute of ``path``.

        Measured with the decoder's own keyframe skipping, because container
        keyframe flags also mark recovery points and non-IDR I-frames that
        ``-skip_frame nokey`` does not output. None means the spacing could
        not be established, so the caller must decode every frame.
        """
        ffprobe = self._ffprobe_path()
        try:
            probe = subprocess.run(
                [
                    ffprobe, "-v", "error", "-skip_frame", "nokey", "-select_streams", "v:0",
                    "-read_intervals", "%+60",
                    "-show_entries", "frame=pts_time", "-of", "csv=p=0", str(path),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if probe.returncode != 0:
            return None
        keyframes: list[float] = []
        for line in (probe.stdout or "").splitlines():
            timestamp = line.strip().partition(",")[0]
            try:
                keyframes.append(float(timestamp))
            except ValueError:
                continue
        if len(keyframes) < 2:
            return None
        keyframes.sort()
        longest = max(later - earlier for earlier, later in zip(keyframes, keyframes[1:]))
        return longest if longest > 0 else None

    @staticmethod
    def _gpu_filter_chain(
        backend: str,
        profile: dict[str, object],
        size: tuple[int, int] | None,
        *,
        before: list[str],
        after: list[str],
        padded: bool = True,
    ) -> str | None:
        """Filter chain that decodes, scales and encodes without leaving the GPU.

        ``before`` and ``after`` only drop frames or rewrite timestamps, so
        they accept hardware frames. There is no hardware pad here: a source
        whose aspect does not fill ``size`` returns None and keeps the
        software filters. QSV scaling re-times frames, so ``after`` must
        restamp them.
        """
        if size is None:
            return None
        width, height = size
        source_width = int(profile.get("width") or 0)
        source_height = int(profile.get("height") or 0)
        if min(width, height, source_width, source_height) <= 0 or width % 2 or height % 2:
            return None
        # Mirror scale=...:force_original_aspect_ratio=decrease: it must
        # already produce exactly ``size`` for the pad to be a no-op. A
        # caller whose software filter scales straight to ``size`` without a
        # pad passes ``padded=False``.
        if not padded:
            pass
        elif width * source_height > height * source_width:
            if round(height * source_width / source_height) != width:
                return None
        elif round(width * source_height / source_width) != height:
            return None
        if backend == "vaapi":
            # format=nv12|vaapi,hwupload also accepts frames from a decoder
            # that fell back to software inside FFmpeg. It follows ``before``
            # so such frames are dropped before they are uploaded.
            return ",".join([
                *before, "format=nv12|vaapi", "hwupload",
                f"scale_vaapi=w={width}:h={height}:format=nv12", *after,
            ])
        if backend == "qsv":
            return ",".join([
                *before, f"vpp_qsv=w={width}:h={height}:format=nv12", *after,
            ])
        return None

    @staticmethod
    def _target_dimensions(
        profile: dict[str, object], requested_height: int = 0
    ) -> tuple[int, int]:
        source_width = max(2, int(profile.get("width") or 0))
        source_height = max(2, int(profile.get("height") or 0))
        target_height = (
            source_height
            if requested_height <= 0
            else max(2, min(int(requested_height), 2160))
        )
        target_height = max(2, round(target_height / 2) * 2)
        target_width = max(
            2,
            round((source_width / source_height) * target_height / 2) * 2,
        )
        if target_width > 7680:
            scale = 7680 / target_width
            target_width = 7680
            target_height = max(2, round(target_height * scale / 2) * 2)
        return target_width, target_height

    def _build_timelapse(
        self,
        job: dict[str, object],
        rows: list[dict],
        work: Path,
        cancel: threading.Event,
    ) -> tuple[Path, list[dict[str, float]]]:
        groups, gaps = self._continuous_groups(
            rows, float(job["start_epoch"]), float(job["end_epoch"]), include_edges=True,
        )
        if not groups:
            raise RuntimeError("no continuous recording spans exist in the selected range")
        options = dict(job.get("options") or {})
        interval = max(1.0, min(float(options.get("sample_interval_seconds") or 30.0), 3600.0))
        output_fps = max(1, min(int(options.get("output_fps") or 30), 60))
        profile = self._probe_source(Path(str(groups[0][0]["path"])))
        requested_height = int(options.get("height") or 0)
        if requested_height > 0:
            target_width, target_height = self._target_dimensions(profile, requested_height)
            gpu_size: tuple[int, int] | None = (target_width, target_height)
            padded = True
            scale_filter = (
                f"scale={target_width}:{target_height}:force_original_aspect_ratio=decrease,"
                f"pad={target_width}:{target_height}:(ow-iw)/2:(oh-ih)/2,setsar=1"
            )
        else:
            # Existing API clients may still select a width. Preserve that
            # contract while the UI and assistant use industry-standard height.
            width = max(320, min(int(options.get("width") or 1280), 3840))
            scale_filter = f"scale='min({width},iw)':-2,setsar=1"
            # The same geometry as scale='min(width,iw)':-2, computed here
            # because hardware scalers take fixed dimensions.
            source_width = int(profile.get("width") or 0)
            source_height = int(profile.get("height") or 0)
            fitted_width = min(width, source_width)
            gpu_size = None
            padded = False
            if fitted_width >= 2 and fitted_width % 2 == 0 and source_height > 0:
                # FFmpeg's -2 rounds half up to a multiple of two; round()
                # rounds half to even and would differ by two pixels on a tie.
                half_height = (
                    (fitted_width * source_height + source_width) // (2 * source_width)
                )
                gpu_size = (fitted_width, max(2, half_height * 2))
        # A concat demuxer collapses recording gaps. That is desirable for a
        # timelapse: missing source time does not become a frozen video span.
        rows = [row for group in groups for row in group]
        local_start, available_duration = concatenated_clip_timing(
            rows, float(job["start_epoch"]), float(job["end_epoch"])
        )
        estimated_frames = max(1, math.ceil(available_duration / interval))
        if estimated_frames > 20000:
            raise RuntimeError("timelapse would exceed 20,000 frames; increase the sample interval")
        concat = self._write_concat(rows, work / "timelapse.ffconcat", cancel=cancel)
        output = work / "timelapse.mp4"
        # A timelapse keeps one frame per interval. When keyframes are much
        # more frequent than that, decode only keyframes instead of every
        # frame. Sampling then snaps to keyframes, which moves each sample by
        # up to one keyframe spacing; the required ratio keeps that uneven
        # spacing small. Frames are chosen per interval bucket: "interval
        # since the last pick" would also drift on every sample.
        #
        # The spacing is measured on the start of the first recording only,
        # and a camera can lengthen it later. A keyframe timelapse that comes
        # out short is therefore discarded and every frame is decoded instead.
        keyframe_interval = self._keyframe_interval(Path(str(groups[0][0]["path"])))
        keyframes_only = (
            keyframe_interval is not None
            and interval >= _KEYFRAME_TIMELAPSE_MIN_INTERVALS * keyframe_interval
        )
        trim = [
            f"trim=start={local_start:.6f}:duration={available_duration:.6f}",
            "setpts=PTS-STARTPTS",
        ]
        restamp = ["settb=AVTB", f"setpts=N/({output_fps}*TB)"]
        backend = self._hardware_backend()
        source_codec = str(profile.get("codec") or "")
        # The whole range is one concat input, so every recording must match.
        uniform_source = self._uniform_stream(rows)
        timing_args = recording_concat_input_args(rows)
        # (name, command, keyframes only), in the order they are tried.
        attempts: list[tuple[str, list[str], bool]] = []
        if keyframes_only:
            sampling = [
                *trim,
                f"select='isnan(prev_selected_t)"
                f"+gt(floor(t/{interval:.6f}),floor(prev_selected_t/{interval:.6f}))'",
            ]
            # Keyframe decode is already cheap on the CPU, and hardware
            # decoders do not all honour -skip_frame: no full-GPU attempt.
            attempts.extend(
                (f"{name} keyframes", command, True)
                for name, command in self._timelapse_commands(
                    backend, concat, output, ",".join([*sampling, scale_filter, *restamp]),
                    output_fps, keyframes_only=True, timing_args=timing_args,
                )
            )
        sampling = [*trim, f"select='isnan(prev_selected_t)+gte(t-prev_selected_t,{interval:.6f})'"]
        gpu_filters = self._gpu_filter_chain(
            backend, profile, gpu_size, before=sampling, after=["setsar=1", *restamp],
            padded=padded,
        ) if uniform_source else None
        attempts.extend(
            (name, command, False)
            for name, command in self._timelapse_commands(
                backend, concat, output, ",".join([*sampling, scale_filter, *restamp]),
                output_fps, gpu_filters=gpu_filters, source_codec=source_codec, timing_args=timing_args,
            )
        )
        last_error = "timelapse generation failed"
        keyframes_rejected = False
        for position, (backend_name, command, keyframe_attempt) in enumerate(attempts):
            if keyframe_attempt and keyframes_rejected:
                continue
            # Only the last attempt, software decoding every frame, may fail the job.
            final = position == len(attempts) - 1
            output.unlink(missing_ok=True)
            progress = work / "timelapse.progress"
            progress.unlink(missing_ok=True)
            if keyframe_attempt:
                # FFmpeg's own count of frames it repeated to fill the output.
                command = [command[0], "-progress", str(progress), *command[1:]]
            try:
                self.store.update(str(job["id"]), phase=f"Encoding timelapse ({backend_name})", progress=12)
                self._run_process(
                    command,
                    cancel,
                    timeout=max(300.0, available_duration * 0.4),
                    process_name="survng-timelapse",
                )
            except RuntimeError as exc:
                last_error = str(exc)
                if not final:
                    LOGGER.warning("%s timelapse export failed; trying fallback: %s", backend_name, last_error)
                    continue
                raise
            if self._valid_video_output(output):
                if keyframe_attempt:
                    # Decoding every frame yields at least this many samples,
                    # so a keyframe result may not have fewer. The container
                    # count also holds repeated frames, so prefer
                    # FFmpeg's report, which separates them.
                    samples = self._encoded_samples(progress)
                    if samples is None:
                        samples = self._video_frame_count(output)
                    if samples is None or samples < estimated_frames:
                        keyframes_rejected = True
                        LOGGER.warning(
                            "keyframe timelapse has fewer than %d frames; decoding every frame",
                            estimated_frames,
                        )
                        continue
                elif backend_name.endswith("-gpu") and not self._has_frames(output, estimated_frames * 0.9):
                    LOGGER.warning("%s timelapse has too few frames; trying fallback", backend_name)
                    continue
                for group in groups:
                    self._verify_recording_clocks(group)
                return output, gaps
            last_error = f"{backend_name} timelapse produced no playable video frames"
            if not final:
                LOGGER.warning("%s; trying fallback", last_error)
                continue
            raise RuntimeError(last_error)
        raise RuntimeError(last_error)

    @staticmethod
    def _encoded_samples(progress: Path) -> int | None:
        """Distinct frames in a finished ``-progress`` report, without repeats."""
        try:
            lines = progress.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return None
        values: dict[str, str] = {}
        for line in lines:
            key, separator, value = line.partition("=")
            if separator:
                values[key.strip()] = value.strip()
        try:
            return int(values["frame"]) - int(values["dup_frames"])
        except (KeyError, ValueError):
            return None

    def _has_frames(self, path: Path, minimum: float) -> bool:
        """True when ``path`` is known to hold at least ``minimum`` frames."""
        frames = self._video_frame_count(path)
        return frames is not None and frames >= max(1, math.floor(minimum))

    @staticmethod
    def _uniform_stream(rows: list[dict]) -> bool:
        """True when every recording is known to share one stream layout.

        A hardware scaler has a fixed output size and stretches a recording
        whose shape differs, where the software filters letterbox it. Rows
        without a fingerprint are not assumed to match.
        """
        fingerprints = {str(row.get("stream_fingerprint") or "") for row in rows}
        return len(fingerprints) == 1 and "" not in fingerprints

    def _video_frame_count(self, path: Path) -> int | None:
        """Frames in a finished MP4, from its header. None when unreadable."""
        ffprobe = self._ffprobe_path()
        try:
            probe = subprocess.run(
                [
                    ffprobe, "-v", "error", "-select_streams", "v:0",
                    "-show_entries", "stream=nb_frames", "-of", "csv=p=0", str(path),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=15,
            )
            return int((probe.stdout or "").strip().split(",")[0]) if probe.returncode == 0 else None
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None

    def _timelapse_commands(
        self,
        backend: str,
        concat: Path,
        output: Path,
        filters: str,
        output_fps: int,
        *,
        keyframes_only: bool = False,
        gpu_filters: str | None = None,
        source_codec: str = "",
        timing_args: Sequence[str] = (),
    ) -> list[tuple[str, list[str]]]:
        """Ordered attempts; see ``_recording_commands`` for ``gpu_filters``.

        ``keyframes_only`` makes the software decoder skip every non-keyframe.
        """
        input_args = [
            *(["-skip_frame", "nokey"] if keyframes_only else []),
            *timing_args, "-f", "concat", "-safe", "0", "-i", str(concat),
            "-map", "0:v:0", "-an",
        ]
        suffix = ["-movflags", "+faststart", "-y", str(output)]
        commands: list[tuple[str, list[str]]] = []
        if backend == "qsv":
            device = self._hardware_device("qsv")
            device_args = ["-qsv_device", device] if device else []
            if gpu_filters and not keyframes_only and source_codec in _QSV_DECODE_CODECS:
                commands.append(("qsv-gpu", [
                    self._ffmpeg_path(), "-hide_banner", "-loglevel", "warning", *device_args,
                    "-hwaccel", "qsv", "-hwaccel_output_format", "qsv",
                    "-c:v", f"{source_codec}_qsv",
                    *input_args,
                    "-vf", gpu_filters, "-r", str(output_fps), "-fps_mode", "cfr",
                    "-c:v", "h264_qsv", "-preset", "veryfast", "-global_quality", "23",
                    *suffix,
                ]))
            commands.append(("qsv", [
                self._ffmpeg_path(), "-hide_banner", "-loglevel", "warning", *device_args,
                *input_args, "-vf", filters, "-r", str(output_fps), "-fps_mode", "cfr",
                "-c:v", "h264_qsv", "-preset", "veryfast", "-global_quality", "23",
                "-pix_fmt", "nv12", *suffix,
            ]))
        elif backend == "vaapi":
            device = self._hardware_device("vaapi") or "/dev/dri/renderD128"
            if gpu_filters and not keyframes_only:
                commands.append(("vaapi-gpu", [
                    self._ffmpeg_path(), "-hide_banner", "-loglevel", "warning",
                    "-vaapi_device", device,
                    "-hwaccel", "vaapi", "-hwaccel_output_format", "vaapi",
                    *input_args,
                    "-vf", gpu_filters, "-r", str(output_fps), "-fps_mode", "cfr",
                    "-c:v", "h264_vaapi", "-qp", "23", *suffix,
                ]))
            commands.append(("vaapi", [
                self._ffmpeg_path(), "-hide_banner", "-loglevel", "warning", "-vaapi_device", device,
                *input_args, "-vf", f"{filters},format=nv12,hwupload", "-r", str(output_fps), "-fps_mode", "cfr",
                "-c:v", "h264_vaapi", "-qp", "23", *suffix,
            ]))
        commands.append(("cpu", [
            self._ffmpeg_path(), "-hide_banner", "-loglevel", "warning",
            *input_args, "-vf", filters, "-r", str(output_fps), "-fps_mode", "cfr",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-pix_fmt", "yuv420p", *suffix,
        ]))
        return commands

    def _valid_video_output(self, path: Path) -> bool:
        try:
            if not self._valid_media_container(path):
                return False
            # Decode one real frame instead of using ffprobe -count_frames,
            # which scans the entire file and falsely times out on long exports.
            decode = subprocess.run(
                [
                    self._ffmpeg_path(), "-v", "error", "-i", str(path),
                    "-map", "0:v:0", "-frames:v", "1", "-f", "null", "-",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=15,
            )
            return decode.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def _valid_media_container(self, path: Path) -> bool:
        try:
            if not path.is_file() or path.stat().st_size < 1024:
                return False
            ffprobe = self._ffprobe_path()
            probe = subprocess.run(
                [
                    ffprobe, "-v", "error", "-select_streams", "v:0",
                    "-show_entries", "stream=codec_type:format=duration", "-of", "json", str(path),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=15,
            )
            payload = json.loads(probe.stdout or "{}") if probe.returncode == 0 else {}
            streams = payload.get("streams") or []
            duration = float((payload.get("format") or {}).get("duration") or 0)
            return bool(streams and duration > 0)
        except (OSError, ValueError, TypeError, json.JSONDecodeError, subprocess.TimeoutExpired):
            return False

    def _named_process_command(self, command: list[str], process_name: str) -> list[str]:
        if not command or not process_name:
            return command
        executable = command[0]
        resolved = shutil.which(executable) if not Path(executable).is_absolute() else executable
        if not resolved:
            return command
        names_dir = self.work_dir / ".process-names"
        named_executable = names_dir / _safe_component(process_name)
        target = Path(resolved).resolve()
        try:
            names_dir.mkdir(parents=True, exist_ok=True)
            if named_executable.is_symlink() and named_executable.resolve() != target:
                named_executable.unlink()
            elif named_executable.exists() and not named_executable.is_symlink():
                LOGGER.warning("media process name path is not a symlink: %s", named_executable)
                return command
            if not named_executable.exists():
                named_executable.symlink_to(target)
            return [str(named_executable), *command[1:]]
        except OSError as exc:
            LOGGER.warning("could not assign media process name %s: %s", process_name, exc)
            return command

    def _run_process(
        self,
        command: list[str],
        cancel: threading.Event,
        timeout: float,
        *,
        process_name: str = "survng-export",
    ) -> None:
        named_command = self._named_process_command(command, process_name)
        with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as stderr_file:
            process = subprocess.Popen(
                named_command,
                stdout=subprocess.DEVNULL,
                stderr=stderr_file,
                text=True,
                start_new_session=True,
            )
            with self._active_lock:
                self._active_process = process
            deadline = time.monotonic() + timeout
            try:
                while process.poll() is None:
                    if cancel.is_set() or self._stop.is_set():
                        self._terminate_process(process)
                        raise InterruptedError
                    if time.monotonic() >= deadline:
                        self._terminate_process(process)
                        raise RuntimeError("export encoding timed out")
                    time.sleep(0.2)
                stderr_file.seek(0)
                stderr = stderr_file.read()
                if process.returncode != 0:
                    raise RuntimeError((stderr or "FFmpeg export failed").strip()[-500:])
            finally:
                with self._active_lock:
                    if self._active_process is process:
                        self._active_process = None

    @staticmethod
    def _terminate_process(process: subprocess.Popen) -> None:
        if process.poll() is not None:
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=3)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def _write_concat(
        self, rows: list[dict], path: Path, *, cancel: threading.Event | None = None,
    ) -> Path:
        ffprobe = self._ffprobe_path()
        with path.open("w", encoding="utf-8") as handle:
            for row in rows:
                if self._stop.is_set() or (cancel is not None and cancel.is_set()):
                    raise InterruptedError
                value = str(Path(str(row["path"])).resolve())
                if "\n" in value or "\r" in value:
                    raise RuntimeError("recording path is invalid")
                escaped = value.replace("\\", "\\\\").replace("'", "'\\''")
                handle.write(f"file '{escaped}'\n")
                # Clip offsets are measured on the indexed video timeline.
                # An initial audio lead must not displace the next cut.
                handle.write(recording_concat_timing(row, Path(value), ffprobe))
        if self._stop.is_set() or (cancel is not None and cancel.is_set()):
            raise InterruptedError
        return path

    def _verify_recording_clocks(self, rows: Sequence[dict]) -> None:
        uncertain = getattr(self._recorder(), "recording_time_uncertain", None)
        if any(
            row.get("timing_uncertain") or (callable(uncertain) and uncertain(row["path"]) is True)
            or untrusted_recording_path(row["path"]) for row in rows
        ):
            raise RuntimeError("Source timing changed during export. Retry with verified recordings.")

    @staticmethod
    def _continuous_groups(
        rows: list[dict], start_epoch: float, end_epoch: float, *, include_edges: bool = False,
    ) -> tuple[list[list[dict]], list[dict[str, float]]]:
        ordered = sorted(rows, key=lambda row: float(row["start_epoch"]))
        groups: list[list[dict]] = []
        gaps: list[dict[str, float]] = []
        withheld = False

        def gap(start: float, end: float) -> None:
            if start < end:
                gaps.append({"start_epoch": start, "end_epoch": end, "duration_seconds": end - start})

        for row in ordered:
            row_start = float(row["start_epoch"])
            row_end = float(row["end_epoch"])
            if row_end <= start_epoch or row_start >= end_epoch:
                continue
            if row.get("timing_uncertain") or untrusted_recording_path(row.get("path", "")):
                # Frozen export plans may predate the rollback. Even a small
                # untimed interval breaks continuity across its neighbours.
                withheld = True
                continue
            previous = groups[-1][-1] if groups else None
            has_gap = previous is not None and row_start > float(previous["end_epoch"]) + 0.5
            previous_fingerprint = str(previous.get("stream_fingerprint") or "") if previous else ""
            row_fingerprint = str(row.get("stream_fingerprint") or "")
            stream_changed = bool(
                previous_fingerprint and row_fingerprint and previous_fingerprint != row_fingerprint
            )
            if not groups or withheld or has_gap or stream_changed:
                if previous is not None:
                    gap(float(previous["end_epoch"]), row_start)
                elif withheld or include_edges:
                    # A measured audio lead belongs to this verified file.
                    gap(start_epoch, row_start if withheld else row_start - recording_video_lead(row))
                groups.append([row])
            else:
                groups[-1].append(row)
            withheld = False
        # A partial list can end before the request. Only an explicit
        # withdrawal or the full export plan establishes a missing edge.
        if withheld or include_edges:
            gap(float(groups[-1][-1]["end_epoch"]) if groups else start_epoch, end_epoch)
        return groups, gaps

    def _prepare_output_directory(self) -> Path:
        root = (
            self.media_storage.directory("exports", "exports")
            if self.media_storage is not None else self.exports_dir
        )
        for kind in ("recording", "timelapse", "manifests"):
            (root / kind).mkdir(parents=True, exist_ok=True)
        return root

    def _verify_destination(self, path: Path) -> None:
        # Rendering and copying can take minutes. A path chosen before either
        # step may now point to a different volume, or to the local mount stub.
        if self.media_storage is not None and (
            path != path.resolve(strict=False)
            or not self.media_storage.contains(path, "exports")
            or self.media_storage.volume_gate().verdict(path) != "confirmed_absent"
        ):
            raise OSError("Cannot verify unused export destination")

    def _publish(
        self,
        job: dict[str, object],
        source: Path,
        cancel: threading.Event,
        *,
        exports_dir: Path | None = None,
        rows: Sequence[dict] = (),
    ) -> tuple[Path, str]:
        exports_dir = exports_dir or self._prepare_output_directory()
        timestamp = datetime.fromtimestamp(float(job["start_epoch"]), timezone.utc).strftime("%Y%m%d-%H%M%S")
        camera = _safe_component(str(job["camera_id"]))
        suffix = source.suffix.lower() if source.suffix else ".mp4"
        name = f"{camera}-{timestamp}-{str(job['kind'])}{suffix}"
        destination_dir = exports_dir / ("recording" if job["kind"] == "recording" else "timelapse")
        final = destination_dir / f"{job['id']}-{name}"
        with source.open("rb") as source_handle, self._publication(
            final, job_id=str(job["id"]), cancel=cancel, rows=rows,
        ) as destination_handle:
            while True:
                if cancel.is_set() or self._stop.is_set():
                    raise InterruptedError
                chunk = source_handle.read(8 * 1024 * 1024)
                if not chunk:
                    break
                destination_handle.write(chunk)
        return final, name

    def _write_manifest(
        self, job_id: str, payload: dict[str, object], *, exports_dir: Path
    ) -> None:
        with self._publication(exports_dir / "manifests" / f"{job_id}.json") as handle:
            handle.write((json.dumps(payload, indent=2) + "\n").encode("utf-8"))

    @contextmanager
    def _publication(
        self, final: Path, *, job_id: str | None = None, cancel: threading.Event | None = None,
        rows: Sequence[dict] = (),
    ) -> Iterator[BinaryIO]:
        # Keep creation and rename on the same directory even if a mount
        # disappears during a copy or while SQLite waits for a writer.
        partial = final.with_suffix(final.suffix + ".partial")
        directory = os.open(final.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        # The manifest belongs to an already recorded output. Worker cleanup
        # must claim that job before removing either it or any of its partials.
        tracked = False
        created = False
        try:
            self._verify_destination(partial)
            if not os.path.samestat(os.fstat(directory), final.parent.stat()):
                raise OSError("Export directory changed")
            fd = os.open(partial.name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666, dir_fd=directory)
            created = True
            with os.fdopen(fd, "wb") as handle:
                yield handle
                handle.flush()
                os.fsync(handle.fileno())
                written = os.fstat(handle.fileno())
            if cancel is not None and (cancel.is_set() or self._stop.is_set()):
                raise InterruptedError
            self._verify_destination(final)
            if job_id is not None:
                # Persist responsibility before rename, including crash recovery.
                self.store.update(job_id, output_path=str(final), size_bytes=written.st_size)
                tracked = True
                self._verify_destination(final)
            if not os.path.samestat(os.fstat(directory), final.parent.stat()) or not os.path.samestat(
                written, os.stat(partial.name, dir_fd=directory, follow_symlinks=False)
            ):
                raise OSError("Export destination changed")
            if rows:
                self._verify_recording_clocks(rows)
            os.replace(partial.name, final.name, src_dir_fd=directory, dst_dir_fd=directory)
            self._sync_directory(final.parent)
        except BaseException:
            if created and not tracked and job_id is not None:
                # The copy stopped before its final path was recorded. Track
                # only the partial we created, never an unclaimed final file.
                try:
                    size = os.stat(partial.name, dir_fd=directory, follow_symlinks=False).st_size
                    self.store.update(job_id, output_path=str(partial), size_bytes=size)
                except (sqlite3.Error, OSError) as exc:
                    # Preserve the original failure. Pathless jobs still own
                    # their ID-prefixed artifacts through expiry and restart.
                    LOGGER.warning("Could not account for interrupted export %s: %s", job_id, exc)
            raise
        finally:
            os.close(directory)

    @staticmethod
    def _sync_directory(directory: Path) -> None:
        descriptor: int | None = None
        try:
            descriptor = os.open(
                directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            )
            os.fsync(descriptor)
        except OSError:
            # Some network filesystems do not support directory fsync. The
            # output file itself remains synced before it is published.
            pass
        finally:
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    pass

    def _remove_artifact(self, path: Path) -> None:
        # Never follow a substituted symlink to another export. An unavailable
        # volume is not proof that an output or a manifest has been deleted.
        if path != path.resolve(strict=False) or not any(
            path.is_relative_to(root) for root in self.export_roots
        ):
            raise ValueError("unexpected export path")
        if self.media_storage is not None:
            self.media_storage.volume_gate().unlink(path, missing_ok=True)
        else:
            path.unlink(missing_ok=True)

    def _cleanup_interrupted_artifacts(self) -> None:
        """Remove final files published before an interrupted DB transition."""
        for job_id in self.store.interrupted_cleanup_ids():
            job = self.store.get(job_id)
            if job:
                self._rollback_publication(job)

    def _remove_unpublished_files(self, job_id: str) -> None:
        for root in self.export_roots:
            for kind in ("recording", "timelapse"):
                try:
                    for path in (root / kind).iterdir():
                        if path.name.startswith(f"{job_id}-"):
                            self._remove_artifact(path)
                except FileNotFoundError:
                    continue
            self._remove_artifact(root / "manifests" / f"{job_id}.json.partial")
            self._remove_artifact(root / "manifests" / f"{job_id}.json")

    def _delete_job_files(self, job: dict[str, object]) -> None:
        job_id = str(job["id"])
        raw = str(job.get("output_path") or "")
        if not raw:
            self._remove_unpublished_files(job_id)
            return
        path = Path(raw)
        # The manifest is written to the same export root as the output.
        root = next((root for root in self.export_roots if path.is_relative_to(root)), None)
        if root is None:
            raise ValueError("outside configured export roots")
        # A crash after the durable claim can leave either rename unfinished.
        if path.name.startswith(f"{job_id}-") and path.suffix != ".partial":
            self._remove_artifact(path.with_suffix(path.suffix + ".partial"))
        self._remove_artifact(root / "manifests" / f"{job_id}.json.partial")
        self._remove_artifact(path)
        self._remove_artifact(root / "manifests" / f"{job_id}.json")

    def _finish_cancelled(self, job_id: str) -> None:
        self.store.update(
            job_id,
            status="cancelled",
            phase="Cancelled",
            progress=0,
            finished_at=_utc_now(),
            expires_at=(datetime.now(timezone.utc) + timedelta(hours=self.retention_hours)).isoformat(),
        )
