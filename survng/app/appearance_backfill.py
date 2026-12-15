from __future__ import annotations

import json
import hashlib
import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

import cv2
import numpy as np

from .appearance_index import AppearanceIndex
from .config import ObjectTrackingConfig
from .evidence_work import attributed_inference
from .incident_utils import event_snapshot_path
from .inference import InferenceUnavailable
from .main_database import (
    connect_main_database,
    mark_startup_recovered,
    stamp_startup_recovery,
    startup_event_links_intact,
    startup_recovery_guard,
    startup_recovery_pending,
)
from .media_storage import MediaStorageRegistry
from .schema_bootstrap import schema_bootstrap
from .schema_migrations import preflight_schema


LOGGER = logging.getLogger(__name__)


class AppearanceEncoder(Protocol):
    def supports_label(self, label: str) -> bool: ...
    def embed_for_label(self, label: str, crop: np.ndarray) -> np.ndarray: ...
    def model_identity_for_label(self, label: str) -> dict[str, Any] | None: ...


# Event ids per orphan-check transaction at startup.
ORPHAN_JOB_BATCH_EVENTS = 5_000
# A running job untouched this long has no live worker.
STALLED_JOB_SECONDS = 600.0

class DeferredAppearanceBackfill:
    """Durably recover ReID evidence when full multi-frame tracking did not."""

    def __init__(
        self,
        database_path: Path,
        storage_dir: Path,
        config: ObjectTrackingConfig,
        event_store: Any,
        index: AppearanceIndex,
        encoder: AppearanceEncoder,
        media_storage: MediaStorageRegistry | None = None,
        database_write_lock: threading.RLock | None = None,
    ) -> None:
        self.database_path = Path(database_path)
        self.storage_dir = Path(storage_dir)
        self.config = config
        self.event_store = event_store
        self.index = index
        self.encoder = encoder
        self.media_storage = media_storage
        self._database_write_lock = database_write_lock or threading.RLock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._claim_lock_deferrals = 0
        self._last_claim_lock_deferral_at = ""
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        connection = connect_main_database(
            self.database_path, timeout=10.0, write_lock=self._database_write_lock
        )
        connection.row_factory = sqlite3.Row
        connection.execute("pragma busy_timeout = 10000")
        connection.execute("pragma foreign_keys = on")
        return connection

    def _init_db(self) -> None:
        with schema_bootstrap(self.database_path), self._connect() as connection:
            preflight_schema(connection, "main", projection=True)
            connection.execute(
                """
                create table if not exists appearance_backfill_jobs (
                    event_id integer primary key,
                    camera_id text not null,
                    state text not null,
                    reason text not null default '',
                    attempts integer not null default 0,
                    indexed_count integer not null default 0,
                    available_at real not null,
                    created_at text not null,
                    updated_at text not null,
                    foreign key(event_id) references events(id) on delete cascade
                )
                """
            )
            connection.execute(
                "create index if not exists idx_appearance_backfill_ready on appearance_backfill_jobs(state, available_at)"
            )
            # status() reads the newest job on every Health poll; without this
            # index SQLite sorts the whole table (93k jobs: ~120 ms) each time.
            connection.execute(
                "create index if not exists idx_appearance_backfill_updated "
                "on appearance_backfill_jobs(updated_at)"
            )
            columns = {row[1] for row in connection.execute("pragma table_info(appearance_backfill_jobs)")}
            if "scene_backfill_version" not in columns:
                connection.execute("alter table appearance_backfill_jobs add column scene_backfill_version integer not null default 1")
                if connection.execute("select 1 from sqlite_master where type='table' and name='scene_observations'").fetchone():
                    now = datetime.now(timezone.utc).isoformat()
                    connection.execute(
                        "insert into appearance_backfill_jobs(event_id,camera_id,state,available_at,created_at,updated_at) "
                        "select event_id,camera_id,'queued',0,?,? from scene_observations where snapshot_path!='' group by event_id "
                        "on conflict(event_id) do update set state='queued',attempts=0,reason='scene observation backfill'",
                        (now, now),
                    )
            # Restart recovery runs once per process: a settings reload builds
            # this service while the previous worker may still hold a job.
            recover = startup_recovery_pending(
                connection, "appearance_backfill", self.database_path,
            )
            if recover:
                check_file = startup_recovery_guard("appearance_backfill", self.database_path)
                connection.execute(
                    "update appearance_backfill_jobs set state = 'queued', "
                    "reason = 'resumed after restart' where state = 'running'"
                )
        if not recover:
            return
        check_file()
        self._repair_orphan_jobs()
        with self._connect() as connection:
            check_file()
            stamp_startup_recovery(connection, "appearance_backfill")
        mark_startup_recovered("appearance_backfill", self.database_path)

    def _repair_orphan_jobs(self) -> None:
        """Check legacy links after the interrupted-job writer has committed."""
        with self._connect() as connection:
            if not connection.execute(
                "select 1 from appearance_backfill_jobs where event_id is not null limit 1"
            ).fetchone():
                return
        if startup_event_links_intact(self._connect, self.database_path, "appearance_backfill"):
            return
        with self._connect() as connection:
            # Both keys are rowids in the normal schema. EXCEPT can walk their
            # covering indexes once, without reading every event's objects_json.
            # Projection-only databases may have a bare events(id) table.
            if not connection.execute(
                "select event_id from appearance_backfill_jobs where event_id is not null "
                "except select id from events limit 1"
            ).fetchone():
                return
            low, last = connection.execute(
                "select (select event_id from appearance_backfill_jobs "
                "where event_id is not null order by event_id limit 1), "
                "(select event_id from appearance_backfill_jobs order by event_id desc limit 1)"
            ).fetchone()
        while low is not None and low <= last:
            high = min(last, low + ORPHAN_JOB_BATCH_EVENTS - 1)
            with self._connect() as connection:
                connection.execute(
                    "delete from appearance_backfill_jobs where event_id between ? and ? "
                    "and not exists (select 1 from events "
                    "where events.id = appearance_backfill_jobs.event_id)",
                    (low, high),
                )
                following = connection.execute(
                    "select event_id from appearance_backfill_jobs where event_id>? order by event_id limit 1",
                    (high,),
                ).fetchone()
                low = following[0] if following is not None else None

    def _requeue_stalled_jobs(self) -> int:
        """Re-queue jobs left running by a worker that died or was replaced.

        Startup recovery re-queues every running job once per process; a
        worker replaced by a settings reload, or one that died on an
        exception, can still leave one behind. Only jobs untouched for
        STALLED_JOB_SECONDS are taken, so a job the previous worker is still
        finishing is left to it.
        """
        cutoff = datetime.fromtimestamp(
            time.time() - STALLED_JOB_SECONDS, timezone.utc
        ).isoformat()
        with self._connect() as connection:
            return int(connection.execute(
                "update appearance_backfill_jobs set state = 'queued', "
                "reason = 'resumed after a stalled worker' "
                "where state = 'running' and updated_at < ?",
                (cutoff,),
            ).rowcount)

    def start(self) -> None:
        if not self.config.deferred_reid_enabled or not self.config.appearance_reid_enabled:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._requeue_stalled_jobs()
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="survng-reid-backfill",
            daemon=True,
        )
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=10.0)
        self._thread = None

    def enqueue(self, event_id: int, camera_id: str, *, delay_seconds: float | None = None) -> bool:
        if not self.config.deferred_reid_enabled or not self.config.appearance_reid_enabled:
            return False
        now = datetime.now(timezone.utc).isoformat()
        available_at = time.time() + (
            self.config.deferred_reid_delay_seconds
            if delay_seconds is None
            else max(0.0, float(delay_seconds))
        )
        with self._connect() as connection:
            connection.execute(
                """
                insert into appearance_backfill_jobs (
                    event_id, camera_id, state, available_at, created_at, updated_at
                ) values (?, ?, 'queued', ?, ?, ?)
                on conflict(event_id) do update set
                    camera_id = excluded.camera_id,
                    state = case
                        when appearance_backfill_jobs.state in ('completed', 'skipped')
                        then appearance_backfill_jobs.state else 'queued' end,
                    available_at = case
                        when appearance_backfill_jobs.state in ('completed', 'skipped')
                        then appearance_backfill_jobs.available_at else excluded.available_at end,
                    updated_at = excluded.updated_at
                """,
                (int(event_id), str(camera_id), available_at, now, now),
            )
            if callable(getattr(self.event_store, "scene_search_observations", None)):
                connection.execute("update appearance_backfill_jobs set state='queued',attempts=0,available_at=? "
                                   "where event_id=? and state in ('completed','skipped')", (available_at, int(event_id)))
        self._wake.set()
        return True

    def _claim(self) -> sqlite3.Row | None:
        # Do not reserve SQLite's single writer slot merely to discover that
        # the durable queue is empty. This worker is normally idle, and a
        # BEGIN IMMEDIATE here used to wait behind retention/telemetry writes
        # on every poll even when there was no work to claim.
        with self._connect() as connection:
            ready = connection.execute(
                """
                select 1 from appearance_backfill_jobs
                where state = 'queued' and available_at <= ? limit 1
                """,
                (time.time(),),
            ).fetchone()
        if ready is None:
            return None

        with self._connect() as connection:
            connection.execute("begin immediate")
            row = connection.execute(
                """
                select * from appearance_backfill_jobs
                where state = 'queued' and available_at <= ?
                order by available_at, event_id limit 1
                """,
                (time.time(),),
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                """
                update appearance_backfill_jobs
                set state = 'running', attempts = attempts + 1, updated_at = ?
                where event_id = ?
                """,
                (datetime.now(timezone.utc).isoformat(), int(row["event_id"])),
            )
            return row

    def _finish(self, event_id: int, state: str, reason: str, indexed_count: int = 0) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                update appearance_backfill_jobs
                set state = ?, reason = ?, indexed_count = ?, updated_at = ?
                where event_id = ?
                """,
                (
                    state,
                    str(reason)[:500],
                    max(0, int(indexed_count)),
                    datetime.now(timezone.utc).isoformat(),
                    int(event_id),
                ),
            )

    def _retry(self, event_id: int, reason: str, attempts: int, *, deferred: bool = False) -> None:
        if not deferred and attempts >= 3:
            self._finish(event_id, "failed", reason)
            return
        with self._connect() as connection:
            connection.execute(
                """
                update appearance_backfill_jobs
                set state = 'queued', reason = ?, available_at = ?, updated_at = ?
                where event_id = ?
                """,
                (
                    str(reason)[:500],
                    time.time() + min(300.0, 30.0 * max(1, attempts)),
                    datetime.now(timezone.utc).isoformat(),
                    int(event_id),
                ),
            )

    def process_event(
        self,
        event_id: int,
        *,
        on_inference_attempt: Callable[[], None] | None = None,
    ) -> tuple[str, int, str]:
        if callable(getattr(self.event_store, "scene_search_observations", None)):
            return self._process_scene_event(event_id, on_inference_attempt=on_inference_attempt)
        if self.index.has_event(event_id):
            return ("skipped", 0, "multi-frame appearance evidence already exists")
        event = self.event_store.get(int(event_id))
        if event is None:
            return ("failed", 0, "event no longer exists")
        try:
            snapshot_path = event_snapshot_path(self.storage_dir, event, self.media_storage)
        except (FileNotFoundError, PermissionError) as exc:
            return ("failed", 0, str(exc))
        frame = cv2.imread(str(snapshot_path), cv2.IMREAD_COLOR)
        if frame is None or frame.size == 0:
            return ("failed", 0, "snapshot could not be decoded")
        try:
            objects = json.loads(str(event.get("objects_json") or "[]"))
        except (TypeError, ValueError, json.JSONDecodeError):
            return ("failed", 0, "event object metadata is invalid")
        if not isinstance(objects, list):
            return ("failed", 0, "event object metadata is invalid")

        frame_height, frame_width = frame.shape[:2]
        created_at = str(event.get("created_at") or datetime.now(timezone.utc).isoformat())
        records: list[dict[str, Any]] = []
        deferred_reason = ""
        failure_reason = ""
        for position, detected in enumerate(objects):
            if (
                not isinstance(detected, dict)
                or detected.get("snapshot_visible") is False
            ):
                continue
            label = str(detected.get("label") or "").strip().lower()
            if not label or not self.config.reid_enabled_for_label(label):
                continue
            box = detected.get("box")
            if not isinstance(box, dict):
                continue
            try:
                source_width = max(1, int(detected.get("detection_frame_width") or frame_width))
                source_height = max(1, int(detected.get("detection_frame_height") or frame_height))
                x1 = int(float(box["x1"]) * frame_width / source_width)
                y1 = int(float(box["y1"]) * frame_height / source_height)
                x2 = int(float(box["x2"]) * frame_width / source_width)
                y2 = int(float(box["y2"]) * frame_height / source_height)
            except (KeyError, TypeError, ValueError):
                continue
            x1, y1 = max(0, x1), max(0, y1)
            x2, y2 = min(frame_width, x2), min(frame_height, y2)
            pixel_area = max(0, x2 - x1) * max(0, y2 - y1)
            if min(x2 - x1, y2 - y1) < 8 or pixel_area < self.config.deferred_reid_min_crop_pixels:
                continue
            crop = frame[y1:y2, x1:x2]
            if crop.size == 0:
                continue
            if not self.encoder.supports_label(label):
                deferred_reason = f"{label} ReID model is not ready"
                continue
            identity = self.encoder.model_identity_for_label(label)
            if identity is None:
                deferred_reason = f"{label} ReID model identity is not ready"
                continue
            if on_inference_attempt is not None:
                on_inference_attempt()
            try:
                embedding = self.encoder.embed_for_label(label, crop)
            except InferenceUnavailable as exc:
                deferred_reason = str(exc)
                continue
            except Exception as exc:
                LOGGER.warning("deferred ReID failed for event %d %s: %s", event_id, label, exc)
                failure_reason = str(exc)
                continue
            quality = min(1.0, max(0.0, float(detected.get("snapshot_quality_score") or 0.5)))
            records.append({
                **identity,
                "embedding": embedding,
                "label": label,
                "track_id": 100_000 + position,
                "observation_count": 1,
                "quality": quality,
                "match_threshold": min(1.0, float(identity["match_threshold"]) + 0.04),
                "first_seen": created_at,
                "last_seen": created_at,
                "created_at": created_at,
                "source": "snapshot_backfill",
            })
        # Publish only complete evidence. A partial append would make has_event
        # suppress the missing crops on every subsequent attempt.
        if deferred_reason:
            return ("deferred", 0, deferred_reason)
        if failure_reason:
            return ("failed", 0, failure_reason)
        if not records:
            return ("skipped", 0, "no eligible ReID crop in saved snapshot")
        indexed = self.index.append_event(
            int(event_id),
            str(event.get("camera_id") or ""),
            records,
        )
        if indexed <= 0 and self.index.has_event(event_id):
            return ("skipped", 0, "appearance evidence was indexed concurrently")
        return ("completed", indexed, f"indexed {indexed} snapshot appearance vector(s)")

    def _process_scene_event(self, event_id: int, *, on_inference_attempt=None) -> tuple[str, int, str]:
        """Index one retained view per subject, without excluding non-alerting people."""
        if self.event_store.get(event_id) is None:
            return ("failed", 0, "event no longer exists")
        covered, tracked = self.index.scene_coverage(event_id)
        subjects = {}
        after_id = ""
        while True:
            rows = self.event_store.scene_search_observations(event_id=event_id, after_id=after_id, limit=100)
            for observation in rows:
                item = json.loads(observation["payload_json"])
                label = str(item.get("label") or "").lower()
                if (observation["object_id"] in covered or item.get("snapshot_visible") is False
                        or not self.config.reid_enabled_for_label(label)):
                    continue
                if item.get("track_id") is not None and (label, int(item["track_id"])) in tracked:
                    continue
                previous = subjects.get(observation["object_id"])
                if previous is None or float(item.get("confidence") or 0) > float(previous[1].get("confidence") or 0):
                    subjects[observation["object_id"]] = (observation, item)
            if len(rows) < 100:
                break
            after_id = rows[-1]["id"]
        records = []
        unavailable = 0
        for object_id, (observation, item) in subjects.items():
            label = str(item["label"]).lower()
            try:
                path = event_snapshot_path(self.storage_dir, observation, self.media_storage)
            except (FileNotFoundError, PermissionError):
                unavailable += 1
                continue
            frame = cv2.imread(str(path), cv2.IMREAD_COLOR)
            if frame is None:
                unavailable += 1
                continue
            box = item.get("box") or item.get("bbox")
            try:
                x1, y1, x2, y2 = ([float(box[key]) for key in ("x1", "y1", "x2", "y2")]
                                  if isinstance(box, dict) else [float(value) for value in box])
                height, width = frame.shape[:2]
                source_width = max(1, int(item.get("detection_frame_width") or width))
                source_height = max(1, int(item.get("detection_frame_height") or height))
                x1, y1 = max(0, int(x1 * width / source_width)), max(0, int(y1 * height / source_height))
                x2, y2 = min(width, int(x2 * width / source_width)), min(height, int(y2 * height / source_height))
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if min(x2 - x1, y2 - y1) < 8 or (x2 - x1) * (y2 - y1) < self.config.deferred_reid_min_crop_pixels:
                continue
            if not self.encoder.supports_label(label):
                return ("deferred", 0, f"{label} ReID model is not ready")
            identity = self.encoder.model_identity_for_label(label)
            if identity is None:
                return ("deferred", 0, f"{label} ReID model identity is not ready")
            if on_inference_attempt is not None:
                on_inference_attempt()
            try:
                embedding = self.encoder.embed_for_label(label, frame[y1:y2, x1:x2])
            except InferenceUnavailable as exc:
                return ("deferred", 0, str(exc))
            # An internal subject key in the reserved high range is distinct
            # from tracker IDs; the explicit scene/observation references carry provenance.
            track_id = (1 << 62) | (int.from_bytes(hashlib.sha256(object_id.encode()).digest()[:8], "big") & ((1 << 62) - 1))
            captured = datetime.fromtimestamp(float(observation["captured_epoch"]), timezone.utc).isoformat()
            records.append({**identity, "embedding": embedding, "label": label, "track_id": track_id,
                            "observation_count": 1, "quality": min(1., max(0., float(item.get("snapshot_quality_score") or .5))),
                            "match_threshold": min(1., float(identity["match_threshold"]) + .04),
                            "first_seen": captured, "last_seen": captured, "created_at": captured,
                            "source": "scene_observation", "observation_id": observation["id"], "scene_object_id": object_id})
        if not records:
            return ("failed", 0, "retained observation images unavailable") if unavailable else ("skipped", 0, "no missing supported subject crops")
        indexed = self.index.append_event(event_id, str(next(iter(subjects.values()))[0]["camera_id"]), records)
        return ("failed" if unavailable else "completed", indexed,
                f"indexed {indexed} retained subject vector(s); {unavailable} unavailable image(s)")

    def _run(self) -> None:
        interval = max(0.5, 60.0 / max(1, self.config.deferred_reid_rate_per_minute))
        while not self._stop.is_set():
            try:
                job = self._claim()
            except sqlite3.OperationalError as exc:
                # Startup and incident persistence can briefly hold SQLite's
                # single writer lock. This durable worker must remain alive and
                # retry queued work instead of permanently losing backfill.
                message = str(exc).lower()
                if "locked" in message or "busy" in message:
                    self._claim_lock_deferrals = int(
                        getattr(self, "_claim_lock_deferrals", 0)
                    ) + 1
                    self._last_claim_lock_deferral_at = datetime.now(
                        timezone.utc
                    ).isoformat()
                    LOGGER.info("deferred appearance backfill waiting for database writer")
                    self._stop.wait(0.5)
                    continue
                LOGGER.exception("deferred appearance backfill could not claim work")
                self._stop.wait(1.0)
                continue
            except Exception:
                LOGGER.exception("deferred appearance backfill could not claim work")
                self._stop.wait(1.0)
                continue
            if job is None:
                self._wake.clear()
                self._wake.wait(timeout=1.0)
                continue
            event_id = int(job["event_id"])
            attempts = int(job["attempts"] or 0) + 1
            indexed = 0
            inference_attempted = False

            def mark_inference_attempt() -> None:
                nonlocal inference_attempted
                inference_attempted = True

            try:
                with attributed_inference("appearance_backfill"):
                    state, indexed, reason = self.process_event(
                        event_id, on_inference_attempt=mark_inference_attempt
                    )
                if state in {"failed", "deferred"}:
                    self._retry(event_id, reason, attempts, deferred=state == "deferred")
                else:
                    self._finish(event_id, state, reason, indexed)
            except Exception as exc:
                LOGGER.exception("deferred appearance backfill crashed for event %d", event_id)
                self._retry(event_id, str(exc), attempts)
            finally:
                # Deferred or failed publication can still consume inference
                # capacity. Pace that work before claiming another event.
                if inference_attempted:
                    self._stop.wait(interval)

    def status(self) -> dict[str, Any]:
        with self._connect() as connection:
            rows = connection.execute(
                "select state, count(*) as count from appearance_backfill_jobs group by state"
            ).fetchall()
            latest = connection.execute(
                "select * from appearance_backfill_jobs order by updated_at desc limit 1"
            ).fetchone()
        counts = {str(row["state"]): int(row["count"] or 0) for row in rows}
        return {
            "enabled": bool(self.config.deferred_reid_enabled and self.config.appearance_reid_enabled),
            "running": bool(self._thread is not None and self._thread.is_alive()),
            "counts": counts,
            "latest": dict(latest) if latest is not None else None,
            "writer_lock_deferrals": int(
                getattr(self, "_claim_lock_deferrals", 0)
            ),
            "last_writer_lock_deferral_at": str(
                getattr(self, "_last_claim_lock_deferral_at", "")
            ),
        }
