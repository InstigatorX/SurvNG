from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import subprocess
import threading
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Iterable
from contextlib import AbstractContextManager
from datetime import datetime, timedelta, timezone
from itertools import groupby, islice
from operator import itemgetter
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from ..config import CameraConfig, RecordingRetentionConfig
from ..main_database import connect_database, create_index_logged
from ..recording_names import (
    GENERATED_STEM, GENERATED_SUFFIX, read_clock_fault, sync_clock_directory, uncertain_recording_time,
    write_clock_fault,
)
from ..media_storage import path_presence
from ..volume_identity import VolumeGate, VolumeIdentityStore, identity_db_path
from ..recording_retention import RECENT_RECORDING_PROTECTION_SECONDS, RETENTION_TOTALS_INDEX
from ..schema_bootstrap import schema_bootstrap
from ..schema_migrations import migrate_schema, preflight_schema
from ..recording_media import (
    first_cut_epoch,
    fragmented_readable_progress,
    fragmented_readable_seconds,
    mp4_playback_metadata,
    mp4_stream_fingerprint,
    recording_video_lead,
)

if TYPE_CHECKING:
    # Annotation-only: recorder.py imports this module, so a runtime import would cycle.
    from .recorder import ProcessItem, RecorderKey
    from ..recording_ownership import RecordingLease


LOGGER = logging.getLogger("survng.app.recorder")
RECORDING_FINALIZE_GRACE_SECONDS = 2.0
OPEN_SEGMENT_RELIST_SECONDS = 1.0
# The index takes a closed segment once it has been stable for a few seconds;
# for this long after a segment's nominal end readers may use the file itself.
OPEN_SEGMENT_PREVIOUS_SECONDS = 15.0
# A segment closes at the first keyframe after its length and its name can be
# a second early: production files stay open about 12 s after their name.
OPEN_SEGMENT_OVERRUN_SECONDS = 5.0
# Segment starts come from file names, which carry whole seconds, and a row
# that has not been validated is no longer than the configured segment. When
# a name lands late, up to this much time before it has no row although the
# video is continuous.
# A file name carries whole seconds, so with continuous recording the next
# name lands less than 1 s after the earlier video ends; the rest is allowance
# for a late segment open. A real outage this short cannot be told apart.
RECORDING_INDEX_HOLE_SECONDS = 1.5
# A validation can outlive its indexed identity or a newer playback read.
# Match nullable values exactly when committing a verdict or removal.
_VALIDATION_COLUMNS = (
    "rowid", "path", "camera_id", "source", "location_id", "size_bytes", "modified_at",
    "start_epoch", "duration_seconds", "end_epoch", "playable", "health_error", "validated",
    "stream_fingerprint", "fingerprint_checked", "playback_duration_seconds",
)
_VALIDATION_MATCH = " AND ".join(f"{column} IS ?" for column in _VALIDATION_COLUMNS)
_NO_FINAL_JOB = "NOT EXISTS (SELECT 1 FROM recording_index_metadata WHERE key='final-index:' || recordings.path)"
# A bounded closed-cut packet read, plus one sentinel to detect truncation.
_CLOSED_CUT_PACKET_LIMIT = 4096
_CLOSED_HEADER_RETRIES = 4096
_DISCOVERY_VALIDATION_LIMIT = 20
# Leave room for one unavailable batch to rotate behind new work. Explicit
# playback requests are not subject to these automatic admission limits.
_DISCOVERY_QUEUE_LIMIT = 2 * _DISCOVERY_VALIDATION_LIMIT
RECORDING_PATH_REBASE_BATCH_SIZE = 1000
# Limit the end-time seek and its small sort to the recent edge. Historical
# windows may have more data after them than before them.
GRID_RECENT_SECONDS = 3600.0


def _packet_spans(
    payload: dict, lead: float, duration: float, *, ordered: bool,
) -> tuple[float, float] | None:
    """Check a complete packet clock before extending indexed coverage.

    stts and fragmented trun durations advance the decode clock. A composition
    offset can put the last displayed sample beyond that sum, and that sample
    need not be the last packet in decode order. Keep the header measurement
    when the packet clock is unavailable or cannot be verified.
    """
    packets = payload["packets"]
    if len(packets) > _CLOSED_CUT_PACKET_LIMIT:
        return None
    try:
        numerator, scale = map(int, payload["streams"][0]["time_base"].split("/"))
        if numerator != 1 or not 0 < scale < 2**32:
            return None
        first_pts = packets[0]["pts"]
        first_dts = next_dts = packets[0]["dts"]
        latest_pts = last_end = first_pts
        for packet in packets:
            pts, dts, ticks = packet["pts"], packet["dts"], packet["duration"]
            if (type(pts) is not int or type(dts) is not int or type(ticks) is not int
                    or ticks <= 0 or dts != next_dts or pts < first_pts
                    or (ordered and pts - first_pts != dts - first_dts)
                    or "D" in packet["flags"] or "C" in packet["flags"]):
                return None
            next_dts += ticks
            latest_pts = max(latest_pts, pts)
            last_end = max(last_end, pts + ticks)
        if abs(first_pts / scale - float(packets[0]["pts_time"])) > 1e-6:
            return None
        # A sample beginning on the decode boundary can extend the picture
        # through its duration. Never bridge a jump into a long audio tail.
        decode_ticks = next_dts - first_dts
        if latest_pts - first_pts > decode_ticks:
            return None
        decode = decode_ticks / scale
        presentation = (last_end - first_pts) / scale
    except (AttributeError, IndexError, KeyError, OverflowError, TypeError, ValueError):
        return None
    # For cut zero only recover a missing presentation tail. For an ordered
    # overrun the two spans must coincide. Never count an audio tail.
    if (not ordered and presentation <= decode) or lead + presentation > duration + .001:
        return None
    return decode, presentation


class PlaybackLeases:
    """Keep playback fences alive across recorder replacement until release or TTL.

    One lazy worker owns just the lease table, never the retired recorder or
    its manager. All mutations and expiry run under the same condition.
    """

    def __init__(self) -> None:
        self.changed = threading.Condition()
        self.manifests: dict[str, float] = {}
        self.handles: dict[str, RecordingLease] = {}
        self.active: dict[str, tuple[str, float, RecordingLease]] = {}
        self.running = False

    def schedule_locked(self) -> None:
        if self.running:
            self.changed.notify()
            return
        threading.Thread(target=self._expire, name="playback-lease-expiry", daemon=True).start()
        self.running = True

    def discard_expired_locked(self) -> None:
        now = time.monotonic()
        for path in [p for p, until in self.manifests.items() if until <= now]:
            del self.manifests[path]
            # All paths in a manifest share one handle. Only dropping its
            # last reference releases the fence for that batch.
            self.handles.pop(path, None)
        for token in [t for t, (_, until, _) in self.active.items() if until <= now]:
            self.active.pop(token)[2].close()
        if self.running and not self.handles and not self.active:
            self.changed.notify_all()

    def _expire(self) -> None:
        with self.changed:
            while True:
                self.discard_expired_locked()
                if not self.handles and not self.active:
                    self.running = False
                    return
                deadline = min(
                    min(self.manifests.values(), default=math.inf),
                    min((until for _, until, _ in self.active.values()), default=math.inf),
                )
                self.changed.wait(min(threading.TIMEOUT_MAX, deadline - time.monotonic()))


