"""Captured faces: one database and one crop directory beside the event store."""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Collection, Iterable
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from ..main_database import connect_database
from ..schema_bootstrap import schema_bootstrap
from ..schema_migrations import migrate_schema, preflight_owner_schema
from . import crop_files, crop_schema
from .groups import drop_empty_groups, ensure_group_schema, recompute_group
from .pipeline import CaptureCancelled, CapturedFace, CaptureResult

LOGGER = logging.getLogger(__name__)

# Bumped when what a capture keeps changes; events captured ("done") by an
# older version are captured again.
CAPTURE_VERSION = 1
CROP_JPEG_QUALITY = 92

SCHEMA = """
create table if not exists face_capture_events (
    event_id integer primary key,
    camera_id text not null,
    event_epoch real not null,
    capture_version integer not null,
    state text not null,
    attempts integer not null default 0,
    faces integer not null default 0,
    candidates integer not null default 0,
    moment_source text not null default '',
    sub_frames integer not null default 0,
    main_frames integer not null default 0,
    seconds real not null default 0,
    error text not null default '',
    updated_at text not null
);
create table if not exists face_captures (
    id integer primary key autoincrement,
    event_id integer not null,
    camera_id text not null,
    track integer not null,
    offset_seconds real not null,
    captured_epoch real not null,
    box_json text not null,
    landmarks_json text not null,
    detector text not null,
    confidence real not null,
    norm real not null,
    embedding blob not null,
    embedding_model text not null,
    crop_path text not null,
    capture_version integer not null,
    created_at text not null
);
create index if not exists face_captures_event on face_captures(event_id);
create table if not exists face_capture_seeds (
    id integer primary key autoincrement,
    start_epoch real not null,
    end_epoch real not null,
    cameras_json text not null,
    state text not null,
    total integer not null,
    processed integer not null default 0,
    faces integer not null default 0,
    failed integer not null default 0,
    created_at text not null,
    updated_at text not null,
    finished_at text not null default ''
);
-- The moments an event's capture decoded (absolute epochs): another event of
-- the same visit skips a moment one of these already covers.
create table if not exists face_capture_moments (
    event_id integer not null,
    camera_id text not null,
    epoch real not null
);
create index if not exists face_capture_moments_time on face_capture_moments(camera_id, epoch);
create index if not exists face_capture_moments_event on face_capture_moments(event_id);
-- Which event's decoded moments an event skipped: when that event is removed,
-- the one that skipped them is captured again.
create table if not exists face_capture_covered (
    event_id integer not null,
    source_event_id integer not null,
    primary key (event_id, source_event_id)
);
create index if not exists face_capture_covered_source on face_capture_covered(source_event_id);
-- Events whose names changed on the People page and still have to be
-- recorded as scene identities (kept across reloads and restarts).
-- Counters other processes (the offline seed) raise for the service to see.
create table if not exists face_capture_state (
    key text primary key,
    value integer not null
);
create table if not exists face_identity_sync (
    event_id integer primary key,
    -- Raised on every queueing: a sync done for an older version leaves the
    -- row for the newer one.
    version integer not null default 1
);
"""


def _count_reset(connection) -> None:
    connection.execute(
        "insert into face_capture_state (key, value) values ('dependents_reset', 1)"
        " on conflict(key) do update set value = value + 1")


class ClosingConnection(sqlite3.Connection):
    """A connection that also closes when its ``with`` block ends."""

    def __exit__(self, *exc_info):
        try:
            return super().__exit__(*exc_info)
        finally:
            self.close()


class FaceCaptureStore:
    DATABASE_NAME = "face-captures.sqlite3"

    def __init__(
        self, database_dir: Path, *, check_recording_index: Callable[[Collection[Path]], None] | None = None,
    ) -> None:
        self._check_recording_index = check_recording_index
        self.path = Path(database_dir).resolve() / self.DATABASE_NAME
        self.crop_dir = self.path.parent / "face-captures"
        self._lock = threading.Lock()
        self._last_cleanup_warning: float | None = None
        # Where the next page of held legacy crop claims starts.
        self._adopt_after = b""
        # The reset counter last seen (see take_dependents_reset).
        self._resets_seen: int | None = None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with schema_bootstrap(self.path), self._connect(create=True) as connection:
            preflight_owner_schema(connection, "face")
            connection.execute("pragma journal_mode = wal")
            connection.executescript(SCHEMA)
            ensure_group_schema(connection)
            migrate_schema(connection, "face")
            for statement in crop_schema.CREATE_INDEXES:
                connection.execute(statement)
        self.retry_crop_deletions()

    def _connect(self, *, create: bool = False) -> sqlite3.Connection:
        return connect_database(self.path, "face", mode="rwc" if create else "rw")

    def retry_crop_deletions(self, *, fresh_only: bool = False) -> int:
        """Retry committed cleanup independently of capture and identity hand-off."""
        try:
            with self._lock, self._connect() as connection:
                unexamined = None
                if not fresh_only:
                    try:
                        # A witness must be durable before its file can move.
                        resume = crop_files.adopt(connection, self.crop_dir, self._adopt_after)
                        connection.commit()
                        self._adopt_after = resume
                    except (OSError, sqlite3.Error) as error:
                        # Held claims stay held. Never let one stall verified cleanup.
                        connection.rollback()
                        unexamined = type(error).__name__
                removed, deferred = crop_files.retry(connection, self.crop_dir, fresh_only=fresh_only)
        except (OSError, sqlite3.Error) as error:
            removed, warning = 0, type(error).__name__
        else:
            if deferred:
                warning = f"{deferred} file(s) busy, unavailable or unverified"
            elif unexamined:
                warning = f"held legacy claims not examined, {unexamined}"
            else:
                return removed
        now = time.monotonic()
        if self._last_cleanup_warning is None or now - self._last_cleanup_warning >= 300:
            LOGGER.warning("Face crop cleanup deferred (%s)", warning)
            self._last_cleanup_warning = now
        return removed

    def attempts(self, event_ids: Iterable[int]) -> dict[int, tuple[str, int, int]]:
        """event id -> (state, attempts, capture version) for events seen before."""
        ids = [int(i) for i in event_ids]
        found: dict[int, tuple[str, int, int]] = {}
        with self._connect() as connection:
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                for row in connection.execute(
                    f"select event_id, state, attempts, capture_version from face_capture_events "
                    f"where event_id in ({','.join('?' * len(chunk))})", chunk,
                ):
                    found[int(row[0])] = (str(row[1]), int(row[2]), int(row[3]))
        return found

    def failed_at(self, event_id: int) -> float | None:
        """Epoch of the event's last failed attempt, or None when it is not failed."""
        with self._connect() as connection:
            row = connection.execute(
                "select updated_at from face_capture_events where event_id = ? and state = 'failed'",
                (int(event_id),),
            ).fetchone()
        if row is None:
            return None
        try:
            return datetime.fromisoformat(str(row[0])).timestamp()
        except ValueError:
            return None

    def record(
        self,
        *,
        event_id: int,
        camera_id: str,
        event_epoch: float,
        result: CaptureResult,
        embedding_model: str,
        seconds: float,
        covered_by: Iterable[int] = (),
        seed_id: int | None = None,
        cancelled: Callable[[], bool] = lambda: False,
    ) -> int:
        """Replace the event's captured faces with ``result``'s; returns the number kept.

        ``covered_by``: the visit's events whose decoded moments this capture skipped.
        """
        now = datetime.now(timezone.utc).isoformat()
        written: list[tuple[CapturedFace, str, str]] = []
        day = datetime.fromtimestamp(event_epoch, timezone.utc).strftime("%Y-%m-%d")
        directory = crop_files.folder(self.crop_dir, camera_id, day, create=True) if result.faces else nullcontext()
        try:
            # Keep the same WAL connection through staging and publication so
            # closing the last writer cannot checkpoint between the two.
            with self._connect() as connection:
                with directory as folder:
                    if folder is not None:
                        for face in result.faces:
                            if cancelled():
                                raise CaptureCancelled()
                            ok, jpeg = cv2.imencode(".jpg", face.crop, [cv2.IMWRITE_JPEG_QUALITY, CROP_JPEG_QUALITY])
                            if not ok:
                                raise OSError("could not encode face crop")
                            path, witness = crop_files.stage(connection, folder, event_id, jpeg.tobytes())
                            written.append((face, path, witness))
                        os.fsync(folder.fd)
                    retired = self._replace_faces(
                        connection=connection, folder=folder, event_id=event_id, camera_id=camera_id,
                        event_epoch=event_epoch, result=result, embedding_model=embedding_model,
                        seconds=seconds, written=written, now=now,
                        covered_by=sorted({int(i) for i in covered_by if int(i) != int(event_id)}),
                        seed_id=seed_id, cancelled=cancelled,
                    )
                if retired:
                    self.retry_crop_deletions(fresh_only=True)
        except Exception:
            self.retry_crop_deletions()
            raise
        return len(written)

    def _replace_faces(
        self, *, connection, folder, event_id, camera_id, event_epoch, result, embedding_model, seconds,
        written, now, covered_by, seed_id, cancelled,
    ) -> int:
        """Swap the event's faces and transfer crop ownership in one transaction."""
        # The directory fsync can take time. Revalidate the source files
        # afterwards, outside the write lock and SQLite transaction.
        verify_sources = result.publication_guard()
        with self._lock:
            connection.execute("begin immediate")
            if cancelled() or (seed_id is not None and not connection.execute(
                "select 1 from face_capture_seeds where id=? and state='running'", (seed_id,),
            ).fetchone()):
                raise CaptureCancelled()
            old_groups = _groups_of(connection, "event_id = ?", (event_id,))
            retired = crop_files.retire(connection, [event_id])
            for group_id in old_groups:
                # Kept when emptied, name and all, so the replacement faces
                # can rejoin it; grouping drops it if they do not.
                recompute_group(connection, group_id, drop_empty=False)
            connection.executemany(
                "insert into face_captures (event_id, camera_id, track, offset_seconds, captured_epoch, box_json,"
                " landmarks_json, detector, confidence, norm, embedding, embedding_model, crop_path,"
                " capture_version, created_at, frame_width, frame_height, crop_witness)"
                " values (?, ?, ?, ?, ?, ?, ?, 'yunet', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        event_id, camera_id, face.track, face.offset, event_epoch + face.offset,
                        json.dumps(list(face.box)), json.dumps(face.landmarks), face.confidence, face.norm,
                        np.asarray(face.embedding, dtype=np.float32).tobytes(), embedding_model, path,
                        CAPTURE_VERSION, now,
                        *(face.frame_size or (None, None)), witness,
                    )
                    for face, path, witness in written
                ],
            )
            # Confirm the new references actually took ownership before
            # releasing reservations, even on a restored schema with IGNORE.
            captures = connection.execute(
                "select crop_path,crop_witness from face_captures where event_id=?", (event_id,)).fetchall()
            expected = {(path, witness) for _, path, witness in written}
            if len(captures) != len(written) or {tuple(row) for row in captures} != expected:
                raise sqlite3.IntegrityError("incomplete face crop publication")
            for _, path, witness in written:
                crop_files.publish(connection, folder, path, witness)
            previous = sorted(round(float(row[0]), 3) for row in connection.execute(
                "select epoch from face_capture_moments where event_id = ?", (event_id,)))
            current = sorted(round(event_epoch + float(moment), 3) for moment in result.decoded_moments)
            if previous != current:
                # Events that skipped moments this event no longer decodes
                # would keep no faces there: capture them again.
                dependents = [int(row[0]) for row in connection.execute(
                    "select event_id from face_capture_covered where source_event_id = ?", (event_id,))]
                connection.executemany(
                    "update face_capture_events set capture_version = 0, attempts = 0 where event_id = ?",
                    [(dependent,) for dependent in dependents])
                if dependents:
                    _count_reset(connection)
                connection.execute("delete from face_capture_covered where source_event_id = ?", (event_id,))
            connection.execute("delete from face_capture_moments where event_id = ?", (event_id,))
            connection.executemany(
                "insert into face_capture_moments (event_id, camera_id, epoch) values (?, ?, ?)",
                [(event_id, camera_id, event_epoch + float(moment)) for moment in result.decoded_moments],
            )
            connection.execute("delete from face_capture_covered where event_id = ?", (event_id,))
            connection.executemany(
                "insert or ignore into face_capture_covered (event_id, source_event_id) values (?, ?)",
                [(event_id, source) for source in covered_by],
            )
            self._upsert_event(
                connection, event_id=event_id, camera_id=camera_id, event_epoch=event_epoch, state="done",
                faces=len(written), result=result, seconds=seconds, error="; ".join(result.errors)[:500], now=now,
            )
            crop_files.verify_claims(connection, retired)
            if cancelled():
                raise CaptureCancelled()
            verify_sources()
            if self._check_recording_index is not None:
                self._check_recording_index(result.recording_generations)
            connection.commit()
            return len(retired)

    def record_failure(self, *, event_id: int, camera_id: str, event_epoch: float, error: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock, self._connect() as connection:
            self._upsert_event(
                connection, event_id=event_id, camera_id=camera_id, event_epoch=event_epoch, state="failed",
                faces=0, result=None, seconds=0.0, error=error[:500], now=now,
            )

    @staticmethod
    def _upsert_event(connection, *, event_id, camera_id, event_epoch, state, faces, result, seconds, error, now):
        change = connection.execute(
            "insert into face_capture_events (event_id, camera_id, event_epoch, capture_version, state, attempts,"
            " faces, candidates, moment_source, sub_frames, main_frames, seconds, error, updated_at)"
            " values (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)"
            " on conflict(event_id) do update set state = excluded.state,"
            # Attempts count per capture version, so a version bump retries afresh.
            " attempts = case when face_capture_events.capture_version = excluded.capture_version"
            " then face_capture_events.attempts + 1 else 1 end, faces = excluded.faces,"
            " candidates = excluded.candidates, moment_source = excluded.moment_source,"
            " sub_frames = excluded.sub_frames, main_frames = excluded.main_frames, seconds = excluded.seconds,"
            " error = excluded.error, capture_version = excluded.capture_version, updated_at = excluded.updated_at",
            (
                event_id, camera_id, event_epoch, CAPTURE_VERSION, state, faces,
                result.candidates if result else 0, result.moment_source if result else "",
                result.sub_frames if result else 0, result.main_frames if result else 0,
                round(seconds, 2), error, now,
            ),
        )
        # Pruning discovers ownership via the event row, including failed captures.
        if change.rowcount != 1 or not connection.execute(
            "select 1 from face_capture_events where event_id=? and capture_version=? and state=? and faces=?",
            (event_id, CAPTURE_VERSION, state, faces),
        ).fetchone():
            raise sqlite3.IntegrityError("incomplete face capture event update")

    def take_dependents_reset(self) -> bool:
        """Whether events were reset to be captured again since the last call
        (by this process or another one, such as the offline seed)."""
        with self._connect() as connection:
            row = connection.execute("select value from face_capture_state where key = 'dependents_reset'").fetchone()
        count = int(row[0]) if row else 0
        with self._lock:
            changed = self._resets_seen is not None and count != self._resets_seen
            self._resets_seen = count
        return changed

    def queue_identity_sync(self, event_ids: Iterable[int]) -> None:
        with self._lock, self._connect() as connection:
            connection.executemany(
                "insert into face_identity_sync (event_id) values (?)"
                " on conflict(event_id) do update set version = version + 1",
                [(int(event_id),) for event_id in event_ids])

    def identity_sync_pending(self) -> bool:
        with self._connect() as connection:
            return connection.execute("select exists(select 1 from face_identity_sync)").fetchone()[0] == 1

    def identity_sync_batch(self, limit: int = 100) -> list[tuple[int, int]]:
        """Queued (event, version), oldest event first; rows stay until done."""
        with self._connect() as connection:
            return [(int(row[0]), int(row[1])) for row in connection.execute(
                "select event_id, version from face_identity_sync order by event_id limit ?", (int(limit),))]

    def identity_sync_done(self, event_id: int, version: int) -> None:
        """Done for this version; an edit that queued the event again since keeps it."""
        with self._lock, self._connect() as connection:
            connection.execute(
                "delete from face_identity_sync where event_id = ? and version = ?", (int(event_id), int(version)))

    def event_places(self, event_ids: Iterable[int]) -> dict[int, tuple[str, float]]:
        """event -> (camera, event time) for captured events."""
        ids = sorted({int(event_id) for event_id in event_ids})
        found: dict[int, tuple[str, float]] = {}
        with self._connect() as connection:
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                for event_id, camera_id, epoch in connection.execute(
                        "select event_id, camera_id, event_epoch from face_capture_events"
                        f" where event_id in ({','.join('?' * len(chunk))})", chunk):
                    found[int(event_id)] = (str(camera_id), float(epoch))
        return found

    def captured_event_ids(self) -> list[int]:
        with self._connect() as connection:
            return [int(row[0]) for row in connection.execute("select event_id from face_capture_events")]

    def forget_events(self, event_ids: Iterable[int]) -> int:
        """Remove events (gone from the event store) and their faces and crops."""
        ids = [int(i) for i in event_ids]
        removed = 0
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ",".join("?" * len(chunk))
            with self._lock, self._connect() as connection:
                connection.execute("begin immediate")
                old_groups = _groups_of(connection, f"event_id in ({marks})", tuple(chunk))
                retired = crop_files.retire(connection, chunk)
                for group_id in old_groups:
                    recompute_group(connection, group_id, drop_empty=False)
                drop_empty_groups(connection)  # and the names only those groups had
                connection.execute(f"delete from face_capture_moments where event_id in ({marks})", chunk)
                # Events that skipped these events' moments have no faces
                # there now: capture them again (as after a version change).
                dependents = [int(row[0]) for row in connection.execute(
                    f"select event_id from face_capture_covered where source_event_id in ({marks})", chunk)]
                if dependents:
                    connection.execute(
                        f"update face_capture_events set capture_version = 0, attempts = 0"
                        f" where event_id in ({','.join('?' * len(dependents))})", dependents)
                    _count_reset(connection)
                connection.execute(
                    f"delete from face_capture_covered where event_id in ({marks}) or source_event_id in ({marks})",
                    (*chunk, *chunk))
                removed += connection.execute(
                    f"delete from face_capture_events where event_id in ({marks})", chunk).rowcount
                if connection.execute(
                    f"select 1 from face_capture_events where event_id in ({marks}) limit 1", chunk,
                ).fetchone():
                    raise sqlite3.IntegrityError("incomplete face capture event removal")
                crop_files.verify_claims(connection, retired)
        self.retry_crop_deletions(fresh_only=True)
        return removed

    def decoded_moments(
        self, camera_id: str, event_ids: Iterable[int], low: float, high: float,
    ) -> list[tuple[int, float]]:
        """(event, epoch) of the moments these events decoded on a camera within [low, high]."""
        ids = sorted({int(event_id) for event_id in event_ids})
        if not ids:
            return []
        with self._connect() as connection:
            return [(int(row[0]), float(row[1])) for row in connection.execute(
                "select event_id, epoch from face_capture_moments where camera_id = ? and epoch between ? and ?"
                f" and event_id in ({','.join('?' * len(ids))})",
                (camera_id, float(low), float(high), *ids))]

    def faces(self, event_id: int) -> list[dict[str, Any]]:
        with self._connect() as connection:
            return [{k: row[k] for k in row.keys() if k != "crop_witness"} for row in connection.execute(
                "select * from face_captures where event_id = ? order by track, offset_seconds", (event_id,))]

    # Seeds: capturing a range of past events on request -------------------

    def create_seed(self, *, start_epoch: float, end_epoch: float, cameras: list[str], total: int) -> int:
        """A running seed over ``[start, end]`` (all cameras when ``cameras`` is
        empty). Only one seed may be running or paused at a time."""
        now = datetime.now(timezone.utc).isoformat()
        with self._lock, self._connect() as connection:
            connection.execute("begin immediate")
            if connection.execute(
                "select 1 from face_capture_seeds where state in ('running', 'paused')"
            ).fetchone() is not None:
                raise SeedConflict("another seed is still running or paused")
            cursor = connection.execute(
                "insert into face_capture_seeds (start_epoch, end_epoch, cameras_json, state, total,"
                " created_at, updated_at) values (?, ?, ?, 'running', ?, ?, ?)",
                (float(start_epoch), float(end_epoch), json.dumps(sorted(cameras)), int(total), now, now),
            )
            return int(cursor.lastrowid)

    def seeds(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = [dict(row) for row in connection.execute(
                "select * from face_capture_seeds order by id desc limit ?", (int(limit),))]
        for row in rows:
            row["cameras"] = json.loads(row.pop("cameras_json") or "[]")
        return rows

    def active_seed(self) -> dict[str, Any] | None:
        return next((seed for seed in self.seeds(5) if seed["state"] in ("running", "paused")), None)

    def set_seed_state(self, seed_id: int, state: str) -> dict[str, Any]:
        """pause (running), resume (paused), cancel (running or paused), done (running)."""
        allowed = {"paused": ("running",), "running": ("paused",), "cancelled": ("running", "paused"),
                   "done": ("running",)}
        if state not in allowed:
            raise ValueError(f"unknown seed state {state}")
        now = datetime.now(timezone.utc).isoformat()
        finished = now if state in ("cancelled", "done") else ""
        with self._lock, self._connect() as connection:
            row = connection.execute("select state from face_capture_seeds where id = ?", (int(seed_id),)).fetchone()
            if row is None:
                raise KeyError(seed_id)
            if row[0] not in allowed[state]:
                raise SeedConflict(f"a {row[0]} seed cannot become {state}")
            connection.execute(
                "update face_capture_seeds set state = ?, updated_at = ?, finished_at = ? where id = ?",
                (state, now, finished, int(seed_id)),
            )
            if state == "done":
                # Every event in the range is finished by then, including those
                # the regular capture loop took; faces stay this seed's own.
                connection.execute(
                    "update face_capture_seeds set processed = max(processed, total) where id = ?",
                    (int(seed_id),),
                )
        return next(seed for seed in self.seeds(50) if seed["id"] == int(seed_id))

    def seed_progress(self, seed_id: int, *, faces: int = 0, failed: bool = False) -> None:
        """Count one seed event as finished (captured, or out of attempts)."""
        now = datetime.now(timezone.utc).isoformat()
        with self._lock, self._connect() as connection:
            connection.execute(
                "update face_capture_seeds set processed = processed + 1, faces = faces + ?,"
                " failed = failed + ?, updated_at = ? where id = ?",
                (int(faces), 1 if failed else 0, now, int(seed_id)),
            )

    def summary(self) -> dict[str, Any]:
        with self._connect() as connection:
            states = dict(connection.execute(
                "select state, count(*) from face_capture_events group by state").fetchall())
            faces = connection.execute("select count(*) from face_captures").fetchone()[0]
        return {"events": states, "faces": int(faces)}


class SeedConflict(RuntimeError):
    """A seed request that conflicts with the seed already running or paused."""


def _groups_of(connection, where: str, args: tuple) -> list[int]:
    return [int(row[0]) for row in connection.execute(
        f"select distinct group_id from face_captures where {where} and group_id is not null", args)]