class RecordingIndexMixin:
    def _volume_gate(self) -> VolumeGate:
        gate = getattr(self, "_volume_gate_instance", None)
        if gate is not None:
            return gate
        if self.media_storage is not None:
            return self.media_storage.volume_gate(Path(self.index_path).parent)
        store = VolumeIdentityStore(identity_db_path(Path(self.index_path).parent, []))
        gate = VolumeGate(store, fallback_root=self.recordings_dir)
        self._volume_gate_instance = gate
        return gate

    def _file_verdict(self, path: Path | str) -> str:
        return self._volume_gate().verdict(path, presence=path_presence)

    def _index_connection(self) -> sqlite3.Connection:
        return connect_database(self.index_path, "recording_index")

    def recording_time_uncertain(self, path: Path | str, *, allow_approximate: bool = False) -> bool:
        """Index-only reads, including the availability grid, never poll media."""
        if self._unverified_clocks and (match := GENERATED_SUFFIX.search(str(path))):
            if match[1] in self._unverified_clocks:
                return True
        return uncertain_recording_time(path, self._clock_faults, allow_approximate=allow_approximate)

    def recording_cut_rows(self, camera_id: str, start: float, end: float) -> list[dict]:
        """A best-effort indexed pair after a clean EOF. Never wait for a writer."""
        with connect_database(self.index_path, "recording_index", mode="ro", timeout=0) as conn:
            rows = conn.execute(
                "SELECT path,start_epoch,end_epoch,playback_duration_seconds,playable,size_bytes,modified_at "
                "FROM recordings INDEXED BY recordings_range "
                "WHERE camera_id=? AND source='main' AND start_epoch BETWEEN ? AND ? "
                "ORDER BY start_epoch,end_epoch LIMIT 3",
                (camera_id, start, end + 1e-6),
            ).fetchall()
        # Keep a third row to expose ambiguity. Never skip an unusable cut.
        if any(not row["playable"] or self.recording_time_uncertain(row["path"]) for row in rows):
            return []
        return [self._bound_recording_availability(dict(row)) for row in rows]

    @staticmethod
    def _tail_identity(row: dict) -> str | None:
        """Tie a measured packet interval to the indexed file, without reading media."""
        try:
            info = Path(row["path"]).stat()
        except OSError:
            LOGGER.debug("cannot verify the last recording picture", exc_info=True)
            return None
        if info.st_size != row["size_bytes"] or info.st_mtime != row["modified_at"]:
            return None
        values = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
                  row["playback_duration_seconds"])
        return hashlib.sha256(repr(values).encode()).hexdigest()

    def recording_tail_picture(
        self, row: dict, offset: float, *, probe_slot: Callable[[], AbstractContextManager[float]],
    ) -> tuple[float, str] | None:
        """Prove which picture was still being displayed at an otherwise empty EOF."""
        path = Path(row["path"])
        measured = row.get("playback_duration_seconds")
        if (not isinstance(measured, (float, int)) or not 0 < offset < measured
                or not row.get("size_bytes") or row.get("modified_at") is None
                or row.get("open") or row.get("timing_uncertain") or not row.get("playable")
                or self.recording_time_uncertain(path) or not GENERATED_SUFFIX.search(path.name)
                or recording_video_lead(row)):
            return None
        identity = self._tail_identity(row)
        if identity is None:
            return None
        video: dict[str, float] = {}
        # Keep both media stats outside the process lease. The caller
        # owns process admission and the remaining sampling deadline.
        with probe_slot() as timeout:
            if timeout <= 0:
                return None
            _, error = self._probe_recording(path, first_video=video, ordered=True, timeout=timeout)
        if error:
            LOGGER.debug("cannot verify the last recording picture from packet metadata")
            return None
        last = video.get("last_pts")
        if (last is None or video["lead"] != 0
                or not math.isclose(video["presentation"], measured, rel_tol=0, abs_tol=1e-6)
                or not last + 1e-6 <= offset < video["presentation"] - 1e-6
                or self.recording_time_uncertain(path) or self._tail_identity(row) != identity):
            return None
        return last, identity

    def recording_clocks_current(
        self, camera_id: str, clocks: dict[str, float], *, fresh: bool,
        cuts: dict[str, tuple[float, str]] | None = None,
        tails: dict[str, str] | None = None,
    ) -> bool:
        """Check indexed clocks. Only a recovered last picture also needs a file stat."""
        if not clocks:
            return False
        # Including camera and source in the predicate can turn a few
        # primary-key lookups into a scan of this camera's entire history.
        # A conflicting row must not look like an unindexed open fragment.
        paths = tuple(dict.fromkeys((*clocks, *cuts))) if cuts else tuple(clocks)

        def selected_rows() -> list[sqlite3.Row]:
            with self._index_connection() as conn:
                return conn.execute(
                    "select path,camera_id,source,start_epoch,playable,end_epoch,playback_duration_seconds,"
                    "size_bytes,modified_at from recordings "
                    f"where path in ({','.join('?' for _ in paths)})", paths,
                ).fetchall()

        rows = selected_rows()
        if any(r["camera_id"] != camera_id or r["source"] != "main" or not r["playable"] for r in rows):
            return False
        if tails:
            indexed = {r["path"]: r for r in rows}
            if any(path not in clocks or path not in indexed or self.recording_time_uncertain(path)
                   or self._tail_identity(indexed[path]) != identity for path, identity in tails.items()):
                return False
            # File access can block. Reject an intervening suspension, cut
            # or changed duration without holding a transaction over I/O.
            if indexed != {r["path"]: r for r in selected_rows()} or any(
                self.recording_time_uncertain(path) for path in tails
            ):
                return False
        starts = {r["path"]: r["start_epoch"] for r in rows}
        key = camera_id, "main"
        # The publisher sees the closing timestamp before its deferred index
        # write. Never wait for the database while holding the recorder lock.
        with self._lock:
            if fresh:
                generation = self._recorder_generation.get(key, 0)
                for recent in (self._open_segments.get(key), self._previous_segments.get(key)):
                    if (recent and recent[0] is not None and str(recent[0]) in clocks
                            and self._current_fragment_locked(key, recent[0], generation)):
                        starts.setdefault(str(recent[0]), recent[1])
            item = self.processes.get(key)
            closed = getattr(item[2], "closed_starts", None) if item else None
            for name in paths:
                if name not in starts:
                    return False
                measured = self._closed_cut_result_locked(key, Path(name))
                if measured is not None:
                    if measured[2] <= 0:
                        return False
                    starts[name] = measured[1]
            if isinstance(closed, deque):
                for path, start in list(closed):
                    if first_cut_epoch(path) is None:
                        starts[str(path)] = start
        if cuts:
            # An unchanged origin does not rule out a shorter measured clip.
            # Check the same boundary again for split and reused negatives.
            indexed = {r["path"]: self._bound_recording_availability(dict(r)) for r in rows}
            for left, (start, right) in cuts.items():
                if (left not in indexed or right not in indexed or right not in clocks
                        or self.recording_time_uncertain(left) or self.recording_time_uncertain(right)
                        or start != indexed[left]["start_epoch"]
                        or not math.isclose(start, starts[left], rel_tol=0, abs_tol=1e-6)
                        or not math.isclose(starts[right], indexed[right]["start_epoch"], rel_tol=0, abs_tol=1e-6)
                        or not 0 <= indexed[right]["start_epoch"] - indexed[left]["end_epoch"] <= 1e-6):
                    return False
        return all(math.isclose(
            starts[name] - recording_video_lead({"path": name, "start_epoch": starts[name]}),
            origin, rel_tol=0, abs_tol=1e-6,
        ) for name, origin in clocks.items())

    def _remember_clock_fault(self, generation: str, first: int) -> None:
        """Withdraw cached reads immediately, before disk or SQLite waits."""
        with self._clock_fault_lock:
            if self._clock_faults.get(generation, first + 1) <= first:
                return
            self._clock_faults[generation] = first
        # A local empty file is the write-ahead record until *both* the
        # volume and the recording index acknowledge the cutoff. No media
        # access or database transaction in either FFmpeg drain thread.
        pending = self.index_path.parent / f".pending-clock-{generation}-{first}"
        try:
            pending.touch(mode=0o600)
            sync_clock_directory(pending.parent)
        except OSError:
            LOGGER.exception("Could not journal recording clock fault locally")

    def _persist_clock_fault(self, generation: str, first: int) -> None:
        # Keep the clock verdict separate from validation and timing upserts.
        with self._index_connection() as db:
            db.execute(
                "INSERT INTO recording_index_metadata(key,value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=MIN(CAST(value AS INTEGER), CAST(excluded.value AS INTEGER))",
                ("clock-fault:" + generation, str(first)),
            )
        for path in self.index_path.parent.glob(f".pending-clock-{generation}-*"):
            seq = path.name.rsplit("-", 1)[1]
            if seq.isdecimal() and int(seq) >= first:
                path.unlink(missing_ok=True)

    def _restore_clock_fault(self, directory: Path, generation: str) -> None:
        """Reconcile an interrupted publication under the recovered lease."""
        self._load_clock_fault(directory, generation, repair=True)

    def _load_clock_fault(self, directory: Path, generation: str, *, repair: bool = False) -> None:
        try:
            media = read_clock_fault(directory, generation)
        except OSError:
            # Also suspend rows that were already in SQLite. A transient
            # failure must not become a permanent cutoff on verified media.
            with self._clock_fault_lock:
                self._unverified_clocks[generation] = directory
            raise
        known = self._clock_faults.get(generation)
        first = min((v for v in (known, media) if v is not None), default=None)
        if first is not None and first != known:
            self._remember_clock_fault(generation, first)
        with self._clock_fault_lock:
            self._unverified_clocks.pop(generation, None)
        if first is None:
            return
        if repair and media != first:
            write_clock_fault(directory, generation, first)
        if repair or first != known:
            self._persist_clock_fault(generation, first)

    def _retry_clock_markers(self, paths: Iterable[str] | None = None) -> None:
        # Periodic discovery only scans recent hours. Rotate older failures
        # through a bounded retry, or check just the requested playback range.
        if not self._unverified_clocks:
            return
        if paths is None:
            with self._clock_fault_lock:
                pending = dict(islice(self._unverified_clocks.items(), _DISCOVERY_VALIDATION_LIMIT))
                for generation in pending:
                    self._unverified_clocks.move_to_end(generation)
        else:
            pending = {
                match[1]: directory for path in paths
                if (match := GENERATED_SUFFIX.search(path))
                and (directory := self._unverified_clocks.get(match[1])) is not None
            }
        for generation, directory in pending.items():
            try:
                # A missing mount cannot prove a marker is absent.
                marker = directory / f".survng-untimed-{generation}"
                if self._file_verdict(marker) in ("present", "confirmed_absent"):
                    self._load_clock_fault(directory, generation)
            except OSError:
                self._log_index_exception("clock-fault", "Cannot verify recording clock marker")

    def _init_recording_index(self) -> None:
        self._clock_fault_lock = threading.Lock()
        self._unverified_clocks: OrderedDict[str, Path] = OrderedDict()
        # Only the active writer's two newest paths can answer fragment
        # requests. Keep independent verdicts when both are suspended.
        self._first_cut_results: dict[RecorderKey, tuple[Path, float, float]] = {}
        self._later_cut_results: dict[RecorderKey, dict[Path, tuple[Path, float, float]]] = {}
        self._missing_closed_headers: dict[Path, tuple[int, int, int, int]] = {}
        self._closed_cut_writes = threading.Lock()
        # At most one ordinary probe per path. Suspension revokes its right
        # to publish even when the same validation error repeats.
        self._closed_cut_validations: dict[Path, bool] = {}
        with schema_bootstrap(self.index_path), self._index_connection() as connection:
            preflight_schema(connection, "recordings")
            fresh = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='recordings'"
            ).fetchone() is None
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS recording_index_metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            if fresh:
                # Before the recordings table: an interrupted first start is
                # then still a first start the next time.
                connection.executemany(
                    "INSERT OR IGNORE INTO recording_index_metadata(key,value) VALUES(?,?)",
                    [("recordings_root", str(self.recordings_dir.resolve())), ("created_epoch", str(time.time()))],
                )
                connection.commit()
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS recordings (
                    path TEXT PRIMARY KEY,
                    camera_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    name TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    modified_at REAL NOT NULL,
                    start_epoch REAL NOT NULL,
                    duration_seconds REAL NOT NULL,
                    end_epoch REAL NOT NULL,
                    playable INTEGER NOT NULL DEFAULT 1,
                    health_error TEXT NOT NULL DEFAULT '',
                    validated INTEGER NOT NULL DEFAULT 0,
                    stream_fingerprint TEXT NOT NULL DEFAULT '',
                    fingerprint_checked INTEGER NOT NULL DEFAULT 0,
                    playback_duration_seconds REAL,
                    location_id TEXT NOT NULL DEFAULT 'default'
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS recordings_range ON recordings(camera_id, source, start_epoch, end_epoch)"
            )
            # Retention planning totals every segment per camera and source.
            # Carrying start, end and size keeps that scan on index pages; the
            # table rows (paths, names, fingerprints) made it ~90 s of random
            # reads on a 2.6 GB index. Its (camera_id, source, end_epoch)
            # prefix also serves the expiry lookups the index below did.
            create_index_logged(
                connection,
                RETENTION_TOTALS_INDEX,
                f"CREATE INDEX IF NOT EXISTS {RETENTION_TOTALS_INDEX} "
                "ON recordings(camera_id, source, end_epoch, start_epoch, size_bytes)",
            )
            create_index_logged(
                connection, "recordings_location_retention",
                "CREATE INDEX IF NOT EXISTS recordings_location_retention "
                "ON recordings(location_id, camera_id, source, start_epoch, end_epoch)",
            )
            connection.execute("DROP INDEX IF EXISTS recordings_retention_expiry")
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS recordings_fingerprint_pending
                ON recordings(start_epoch DESC)
                WHERE fingerprint_checked = 0
                """
            )
            migrate_schema(connection, "recordings")
            self._clock_faults = {
                key.removeprefix("clock-fault:"): int(value)
                for key, value in connection.execute(
                    "SELECT key,value FROM recording_index_metadata WHERE key GLOB 'clock-fault:*'"
                )
            }

        for path in self.index_path.parent.glob(".pending-clock-*"):
            match = re.fullmatch(r"[.]pending-clock-([0-9a-f]{32})-([0-9]{1,10})", path.name)
            if match:
                generation, first = match[1], int(match[2])
                self._clock_faults[generation] = min(first, self._clock_faults.get(generation, first))

    def _rebase_recording_index_paths(self) -> None:
        """Rebase absolute media paths when the same index is used under a new mount."""
        if len(self.recording_roots) > 1:
            # In a storage pool, absolute paths remain valid and a root
            # change must be handled by an explicit drain/migration operation.
            # Rebasing every row onto the first root would corrupt placement.
            return
        recordings_root = self.recordings_dir.resolve()
        root_value = str(recordings_root)
        root_prefix = f"{root_value}{os.sep}"
        root_upper_bound = f"{root_prefix}\U0010ffff"
        with self._index_connection() as connection:
            metadata = connection.execute(
                "SELECT value FROM recording_index_metadata WHERE key = 'recordings_root'"
            ).fetchone()
            if metadata is not None and str(metadata["value"]) == root_value:
                return
            if metadata is None:
                return
            previous_root = Path(str(metadata["value"]))
            changed = 0
            last_rowid = 0
            while True:
                rows = connection.execute(
                    """
                    SELECT rowid, path FROM recordings
                    WHERE rowid > ?
                    ORDER BY rowid
                    LIMIT ?
                    """,
                    (last_rowid, RECORDING_PATH_REBASE_BATCH_SIZE),
                ).fetchall()
                if not rows:
                    break
                last_rowid = int(rows[-1]["rowid"])
                updates: list[tuple[str, str]] = []
                for row in rows:
                    old_path = str(row["path"])
                    if root_prefix <= old_path < root_upper_bound:
                        continue
                    candidate = self._rebased_recording_path(
                        old_path,
                        recordings_root,
                        previous_root,
                    )
                    if candidate is not None and str(candidate) != old_path:
                        updates.append((str(candidate), old_path))
                if not updates:
                    continue
                # A target may already exist when two old roots indexed the
                # same segment. Preserve that row, then discard the duplicate
                # source path. Processing bounded batches avoids a multi-
                # million-entry Python set during a real mount migration.
                renamed = connection.executemany(
                    "UPDATE OR IGNORE recordings SET path = ? WHERE path = ?",
                    updates,
                ).rowcount
                discarded = connection.executemany(
                    "DELETE FROM recordings WHERE path = ?",
                    [(old_path,) for _new_path, old_path in updates],
                ).rowcount
                # total_changes also counts cache invalidations by triggers.
                changed += renamed + discarded
                connection.commit()
            connection.execute(
                """
                INSERT INTO recording_index_metadata(key, value)
                VALUES ('recordings_root', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (root_value,),
            )
        if changed:
            LOGGER.info(
                "Rebased %d recording index paths for storage root %s",
                changed,
                self.storage_dir,
            )


    @staticmethod
    def _rebased_recording_path(
        old_path: str,
        recordings_root: Path,
        previous_root: Path | None,
    ) -> Path | None:
        path = Path(old_path)
        if previous_root is not None:
            try:
                relative = path.relative_to(previous_root)
            except ValueError:
                pass
            else:
                if relative.parts and all(
                    part not in {"", ".", ".."} for part in relative.parts
                ):
                    return recordings_root.joinpath(*relative.parts)

        return None

    def recent_files(self, camera_id: str, limit: int = 20, source: str = "main") -> list[str]:
        source = "main" if source == "main" else "live"
        search_dirs = self._recording_search_dirs(camera_id, source)
        files = []
        for camera_dir in search_dirs:
            if camera_dir.exists():
                files.extend(camera_dir.glob("????-??-??/??/*.mp4"))
        files = sorted(
            set(files),
            key=lambda path: self.recording_start_epoch(path) or path.stat().st_mtime,
        )
        return [str(path) for path in files[-limit:]][::-1]

    @staticmethod
    def _bound_recording_availability(row: dict) -> dict:
        """Do not advertise wall-clock coverage beyond known playable media."""
        try:
            start_epoch = float(row["start_epoch"])
            end_epoch = float(row["end_epoch"])
            playback_duration = float(row["playback_duration_seconds"])
        except (KeyError, TypeError, ValueError):
            return row
        if not math.isfinite(playback_duration) or playback_duration <= 0:
            return row
        bounded_end = min(end_epoch, start_epoch + playback_duration)
        if bounded_end < end_epoch:
            row["end_epoch"] = bounded_end
            row["duration_seconds"] = max(0.0, bounded_end - start_epoch)
        return row

    def recording_rows(self, camera_id: str, limit: int = 1000, source: str = "main") -> list[dict]:
        """Return recent playable recordings from the local index only."""
        source = "main" if source == "main" else "live"
        with self._index_connection() as connection:
            rows = connection.execute(
                """
                SELECT path, name, size_bytes, modified_at, start_epoch, duration_seconds,
                       end_epoch, source, playable, health_error, validated,
                       stream_fingerprint, fingerprint_checked, playback_duration_seconds, location_id
                FROM recordings
                WHERE camera_id = ? AND source = ? AND playable = 1
                ORDER BY start_epoch DESC LIMIT ?
                """,
                (camera_id, source, max(1, int(limit))),
            ).fetchall()
        payloads = [dict(row) for row in reversed(rows)]
        for row in payloads:
            self._bound_recording_availability(row)
            if self.recording_time_uncertain(row["path"]):
                row["timing_uncertain"] = True
            row["start_at"] = datetime.fromtimestamp(
                float(row["start_epoch"]), timezone.utc
            ).isoformat()
        return payloads

    def recording_rows_between(
        self,
        camera_id: str,
        start_epoch: float,
        end_epoch: float,
        source: str = "main",
        *,
        discover_missing: bool = True,
        approximate_clips: list[dict] | None = None,
    ) -> list[dict]:
        """Return timed rows. Index-only timeline reads can collect standalone clips separately."""
        source = "main" if source == "main" else "live"

        def range_hint(connection: sqlite3.Connection) -> str:
            # ORDER BY start_epoch normally walks all earlier segments.
            # Probe the end-time index in the same snapshot instead of
            # assuming that the last segment is near the current clock.
            # Only the probe is capped: a long clip may overlap any window.
            if not connection.in_transaction:
                connection.execute("BEGIN")
            try:
                large_tail = connection.execute(
                    f"SELECT 1 FROM recordings INDEXED BY {RETENTION_TOTALS_INDEX} "
                    "WHERE camera_id = ? AND source = ? AND end_epoch > ? LIMIT 1 OFFSET 512",
                    (camera_id, source, start_epoch),
                ).fetchone()
            except sqlite3.OperationalError as error:
                if str(error) != f"no such index: {RETENTION_TOTALS_INDEX}":
                    raise
                return ""  # Older indexes still support the original query.
            return "" if large_tail else f"INDEXED BY {RETENTION_TOTALS_INDEX}"

        def indexed_rows() -> list[dict]:
            with self._index_connection() as connection:
                hint = range_hint(connection)
                # Preserve the start-time index's tie order on either plan.
                indexed = connection.execute(
                    f"""
                    SELECT path, name, size_bytes, modified_at, start_epoch, duration_seconds, end_epoch, source,
                           playable, health_error, stream_fingerprint, fingerprint_checked,
                           playback_duration_seconds, location_id
                    FROM recordings {hint}
                    WHERE camera_id = ? AND source = ? AND playable = 1 AND end_epoch > ? AND start_epoch < ?
                    ORDER BY start_epoch, end_epoch, rowid
                    """,
                    (camera_id, source, start_epoch, end_epoch),
                ).fetchall()
            if discover_missing:
                self._retry_clock_markers(row["path"] for row in indexed)
            rows = []
            for raw in indexed:
                row = self._bound_recording_availability(dict(raw))
                if float(row["end_epoch"]) <= start_epoch or float(row["start_epoch"]) >= end_epoch:
                    continue
                if self.recording_time_uncertain(row["path"]):
                    if (approximate_clips is not None and not discover_missing
                            and int(row["size_bytes"] or 0) > 1024
                            and not self.recording_time_uncertain(row["path"], allow_approximate=True)):
                        approximate_clips.append(row)
                    continue
                rows.append(row)
            return rows

        rows = indexed_rows()
        if not discover_missing:
            for row in rows:
                row["start_at"] = datetime.fromtimestamp(float(row["start_epoch"]), timezone.utc).isoformat()
            return rows

        # Only a confirmed absence on the expected volume drops the index row.
        # Unknown or unavailable storage is withheld from playback and kept.
        stale_paths = {
            str(row["path"])
            for row in rows
            if self._file_verdict(str(row["path"])) == "confirmed_absent"
        }
        withheld = {
            str(row["path"])
            for row in rows
            if self._file_verdict(str(row["path"])) != "present"
        }
        if stale_paths:
            self._delete_index_paths(list(stale_paths))
        rows = [row for row in rows if str(row["path"]) not in withheld]

        start_date = datetime.fromtimestamp(start_epoch).date() - timedelta(days=1)
        end_date = datetime.fromtimestamp(end_epoch).date() + timedelta(days=1)
        files: list[Path] = []
        current_date = start_date
        while current_date <= end_date:
            for camera_dir in self._recording_search_dirs(camera_id, source):
                day_dir = camera_dir / current_date.isoformat()
                files.extend(self._glob_mp4s(day_dir, "??/*.mp4"))
            current_date += timedelta(days=1)
        with self._index_connection() as connection:
            hint = range_hint(connection)
            indexed_paths = {
                str(row[0])
                for row in connection.execute(
                    f"""
                    SELECT path FROM recordings {hint}
                    WHERE camera_id = ? AND source = ? AND end_epoch > ? AND start_epoch < ?
                    """,
                    (camera_id, source, start_epoch, end_epoch),
                )
            }
        relevant_files = [
            path
            for path in files
            if (file_start := self.recording_start_epoch(path)) is not None
            and file_start < end_epoch
            and file_start + self.segment_seconds > start_epoch
        ]
        with self._lock:
            active_item = self.processes.get((camera_id, source))
            recorder_active = active_item is not None and active_item[0].poll() is None
        if recorder_active and relevant_files:
            now = datetime.now()
            current_hours = set(self._recording_hour_dirs(camera_id, source, now))
            active_tail = max(relevant_files, key=lambda path: self.recording_start_epoch(path) or 0.0)
            if active_tail.parent in current_hours:
                relevant_files.remove(active_tail)
        if any(str(path) not in indexed_paths for path in relevant_files):
            discovered = [
                row for row in self._recording_rows_for_files(camera_id, source, files)
                if row.get("start_epoch") is not None
                and row.get("end_epoch") is not None
                and float(row["end_epoch"]) > start_epoch
                and float(row["start_epoch"]) < end_epoch
            ]
            self._store_recording_rows(camera_id, source, discovered)
            self.queue_recording_validation(discovered)
            rows = indexed_rows()
        rows = [row for row in rows if not self.recording_time_uncertain(row["path"])]
        for row in rows:
            row["start_at"] = datetime.fromtimestamp(float(row["start_epoch"]), timezone.utc).isoformat()
        return rows

    def lease_recordings_for_playback(
        self,
        rows: list[dict],
        *,
        ttl_seconds: float = 90.0,
        require_all: bool = False,
    ) -> list[dict]:
        """Return only rows protected from retention for the requested TTL."""
        candidates: list[tuple[dict, str]] = []
        for row in rows:
            raw_path = str(row.get("path") or "")
            if not raw_path:
                continue
            resolved = Path(raw_path).resolve(strict=False)
            if self.media_storage is not None:
                if not self.media_storage.contains(resolved, "recordings"):
                    continue
            else:
                try:
                    resolved.relative_to(self.recordings_dir.resolve())
                except ValueError:
                    continue
            candidates.append((row, str(resolved)))
        if not candidates or (require_all and len(candidates) != len(rows)):
            return []
        with self._playback.changed:
            self._playback.discard_expired_locked()
            expires_at = time.monotonic() + max(10.0, float(ttl_seconds))
            extending = {p for _, p in candidates if self._playback_leases.get(p, 0.0) < expires_at}
            if extending:
                if require_all:
                    # Exports cannot use a partial range. Avoid leaving hours
                    # of reservations behind when one segment is busy.
                    handle = self._recording_locks.shared(extending)
                    if handle is None:
                        return []
                    acquired = extending
                else:
                    handle, acquired = self._recording_locks.shared_available(extending)
                if handle is not None:
                    self._playback.schedule_locked()
                    for path in acquired:
                        self._playback_leases[path] = expires_at
                        self._playback.handles[path] = handle
            return [row for row, path in candidates if self._playback_leases.get(path, 0.0) >= expires_at]

    def acquire_recording_for_playback(
        self, row: dict, *, ttl_seconds: float = 6 * 60 * 60,
    ) -> str | None:
        """Atomically fence retention and return a release token for one segment."""
        raw_path = str(row.get("path") or "")
        if not raw_path:
            return None
        resolved_path = Path(raw_path).resolve(strict=False)
        if self.media_storage is not None:
            if not self.media_storage.contains(resolved_path, "recordings"):
                return None
        else:
            try:
                resolved_path.relative_to(self.recordings_dir.resolve())
            except ValueError:
                return None
        resolved = str(resolved_path)
        with self._playback.changed:
            self._playback.discard_expired_locked()
            handle = self._recording_locks.shared([resolved])
            if handle is None:
                return None
            token = uuid.uuid4().hex
            self._playback.schedule_locked()
            self._playback.active[token] = (
                resolved, time.monotonic() + max(60.0, float(ttl_seconds)), handle,
            )
        return token

    def release_recording_playback(self, token: str) -> None:
        with self._playback.changed:
            entry = self._playback.active.pop(str(token), None)
            if entry is not None:
                entry[2].close()
                self._playback.changed.notify()

    def discard_missing_recording_rows(
        self,
        rows: list[dict],
        *,
        keep_unknown: bool = False,
    ) -> list[dict]:
        """Filter playback manifests without dropping index rows on flaky storage.

        Confirmed-missing files on a healthy root are removed from the index.
        Unknown stats and missing paths under an unavailable recording root are
        withheld from the manifest but left indexed so historical segments
        reappear when the volume returns. With ``keep_unknown`` they are
        returned instead, marked ``_storage_unavailable``, for a caller that
        must tell an unreadable row from one that has left the index.
        """
        existing: list[dict] = []
        stale_paths: list[str] = []
        for row in rows:
            path = str(row.get("path") or "")
            verdict = self._file_verdict(path) if path else "unknown"
            if verdict == "present":
                existing.append(row)
            elif verdict == "confirmed_absent":
                stale_paths.append(path)
            elif keep_unknown:
                existing.append({**row, "_storage_unavailable": "storage verdict unknown"})
        self._delete_index_paths(stale_paths)
        return existing

    def _protected_recording_paths(self) -> set[str]:
        return self._with_playback_leases(self._external_protected_recording_paths())

    def _protected_recording_subset(self, paths: set[str]) -> set[str] | None:
        provider = self._external_protected_recording_subset
        # A provider filtering in place must not narrow the playback lease check.
        protected = provider(paths.copy()) if provider is not None else None
        if protected is None:
            return None
        return self._with_playback_leases(protected) & paths

    def _with_playback_leases(self, references: set[str]) -> set[str]:
        # Providers may reuse their result. A playback lease belongs only to this read.
        protected = set(references)
        with self._playback.changed:
            self._playback.discard_expired_locked()
            protected.update(self._playback_leases)
            protected.update(path for path, _, _ in self._playback.active.values())
        return protected

    def _retired_generation_settled(self, stage: Path) -> bool:
        # A retired UUID is never reused. Its directory survives every
        # unacknowledged correction, including interrupted recovery.
        try:
            stage.lstat()
        except FileNotFoundError:
            # An empty mount point alone is not proof of completion.
            return self._file_verdict(stage / "owner") == "confirmed_absent"
        return False

    def _unsettled_recording_timings(self, rows: list[sqlite3.Row]) -> dict[str, str]:
        """Map each vetoed path to the path or generation to defer next pass."""
        roots = tuple(root.absolute() for root in self.recording_roots)
        with self._lock:
            writers = {getattr(item[2], "stage", None): item[2] for item in self.processes.values()}
        limits: dict[Path, int] = {}
        selected: dict[str, tuple[float, float]] = {}
        blocked: dict[str, str] = {}
        for row in rows:
            raw = str(row["path"])
            path = Path(raw)
            if not GENERATED_STEM.fullmatch(path.stem):
                continue
            # A changed range, pending final probe, or invalid path says
            # nothing about the eligibility of other cuts in its generation.
            blocked[raw] = raw
            if (".." in path.parts or len(path.parents) < 6 or path.parents[4] not in roots
                    or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", path.parents[1].name)
                    or not re.fullmatch(r"[0-9]{2}", path.parent.name)):
                continue
            _, generation, sequence = path.stem.rsplit("-", 2)
            stage = path.parents[2] / (".survng-" + generation)
            if stage not in limits:
                writer = writers.get(stage)
                limits[stage] = 0
                if writer is not None:
                    limits[stage] = writer.settled_sequence_limit()
                else:
                    # Check once per generation per page outside any lock or
                    # database snapshot. Unknown storage stays protected.
                    try:
                        if self._retired_generation_settled(stage):
                            limits[stage] = 10**10
                    except OSError:
                        self._log_index_exception("retention-generation", "Could not verify recording generation")
            if limits[stage] == 0:
                blocked[raw] = generation
            elif int(sequence) < limits[stage]:
                selected[raw] = (row["start_epoch"], row["end_epoch"])
        if selected:
            # Take a fresh snapshot *after* checking ownership. A correction
            # can commit and release the generation during selection. A final
            # probe can also change duration after the journal is released.
            placeholders = ",".join("?" for _ in selected)
            try:
                with self._index_connection() as connection:
                    current = connection.execute(
                        f"""SELECT path, start_epoch, end_epoch FROM recordings
                            WHERE path IN ({placeholders}) AND NOT EXISTS (
                                SELECT 1 FROM recording_index_metadata
                                WHERE key = 'final-index:' || recordings.path
                            )""", tuple(selected),
                    ).fetchall()
            except sqlite3.Error:
                self._log_index_exception("retention-timing", "Could not confirm recording timing")
            else:
                for row in current:
                    if selected.get(row["path"]) == (row["start_epoch"], row["end_epoch"]):
                        blocked.pop(row["path"], None)
        return blocked

    def _delete_recording_for_retention(self, path: Path) -> bool:
        """Fence direct deletions just as the retention service fences batches."""
        resolved = path.resolve(strict=False)
        with self._playback.changed:
            self._playback.discard_expired_locked()
        handle = self._recording_locks.exclusive([str(resolved)])
        if handle is None:
            return False
        with handle:
            return self._delete_fenced_recording(resolved)

    def _delete_fenced_recording(self, path: Path) -> bool:
        """The caller holds the exclusive recording lease through finalization."""
        resolved = str(path)
        with self._playback.changed:
            self._playback.discard_expired_locked()
            if resolved in self._playback_leases or any(
                owner == resolved for owner, _, _ in self._playback.active.values()
            ):
                return False
        self._volume_gate().unlink(path)
        return True

    def recording_availability_between(
        self,
        camera_id: str,
        start_epoch: float,
        end_epoch: float,
        source: str = "main",
        *,
        discover_missing: bool = True,
    ) -> dict:
        source = "main" if source == "main" else "live"
        clips: list[dict] = []
        rows = [
            {"start_epoch": row["start_epoch"], "end_epoch": row["end_epoch"]}
            for row in self.recording_rows_between(
                camera_id,
                start_epoch,
                end_epoch,
                source,
                discover_missing=discover_missing,
                approximate_clips=clips,
            )
            if int(row.get("size_bytes") or 0) > 1024
        ]
        return {
            "approximate_clips": [
                {"source": source, "name": clip["name"], "start_epoch": clip["start_epoch"], "end_epoch": clip["end_epoch"]}
                for clip in clips
            ],
            "ranges": self._merge_availability_rows(
                rows,
                start_epoch,
                end_epoch,
                gap_tolerance=min(5.0, max(0.25, self.segment_seconds / 2)),
            ),
            "segment_count": len(rows),
        }

    def recording_ranges_for_windows(
        self, camera_id: str, start_epoch: float, end_epoch: float, windows: list[tuple[float, float]],
    ) -> list[tuple[float, float]]:
        """Return coverage for sparse windows, merging gaps separately per stream.

        A gap across a requested moment can be bridged by recordings on
        either side. Include those neighbors, but clip and merge against the
        original batch bounds, just as recording_availability_between does.
        """
        if not windows:
            return []
        gap = min(5.0, max(0.25, self.segment_seconds / 2))
        expanded: list[tuple[float, float]] = []
        for start, end in sorted(windows):
            if not start < end:
                # A zero-length legacy chunk can count as fully covered by
                # any earlier interval. Keep the full batch in that case.
                expanded = [(start_epoch, end_epoch)]
                break
            low, high = max(start_epoch, start - gap), min(end_epoch, end + gap)
            if expanded and low <= expanded[-1][1]:
                expanded[-1] = expanded[-1][0], max(expanded[-1][1], high)
            else:
                expanded.append((low, high))

        # For disjoint windows only the last one starting by a recording's
        # end can prove an overlap. Find matching rowids on a covering index
        # before reading playback bounds, even for very long recordings.
        query = """
            SELECT name, start_epoch, end_epoch, playback_duration_seconds, size_bytes
            FROM recordings NOT INDEXED
            WHERE playable = 1 AND rowid IN (
                SELECT r.rowid FROM recordings AS r
                WHERE r.camera_id = ? AND r.source = ?
                  AND r.end_epoch >= ? AND r.start_epoch <= ?
                  AND (SELECT high FROM requested_windows WHERE low <= r.end_epoch
                       ORDER BY low DESC LIMIT 1) >= r.start_epoch
            )
            ORDER BY start_epoch, end_epoch, rowid
        """

        def available(rows: sqlite3.Cursor) -> Iterable[dict]:
            for raw in rows:
                if self.recording_time_uncertain(raw["name"]):
                    continue
                row = self._bound_recording_availability(dict(raw))
                # Match recording_rows_between's overlap and UTC checks
                # before filtering by size. Bad timing must fail the read.
                if float(row["end_epoch"]) > start_epoch and float(row["start_epoch"]) < end_epoch:
                    datetime.fromtimestamp(float(row["start_epoch"]), timezone.utc)
                    if int(row["size_bytes"] or 0) > 1024:
                        yield row

        ranges = []
        with self._index_connection() as connection:
            connection.execute("BEGIN")
            connection.execute(
                "CREATE TEMP TABLE requested_windows (low REAL PRIMARY KEY, high REAL NOT NULL) WITHOUT ROWID"
            )
            connection.executemany("INSERT INTO requested_windows VALUES (?, ?)", expanded)
            for source in ("main", "live"):
                rows = connection.execute(query, (camera_id, source, expanded[0][0], expanded[-1][1]))
                for item in self._merge_availability_rows(available(rows), start_epoch, end_epoch, gap):
                    ranges.append((item["start_epoch"], item["end_epoch"]))
        return ranges

    def recording_grid_availability_between(
        self,
        camera_ids: list[str],
        start_epoch: float,
        end_epoch: float,
    ) -> dict[str, dict[str, dict]]:
        """Read compact Main/Sub availability for multiple cameras in one index query."""
        unique_camera_ids = list(dict.fromkeys(str(camera_id) for camera_id in camera_ids if camera_id))
        result = {
            camera_id: {
                source: {"ranges": [], "segment_count": 0}
                for source in ("main", "live")
            }
            for camera_id in unique_camera_ids
        }
        if not unique_camera_ids:
            return result
        placeholders = ",".join("?" for _ in unique_camera_ids)
        # SQLite normally prefers the start-time index to satisfy ORDER BY,
        # reading weeks of segments for every near-live update. Seek on end
        # instead and sort the matches. Keep both overlap predicates intact
        # so even unusually long segments spanning the window are included.
        recent = start_epoch >= time.time() - GRID_RECENT_SECONDS
        hint = f"INDEXED BY {RETENTION_TOTALS_INDEX}" if recent else ""
        query = """
            SELECT name, camera_id, source, start_epoch, end_epoch,
                   duration_seconds, playback_duration_seconds
            FROM recordings {hint}
            WHERE camera_id IN ({placeholders})
                AND source IN ('main', 'live')
                AND playable = 1
                AND size_bytes > 1024
                AND end_epoch > ?
                AND start_epoch < ?
            ORDER BY camera_id, source, start_epoch
        """
        params = (*unique_camera_ids, start_epoch, end_epoch)
        with self._index_connection() as connection:
            try:
                indexed = connection.execute(query.format(hint=hint, placeholders=placeholders), params).fetchall()
            except sqlite3.OperationalError as error:
                if not hint or "no such index" not in str(error):
                    raise
                # Older indexes can still serve the same query without a hint.
                LOGGER.debug("Recording grid falling back to the legacy index: %s", error)
                indexed = connection.execute(query.format(hint="", placeholders=placeholders), params).fetchall()

        # The query already groups each stream chronologically. Feed the
        # merger directly without retaining a second copy of the full grid.
        def available(rows: Iterable[sqlite3.Row]) -> Iterable[sqlite3.Row | dict]:
            for row in rows:
                if self.recording_time_uncertain(row["name"]):
                    continue
                if row["playback_duration_seconds"] is None:
                    yield row
                else:
                    yield self._bound_recording_availability(dict(row))

        gap = min(5.0, max(0.25, self.segment_seconds / 2))
        for (camera_id, source), rows in groupby(indexed, itemgetter("camera_id", "source")):
            ranges = self._merge_availability_rows(available(rows), start_epoch, end_epoch, gap)
            result[camera_id][source] = {
                "ranges": ranges,
                "segment_count": sum(item["segment_count"] for item in ranges),
            }
        return result

    def _log_index_exception(self, key: str, message: str, *args: object) -> None:
        now = time.monotonic()
        last = getattr(self, "_index_error_log_at", {}).get(key, -math.inf)
        if now - last < 60.0:
            LOGGER.debug(message, *args, exc_info=True)
            return
        log_at = getattr(self, "_index_error_log_at", None)
        if isinstance(log_at, dict):
            log_at[key] = now
        LOGGER.exception(message, *args)

    @staticmethod
    def _glob_mp4s(directory: Path, pattern: str) -> list[Path]:
        try:
            return list(directory.glob(pattern))
        except OSError:
            return []

    @staticmethod
    def _glob_mp4s_with_status(directory: Path, pattern: str) -> tuple[list[Path], bool]:
        """Return matching files and whether the directory could be enumerated."""
        try:
            return list(directory.glob(pattern)), True
        except OSError:
            return [], False

    def _recording_hour_dirs(
        self,
        camera_id: str,
        source: str,
        when: datetime,
    ) -> list[Path]:
        relative = Path(when.strftime("%Y-%m-%d")) / when.strftime("%H")
        return [
            search_dir / relative
            for search_dir in self._recording_search_dirs(camera_id, source)
        ]

    def _recent_hour_recording_files(
        self,
        camera_id: str,
        source: str,
        *,
        after_epoch: float | None = None,
        hours_back: tuple[int, ...] = (1, 0),
    ) -> list[Path]:
        now = datetime.now()
        files: list[Path] = []
        seen: set[Path] = set()
        for offset in hours_back:
            for hour_dir in self._recording_hour_dirs(
                camera_id,
                source,
                now - timedelta(hours=offset),
            ):
                for path in self._glob_mp4s(hour_dir, "*.mp4"):
                    if path in seen:
                        continue
                    if after_epoch is not None and (
                        self.recording_start_epoch(path) or 0.0
                    ) < after_epoch:
                        continue
                    seen.add(path)
                    files.append(path)
        return files

    def _queue_final_index(self, key: RecorderKey, item: ProcessItem) -> None:
        # Disabled cameras drop out of _wanted_keys immediately. The indexer
        # still owes them a final pass, independent of policy and reader demand.
        with self._lock:
            self._final_index_pending[item[2]] = (key, time.time(), item)
        if self._index_stop.is_set():
            return  # stop_all drains the outstanding tails
        if self._index_thread is not None and self._index_thread.is_alive():
            self._index_wake.set()
        else:
            self._drain_final_index()

    def _drain_final_index(self) -> None:
        with self._lock:
            pending = dict(self._final_index_pending)
        batches = []
        drained = []
        for keeper, request in pending.items():
            key, stopped_at, (process, _, _) = request
            # Never probe a writer that has not exited. At shutdown checkpoint
            # its published names for the next startup after stale cleanup.
            if process.poll() is None or keeper.is_alive():
                if not self._index_stop.is_set():
                    continue
            published = getattr(keeper, "published_paths", None)
            if isinstance(published, deque):
                # One bounded list per generation survives clock jumps,
                # catch-up, hour boundaries and an immediate new writer.
                files = list(published)
            else:
                # Direct-to-disk writers have no journal.
                files = self._recent_hour_recording_files(
                    *key, after_epoch=stopped_at - max(30.0, 3 * self.segment_seconds),
                )
                files.sort(key=lambda path: self.recording_start_epoch(path) or 0)
            batches.append((*key, files))
            drained.append(keeper)
        if batches:
            self._checkpoint_closed_recordings(batches)
            with self._lock:
                for keeper in drained:
                    if self._final_index_pending.get(keeper) is pending[keeper]:
                        del self._final_index_pending[keeper]
        # Production probes run on the maintenance worker. Standalone
        # recorders without a worker can still finalize on a normal stop.
        worker = self._index_maintenance_thread
        if not self._index_stop.is_set() and (worker is None or not worker.is_alive()):
            self._resume_final_index(recover=False)

    def _queue_closed_recordings(self, camera_id: str, source: str, paths: list[Path]) -> None:
        """Accept the final files of a recovered generation, even when disabled."""
        self._checkpoint_closed_recordings([(camera_id, source, paths)])

    def _checkpoint_closed_recordings(self, batches: list[tuple[str, str, list[Path]]]) -> None:
        # One local transaction for all shutdown tails. No per-file media
        # reads or probes. Repeat requests for the same path coalesce.
        values = []
        for camera_id, source, files in batches:
            for i, path in enumerate(files):
                # Recheck the last two cuts even if discovery raced close.
                values.append((
                    "final-index:" + str(path), json.dumps([camera_id, source, str(path)]),
                    i >= len(files) - 2, str(path),
                ))
        if values:
            with self._index_connection() as connection:
                connection.executemany(
                    """INSERT OR IGNORE INTO recording_index_metadata(key, value)
                       SELECT ?, ? WHERE ? OR NOT EXISTS (SELECT 1 FROM recordings WHERE path = ?)""",
                    values,
                )

    def _resume_final_index(self, limit: int = 20, *, recover: bool = True) -> None:
        # Only maintenance retries abandoned generations' timing writes.
        # Rotate stream keys so a bad volume cannot monopolize the worker.
        if recover and not self._index_stop.is_set():
            with self._lock:
                stream = next(iter(self._recovery_pending), None)
            if stream is not None:
                self._recover_recording_segments(*stream)
        # Always commit validated data before acknowledging its work item.
        # Replay after a crash is idempotent by recording path. Rotate deferred
        # items behind other disks so an outage cannot starve healthy readers.
        with self._index_connection() as connection:
            pending = connection.execute(
                """SELECT rowid, key, value FROM recording_index_metadata
                   WHERE key GLOB 'final-index:*' ORDER BY rowid LIMIT ?""", (limit,),
            ).fetchall()
        deadline = time.monotonic() + 2.0
        for job, key, value in pending:
            if self._index_stop.is_set() or time.monotonic() >= deadline:
                break
            try:
                camera_id, source, path = json.loads(value)
                complete = self._index_closed_recording(camera_id, source, Path(path), job)
            except Exception:
                self._log_index_exception("final-index", "Final recording index refresh failed")
                complete = False
            if not complete and self._index_stop.is_set():
                # No retry rotation on shutdown. Leave the job intact.
                break
            with self._index_connection() as connection:
                # A playback suspension may have renewed this job after the
                # probe committed. Acknowledge only the work we picked up.
                if complete:
                    connection.execute("DELETE FROM recording_index_metadata WHERE key=? AND rowid=?", (key, job))
                else:
                    connection.execute(
                        """UPDATE recording_index_metadata
                           SET rowid=(SELECT max(rowid)+1 FROM recording_index_metadata)
                           WHERE key=? AND rowid=?""", (key, job),
                    )

    def _validate_queued_path(self, path: Path) -> bool:
        # Claim before the first media read. A repeated suspension may leave
        # every indexed field identical and still revoke this probe.
        with self._closed_cut_writes:
            if path in self._closed_cut_validations:
                return False
            self._closed_cut_validations[path] = True
        try:
            with self._index_connection() as connection:
                indexed = connection.execute(
                    f"SELECT {','.join(_VALIDATION_COLUMNS)} FROM recordings "
                    f"WHERE path=? AND validated=0 AND {_NO_FINAL_JOB}", (str(path),),
                ).fetchone()
            if indexed is None:
                return False
            verdict = self._file_verdict(path)
            if verdict == "confirmed_absent":
                if self._file_verdict(path) != "confirmed_absent":
                    return False
                with self._closed_cut_writes:
                    if not self._closed_cut_validations.get(path) or self._index_stop.is_set():
                        return False
                    with self._index_connection() as connection:
                        connection.execute(
                            f"DELETE FROM recordings WHERE {_VALIDATION_MATCH} AND {_NO_FINAL_JOB}",
                            tuple(indexed),
                        )
                return False
            if verdict != "present":
                return False
            if GENERATED_STEM.fullmatch(path.stem):
                if not self._recording_file_is_stable(path):
                    return False
                return self._validate_generated_cut(indexed["camera_id"], indexed["source"], path, indexed["rowid"])
            return self._validate_legacy_cut(path, indexed)
        finally:
            with self._closed_cut_writes:
                del self._closed_cut_validations[path]

    def _validate_generated_cut(self, camera_id: str, source: str, path: Path, rowid: int) -> bool:
        # A stalled cut can pass the age and stable-mtime tests.
        # Ordinary validation lacks the final job's proof of closure.
        with self._lock:
            item = self.processes.get((camera_id, source))
            published = getattr(item[2], "published_paths", None) if item else None
            if isinstance(published, deque) and list(published)[-1:] == [path] and item[0].poll() is None:
                closed = getattr(item[2], "closed_starts", None)
                if not isinstance(closed, deque) or not any(name == path for name, _ in list(closed)):
                    return False
        return self._index_closed_recording(camera_id, source, path, validation_rowid=rowid)

    def _validate_legacy_cut(self, path: Path, indexed: sqlite3.Row) -> bool:
        try:
            before = path.stat()
        except OSError:
            return False
        if not self._recording_file_is_stable(path):
            return False
        duration, error = self._probe_recording(path)
        if error.startswith("probe failed: temporary") or self._index_stop.is_set():
            return False
        fingerprint, playback = "", None
        if duration is None:
            error = error or "recording validation failed"
        else:
            fingerprint, playback = mp4_playback_metadata(path, fresh=True)
            if playback is not None and (not math.isfinite(playback) or playback <= 0):
                playback = None
        if self._file_verdict(path) != "present":
            return False
        try:
            after = path.stat()
        except OSError:
            return False
        if (not os.path.samestat(before, after)
                or (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
            return False
        # The file may have finished growing before this attempt. Adopt its
        # stable identity, validation and playback metadata in a single write.
        with self._closed_cut_writes:
            if not self._closed_cut_validations.get(path) or self._index_stop.is_set():
                return False
            with self._index_connection() as connection:
                return bool(connection.execute(
                    f"""UPDATE recordings SET size_bytes=?, modified_at=?,
                        duration_seconds=coalesce(?,duration_seconds), end_epoch=coalesce(start_epoch+?,end_epoch),
                        playable=?, health_error=?, validated=1, stream_fingerprint=?,
                        fingerprint_checked=?, playback_duration_seconds=?
                        WHERE {_VALIDATION_MATCH} AND {_NO_FINAL_JOB}""",
                    (after.st_size, after.st_mtime, duration, duration, not error, error,
                     fingerprint, duration is not None, playback, *indexed),
                ).rowcount)

    def _index_closed_recording(
        self, camera_id: str, source: str, path: Path, final_job: int | None = None, *, validation_rowid: int | None = None,
    ) -> bool:
        verdict = self._file_verdict(path)
        if verdict != "present":
            if validation_rowid is not None:
                # This queued check already saw the file. Retry conflicting
                # observations through its guarded double-absence check.
                return False
            if verdict == "confirmed_absent":
                with self._lock:
                    self._missing_closed_headers.pop(path, None)
            return verdict == "confirmed_absent"
        before = path.stat()
        rows = self._recording_rows_for_files(camera_id, source, [path], writer_closed=True)
        if not rows:
            return False
        origin = first_cut_epoch(path)
        later = origin is None and GENERATED_STEM.fullmatch(path.stem) is not None
        previous = None
        prior_legacy = None
        if final_job is not None:
            # Discovery can make a provisional row before trailer completion.
            # Allow that identity to be superseded, but never an intervening
            # replacement or delete while reading packet data.
            fields = "rowid,size_bytes,modified_at" if origin is not None or later else ",".join(_VALIDATION_COLUMNS)
            with self._index_connection() as connection:
                prior = connection.execute(
                    f"SELECT {fields} FROM recordings WHERE path=?", (str(path),),
                ).fetchone()
            previous = tuple(prior or ())
            if origin is None and not later:
                prior_legacy = prior
        timing: dict[str, float] = {}
        limit = max(60.0, 3 * self.segment_seconds)
        retried_header = False
        fingerprint, video_seconds = mp4_playback_metadata(path, fresh=True)
        if origin is not None or later:
            if video_seconds is None or not 0 < video_seconds <= limit:
                # A rotating backlog larger than the retry cache must not
                # evict every first attempt before its second turn. If all
                # slots are occupied, retry the header in this same probe,
                # inside the same file identity and job fences.
                with self._lock:
                    retried_header = (
                        len(self._missing_closed_headers) >= _CLOSED_HEADER_RETRIES
                        and path not in self._missing_closed_headers
                    )
                if retried_header:
                    fingerprint, video_seconds = mp4_playback_metadata(path, fresh=True)
        overrun = later and video_seconds is not None and video_seconds > self.segment_seconds + 0.1
        if origin is not None:
            duration, error = self._probe_recording(path, first_video=timing)
        elif overrun:
            duration, error = self._probe_recording(path, first_video=timing, ordered=True)
        else:
            duration, error = self._probe_recording(path)
        if error.startswith("probe failed: temporary") or self._index_stop.is_set():
            return False
        after = path.stat()
        if (
            self._file_verdict(path) != "present"
            or not os.path.samestat(before, after)
            or (origin is None and not later and before.st_ctime_ns != after.st_ctime_ns)
            or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)
            or (rows[0]["size_bytes"], rows[0]["modified_at"]) != (after.st_size, after.st_mtime)
        ):
            return False
        missing = (
            not error and (origin is not None or (duration or 0) > self.segment_seconds + 0.1)
            and (video_seconds is None or not 0 < video_seconds <= limit)
        )
        if origin is not None or later:
            # Header reads can fail without raising. Give an unchanged file
            # another fresh probe before retiring it as unplayable. Actual
            # storage outages and subprocess timeouts are retried above.
            identity = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
            with self._lock:
                last = self._missing_closed_headers.pop(path, None)
                if missing and last != identity and not retried_header:
                    # If the last slot filled during I/O, rotate this job
                    # once. Its next attempt can retry inline if needed.
                    if len(self._missing_closed_headers) < _CLOSED_HEADER_RETRIES:
                        self._missing_closed_headers[path] = identity
                    return False
            if missing and origin is not None:
                error = "first video duration unavailable"
        # Keep an unplayable row for an empty/header-only MP4. Otherwise
        # ordinary on-demand discovery would recreate it as playable.
        row = rows[0]
        if later and not error and duration is not None:
            # The journal proves closure, not coverage. Extend only when
            # the video header agrees with every consecutive packet. Neither
            # the next filename nor a long audio track can supply the tail.
            verified = video_seconds == timing.get("decode") and timing.get("lead") == 0
            duration = min(duration, self.segment_seconds)
            if missing or (overrun and not verified):
                # A usable keyframe can validate an existing conservative
                # span but cannot prove an extension. Commit the verdict
                # through the normal guarded write, including for historical
                # repair, so a provisional row does not monopolize the queue.
                with self._index_connection() as connection:
                    current = connection.execute(
                        """SELECT playable, validated, duration_seconds, stream_fingerprint, size_bytes, modified_at
                           FROM recordings WHERE path=?""", (str(path),),
                    ).fetchone()
                if current is None:
                    if previous or validation_rowid is not None or self._index_stop.is_set():
                        return False
                    # A tail checkpoint may still owe an ordinary discovery.
                    return bool(self._store_recording_rows(
                        camera_id, source, rows, final_job=final_job, previous=previous,
                    ))
                video_seconds = None
                overrun = False
                if not current["playable"]:
                    error = "closed video coverage unavailable"
                elif (current["validated"] and current["size_bytes"] == row["size_bytes"]
                      and current["modified_at"] == row["modified_at"]):
                    # A failed replay must not erase a prior measurement
                    # or transfer that measurement to a replacement file.
                    duration = current["duration_seconds"]
                    fingerprint = current["stream_fingerprint"]
                    overrun = duration > self.segment_seconds + 0.1
                else:
                    duration = min(duration, current["duration_seconds"])
        row.update(
            playable=not error and duration is not None, validated=True, health_error=error,
            stream_fingerprint=fingerprint, fingerprint_checked=True,
        )
        first_video = False
        if not error and duration is not None:
            if video_seconds is not None and 0 < video_seconds <= limit:
                if origin is not None and "lead" in timing:
                    # The generated name marks the file origin. The first
                    # keyframe can follow audio, and the container duration
                    # can include an audio tail. Never fill to the next name.
                    row["start_epoch"] = origin + timing["lead"]
                    # Both spans are integer ticks divided by the track scale.
                    # Even a sub-microsecond difference can be a missing tick.
                    if video_seconds == timing.get("decode") and timing["presentation"] <= limit:
                        video_seconds = timing["presentation"]
                    first_video = True
                if later or first_video or final_job is not None:
                    row["playback_duration_seconds"] = video_seconds
                duration = video_seconds
            row.update(duration_seconds=duration, end_epoch=row["start_epoch"] + duration)
        if origin is None and not later and final_job is None:
            self._store_recording_rows(camera_id, source, rows)
            return True
        if (prior_legacy is not None and row.get("playback_duration_seconds") is None
                and prior_legacy["playback_duration_seconds"] is not None
                and (prior_legacy["size_bytes"], prior_legacy["modified_at"]) == (after.st_size, after.st_mtime)):
            # An inconclusive header must not separate the playback span
            # from the fingerprint obtained in the same successful read.
            row.update(stream_fingerprint=prior_legacy["stream_fingerprint"],
                       fingerprint_checked=prior_legacy["fingerprint_checked"],
                       playback_duration_seconds=prior_legacy["playback_duration_seconds"])
        # Serialize commit and publication with playback suspension. No
        # media probes or recorder lock while waiting for a database writer.
        with self._closed_cut_writes:
            if self._index_stop.is_set():
                return False
            if validation_rowid is None:
                if not self._store_recording_rows(
                    camera_id, source, rows, closed_timing=first_video, final_job=final_job, previous=previous,
                ):
                    return False
            elif not self._closed_cut_validations.get(path) or not self._update_generated_validation(
                camera_id, source, row, validation_rowid,
            ):
                return False
            if origin is not None:
                self._cache_closed_cut(path, row["start_epoch"], row["duration_seconds"] if first_video else 0.0)
            elif later:
                # Ordinary playable cuts retain the legacy fragment lookup.
                span = row["duration_seconds"] if overrun else None
                self._cache_closed_cut(path, row["start_epoch"], span if row["playable"] else 0.0)
        return True

    def _update_generated_validation(
        self, camera_id: str, source: str, row: dict, validation_rowid: int,
    ) -> bool:
        # Unlike the final-index job, ordinary validation never owns an
        # insert. A concurrent delete, replacement or final probe wins.
        duration = row["duration_seconds"] if row["playable"] else None
        # A later filename is provisional. Preserve any CSV start that
        # committed while the video was being probed. Without a video clock
        # never grow a shorter CSV duration committed during the probe.
        start = row["start_epoch"] if duration and first_cut_epoch(Path(row["path"])) is not None else None
        span = "min(?,duration_seconds)" if duration and row.get("playback_duration_seconds") is None else "?"
        with self._index_connection() as connection:
            return bool(connection.execute(
                f"""UPDATE recordings SET
                       start_epoch=coalesce(?,start_epoch),
                       duration_seconds=coalesce({span},duration_seconds),
                       end_epoch=coalesce(coalesce(?,start_epoch) + {span},end_epoch),
                       playback_duration_seconds=coalesce(?,playback_duration_seconds),
                       playable=?, validated=1, health_error=?,
                       stream_fingerprint=coalesce(nullif(?,''),stream_fingerprint), fingerprint_checked=1
                   WHERE rowid=? AND path=? AND camera_id=? AND source=?
                     AND size_bytes=? AND modified_at=? AND validated=0
                     AND NOT EXISTS (SELECT 1 FROM recording_index_metadata WHERE key='final-index:' || recordings.path)
                """, (
                    start, duration, start, duration,
                    row.get("playback_duration_seconds"), row["playable"], row["health_error"], row["stream_fingerprint"],
                    validation_rowid, row["path"], camera_id, source, row["size_bytes"], row["modified_at"],
                ),
            ).rowcount)

    def _cache_closed_cut(self, path: Path, start: float, duration: float | None) -> None:
        # Zero suppresses playback and the gap bridge. None releases a
        # suspension when the ordinary fragment clock is again appropriate.
        with self._lock:
            for key, item in self.processes.items():
                published = getattr(item[2], "published_paths", None)
                recent = list(published)[-2:] if isinstance(published, deque) else []
                if path not in recent:
                    continue
                if path.name.endswith("-000000000.mp4"):
                    self._first_cut_results[key] = (path, start, duration or 0.0)
                    return
                results = self._later_cut_results.setdefault(key, {})
                for stale in results.keys() - set(recent):
                    del results[stale]
                if duration is None:
                    results.pop(path, None)
                else:
                    # The published name predates the CSV start correction.
                    # Match by path even if a successor has also closed.
                    closed = getattr(item[2], "closed_starts", None)
                    if duration and isinstance(closed, deque):
                        for name, corrected in list(closed):
                            if path == name:
                                start = corrected
                    results[path] = (path, start, duration)
                return

    def _closed_cut_result_locked(self, key: RecorderKey, path: Path) -> tuple[Path, float, float] | None:
        # The MP4 can be valid even when the initial packet burst left
        # the wall-clock origin unknowable. A duration probe cannot recover
        # that clock. Use the same zero-coverage result for open and previous
        # reads, without treating the file as corrupt or deleting it.
        if self.recording_time_uncertain(path):
            return path, 0.0, 0.0
        first = self._first_cut_results.get(key)
        if first and first[0] == path:
            return first
        return self._later_cut_results.get(key, {}).get(path)

    def _current_fragment_locked(self, key: RecorderKey, path: Path, generation: int) -> bool:
        if key not in self._fragmented_keys or self._recorder_generation.get(key, 0) != generation:
            return False
        item = self.processes.get(key)
        if item is None:
            return False
        # Rollover within one generation also retires old cached verdicts.
        published = getattr(item[2], "published_paths", None)
        return not isinstance(published, deque) or path in list(published)[-2:]

    def refresh_recording_edge(
        self,
        camera_id: str,
        source: str,
        after_epoch: float,
    ) -> int:
        """Index completed segments near a live playback edge without probing them."""
        source = "main" if source == "main" else "live"
        cutoff = after_epoch - max(5.0, self.segment_seconds * 2)
        files = self._recent_hour_recording_files(
            camera_id,
            source,
            after_epoch=cutoff,
        )
        rows = self._recording_rows_for_files(camera_id, source, files)
        self._store_recording_rows(camera_id, source, rows)
        return len(rows)

    @staticmethod
    def _merge_availability_rows(
        rows: Iterable[dict | sqlite3.Row],
        start_epoch: float,
        end_epoch: float,
        gap_tolerance: float = 0.25,
    ) -> list[dict]:
        ranges: list[dict] = []
        for row in rows:
            try:
                row_start = max(start_epoch, float(row["start_epoch"]))
                row_end = min(end_epoch, float(row["end_epoch"]))
            except (KeyError, TypeError, ValueError):
                continue
            if row_end <= row_start:
                continue
            if ranges and row_start <= float(ranges[-1]["end_epoch"]) + gap_tolerance:
                current = ranges[-1]
                current["end_epoch"] = max(float(current["end_epoch"]), row_end)
                current["duration_seconds"] = float(current["end_epoch"]) - float(current["start_epoch"])
                current["segment_count"] = int(current["segment_count"]) + 1
                continue
            ranges.append({
                "start_epoch": row_start,
                "end_epoch": row_end,
                "duration_seconds": row_end - row_start,
                "segment_count": 1,
            })
        return ranges

    def _recording_rows_for_files(
        self, camera_id: str, source: str, files: list[Path], *, writer_closed: bool = False,
    ) -> list[dict]:
        files = list({path for path in files if path.is_file()})
        def file_order(path: Path) -> float:
            start_epoch = self.recording_start_epoch(path)
            if start_epoch is not None:
                return start_epoch
            try:
                return path.stat().st_mtime
            except OSError:
                return float("inf")

        files.sort(key=file_order)
        all_files = files
        with self._lock:
            item = self.processes.get((camera_id, source))
            recorder_active = item is not None and item[0].poll() is None
        if not writer_closed and recorder_active and files and self._recording_file_may_be_active(files[-1]):
            files = files[:-1]
        rows: list[dict] = []
        locations_by_directory: dict[Path, str] = {}
        checked_clocks: set[str] = set()
        unavailable_clocks: set[str] = set()

        def location_id(file_path: Path) -> str:
            if self.media_storage is None:
                return "default"
            if file_path.is_symlink():
                return self.media_storage.location_id_for(file_path, "recordings") or "default"
            directory = file_path.parent
            if directory not in locations_by_directory:
                locations_by_directory[directory] = (
                    self.media_storage.location_id_for(file_path, "recordings") or "default"
                )
            return locations_by_directory[directory]

        for index, file_path in enumerate(files):
            # Discovery also covers a completely new index and recordings
            # copied to a new mount. Read at most one marker per generation.
            match = GENERATED_SUFFIX.search(file_path.name)
            if match and match[1] not in checked_clocks and len(file_path.parents) >= 3:
                generation = match[1]
                checked_clocks.add(generation)
                try:
                    self._load_clock_fault(file_path.parents[2], generation)
                except OSError:
                    self._log_index_exception("clock-fault", "Cannot verify recording clock marker")
                    unavailable_clocks.add(generation)
            if match and match[1] in unavailable_clocks:
                continue
            try:
                stat = file_path.stat()
            except OSError:
                continue
            start_epoch = self.recording_start_epoch(file_path)
            if start_epoch is None:
                continue
            next_start_epoch = self.recording_start_epoch(all_files[index + 1]) if index + 1 < len(all_files) else None
            duration_seconds = self.segment_seconds
            if start_epoch is not None and next_start_epoch is not None:
                duration_seconds = max(1.0, min(self.segment_seconds, next_start_epoch - start_epoch))
            rows.append(
                {
                    "path": str(file_path),
                    "name": file_path.name,
                    "size_bytes": stat.st_size,
                    "modified_at": stat.st_mtime,
                    "start_epoch": start_epoch,
                    "start_at": (
                        datetime.fromtimestamp(start_epoch, timezone.utc).isoformat()
                        if start_epoch is not None
                        else ""
                    ),
                    "duration_seconds": duration_seconds,
                    "end_epoch": start_epoch + duration_seconds,
                    "source": source,
                    "location_id": location_id(file_path),
                }
            )
        return rows

    def _recording_file_may_be_active(self, path: Path, now_epoch: float | None = None) -> bool:
        now_epoch = time.time() if now_epoch is None else now_epoch
        start_epoch = self.recording_start_epoch(path)
        if start_epoch is not None:
            return now_epoch < start_epoch + self.segment_seconds + RECORDING_FINALIZE_GRACE_SECONDS
        try:
            return now_epoch - path.stat().st_mtime < self.segment_seconds + RECORDING_FINALIZE_GRACE_SECONDS
        except OSError:
            return False

    def _recording_file_is_stable(self, path: Path, now_epoch: float | None = None) -> bool:
        """Return whether FFmpeg has had enough time to finalize a segment."""
        now_epoch = time.time() if now_epoch is None else now_epoch
        try:
            modified_at = path.stat().st_mtime
        except OSError:
            return False
        start_epoch = self.recording_start_epoch(path)
        if (
            start_epoch is not None
            and now_epoch < start_epoch + self.segment_seconds + RECORDING_FINALIZE_GRACE_SECONDS
        ):
            return False
        return now_epoch - modified_at >= RECORDING_FINALIZE_GRACE_SECONDS

    def _store_segment_timing(
        self, camera_id: str, source: str, path: Path, start: float, duration: float,
    ) -> None:
        """Store a closed cut's CSV range without replacing its published name."""
        if first_cut_epoch(path) is not None:
            # CSV zero is the muxer's origin, not the first video PTS. Hand
            # off durably to the bounded final-probe worker before releasing
            # the timing marker. Its pending key also fences retention.
            self._checkpoint_closed_recordings([(camera_id, source, [path])])
            return
        overrun = duration > self.segment_seconds + 0.1 and GENERATED_STEM.fullmatch(path.stem) is not None
        if overrun:
            opened = self.recording_start_epoch(path)
            # An overrun already publishes its CSV start to recent readers.
            # Persist that same origin even for sub-frame corrections, or
            # a measured frame will move when the publisher history rotates.
            if opened is not None and math.isclose(start, opened, rel_tol=0, abs_tol=1e-6):
                self._checkpoint_closed_recordings([(camera_id, source, [path])])
                return
            # Correct the start independently. The packet probe owns any
            # extension beyond the configured cut length.
            duration = self.segment_seconds
        verdict = self._file_verdict(path)
        if verdict == "confirmed_absent":
            # Retention may already have removed both the file and index row.
            with self._index_connection() as connection:
                if not connection.execute("SELECT 1 FROM recordings WHERE path = ?", (str(path),)).fetchone():
                    return
        if verdict != "present":
            raise OSError("recording volume unavailable")
        rows = self._recording_rows_for_files(camera_id, source, [path], writer_closed=True)
        if not rows:
            raise OSError("recording timing correction deferred")
        rows[0].update(start_epoch=start, end_epoch=start + duration, duration_seconds=duration)
        self._store_recording_rows(camera_id, source, rows, closed_timing=True)
        # Ordinary discovery may skip an identity conflict or lose the
        # second compare-and-swap. Only acknowledge a committed correction
        # for this file. A validated probe may supersede the CSV duration.
        with self._index_connection() as connection:
            saved = connection.execute(
                """SELECT 1 FROM recordings WHERE path = ? AND camera_id = ? AND source = ?
                   AND size_bytes = ? AND modified_at = ? AND start_epoch = ?
                   AND (duration_seconds = ? OR ((validated = 1 OR playable = 0)
                        AND playback_duration_seconds = duration_seconds))
                   AND end_epoch = start_epoch + duration_seconds""",
                (str(path), camera_id, source, rows[0]["size_bytes"], rows[0]["modified_at"], start, duration),
            ).fetchone()
        if not saved:
            raise OSError("recording timing update unconfirmed")
        if overrun:
            self._checkpoint_closed_recordings([(camera_id, source, [path])])

    def _drain_segment_timings(self) -> None:
        # Never hold the recorder lock across storage or database access.
        with self._lock:
            keepers = [item[2] for item in self.processes.values()]
        for keeper in keepers:
            if self._index_stop.is_set():
                return
            drain = getattr(keeper, "drain_timings", None)
            if drain is not None:
                try:
                    drain(limit=16)
                except (OSError, ValueError, OverflowError, sqlite3.Error):
                    self._log_index_exception("closed-timing", "Recording timing update deferred")

    def _store_recording_rows(
        self, camera_id: str, source: str, rows: list[dict], validate_new: bool = False, *, closed_timing: bool = False,
        final_job: int | None = None, previous: tuple | None = None,
    ) -> int:
        if not rows:
            return 0
        new_metadata_rows = []
        if validate_new:
            with self._index_connection() as connection:
                existing = {
                    str(row[0])
                    for row in connection.execute(
                        "SELECT path FROM recordings WHERE path IN ({})".format(",".join("?" for _ in rows)),
                        [row["path"] for row in rows],
                    )
                }
            validated_rows: list[dict] = []
            for row in rows:
                if row["path"] not in existing:
                    duration, error = self._probe_recording(Path(row["path"]))
                    if error.startswith("probe failed") or error.startswith("probe metadata"):
                        continue
                    row["playable"] = not error
                    row["health_error"] = error
                    row["validated"] = True
                    row["stream_fingerprint"] = mp4_stream_fingerprint(Path(row["path"]))
                    row["fingerprint_checked"] = True
                    new_metadata_rows.append(row)
                    if duration is not None and row.get("start_epoch") is not None:
                        row["duration_seconds"] = duration
                        row["end_epoch"] = float(row["start_epoch"]) + duration
                validated_rows.append(row)
            rows = validated_rows
            if not rows:
                return 0
        fields = "?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?"
        inputs = f"VALUES ({fields})"
        job = ()
        final_generated = False
        if final_job is not None:
            # The probe can outlive its job. Guard both INSERT and UPDATE
            # against a suspension during media reads, in the write itself.
            assert len(rows) == 1
            final_generated = bool(GENERATED_STEM.fullmatch(Path(rows[0]["path"]).stem))
            inputs = f"SELECT {fields} FROM recording_index_metadata WHERE rowid=? AND key=?"
            job = (final_job, "final-index:" + rows[0]["path"])
            if previous is not None:
                if previous:
                    # Generated cuts merge concurrent CSV corrections. Legacy
                    # files instead require the full pre-probe snapshot.
                    match = "rowid=? AND size_bytes=? AND modified_at=?" if final_generated else _VALIDATION_MATCH
                    inputs += (" AND EXISTS (SELECT 1 FROM recordings WHERE path=? AND camera_id=? AND source=?"
                               f" AND {match})")
                    job += (rows[0]["path"], camera_id, source, *previous)
                else:
                    inputs += " AND NOT EXISTS (SELECT 1 FROM recordings WHERE path=?)"
                    job += (rows[0]["path"],)
        values = [
            (
                row["path"], camera_id, source, row["name"], row["size_bytes"], row["modified_at"],
                row["start_epoch"], row["duration_seconds"], row["end_epoch"],
                1 if row.get("playable", True) else 0, str(row.get("health_error") or ""),
                1 if row.get("validated", False) else 0,
                str(row.get("stream_fingerprint") or ""),
                1 if row.get("fingerprint_checked", False) else 0,
                str(row.get("location_id") or "default"),
                row.get("playback_duration_seconds") if closed_timing or final_job is not None else None,
                *job,
                closed_timing, closed_timing, closed_timing,
            )
            for row in rows
        ]
        # A failed replay can change playability but cannot replace a
        # confirmed span with discovery's estimate. While validation is
        # suspended, a measured video duration still outranks CSV rounding.
        same_file = "recordings.size_bytes = excluded.size_bytes AND recordings.modified_at = excluded.modified_at"
        measured = f"""({same_file}) AND (
            (recordings.validated = 1 AND recordings.playable = 1)
            OR (recordings.playable = 0 AND recordings.playback_duration_seconds = recordings.duration_seconds)
        )"""
        if closed_timing:
            # Keyframe validation alone can preserve a provisional span
            # through discovery. Only measured video outranks a later CSV
            # correction, including while that measurement is suspended.
            measured += " AND recordings.playback_duration_seconds = recordings.duration_seconds"
        span = "excluded.duration_seconds"
        if final_generated and rows[0].get("playback_duration_seconds") is None:
            # The correction can also win the race to this write. Clamp
            # both duration and end against its span in the same statement.
            span = "min(recordings.duration_seconds,excluded.duration_seconds)"
        failed_replay = f"excluded.validated = 1 AND excluded.playable = 0 AND {same_file}"
        insert = """
                INSERT INTO recordings(path, camera_id, source, name, size_bytes, modified_at, start_epoch,
                                       duration_seconds, end_epoch, playable, health_error, validated,
                                       stream_fingerprint, fingerprint_checked, location_id, playback_duration_seconds)
                """
        update = f"""
                ON CONFLICT(path) DO UPDATE SET
                    size_bytes=excluded.size_bytes,
                    modified_at=excluded.modified_at,
                    -- A closed cut's measured interval survives rediscovery,
                    -- even while playback is suspended for revalidation.
                    start_epoch=CASE WHEN ? THEN excluded.start_epoch ELSE recordings.start_epoch END,
                    duration_seconds=CASE
                        WHEN {failed_replay} THEN recordings.duration_seconds
                        WHEN excluded.validated = 1 THEN {span}
                        WHEN {measured} THEN recordings.duration_seconds
                        WHEN ? OR recordings.start_epoch = excluded.start_epoch THEN excluded.duration_seconds
                        ELSE recordings.duration_seconds END,
                    end_epoch=CASE
                        WHEN {failed_replay} THEN recordings.end_epoch
                        WHEN ? THEN excluded.start_epoch + CASE
                            WHEN excluded.validated = 0 AND {measured}
                            THEN recordings.duration_seconds ELSE excluded.duration_seconds END
                        WHEN excluded.validated = 1 THEN recordings.start_epoch + {span}
                        WHEN recordings.start_epoch != excluded.start_epoch OR ({measured})
                        THEN recordings.end_epoch ELSE excluded.end_epoch END,
                    playback_duration_seconds=CASE
                        WHEN excluded.playback_duration_seconds IS NOT NULL THEN excluded.playback_duration_seconds
                        WHEN recordings.size_bytes = excluded.size_bytes AND recordings.modified_at = excluded.modified_at
                        THEN recordings.playback_duration_seconds ELSE NULL END,
                    validated=CASE WHEN excluded.validated = 1 THEN excluded.validated
                        WHEN recordings.size_bytes = excluded.size_bytes AND recordings.modified_at = excluded.modified_at
                        THEN recordings.validated ELSE 0 END,
                    -- A fresh file identity invalidates old metadata, but
                    -- only validation can lift a pending playback suspension.
                    playable=CASE WHEN excluded.validated = 1 THEN excluded.playable
                        WHEN recordings.playable = 0 AND recordings.validated = 0 THEN 0
                        WHEN recordings.size_bytes = excluded.size_bytes AND recordings.modified_at = excluded.modified_at
                        THEN recordings.playable ELSE excluded.playable END,
                    health_error=CASE WHEN excluded.validated = 1 THEN excluded.health_error
                        WHEN recordings.playable = 0 AND recordings.validated = 0 THEN recordings.health_error
                        WHEN recordings.size_bytes = excluded.size_bytes AND recordings.modified_at = excluded.modified_at
                        THEN recordings.health_error ELSE '' END,
                    stream_fingerprint=CASE
                        WHEN {failed_replay} AND excluded.stream_fingerprint = '' THEN recordings.stream_fingerprint
                        WHEN excluded.validated = 1 THEN excluded.stream_fingerprint
                        WHEN recordings.size_bytes != excluded.size_bytes OR recordings.modified_at != excluded.modified_at THEN ''
                        WHEN excluded.fingerprint_checked = 1 THEN excluded.stream_fingerprint
                        ELSE recordings.stream_fingerprint
                    END,
                    fingerprint_checked=CASE WHEN excluded.validated = 1 THEN excluded.fingerprint_checked
                        WHEN recordings.size_bytes = excluded.size_bytes AND recordings.modified_at = excluded.modified_at
                        THEN MAX(recordings.fingerprint_checked, excluded.fingerprint_checked) ELSE 0 END,
                    location_id=excluded.location_id
                """
        upsert = f"""{insert} {inputs} {update}
                WHERE (recordings.validated = 0 AND recordings.playable = 1) OR excluded.validated = 1
                    OR (recordings.size_bytes = excluded.size_bytes AND recordings.modified_at = excluded.modified_at)
                """
        with self._index_connection() as connection:
            changed = connection.executemany(upsert, values).rowcount
        if final_job is None and changed < len(values):
            # Ordinary discovery can race writer close. Only revisit a
            # conflicting validated or suspended identity if discovery describes
            # the file on disk. Never stat media inside a write transaction.
            retry = []
            by_path = {row["path"]: (row, value) for row, value in zip(rows, values, strict=True)}
            paths = list(by_path)
            conflicts = []
            with self._index_connection() as connection:
                for offset in range(0, len(paths), 500):
                    batch = paths[offset:offset + 500]
                    placeholders = ",".join("?" for _ in batch)
                    indexed = connection.execute(
                        f"SELECT path, rowid, size_bytes, modified_at, validated, playable, health_error FROM recordings "
                        f"WHERE (validated = 1 OR playable = 0) AND path IN ({placeholders})", batch,
                    )
                    for stored in indexed:
                        row, _ = by_path[stored[0]]
                        if (row["size_bytes"], row["modified_at"]) != (stored[2], stored[3]):
                            conflicts.append(stored)
            # A volume check or stat can block on remote storage. Close the
            # reader first and keep the original indexed identity for CAS.
            for stored in conflicts:
                path_value = stored[0]
                row, value = by_path[path_value]
                path = Path(path_value)
                if self._file_verdict(path) != "present":
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if (stat.st_size, stat.st_mtime) == (row["size_bytes"], row["modified_at"]):
                    # Bind the reader's evidence between the INSERT values
                    # and the three timing flags used by the UPDATE.
                    retry.append((*value[:-3], *stored, *value[-3:]))
            if retry:
                # A retry owns only the exact conflict. A WHERE on the
                # UPDATE alone can resurrect a deletion via INSERT, or lose
                # a new suspension or replacement to ordinary discovery.
                guarded = f"""{insert} SELECT {fields} FROM recordings
                    WHERE path=? AND rowid=? AND size_bytes=? AND modified_at=?
                      AND validated=? AND playable=? AND health_error=?
                    {update}"""
                with self._index_connection() as connection:
                    changed += connection.executemany(guarded, retry).rowcount
        if new_metadata_rows:
            self.resolve_recording_playback_metadata(new_metadata_rows)
        return changed

    def start_indexer(self, cameras: list[CameraConfig]) -> None:
        self._rebase_recording_index_paths()
        # Recover abandoned writers even if policy disabled this stream, or
        # the next placement goes to a different recording root.
        for camera in cameras:
            for source in ("main", "live"):
                self._recover_recording_segments(camera.id, source, drain=False)
        camera_map = {camera.id: camera for camera in cameras if camera.record or camera.record_sub}
        self._index_stop.clear()
        self._index_wake.clear()
        self.retention.start(cameras)
        if self._index_thread is None or not self._index_thread.is_alive():
            self._index_thread = threading.Thread(
                target=self._recording_index_loop,
                args=(camera_map,),
                name="recording-indexer",
                daemon=True,
            )
            self._index_thread.start()
        if (
            self._index_maintenance_thread is None
            or not self._index_maintenance_thread.is_alive()
        ):
            self._index_maintenance_thread = threading.Thread(
                target=self._recording_index_maintenance_loop,
                args=(camera_map,),
                name="recording-index-maintenance",
                daemon=True,
            )
            self._index_maintenance_thread.start()

    def retention_status(self) -> dict[str, object]:
        return self.retention.status()

    def request_retention_run(self, *, apply: bool = False) -> dict[str, object]:
        return self.retention.request_run(apply=apply)

    def reconfigure_retention(
        self,
        config: RecordingRetentionConfig,
        cameras: list[CameraConfig],
    ) -> None:
        self.retention.reconfigure(config, cameras)

    def _recording_index_loop(self, camera_map: dict[str, CameraConfig]) -> None:
        try:
            self.refresh_recording_index(camera_map, full=False, run_maintenance=False)
        except Exception:
            LOGGER.exception("Initial recording index discovery failed")
        next_discovery = time.monotonic() + 10.0
        while not self._index_stop.is_set():
            self._index_wake.wait(max(0.0, next_discovery - time.monotonic()))
            self._index_wake.clear()
            if self._index_stop.is_set():
                return
            try:
                self._drain_final_index()
            except Exception:
                self._log_index_exception("final-queue", "Could not checkpoint closed recording paths")
            for (camera_id, source), after_epoch in self._take_recording_edge_refreshes().items():
                try:
                    self.refresh_recording_edge(camera_id, source, after_epoch)
                except Exception:
                    self._log_index_exception(
                        f"edge:{camera_id}:{source}",
                        "Near-live recording index discovery failed for %s/%s",
                        camera_id,
                        source,
                    )
                finally:
                    # A failed discovery also ends the wait: the row is not coming.
                    self._finish_recording_edge_refresh((camera_id, source))
            if time.monotonic() < next_discovery:
                continue
            try:
                self.refresh_recording_index(camera_map, full=False, run_maintenance=False)
            except Exception:
                self._log_index_exception(
                    "index",
                    "Recording index discovery failed",
                )
            finally:
                next_discovery = time.monotonic() + 10.0

    def _recording_index_maintenance_loop(self, camera_map: dict[str, CameraConfig]) -> None:
        try:
            self._resume_final_index()
        except Exception:
            self._log_index_exception("final-startup", "Could not resume closed recording checks")
        if self._index_stop.wait(30):
            return
        next_snapshot_size_migration = 0.0
        while not self._index_stop.is_set():
            try:
                self._drain_segment_timings()
                now = time.monotonic()
                if (
                    self._migrate_snapshot_sizes is not None
                    and now >= next_snapshot_size_migration
                ):
                    self._migrate_snapshot_sizes(limit=50, write_batch_size=25)
                    next_snapshot_size_migration = now + 30.0
                self._resume_final_index()
                self._validate_index_batch(limit=20)
                self._backfill_stream_fingerprints(limit=20)
            except Exception:
                LOGGER.exception("Recording index maintenance failed")
            if self._prepare_motion_history is not None and not self._index_stop.is_set():
                try:
                    self._prepare_motion_history(self._index_stop.is_set)
                except Exception:
                    self._log_index_exception("motion-history", "Could not refresh motion report index")
            if self._index_stop.wait(5):
                return

    def _reconcile_recording_source(self, camera_id: str, source: str) -> None:
        files = [
            path
            for camera_dir in self._recording_search_dirs(camera_id, source)
            if camera_dir.exists()
            for path in camera_dir.glob("????-??-??/??/*.mp4")
        ]
        rows = self._recording_rows_for_files(camera_id, source, files)
        self._store_recording_rows(camera_id, source, rows)
        self._prune_recording_index(camera_id, source, files)

    def _unavailable_recording_roots(self) -> list[Path]:
        unavailable: list[Path] = []
        for root in self.recording_roots:
            try:
                if not root.is_dir():
                    unavailable.append(root)
            except OSError:
                unavailable.append(root)
        return unavailable

    @staticmethod
    def _path_under_roots(path_value: str, roots: list[Path]) -> bool:
        path = Path(path_value)
        for root in roots:
            try:
                path.relative_to(root)
                return True
            except ValueError:
                try:
                    path.resolve(strict=False).relative_to(root.resolve(strict=False))
                    return True
                except ValueError:
                    continue
        return False

    def _confirm_missing_index_paths(
        self,
        candidates: set[str],
        *,
        discovered_paths: set[str],
        unavailable_roots: list[Path],
        cancel_event: threading.Event | None = None,
        progress: Callable[[str, int, int | None], None] | None = None,
    ) -> tuple[list[str], list[str], list[str]]:
        """Split undiscovered index paths into missing, present, and unknown."""
        stale: list[str] = []
        retained_present: list[str] = []
        unknown: list[str] = []
        ordered = sorted(candidates - discovered_paths)
        for index, path in enumerate(ordered, start=1):
            self._raise_if_cancelled(cancel_event)
            verdict = self._file_verdict(path)
            if verdict == "confirmed_absent" and not self._path_under_roots(path, unavailable_roots):
                stale.append(path)
            elif verdict == "present":
                retained_present.append(path)
            else:
                unknown.append(path)
            if progress and index % 100 == 0:
                progress("Confirming indexed recordings", index, len(ordered))
        return stale, retained_present, unknown

    def storage_index_health(
        self,
        *,
        full: bool = False,
        cancel_event: threading.Event | None = None,
        progress: Callable[[str, int, int | None], None] | None = None,
        quick_index_limit: int = 1000,
        quick_hours: int = 6,
    ) -> dict[str, object]:
        """Compare recording files with the index using bounded or exhaustive discovery."""
        unavailable_roots = self._unavailable_recording_roots()
        if full:
            # Freeze the index side before walking remote storage. A full NFS walk
            # can take hours while the live index keeps receiving new segments.
            # Reading it afterward would misclassify those new rows as files that
            # disappeared merely because their directory was visited earlier.
            with self._index_connection() as connection:
                indexed_total = int(connection.execute("SELECT count(*) FROM recordings").fetchone()[0])
                indexed_rows = connection.execute(
                    "SELECT path, camera_id, source FROM recordings"
                ).fetchall()
            files_by_source = self._recording_files_by_source(cancel_event=cancel_event, progress=progress)
        else:
            files_by_source = self._recent_recording_files_by_source(
                hours=quick_hours,
                cancel_event=cancel_event,
                progress=progress,
            )
            with self._index_connection() as connection:
                indexed_total = int(connection.execute("SELECT count(*) FROM recordings").fetchone()[0])
                indexed_rows = connection.execute(
                    "SELECT path, camera_id, source FROM recordings ORDER BY start_epoch DESC LIMIT ?",
                    (max(1, quick_index_limit),),
                ).fetchall()
        all_disk_paths = {
            str(path)
            for files in files_by_source.values()
            for path in files
        }
        stable_disk_paths = {
            str(path)
            for files in files_by_source.values()
            for path in files
            if not self._recording_file_may_be_active(path)
        }
        indexed_sample = {str(row["path"]) for row in indexed_rows}
        # Never treat a path discovered in this same snapshot as stale, even when a
        # later independent is_file()/stat probe fails on flaky network storage.
        stale, retained_present, unknown = self._confirm_missing_index_paths(
            indexed_sample,
            discovered_paths=all_disk_paths,
            unavailable_roots=unavailable_roots,
            cancel_event=cancel_event,
            progress=progress,
        )
        if full:
            discovery_candidates = stable_disk_paths - indexed_sample
            indexed_for_discovery = indexed_sample | self.indexed_path_subset(discovery_candidates)
        else:
            indexed_for_discovery = self.indexed_path_subset(stable_disk_paths)
        unindexed = sorted(stable_disk_paths - indexed_for_discovery)
        return {
            "recording_files": len(all_disk_paths),
            "recent_recording_files": len(all_disk_paths - stable_disk_paths),
            "indexed_recordings": indexed_total,
            "index_rows_scanned": len(indexed_sample),
            "recording_hours_scanned": None if full else max(1, quick_hours),
            "scan_complete": full and not unavailable_roots and not unknown,
            "missing_index_files": stale,
            "unindexed_files": unindexed,
            "index_rows_retained_present": len(retained_present),
            "index_rows_presence_unknown": len(unknown),
            "unavailable_recording_roots": [str(root) for root in unavailable_roots],
            "files_by_source": files_by_source,
        }

    def reconcile_storage_index(
        self,
        *,
        full: bool = False,
        cancel_event: threading.Event | None = None,
        progress: Callable[[str, int, int | None], None] | None = None,
        health: dict[str, object] | None = None,
    ) -> dict[str, int]:
        """Synchronize the local index with a recording-storage snapshot.

        Callers that already collected health may supply it so a full repair does
        not walk a large remote recording library a second time.
        """
        if health is None:
            health = self.storage_index_health(full=full, cancel_event=cancel_event, progress=progress)
        files_by_source = health.get("files_by_source", {})
        if not isinstance(files_by_source, dict):
            raise ValueError("recording health is missing its file snapshot")
        snapshot_paths = {
            str(path)
            for files in files_by_source.values()
            for path in files
        }
        added = 0
        unindexed = set(health.get("unindexed_files", []))
        for (camera_id, source), files in files_by_source.items():
            rows = self._recording_rows_for_files(camera_id, source, files)
            if rows:
                self._store_recording_rows(camera_id, source, rows)
                added += sum(1 for row in rows if str(row["path"]) in unindexed)
        stale_candidates = [
            str(path)
            for path in health.get("missing_index_files", [])
            if str(path) not in snapshot_paths
        ]
        confirmed_missing = [
            path for path in stale_candidates if self._file_verdict(path) == "confirmed_absent"
        ]
        self._delete_index_paths(confirmed_missing)
        return {
            "recordings_reindexed": added,
            "stale_index_rows_removed": len(confirmed_missing),
            "stale_index_rows_skipped": len(stale_candidates) - len(confirmed_missing),
        }

    def _recording_files_by_source(
        self,
        *,
        cancel_event: threading.Event | None = None,
        progress: Callable[[str, int, int | None], None] | None = None,
    ) -> dict[RecorderKey, list[Path]]:
        """Discover current recording layouts without relying on config state."""
        grouped: dict[RecorderKey, list[Path]] = {}
        index = 0
        for recording_root in self.recording_roots:
            if not recording_root.exists():
                continue
            for path in recording_root.glob("*/**/*.mp4"):
                index += 1
                self._raise_if_cancelled(cancel_event)
                try:
                    parts = path.relative_to(recording_root).parts
                except ValueError:
                    continue
                if len(parts) == 5 and parts[1] in {"main", "live"}:
                    camera_id, source = parts[0], parts[1]
                else:
                    continue
                grouped.setdefault((camera_id, source), []).append(path)
                if progress and index % 1000 == 0:
                    progress("Scanning all recording files", index, None)
        return grouped

    def _recent_recording_files_by_source(
        self,
        *,
        hours: int,
        cancel_event: threading.Event | None = None,
        progress: Callable[[str, int, int | None], None] | None = None,
    ) -> dict[RecorderKey, list[Path]]:
        grouped: dict[RecorderKey, list[Path]] = {}
        camera_dirs = [
            path
            for root in self.recording_roots if root.exists()
            for path in root.iterdir() if path.is_dir()
        ]
        targets = [datetime.now() - timedelta(hours=offset) for offset in range(max(1, hours) + 1)]
        total = max(1, len(camera_dirs) * len(targets) * 2)
        checked = 0
        for camera_dir in camera_dirs:
            self._raise_if_cancelled(cancel_event)
            for source in ("main", "live"):
                search_roots = [camera_dir / source]
                files: list[Path] = []
                for target in targets:
                    for root in search_roots:
                        self._raise_if_cancelled(cancel_event)
                        hour_dir = root / target.strftime("%Y-%m-%d") / target.strftime("%H")
                        if hour_dir.exists():
                            files.extend(hour_dir.glob("*.mp4"))
                    checked += 1
                    if progress and checked % 10 == 0:
                        progress("Scanning recent recording folders", min(checked, total), total)
                if files:
                    grouped[(camera_dir.name, source)] = list(set(files))
        return grouped

    def indexed_path_subset(self, paths: set[str]) -> set[str]:
        """Return paths present in the local index without touching media storage."""
        if not paths:
            return set()
        found: set[str] = set()
        values = list(paths)
        with self._index_connection() as connection:
            for offset in range(0, len(values), 500):
                batch = values[offset:offset + 500]
                placeholders = ",".join("?" for _ in batch)
                found.update(
                    str(row[0])
                    for row in connection.execute(
                        f"SELECT path FROM recordings WHERE path IN ({placeholders})",
                        batch,
                    )
                )
        return found

    def deleted_recordings(self, paths: set[str]) -> set[str]:
        """Paths whose recording was deleted, read without touching media storage.

        A segment is indexed soon after it closes, so one that is missing later
        was deleted. A new index does not know about footage older than itself.
        Callers can do without the answer, so a locked index fails at once.
        """
        with connect_database(self.index_path, "recording_index", mode="rw", timeout=0.25) as connection:
            created = connection.execute(
                "SELECT value FROM recording_index_metadata WHERE key = 'created_epoch'"
            ).fetchone()
            missing = paths - {str(row[0]) for row in connection.execute(
                "SELECT path FROM recordings WHERE path IN (SELECT value FROM json_each(?))",
                (json.dumps(list(paths)),),
            )}
        oldest = float(created[0]) if created else 0.0
        # Cleanup never deletes this footage, and its last segment may be open.
        newest = time.time() - RECENT_RECORDING_PROTECTION_SECONDS - self.segment_seconds
        starts = {path: self.recording_start_epoch(Path(path)) for path in missing}
        return {path for path, start in starts.items() if start is not None and oldest <= start < newest}

    @staticmethod
    def _raise_if_cancelled(cancel_event: threading.Event | None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("storage maintenance was cancelled")

    def _changed_discovery_rows(
        self, rows: list[dict], pending: list[tuple[str, int, float]],
    ) -> list[dict]:
        """Skip ordinary rediscovery only when the upsert would change nothing."""
        if not rows or len({row["path"] for row in rows}) != len(rows):
            # Repeated paths must retain the writer's sequential semantics.
            return rows
        # Plain discovery supplies no validation or fingerprint results.
        # Neither corrected starts nor measured spans can be overwritten by
        # its filename estimates. Let the existing writer decide all other
        # cases, including a concurrent finalization or identity change.
        changed: set[str] = set()
        with self._index_connection() as connection:
            # Seven parameters per row, below SQLite's legacy limit of 999.
            for offset in range(0, len(rows), 128):
                batch = rows[offset:offset + 128]
                placeholders = ",".join("(?,?,?,?,?,?,?)" for _ in batch)
                values = [
                    value for row in batch for value in (
                        row["path"], row["size_bytes"], row["modified_at"], str(row.get("location_id") or "default"),
                        row["start_epoch"], row["duration_seconds"], row["end_epoch"],
                    )
                ]
                for path, dirty, suspended, size, modified in connection.execute(
                    f"""WITH found(path, size, modified, location, start, duration, finish) AS (VALUES {placeholders}),
                        checked AS (
                            SELECT f.path, CASE WHEN r.size_bytes=f.size AND r.modified_at=f.modified
                                AND r.location_id=f.location
                                AND (r.start_epoch!=f.start OR (r.duration_seconds=f.duration AND r.end_epoch=f.finish)
                                     OR (r.validated=1 AND r.playable=1)
                                     OR (r.playable=0 AND r.playback_duration_seconds=r.duration_seconds))
                                THEN 0 ELSE 1 END AS dirty,
                                r.playable=0 AND r.validated=0 AS suspended, f.size, f.modified
                            FROM found AS f LEFT JOIN recordings AS r ON r.path=f.path
                        )
                        SELECT path, dirty, suspended, size, modified FROM checked WHERE dirty OR suspended""", values,
                ):
                    if dirty:
                        changed.add(path)
                    # Recovery is limited to generated cuts. Legacy files
                    # still require an explicit request or historical repair.
                    if suspended and GENERATED_STEM.fullmatch(Path(path).stem):
                        pending.append((path, size, modified))
        return [row for row in rows if row["path"] in changed]

    def _restore_discovered_validations(self, pending: list[tuple[str, int, float]], budget: int) -> int:
        # A crash can also follow a replacement commit but precede its
        # validation. Recover only paths seen on this scan, filling at most
        # one maintenance batch without displacing explicit requests.
        if not pending or budget <= 0:
            return 0
        with self._validation_lock:
            room = min(budget, _DISCOVERY_QUEUE_LIMIT - len(self._validation_pending))
            if room <= 0:
                return 0
            candidates = [item for item in pending if item[0] not in self._validation_pending_set]
        if not candidates:
            return 0
        # Recheck identity after the guarded write. Never enqueue a failed
        # replacement, a confirmed error or a cut with a durable final job.
        eligible = []
        with self._index_connection() as connection:
            for offset in range(0, len(candidates), 128):
                batch = candidates[offset:offset + 128]
                placeholders = ",".join("(?,?,?)" for _ in batch)
                values = [value for item in batch for value in item]
                eligible.extend(row[0] for row in connection.execute(
                    f"""WITH found(path, size, modified) AS (VALUES {placeholders})
                        SELECT r.path FROM found AS f JOIN recordings AS r ON r.path=f.path
                        WHERE r.size_bytes=f.size AND r.modified_at=f.modified
                          AND r.playable=0 AND r.validated=0 AND NOT EXISTS (
                              SELECT 1 FROM recording_index_metadata WHERE key='final-index:' || r.path
                          ) LIMIT ?""", (*values, room - len(eligible)),
                ))
                if len(eligible) >= room:
                    break
        queued = 0
        with self._validation_lock:
            for path in eligible:
                if len(self._validation_pending) >= _DISCOVERY_QUEUE_LIMIT:
                    break
                if path not in self._validation_pending_set:
                    self._validation_pending.append(path)
                    self._validation_pending_set.add(path)
                    queued += 1
        return queued

    def refresh_recording_index(
        self,
        camera_map: dict[str, CameraConfig],
        full: bool = False,
        run_maintenance: bool = True,
    ) -> None:
        self._retry_clock_markers()
        wanted = self._wanted_keys(camera_map)
        budget = _DISCOVERY_VALIDATION_LIMIT
        for camera_id, source in wanted:
            try:
                if full:
                    files = []
                    enumeration_complete = True
                    for search_dir in self._recording_search_dirs(camera_id, source):
                        discovered, complete = self._glob_mp4s_with_status(
                            search_dir, "????-??-??/??/*.mp4"
                        )
                        files.extend(discovered)
                        enumeration_complete = enumeration_complete and complete
                else:
                    files = self._recent_hour_recording_files(camera_id, source)
                rows = self._recording_rows_for_files(camera_id, source, files)
                pending: list[tuple[str, int, float]] = []
                updates = rows if full else self._changed_discovery_rows(rows, pending)
                self._store_recording_rows(camera_id, source, updates)
                if not full:
                    budget -= self._restore_discovered_validations(pending, budget)
                    cutoff = time.time() - max(60.0, self.segment_seconds * 6)
                    self.queue_stream_fingerprints([row for row in rows if row["start_epoch"] >= cutoff])
                if full and enumeration_complete:
                    self._prune_recording_index(camera_id, source, files)
            except Exception:
                self._log_index_exception(
                    f"discover:{camera_id}:{source}",
                    "Recording index discovery failed for %s/%s",
                    camera_id,
                    source,
                )
        if run_maintenance:
            self._prune_missing_index_rows()
            self._validate_index_batch()
            self._backfill_stream_fingerprints()

    def resolve_recording_playback_metadata(self, rows: list[dict]) -> None:
        """Resolve video sample duration and persist only a stable indexed file identity."""
        updates = []
        for row in rows:
            path = Path(row["path"])
            try:
                before = path.stat()
            except OSError:
                continue
            indexed_identity = (row.get("size_bytes"), row.get("modified_at"))
            matches_index = (before.st_size, before.st_mtime) == indexed_identity
            duration = row.get("playback_duration_seconds")
            fingerprint = str(row.get("stream_fingerprint") or "")
            reusable = (
                matches_index and int(row.get("fingerprint_checked") or 0) and isinstance(duration, (int, float))
                and math.isfinite(duration) and duration > 0
            )
            if not reusable:
                fingerprint, duration = mp4_playback_metadata(path)
                try:
                    after = path.stat()
                except OSError:
                    continue
                if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                    continue
                valid_duration = duration is not None and math.isfinite(duration) and duration > 0
                if matches_index and self._recording_file_is_stable(path):
                    saved_duration = duration if valid_duration else None
                    # A closed-cut probe can commit between the header read
                    # and this write without changing file size or mtime.
                    updates.append((
                        fingerprint, saved_duration, str(path), *indexed_identity, row["start_epoch"],
                        int(row.get("fingerprint_checked") or 0), str(row.get("stream_fingerprint") or ""),
                        row.get("playback_duration_seconds"),
                    ))
                    row["playback_duration_seconds"] = saved_duration
                    row["fingerprint_checked"] = 1
            row["stream_fingerprint"] = fingerprint
            if duration is not None and math.isfinite(duration) and duration > 0:
                row["duration_seconds"] = duration
                row["end_epoch"] = float(row["start_epoch"]) + duration
        if updates:
            with self._index_connection() as connection:
                connection.executemany(
                    """UPDATE recordings SET stream_fingerprint = ?, fingerprint_checked = 1,
                           playback_duration_seconds = ?
                       WHERE path = ? AND size_bytes = ? AND modified_at = ? AND start_epoch = ?
                         AND fingerprint_checked = ? AND stream_fingerprint = ? AND playback_duration_seconds IS ?""",
                    updates,
                )

    def queue_stream_fingerprints(self, rows: list[dict]) -> None:
        candidates = [str(row.get("path") or "") for row in rows if not int(row.get("fingerprint_checked") or 0)]
        candidates = [path for path in candidates if path]
        if not candidates:
            return
        # Discovery rows have no flags. Check the index so every discovery pass
        # does not enqueue files whose headers were already processed.
        eligible = set()
        with self._index_connection() as connection:
            for offset in range(0, len(candidates), 500):
                batch = candidates[offset:offset + 500]
                placeholders = ",".join("?" for _ in batch)
                eligible.update(str(row[0]) for row in connection.execute(
                    f"SELECT path FROM recordings WHERE playable = 1 AND fingerprint_checked = 0 AND path IN ({placeholders})",
                    batch,
                ))
        with self._fingerprint_lock:
            for path in candidates:
                if path in eligible and path not in self._fingerprint_pending_set:
                    self._fingerprint_pending.append(path)
                    self._fingerprint_pending_set.add(path)

    def queue_recording_validation(self, rows: list[dict]) -> None:
        candidates = [str(row.get("path") or "") for row in rows if not int(row.get("validated") or 0)]
        candidates = [path for path in candidates if path]
        if not candidates:
            return
        eligible: set[str] = set()
        with self._index_connection() as connection:
            for offset in range(0, len(candidates), 500):
                batch = candidates[offset:offset + 500]
                placeholders = ",".join("?" for _ in batch)
                eligible.update(
                    str(row[0])
                    for row in connection.execute(
                        f"SELECT path FROM recordings WHERE validated = 0 AND path IN ({placeholders})",
                        batch,
                    )
                )
        with self._validation_lock:
            for path in candidates:
                if path in eligible and path not in self._validation_pending_set:
                    self._validation_pending.append(path)
                    self._validation_pending_set.add(path)

    def _backfill_stream_fingerprints(
        self,
        limit: int = 20,
        *,
        discover_unqueued: bool = False,
    ) -> int:
        batch_limit = max(1, limit)
        paths: list[str] = []
        with self._fingerprint_lock:
            while self._fingerprint_pending and len(paths) < batch_limit:
                path = self._fingerprint_pending.popleft()
                self._fingerprint_pending_set.discard(path)
                paths.append(path)
        if discover_unqueued and len(paths) < batch_limit:
            with self._index_connection() as connection:
                paths.extend(
                    str(row[0])
                    for row in connection.execute(
                        """
                        SELECT path FROM recordings
                        WHERE fingerprint_checked = 0
                        ORDER BY start_epoch DESC LIMIT ?
                        """,
                        (batch_limit - len(paths),),
                    )
                    if str(row[0]) not in paths
                )
        updated = 0
        for path_value in paths:
            if self._index_stop.is_set():
                break
            path = Path(path_value)
            verdict = self._file_verdict(path)
            if verdict == "confirmed_absent":
                self._delete_index_paths([path_value])
                continue
            if verdict != "present":
                with self._fingerprint_lock:
                    if path_value not in self._fingerprint_pending_set:
                        self._fingerprint_pending.append(path_value)
                        self._fingerprint_pending_set.add(path_value)
                continue
            with self._index_connection() as connection:
                indexed = connection.execute("SELECT * FROM recordings WHERE path = ?", (path_value,)).fetchone()
            if indexed is not None:
                self.resolve_recording_playback_metadata([dict(indexed)])
                updated += 1
        return updated

    def _prune_recording_index(self, camera_id: str, source: str, files: list[Path]) -> None:
        existing_paths = {str(path) for path in files}
        with self._index_connection() as connection:
            indexed_paths = [
                str(row[0])
                for row in connection.execute(
                    "SELECT path FROM recordings WHERE camera_id = ? AND source = ?",
                    (camera_id, source),
                )
            ]
        stale = [path for path in indexed_paths if path not in existing_paths]
        self._delete_index_paths(stale)

    def _delete_index_paths(self, paths: list[str]) -> None:
        confirmed = [path for path in paths if self._file_verdict(path) == "confirmed_absent"]
        if not confirmed:
            return
        with self._index_connection() as connection:
            connection.executemany(
                "DELETE FROM recordings WHERE path = ?",
                [(path,) for path in confirmed],
            )

    def _prune_missing_index_rows(self, limit: int = 500) -> int:
        with self._index_connection() as connection:
            rows = connection.execute(
                "SELECT rowid, path FROM recordings WHERE rowid > ? ORDER BY rowid LIMIT ?",
                (self._prune_cursor, max(1, limit)),
            ).fetchall()
            if not rows and self._prune_cursor:
                self._prune_cursor = 0
                rows = connection.execute(
                    "SELECT rowid, path FROM recordings ORDER BY rowid LIMIT ?",
                    (max(1, limit),),
                ).fetchall()
        if not rows:
            return 0
        self._prune_cursor = int(rows[-1]["rowid"])
        stale_paths = [
            str(row["path"])
            for row in rows
            if self._file_verdict(str(row["path"])) == "confirmed_absent"
        ]
        self._delete_index_paths(stale_paths)
        return len(stale_paths)

    def _validate_index_batch(
        self,
        limit: int = 20,
        *,
        discover_unqueued: bool = False,
    ) -> int:
        batch_limit = max(1, limit)
        remaining: deque[str] = deque()
        with self._validation_lock:
            while self._validation_pending and len(remaining) < batch_limit:
                path = self._validation_pending.popleft()
                self._validation_pending_set.discard(path)
                remaining.append(path)
        validated = 0
        active = None
        try:
            if discover_unqueued and len(remaining) < batch_limit:
                with self._index_connection() as connection:
                    remaining.extend(
                        str(row[0])
                        for row in connection.execute(
                            """
                            SELECT path FROM recordings
                            WHERE validated = 0
                            ORDER BY start_epoch DESC LIMIT ?
                            """,
                            (batch_limit - len(remaining),),
                        )
                        if str(row[0]) not in remaining
                    )
            while remaining and not self._index_stop.is_set():
                active = remaining.popleft()
                if self._validate_queued_path(Path(active)):
                    validated += 1
                elif self._index_stop.is_set():
                    remaining.appendleft(active)
                    active = None
                    break
                else:
                    # A pending final job, unavailable volume or changed
                    # identity rotates behind other work. Recheck eligibility
                    # so a deleted row or completed verdict leaves the queue.
                    self.queue_recording_validation([{"path": active}])
                active = None
        finally:
            # Restore unattempted paths ahead of the original queue suffix.
            # Only the path that raised goes to the global tail. Rotating
            # within a batch can repeatedly hide healthy paths between faults.
            if remaining or active is not None:
                with self._validation_lock:
                    for path in reversed(remaining):
                        if path not in self._validation_pending_set:
                            self._validation_pending.appendleft(path)
                            self._validation_pending_set.add(path)
                    if active is not None and active not in self._validation_pending_set:
                        self._validation_pending.append(active)
                        self._validation_pending_set.add(active)
        return validated

    def maintain_historical_metadata(self, limit: int = 20) -> dict[str, int]:
        """Advance legacy recording metadata only during an explicit repair.

        Normal background work drains queues populated by recent indexing,
        playback, and playback-failure recovery. This bounded opt-in path keeps
        old validation and codec fingerprinting available without continuously
        reading the historical recording library.
        """
        safe_limit = max(1, min(100, int(limit)))
        validated = self._validate_index_batch(
            limit=safe_limit,
            discover_unqueued=True,
        )
        fingerprints = self._backfill_stream_fingerprints(
            limit=safe_limit,
            discover_unqueued=True,
        )
        return {
            "recordings_validated": validated,
            "recording_fingerprints_added": fingerprints,
        }

    def _probe_recording(
        self, path: Path, *, first_video: dict[str, float] | None = None, ordered: bool = False,
        timeout: float = 8,
    ) -> tuple[float | None, str]:
        ffprobe = str(Path(self.ffmpeg_path).with_name("ffprobe")) if Path(self.ffmpeg_path).name == "ffmpeg" else "ffprobe"
        count = 1 if first_video is None else _CLOSED_CUT_PACKET_LIMIT + 1
        entries = "format=duration,start_time:packet=flags,pts_time"
        if first_video is not None:
            entries += ",pts,dts,duration:stream=time_base"
        try:
            result = subprocess.run(
                [
                    ffprobe, "-v", "error", "-select_streams", "v:0", "-read_intervals", f"%+#{count}",
                    "-show_entries", entries, "-of", "json", str(path),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return None, f"probe failed: temporary {exc}"
        if result.returncode != 0:
            return None, f"probe failed: {(result.stderr or 'invalid media').strip()[-240:]}"
        try:
            payload = json.loads(result.stdout or "{}")
            duration = float((payload.get("format") or {}).get("duration") or 0)
            flags = str(((payload.get("packets") or [{}])[0]).get("flags") or "")
        except (ValueError, TypeError, IndexError) as exc:
            return None, f"probe metadata invalid: {exc}"
        if not math.isfinite(duration) or duration <= 0 or duration > max(60.0, self.segment_seconds * 3):
            return None, "recording duration is invalid"
        if "K" not in flags:
            return duration, "recording does not start on a video keyframe"
        if first_video is not None:
            try:
                lead = float(payload["packets"][0]["pts_time"]) - float(payload["format"]["start_time"])
            except (KeyError, IndexError, ValueError, TypeError):
                return None, "invalid first video presentation time"
            if "D" in flags or not -0.000001 <= lead < duration:
                return None, "invalid first video presentation time"
            first_video["lead"] = max(0.0, lead)
            spans = _packet_spans(payload, first_video["lead"], duration, ordered=ordered)
            if spans is not None:
                first_video["decode"], first_video["presentation"] = spans
                # Ordinary index measurements need no EOF guarantee. A last
                # picture requires an explicitly clean video probe.
                if ordered and getattr(result, "stderr", None) == "":
                    scale = int(payload["streams"][0]["time_base"].split("/")[1])
                    first_video["last_pts"] = (payload["packets"][-1]["pts"] - payload["packets"][0]["pts"]) / scale
        return duration, ""

    def schedule_revalidation(self, path: Path, error: str) -> None:
        path_value = str(path)
        origin = first_cut_epoch(path)
        generated = GENERATED_STEM.fullmatch(path.stem)
        with self._closed_cut_writes:
            with self._index_connection() as connection:
                connection.execute(
                    "UPDATE recordings SET playable = 0, health_error = ?, validated = 0 WHERE path = ?",
                    (str(error)[-500:], path_value),
                )
                # Move an in-flight final probe to the back of the queue
                # atomically with suspension. Allocate its new rowid while
                # the old one still exists, even for a single pending job.
                connection.execute(
                    """UPDATE recording_index_metadata
                       SET rowid=(SELECT max(rowid)+1 FROM recording_index_metadata)
                       WHERE key=?""", ("final-index:" + path_value,),
                )
            if path in self._closed_cut_validations:
                self._closed_cut_validations[path] = False
            if generated:
                self._cache_closed_cut(path, origin or self.recording_start_epoch(path) or 0.0, 0.0)
        with self._validation_lock:
            if path_value not in self._validation_pending_set:
                self._validation_pending.append(path_value)
                self._validation_pending_set.add(path_value)

    def latest_indexed_row(self, camera_id: str, source: str) -> dict | None:
        source = "main" if source == "main" else "live"
        with self._index_connection() as connection:
            row = connection.execute(
                """
                SELECT path, name, size_bytes, modified_at, start_epoch, duration_seconds, end_epoch, source
                FROM recordings
                WHERE camera_id = ? AND source = ? AND playable = 1
                ORDER BY start_epoch DESC LIMIT 1
                """,
                (camera_id, source),
            ).fetchone()
        return dict(row) if row is not None else None

    def recording_at(
        self,
        camera_id: str,
        epoch: float,
        limit: int = 1000,
        source: str = "main",
        *,
        request_refresh: bool = True,
    ) -> dict | None:
        """Return an indexed recording without scanning media storage on the request path.

        A near-live miss asks the indexer to discover the segment, unless the
        caller has just waited for such a discovery and is only re-reading.
        """
        del limit  # Retained for API compatibility with older callers.
        source = "main" if source == "main" else "live"
        maximum_duration = max(60.0, self.segment_seconds * 3)
        with self._index_connection() as connection:
            rows = connection.execute(
                """
                SELECT path, name, size_bytes, modified_at, start_epoch, duration_seconds,
                       end_epoch, source, playable, health_error, validated,
                       stream_fingerprint, fingerprint_checked, playback_duration_seconds
                FROM recordings
                WHERE camera_id = ? AND source = ? AND playable = 1
                  AND start_epoch > ? AND start_epoch <= ? AND end_epoch > ?
                ORDER BY start_epoch DESC
                """,
                (camera_id, source, epoch - maximum_duration, epoch, epoch),
            ).fetchall()
        excluded = False
        for row in rows:
            if self.recording_time_uncertain(row["path"]):
                excluded = True
                continue
            payload = self._bound_recording_availability(dict(row))
            if float(payload["start_epoch"]) <= epoch < float(payload["end_epoch"]):
                verdict = self._file_verdict(str(payload["path"]))
                if verdict == "present":
                    if not self.recording_time_uncertain(payload["path"]):
                        return payload
                    excluded = True
                    continue
                if verdict == "confirmed_absent":
                    self._delete_index_paths([str(payload["path"])])
                # Unavailable or unknown storage keeps the row and is not playable.
        if request_refresh and not excluded and abs(time.time() - epoch) <= max(60.0, self.segment_seconds * 6):
            self.request_recording_edge_refresh(camera_id, source, epoch)
        return None

    def reads_open_segments(self, camera_id: str, source: str = "main") -> bool:
        """Whether this camera's running recorder writes segments readable while open."""
        key = (camera_id, "main" if source == "main" else "live")
        with self._lock:
            item = self.processes.get(key)
            return (
                key in self._fragmented_keys
                and item is not None
                and item[0].poll() is None
            )

    def open_recording(self, camera_id: str, epoch: float, source: str = "main") -> dict | None:
        """The segment being written, if ``epoch`` falls at or after its start.

        The row is never stored in the index. ``end_epoch`` is the end of the
        fragments FFmpeg has completed, so a caller compares it with the time
        it wants: at or beyond it means "not written yet, ask again", which is
        different from None ("this is not in the open segment; use the index").
        The start comes from the file name, as it does for indexed segments.
        """
        key = (camera_id, "main" if source == "main" else "live")
        if not self.reads_open_segments(camera_id, key[1]):
            return None
        now = time.time()
        with self._lock:
            cached = self._open_segments.get(key)
            previous = self._previous_segments.get(key)
            generation = self._recorder_generation.get(key, 0)
            started_at = self._recorder_started_at.get(key, 0.0)
            item = self.processes.get(key)
            published = getattr(item[2], "published_paths", None) if item else None
            if isinstance(published, deque) and cached and published and cached[0] != published[-1]:
                cached = None
        # A segment stays open for at least segment_seconds from its start, and
        # closes at the next keyframe after that. Until then the listing is not
        # repeated. Around the rollover, and while no file can be the open one
        # (stalled stream, slow storage, just restarted), it is repeated at
        # most once a second, whatever the number of lookups. File names carry
        # whole seconds, so a file named in the second the process started may
        # be the previous process's last one: keep looking until a later name
        # appears or the segment has run its length.
        if cached is None or (
            (
                cached[0] is None
                or now >= cached[1] + self.segment_seconds
                or cached[1] <= math.floor(started_at)
            )
            and now - cached[2] >= OPEN_SEGMENT_RELIST_SECONDS
        ):
            found, closed = self._find_open_segment(camera_id, key[1], now, started_at)
            listed = (found[0], found[1], now) if found is not None else (None, 0.0, now)
            if closed is not None:
                # The file before the open one, taken from this same listing
                # and not from whatever was cached: on a quiet camera the last
                # lookup may be hours old. It is complete, and the index takes
                # it only after it has been stable for a while.
                previous = (
                    closed[0],
                    closed[1],
                    closed[1] + self.segment_seconds + OPEN_SEGMENT_PREVIOUS_SECONDS,
                    closed[2],
                )
            with self._lock:
                # Not if the recorder restarted or stopped while this listed.
                if (
                    key in self._fragmented_keys
                    and self._recorder_generation.get(key, 0) == generation
                ):
                    self._open_segments[key] = listed
                    if closed is not None:
                        self._previous_segments[key] = previous
                else:
                    return None
            cached = listed
        path, start_epoch, _listed_at = cached
        if path is not None and epoch >= start_epoch:
            selected = path
        elif previous is not None and now < previous[2]:
            selected = previous[0]
        else:
            return None
        # The successor's link can lag behind a closed-file probe. Recheck
        # the selected file and any bridge destination after fragment I/O.
        with self._lock:
            if not self._current_fragment_locked(key, selected, generation):
                return None
            measured = self._closed_cut_result_locked(key, selected)
        if measured is not None:
            return self._measured_cut_row(key, epoch, measured)
        row = self._read_open_recording(key, epoch, path, start_epoch, previous)
        with self._lock:
            if not self._current_fragment_locked(key, selected, generation):
                return None
            measured = self._closed_cut_result_locked(key, selected)
            if measured is None and row and "covers_from" in row and path is not None:
                measured = self._closed_cut_result_locked(key, path)
        if measured is not None:
            return self._measured_cut_row(key, epoch, measured)
        return row

    @staticmethod
    def _measured_cut_row(key: RecorderKey, epoch: float, measured: tuple[Path, float, float]) -> dict | None:
        # A confirmed interval owns neither the audio lead nor a gap to
        # the next cut. A suspended interval has zero duration.
        path, start, duration = measured
        if not start <= epoch < start + duration:
            return None
        return {
            "path": str(path), "name": path.name, "source": key[1],
            "start_epoch": start, "end_epoch": start + duration,
            "duration_seconds": duration, "open": False,
        }

    def _read_open_recording(
        self, key: RecorderKey, epoch: float, path: Path | None, start_epoch: float,
        previous: tuple[Path, float, float, bool] | None,
    ) -> dict | None:
        if path is not None and epoch >= start_epoch:
            return self._open_segment_row(key, path, start_epoch)
        if previous is None or epoch < previous[1]:
            return None
        closed_row = self._closed_segment_row(key, previous[0], previous[1], previous[3])
        if (
            path is not None
            # A file with no fragments to count (a plain MP4 from before the
            # camera was switched, or one that cannot be read) says nothing
            # about where its video ends.
            and closed_row["duration_seconds"] > 0
            and epoch >= closed_row["end_epoch"]
            and start_epoch - closed_row["end_epoch"] <= RECORDING_INDEX_HOLE_SECONDS
        ):
            if GENERATED_SUFFIX.search(path.name) or GENERATED_SUFFIX.search(previous[0].name):
                return None
            # Past the closed file's video and before the open file's name:
            # the name landed late, and the open file starts with this frame.
            # The index cannot say so until that file closes.
            row = self._open_segment_row(key, path, start_epoch)
            # Lets a caller that keeps this row answer its other samples in
            # the same hole without asking again.
            row["covers_from"] = closed_row["end_epoch"]
            return row
        return closed_row

    def _closed_segment_row(
        self, key: RecorderKey, path: Path, start_epoch: float, has_successor: bool,
    ) -> dict:
        """Row for the newest file that is not the open one.

        Its length is read once, not per lookup, when a newer file shows it
        is closed. Without one it is only overdue (a stalled stream, a very
        long keyframe interval) and may still grow, so it is measured each time.
        """
        with self._lock:
            known = self._closed_segment_lengths.get(key)
        if known is not None and known[0] == path:
            duration = known[1]
        else:
            readable = fragmented_readable_seconds(path)
            duration = float(readable) if readable is not None and math.isfinite(readable) else 0.0
            if duration > 0 and has_successor:
                # A closed file does not grow. One that could not be read is
                # asked again next time.
                with self._lock:
                    self._closed_segment_lengths[key] = (path, duration)
        return {
            "path": str(path),
            "name": path.name,
            "source": key[1],
            "start_epoch": start_epoch,
            "duration_seconds": duration,
            "end_epoch": start_epoch + duration,
            "open": False,
            "unindexed": True,
        }

    def _open_segment_row(self, key: RecorderKey, path: Path, start_epoch: float) -> dict:
        # Every job on the camera asks several times a second. The scan is
        # kept per recorder so each lookup reads only the fragments added
        # since the last one, not the whole file's headers again.
        with self._lock:
            kept = self._open_segment_scans.get(key)
            generation = self._recorder_generation.get(key, 0)
        readable, scan = fragmented_readable_progress(
            path, kept[1] if kept is not None and kept[0] == path else None,
        )
        with self._lock:
            if self._recorder_generation.get(key, 0) == generation:
                if scan is not None:
                    self._open_segment_scans[key] = (path, scan)
                else:
                    self._open_segment_scans.pop(key, None)
        duration = float(readable) if readable is not None and math.isfinite(readable) else 0.0
        return {
            "path": str(path),
            "name": path.name,
            "source": key[1],
            "start_epoch": start_epoch,
            "duration_seconds": duration,
            "end_epoch": start_epoch + duration,
            "open": True,
            "unindexed": True,
        }

    def _find_open_segment(
        self,
        camera_id: str,
        source: str,
        now: float,
        process_started_at: float = 0.0,
    ) -> tuple[tuple[Path, float] | None, tuple[Path, float, bool] | None]:
        """(the file the running FFmpeg can be writing, the newest other one).

        Both come from one listing of the recent hour directories, by name.
        Either may be None. The second carries whether a newer file exists,
        which is what shows it is closed.
        """
        with self._lock:
            item = self.processes.get((camera_id, source))
            published = getattr(item[2], "published_paths", None) if item else None
            measured = self._first_cut_results.get((camera_id, source))
        if isinstance(published, deque):
            # A restarted process can share the previous writer's second,
            # or start earlier after a clock correction. Only this generation
            # can have an open file. Its publication order identifies the tail.
            recent = list(published)[-2:]
            if not recent:
                return None, None
            if measured is not None and measured[0] == recent[-1]:
                return None, (recent[-1], measured[1], False)
            latest = self.recording_start_epoch(recent[-1])
            if latest is None:
                return None, None
            if now >= latest + self.segment_seconds + OPEN_SEGMENT_OVERRUN_SECONDS:
                return None, (recent[-1], latest, False)
            previous = self.recording_start_epoch(recent[0]) if len(recent) == 2 else None
            corrections = getattr(item[2], "closed_starts", None) if item else None
            if previous is not None and isinstance(corrections, deque) and corrections:
                path, corrected = corrections[-1]
                if path == recent[0]:
                    previous = corrected
            if previous is not None and measured is not None and measured[0] == recent[0]:
                previous = measured[1]
            closed = (recent[0], previous, True) if previous is not None else None
            return (recent[-1], latest), closed

        named: list[tuple[float, Path]] = []
        # Wide enough to still see the closed file when the open one is at the
        # end of its run; how long that file may be used is bounded elsewhere.
        for path in self._recent_hour_recording_files(
            camera_id,
            source,
            after_epoch=now - 3.0 * self.segment_seconds - RECORDING_FINALIZE_GRACE_SECONDS,
        ):
            start_epoch = self.recording_start_epoch(path)
            if start_epoch is not None:
                named.append((start_epoch, path))
        named.sort(key=lambda item: item[0], reverse=True)
        if not named:
            return None, None
        newest_start, newest_path = named[0]
        # File names carry whole seconds. One named before this process
        # started belongs to the process it replaced and is already closed.
        # The newest name is the file being written for as long as a segment
        # can plausibly stay open: its length, a late cut, and a late name.
        # Beyond that the stream has stalled and the file is not growing.
        if (
            now < newest_start + self.segment_seconds + OPEN_SEGMENT_OVERRUN_SECONDS
            and newest_start >= math.floor(process_started_at)
        ):
            closed = (named[1][1], named[1][0], True) if len(named) > 1 else None
            return (newest_path, newest_start), closed
        return None, (newest_path, newest_start, False)

    def recording_plan_missing(self, camera_id: str, epochs: tuple[float, ...]) -> bool:
        """Check for a complete outage without requesting discovery for every slot."""
        first, last = min(epochs), max(epochs)
        horizon = max(60.0, self.segment_seconds * 3)
        # One range read also finds the neighbors required to bridge an
        # index hole. No predecessor or no successor rules out that fallback.
        rows = self.recording_rows_between(
            camera_id, first - horizon, last + horizon + 1, "main", discover_missing=False,
        )
        if any(row["start_epoch"] <= last and row["end_epoch"] >= first for row in rows):
            return False
        if self.reads_open_segments(camera_id):
            if any(self.open_recording(camera_id, epoch) is not None for epoch in epochs):
                return False
        following = min((row["start_epoch"] for row in rows if row["start_epoch"] > last), default=None)
        if following is None or not any(row["end_epoch"] < first for row in rows):
            return True
        # All slots are between the same two cuts. The earlier file can
        # only extend coverage from the left. Test the first slot for which
        # the following cut is within the hole reader's search horizon.
        probe = min((epoch for epoch in epochs if epoch + horizon >= following), default=None)
        return probe is None or self.recording_for_index_hole(camera_id, probe) is None

    def recording_for_index_hole(self, camera_id: str, epoch: float, source: str = "main") -> dict | None:
        """The segment holding the video for an instant between two index rows.

        A row that has not been validated runs from its file name's second
        for at most the configured segment length, so it can end before the
        file does. Two things then hide video that exists:

        - the earlier file is longer than its row (a cut on a late keyframe).
          Its real length is taken from the index if measured, else read from
          the file, and the row is returned extended to it;
        - the earlier file really ends there and the next name landed late.
          The next segment is returned, when it starts within
          ``RECORDING_INDEX_HOLE_SECONDS`` of where the earlier video ends;
          callers read it from its beginning.

        Both need the earlier file's measured length; without one the answer
        is None, because the row end alone cannot tell a hole from an outage.

        Only an instant with an indexed segment on both sides qualifies. At
        the live edge the next segment is still to come, and answering from
        the earlier file would give a different frame from the one the same
        lookup finds a few seconds later. Anything else (a covered instant, a
        longer stretch with no video) returns None too.
        """
        source = "main" if source == "main" else "live"
        horizon = max(60.0, self.segment_seconds * 3)
        columns = (
            "path, name, size_bytes, modified_at, start_epoch, duration_seconds, "
            "end_epoch, source, playable, health_error, validated, "
            "stream_fingerprint, fingerprint_checked, playback_duration_seconds"
        )
        with self._index_connection() as connection:
            previous = connection.execute(
                f"""
                SELECT {columns} FROM recordings
                WHERE camera_id = ? AND source = ? AND playable = 1
                  AND start_epoch <= ? AND start_epoch > ?
                ORDER BY start_epoch DESC LIMIT 1
                """,
                (camera_id, source, epoch, epoch - horizon),
            ).fetchone()
            following = connection.execute(
                f"""
                SELECT {columns} FROM recordings
                WHERE camera_id = ? AND source = ? AND playable = 1
                  AND start_epoch > ? AND start_epoch <= ?
                ORDER BY start_epoch ASC LIMIT 1
                """,
                (camera_id, source, epoch, epoch + horizon),
            ).fetchone()
        if previous is None or following is None:
            return None
        if self.recording_time_uncertain(previous["path"]) or self.recording_time_uncertain(following["path"]):
            return None
        earlier_start = float(previous["start_epoch"])
        earlier = self._bound_recording_availability(dict(previous))
        if epoch < float(earlier["end_epoch"]):
            # Covered; a miss here is about the file, not about a hole.
            return None
        if self._file_verdict(str(earlier["path"])) != "present":
            # Storage is not answering for this file: do not read it to find out.
            return None
        # The bound above only ever shortens a row. How long the video really
        # is comes from the measured duration, stored or read now.
        measured = previous["playback_duration_seconds"]
        if not (isinstance(measured, (int, float)) and math.isfinite(measured) and measured > 0):
            _fingerprint, measured = mp4_playback_metadata(Path(str(earlier["path"])))
        if measured is None or not math.isfinite(measured) or measured <= 0:
            # Where the earlier video ends is unknown (no readable header: a
            # recorder killed mid-segment, or a read that failed). The row end
            # is only an estimate, and trusting it could bridge a real outage.
            return None
        video_end = earlier_start + min(float(measured), horizon)
        if self.recording_time_uncertain(previous["path"]) or self.recording_time_uncertain(following["path"]):
            return None
        if epoch < video_end:
            earlier["end_epoch"] = video_end
            earlier["duration_seconds"] = video_end - earlier_start
            return earlier
        later = self._bound_recording_availability(dict(following))
        if float(later["start_epoch"]) - video_end > RECORDING_INDEX_HOLE_SECONDS:
            return None
        # This instant is past the measured video and before the next
        # start. Only legacy whole-second names can explain that gap by
        # rounding. A packet-timed cut cannot answer for a future frame.
        if GENERATED_SUFFIX.search(earlier["path"]) or GENERATED_SUFFIX.search(later["path"]):
            return None
        if self._file_verdict(str(later["path"])) != "present":
            return None
        if self.recording_time_uncertain(previous["path"]) or self.recording_time_uncertain(following["path"]):
            return None
        return later

    def request_recording_edge_refresh(self, camera_id: str, source: str, after_epoch: float) -> None:
        """Ask the background indexer to discover a newly finalized near-live segment."""
        key = (camera_id, "main" if source == "main" else "live")
        with self._edge_refresh_lock:
            previous = self._edge_refresh_requests.get(key)
            self._edge_refresh_requests[key] = (
                min(previous, after_epoch) if previous is not None else after_epoch
            )
            self._edge_refresh_tickets[key] = self._edge_refresh_tickets.get(key, 0) + 1
        self._index_wake.set()

    def recording_edge_refresh_ticket(self, camera_id: str, source: str = "main") -> int:
        """The newest discovery request for this camera and source.

        It changes exactly when a discovery is requested, so reading it before
        and after a lookup tells the caller whether its miss requested one.
        """
        key = (camera_id, "main" if source == "main" else "live")
        with self._edge_refresh_lock:
            return self._edge_refresh_tickets.get(key, 0)

    def wait_for_recording_edge_refresh(
        self,
        camera_id: str,
        ticket: int,
        timeout: float,
        source: str = "main",
    ) -> bool:
        """Wait until a discovery that started after ``ticket`` was issued has run.

        A discovery already in flight when the request was made does not count:
        it listed the directory before the caller's segment was asked for. This
        requests nothing itself. False means it timed out.
        """
        key = (camera_id, "main" if source == "main" else "live")
        with self._edge_refresh_done:
            return self._edge_refresh_done.wait_for(
                lambda: self._edge_refresh_completed.get(key, 0) >= ticket,
                timeout=max(0.0, float(timeout)),
            )

    def _take_recording_edge_refreshes(self) -> dict[RecorderKey, float]:
        with self._edge_refresh_lock:
            requests = self._edge_refresh_requests
            self._edge_refresh_requests = {}
            for key in requests:
                self._edge_refresh_taken[key] = self._edge_refresh_tickets.get(key, 0)
        return requests

    def _finish_recording_edge_refresh(self, key: RecorderKey) -> None:
        """Complete every ticket the discovery that just ran had taken."""
        with self._edge_refresh_lock:
            taken = self._edge_refresh_taken.get(key, 0)
        with self._edge_refresh_done:
            if taken > self._edge_refresh_completed.get(key, 0):
                self._edge_refresh_completed[key] = taken
            self._edge_refresh_done.notify_all()

    def recording_start_epoch(self, path: Path) -> float | None:
        try:
            generated = GENERATED_STEM.fullmatch(path.stem)
            if generated:
                return datetime.strptime(generated["stamp"], "%Y%m%d-%H%M%S.%f%z").timestamp()
            value = datetime.strptime(path.stem, "%Y%m%d-%H%M%S%z")
            return value.timestamp()
        except ValueError:
            try:
                value = datetime.strptime(path.stem, "%Y%m%d-%H%M%S")
            except ValueError:
                return None
        return value.astimezone(timezone.utc).timestamp()
