from __future__ import annotations

import copy
import logging
import shutil
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .config import MediaStorageRole
from .main_database import connect_main_database
from .media_storage import MediaStorageRegistry, path_presence
from .recorder import Recorder


LOGGER = logging.getLogger(__name__)
MEDIA_SAMPLE_LIMIT = 20
RECENT_MEDIA_SECONDS = 60.0
# Age gate for opt-in orphan reclaim (crash debris between write and DB commit).
DEFAULT_ORPHAN_MIN_AGE_SECONDS = 86400 * 7
QUICK_MEDIA_REFERENCE_LIMIT = 500
# Location states in which the configured directory exists, any required
# mount is present, the location is enabled, and the service can write it.
# "unavailable" (disabled, missing directory, stat failure) and "not_mounted"
# block repair, and so does "read_only": the mountpoint an absent disk leaves
# behind is typically a directory the service cannot write, and a filesystem
# remounted read-only after errors is no basis for destructive repair.
VOLUME_CONFIRMED_LOCATION_STATES = frozenset({"online", "low_space", "full"})
# Owners of snapshot files that are not always copied onto events.snapshot_path.
# This matches EventStore._delete_snapshot_if_unreferenced, plus the retention
# registry (scene_snapshot_assets), which can be the only row for a supporting
# frame. Orphan reclaim must keep every file one of these rows still names.
_DURABLE_SNAPSHOT_TABLES = (
    "scene_observations",
    "scene_evidence_images",
    "acquired_observations",
    "acquired_samples",
    "scene_snapshot_assets",
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class StorageReconciler:
    """Audit media references and repair indexes.

    Default repair clears confirmed-missing database links and reconciles the
    recording index. Opt-in orphan reclaim may delete unreferenced incident
    snapshots / motion samples that are older than the configured age gate;
    recordings and regenerable caches are never deleted here.
    """

    def __init__(
        self,
        storage_dir: Path,
        database_path: Path,
        recorder: Recorder,
        *,
        media_storage: MediaStorageRegistry | None = None,
        cancel_event: threading.Event | None = None,
        progress: Callable[[str, int, int | None], None] | None = None,
        database_write_lock: threading.RLock | None = None,
    ) -> None:
        self.storage_dir = storage_dir.resolve()
        self.database_path = database_path
        self.recorder = recorder
        self.media_storage = media_storage
        self.cancel_event = cancel_event
        self.progress = progress
        self._database_write_lock = database_write_lock or threading.RLock()

    def run(
        self,
        *,
        apply: bool = False,
        full: bool = False,
        reclaim_orphans: bool = False,
        reclaim_dry_run: bool = True,
        orphan_min_age_seconds: float | None = None,
    ) -> dict[str, object]:
        min_age = (
            DEFAULT_ORPHAN_MIN_AGE_SECONDS
            if orphan_min_age_seconds is None
            else float(orphan_min_age_seconds)
        )
        if min_age < RECENT_MEDIA_SECONDS:
            raise ValueError(
                f"orphan_min_age_seconds must be >= {RECENT_MEDIA_SECONDS}"
            )
        repairs = {
            "stale_index_rows_removed": 0,
            "stale_index_rows_skipped": 0,
            "recordings_reindexed": 0,
            "recordings_validated": 0,
            "recording_fingerprints_added": 0,
            "event_media_references_cleared": 0,
            "motion_sample_references_cleared": 0,
            "face_media_references_cleared": 0,
            "media_references_skipped": 0,
            "orphan_media_reclaim_candidates": 0,
            "orphan_media_reclaim_candidate_bytes": 0,
            "orphan_media_deleted": 0,
            "orphan_media_bytes_deleted": 0,
            "orphan_media_reclaim_skipped": 0,
        }
        repaired_recording_health: dict[str, object] | None = None
        if apply:
            self._report("Reconciling recording index", 0, None)
            recording_health = self.recorder.storage_index_health(
                full=full,
                cancel_event=self.cancel_event,
                progress=self._report,
            )
            index_repairs = self.recorder.reconcile_storage_index(
                full=full,
                cancel_event=self.cancel_event,
                progress=self._report,
                health=recording_health,
            )
            repairs.update(index_repairs)
            self._report("Checking a bounded recording metadata batch", 0, 20)
            repairs.update(self.recorder.maintain_historical_metadata(limit=20))
            unindexed_paths = {
                str(path) for path in recording_health.get("unindexed_files", [])
            }
            remaining_unindexed = sorted(
                unindexed_paths - self.recorder.indexed_path_subset(unindexed_paths)
            )
            original_stale = {
                str(path) for path in recording_health.get("missing_index_files", [])
            }
            remaining_stale = sorted(self.recorder.indexed_path_subset(original_stale))
            repaired_recording_health = self._repaired_recording_health(
                recording_health,
                repairs,
                remaining_unindexed=remaining_unindexed,
                remaining_stale=remaining_stale,
            )
            repairs.update(self._clear_missing_references(full=full))
        summary = self._scan(full=full, recording_health=repaired_recording_health)
        if apply and reclaim_orphans and full:
            repairs.update(
                self._reclaim_orphan_media(
                    min_age_seconds=min_age,
                    dry_run=reclaim_dry_run,
                )
            )
            if not reclaim_dry_run:
                deleted = int(repairs.get("orphan_media_deleted", 0) or 0)
                deleted_bytes = int(repairs.get("orphan_media_bytes_deleted", 0) or 0)
                summary = {
                    **summary,
                    "orphan_media_files": max(
                        0, int(summary.get("orphan_media_files", 0) or 0) - deleted
                    ),
                    "orphan_media_bytes": max(
                        0, int(summary.get("orphan_media_bytes", 0) or 0) - deleted_bytes
                    ),
                }
        note = (
            "No changes were made. Run Repair to reconcile the local databases."
            if not apply
            else (
                "Repairs completed from one recording-library snapshot. Only confirmed-missing "
                "index rows and media links were cleared. Recordings created or removed after "
                "that snapshot are reconciled continuously. Incident, motion-audit, and face "
                "history was preserved."
            )
        )
        if apply and reclaim_orphans and full:
            if reclaim_dry_run:
                note += (
                    " Orphan media reclaim was requested in dry-run mode; "
                    "candidates were counted but no files were deleted."
                )
            else:
                note += (
                    " Age-gated unreferenced incident snapshots and motion samples "
                    "were deleted when reclaim_orphans was applied."
                )
        elif reclaim_orphans and not (apply and full):
            note += (
                " Orphan media reclaim requires apply=true and full=true; "
                "it was skipped."
            )
        return {
            "mode": "repair" if apply else "scan",
            "full": full,
            "reclaim_orphans": reclaim_orphans,
            "reclaim_dry_run": reclaim_dry_run,
            "orphan_min_age_seconds": min_age,
            "generated_at": _utc_now(),
            "summary": summary,
            "repairs": repairs,
            "note": note,
        }

    @staticmethod
    def _repaired_recording_health(
        health: dict[str, object],
        repairs: dict[str, int],
        *,
        remaining_unindexed: list[str],
        remaining_stale: list[str],
    ) -> dict[str, object]:
        """Describe the reconciled state of the exact storage snapshot used by repair."""
        stale_removed = int(repairs.get("stale_index_rows_removed", 0) or 0)
        indexed_count = int(health.get("indexed_recordings", 0) or 0)
        added_count = int(repairs.get("recordings_reindexed", 0) or 0)
        return {
            **health,
            "indexed_recordings": max(0, indexed_count - stale_removed + added_count),
            "missing_index_files": remaining_stale,
            "unindexed_files": remaining_unindexed,
            "recording_snapshot_reused": True,
        }

    def _raise_if_cancelled(self) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise InterruptedError("storage maintenance was cancelled")

    def _report(self, phase: str, current: int, total: int | None) -> None:
        self._raise_if_cancelled()
        if self.progress:
            self.progress(phase, current, total)

    def _connect(self) -> sqlite3.Connection:
        connection = connect_main_database(
            self.database_path, timeout=10.0, write_lock=self._database_write_lock
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 10000")
        return connection

    def _media_path(self, path_value: object) -> Path:
        raw_path = str(path_value or "").strip()
        path = Path(raw_path)
        return path if path.is_absolute() else self.storage_dir / path

    def _media_verdict(self, path_value: object) -> str:
        path = self._media_path(path_value)
        checker = getattr(self.recorder, "_file_verdict", None)
        if checker is not None:
            return checker(path)
        presence = path_presence(path)
        if presence == "present":
            return "present"
        if presence == "missing":
            return "confirmed_absent"
        return "unknown"

    def _missing(self, path_value: object) -> bool:
        raw_path = str(path_value or "").strip()
        return bool(raw_path) and self._media_verdict(raw_path) == "confirmed_absent"

    def _media_location_blocks(self, path_value: object, *, expected: str) -> bool:
        """Refuse a destructive step unless the expected volume confirms *expected*.

        ``expected`` is "confirmed_absent" before clearing a reference and
        "present" before deleting a file, so a file that reappears (or a
        verdict that disagrees with the earlier stat) is never acted on.
        Both checks must pass. The volume gate confirms the file against the
        expected disk; the registry state covers what the gate does not judge
        (a disabled location, a required mount that is absent) and keeps
        repair from acting where every other media writer already refuses.
        """
        if self._media_verdict(path_value) != expected:
            return True
        return not self._media_location_confirmed(path_value)

    def _media_location_confirmed(self, path_value: object) -> bool:
        """Return whether every location containing the path reports its volume present.

        Every containing location is checked, so a nested root on a disk that
        is absent is not masked by an online parent location. A path outside
        every location is left to the volume gate, which refuses it when the
        recorder has the registry.
        """
        if self.media_storage is None:
            return True
        try:
            resolved = self._media_path(path_value).resolve(strict=False)
            for location_id, root in self.media_storage._roots.items():
                try:
                    resolved.relative_to(root)
                except ValueError:
                    continue
                if self.media_storage.status(location_id).state not in VOLUME_CONFIRMED_LOCATION_STATES:
                    return False
        except OSError:
            return False
        return True

    def _display_path(self, path_value: object) -> str:
        path = self._media_path(path_value)
        try:
            return str(path.resolve().relative_to(self.storage_dir))
        except ValueError:
            if self.media_storage is not None:
                location_id = self.media_storage.location_id_for(path)
                if location_id is not None:
                    location_root = self.media_storage.status(location_id).path
                    return f"{location_id}:{path.resolve().relative_to(location_root)}"
            return str(path)

    def _role_roots(self, role: MediaStorageRole, fallback: str) -> list[Path]:
        if self.media_storage is None:
            return [self.storage_dir / fallback]
        return list(dict.fromkeys(self.media_storage.roots_for(role)))

    def _path_key(self, path_value: object) -> str:
        return str(self._media_path(path_value).absolute())

    def _media_references(self, *, limit: int | None = None) -> tuple[list[dict[str, object]], set[str]]:
        references: list[dict[str, object]] = []
        known_paths: set[str] = set()
        suffix = f" ORDER BY id DESC LIMIT {max(1, int(limit))}" if limit is not None else ""
        with self._connect() as connection:
            for row in connection.execute(
                f"SELECT id, camera_id, snapshot_path, recording_path FROM events{suffix}"
            ):
                self._raise_if_cancelled()
                for kind, column in (("event_snapshot", "snapshot_path"), ("event_recording", "recording_path")):
                    path = str(row[column] or "")
                    if path:
                        known_paths.add(self._path_key(path))
                    if path:
                        references.append({
                            "table": "events", "id": int(row["id"]), "camera_id": str(row["camera_id"]),
                            "kind": kind, "column": column, "path": path,
                        })
            for row in connection.execute(
                f"SELECT id, camera_id, snapshot_path FROM motion_audits WHERE snapshot_path != ''{suffix}"
            ):
                self._raise_if_cancelled()
                path = str(row["snapshot_path"] or "")
                known_paths.add(self._path_key(path))
                references.append({
                    "table": "motion_audits", "id": int(row["id"]), "camera_id": str(row["camera_id"]),
                    "kind": "motion_snapshot", "column": "snapshot_path", "path": path,
                })
            face_table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'face_observations'"
            ).fetchone()
            if face_table:
                for row in connection.execute(
                    f"SELECT id, camera_id, snapshot_path FROM face_observations WHERE snapshot_path != ''{suffix}"
                ):
                    self._raise_if_cancelled()
                    path = str(row["snapshot_path"] or "")
                    known_paths.add(self._path_key(path))
                    references.append({
                        "table": "face_observations", "id": int(row["id"]), "camera_id": str(row["camera_id"]),
                        "kind": "face_snapshot", "column": "snapshot_path", "path": path,
                    })
            self._add_durable_snapshot_paths(connection, known_paths)
        return references, known_paths

    def _add_durable_snapshot_paths(
        self,
        connection: sqlite3.Connection,
        known_paths: set[str],
    ) -> None:
        """Keep scene, gallery, and acquisition images out of orphan reclaim.

        Repair candidate lists stay limited to events, motion audits, and
        faces. These extra tables only protect files from deletion.
        """
        existing = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        for table in _DURABLE_SNAPSHOT_TABLES:
            if table not in existing:
                continue
            for row in connection.execute(
                f"SELECT snapshot_path FROM {table} WHERE snapshot_path != ''"
            ):
                self._raise_if_cancelled()
                path = str(row[0] or "")
                if path:
                    known_paths.add(self._path_key(path))
        if "event_cover_requirements" not in existing:
            return
        for row in connection.execute(
            """
            SELECT json_extract(payload_json, '$.snapshot_path')
            FROM event_cover_requirements
            WHERE state = 'pending'
              AND deadline_epoch > unixepoch()
              AND json_extract(payload_json, '$.snapshot_path') IS NOT NULL
            """
        ):
            self._raise_if_cancelled()
            path = str(row[0] or "")
            if path:
                known_paths.add(self._path_key(path))

    def _scan(
        self,
        *,
        full: bool,
        recording_health: dict[str, object] | None = None,
    ) -> dict[str, object]:
        reference_limit = None if full else QUICK_MEDIA_REFERENCE_LIMIT
        self._report("Reading media references", 0, reference_limit)
        all_references, known_paths = self._media_references(limit=reference_limit)
        if recording_health is None:
            self._report("Checking recording index", 0, None)
            recording_health = self.recorder.storage_index_health(
                full=full,
                cancel_event=self.cancel_event,
                progress=self._report,
            )
        else:
            self._report(
                "Using repaired recording snapshot",
                int(recording_health.get("recording_files", 0) or 0),
                int(recording_health.get("recording_files", 0) or 0),
            )
        recording_health = dict(recording_health)
        files_by_source = recording_health.pop("files_by_source", {})
        recording_paths = {
            self._path_key(path)
            for files in files_by_source.values()
            for path in files
        }
        missing_index_files = list(recording_health.pop("missing_index_files", []))
        unindexed_files = list(recording_health.pop("unindexed_files", []))
        media_files: list[Path] = []
        if full:
            media_files = self._walk_incident_media_files()
            media_paths = {self._path_key(path) for path in media_files}
            candidate_references = [
                reference for reference in all_references
                if self._path_key(reference["path"]) not in (
                    recording_paths if reference["kind"] == "event_recording" else media_paths
                )
            ]
            # Walk membership only nominates candidates. Confirm absence so an
            # incomplete NFS walk cannot report or clear valid media links.
            references = []
            for index, reference in enumerate(candidate_references, start=1):
                self._raise_if_cancelled()
                if self._missing(reference["path"]):
                    references.append(reference)
                if index % 100 == 0:
                    self._report(
                        "Confirming missing media references",
                        index,
                        len(candidate_references),
                    )
        else:
            references = []
            for index, reference in enumerate(all_references, start=1):
                self._raise_if_cancelled()
                if self._missing(reference["path"]):
                    references.append(reference)
                if index % 100 == 0:
                    self._report("Checking recent media references", index, len(all_references))
        per_camera: dict[str, dict[str, int]] = {}
        counts = {
            "event_snapshot": 0,
            "event_recording": 0,
            "motion_snapshot": 0,
            "face_snapshot": 0,
        }
        for reference in references:
            kind = str(reference["kind"])
            counts[kind] += 1
            camera_counts = per_camera.setdefault(str(reference["camera_id"]), {})
            camera_counts[kind] = camera_counts.get(kind, 0) + 1
        for kind, paths in (("recording_index_missing", missing_index_files), ("recording_unindexed", unindexed_files)):
            for path in paths:
                camera_id = self._recording_camera_id(path)
                camera_counts = per_camera.setdefault(camera_id, {})
                camera_counts[kind] = camera_counts.get(kind, 0) + 1

        orphan_files = self._filter_orphan_media(
            media_files,
            known_paths,
            min_age_seconds=RECENT_MEDIA_SECONDS,
        )
        orphan_bytes = sum(self._file_size(path) for path in orphan_files)
        cache_bytes = None
        if full:
            clip_roots = self._role_roots("clips", "event_clips")
            cache_bytes = sum(self._directory_size(path) for path in clip_roots)
            cache_bytes += sum(
                self._directory_size(self.storage_dir / name)
                for name in ("playback-cache", "hls")
            )
        self._report("Reading storage capacity", 1, 1)
        usage = shutil.disk_usage(self.storage_dir)
        locations = (
            self.media_storage.payload()["locations"]
            if self.media_storage is not None
            else []
        )
        return {
            "scan_complete": bool(recording_health.get("scan_complete", full)),
            "reference_rows_scanned": len(all_references),
            "storage_total_bytes": usage.total,
            "storage_used_bytes": usage.used,
            "storage_free_bytes": usage.free,
            "media_locations": locations,
            **recording_health,
            "missing_index_rows": len(missing_index_files),
            "unindexed_recording_files": len(unindexed_files),
            "missing_event_snapshots": counts["event_snapshot"],
            "missing_event_recordings": counts["event_recording"],
            "missing_motion_snapshots": counts["motion_snapshot"],
            "missing_face_snapshots": counts["face_snapshot"],
            "orphan_media_files": len(orphan_files),
            "orphan_media_bytes": orphan_bytes,
            "regenerable_cache_bytes": cache_bytes,
            "per_camera": per_camera,
            "missing_reference_samples": [
                {
                    key: (self._display_path(value) if key == "path" else value)
                    for key, value in item.items() if key not in {"table", "column"}
                }
                for item in references[:MEDIA_SAMPLE_LIMIT]
            ],
            "orphan_media_samples": [self._display_path(path) for path in orphan_files[:MEDIA_SAMPLE_LIMIT]],
            "missing_index_samples": [self._display_path(path) for path in missing_index_files[:MEDIA_SAMPLE_LIMIT]],
            "unindexed_samples": [self._display_path(path) for path in unindexed_files[:MEDIA_SAMPLE_LIMIT]],
        }

    def _recording_camera_id(self, path_value: object) -> str:
        path = self._media_path(path_value)
        try:
            parts = path.resolve().relative_to(self.storage_dir / "recordings").parts
        except ValueError:
            return "Unknown camera"
        return parts[0] if parts else "Unknown camera"

    def _walk_incident_media_files(self) -> list[Path]:
        """Walk snapshot and motion-sample roots only (never recordings/caches)."""
        media_files: list[Path] = []
        media_roots = [
            *self._role_roots("snapshots", "snapshots"),
            *self._role_roots("motion_audits", "motion_samples"),
        ]
        for directory in dict.fromkeys(media_roots):
            if not directory.exists():
                continue
            for index, path in enumerate(directory.rglob("*"), start=1):
                self._raise_if_cancelled()
                if path.is_file():
                    media_files.append(path)
                if index % 500 == 0:
                    self._report("Scanning all incident media", index, None)
        return media_files

    def _filter_orphan_media(
        self,
        media_files: list[Path],
        known_paths: set[str],
        *,
        min_age_seconds: float,
    ) -> list[Path]:
        orphan_files: list[Path] = []
        now = datetime.now(timezone.utc).timestamp()
        for path in media_files:
            if self._path_key(path) in known_paths:
                continue
            try:
                if now - path.stat().st_mtime < min_age_seconds:
                    continue
            except OSError:
                continue
            orphan_files.append(path)
        return orphan_files

    def _reclaim_orphan_media(
        self,
        *,
        min_age_seconds: float,
        dry_run: bool,
    ) -> dict[str, int]:
        """Delete or count age-gated unreferenced incident media files."""
        self._report("Reclaiming orphan incident media", 0, None)
        _, known_paths = self._media_references(limit=None)
        media_files = self._walk_incident_media_files()
        candidates = self._filter_orphan_media(
            media_files,
            known_paths,
            min_age_seconds=min_age_seconds,
        )
        candidate_count = 0
        candidate_bytes = 0
        deleted = 0
        deleted_bytes = 0
        skipped = 0
        for index, path in enumerate(candidates, start=1):
            self._raise_if_cancelled()
            if index % 100 == 0:
                self._report("Reclaiming orphan incident media", index, len(candidates))
            presence = path_presence(path)
            if presence != "present" or self._media_location_blocks(path, expected="present"):
                skipped += 1
                continue
            size = self._file_size(path)
            candidate_count += 1
            candidate_bytes += size
            if dry_run:
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                skipped += 1
                continue
            deleted += 1
            deleted_bytes += size
        return {
            "orphan_media_reclaim_candidates": candidate_count,
            "orphan_media_reclaim_candidate_bytes": candidate_bytes,
            "orphan_media_deleted": deleted,
            "orphan_media_bytes_deleted": deleted_bytes,
            "orphan_media_reclaim_skipped": skipped,
        }

    def _clear_missing_references(self, *, full: bool) -> dict[str, int]:
        references, _ = self._media_references(limit=None if full else QUICK_MEDIA_REFERENCE_LIMIT)
        missing: list[dict[str, object]] = []
        skipped = 0
        for index, reference in enumerate(references, start=1):
            self._raise_if_cancelled()
            presence = path_presence(self._media_path(reference["path"]))
            if presence == "missing":
                if self._media_location_blocks(reference["path"], expected="confirmed_absent"):
                    skipped += 1
                else:
                    missing.append(reference)
            elif presence == "unknown":
                skipped += 1
            if index % 100 == 0:
                self._report("Checking repair candidates", index, len(references))
        counts = {"events": 0, "motion_audits": 0, "face_observations": 0}
        with self._connect() as connection:
            for reference in missing:
                self._raise_if_cancelled()
                table = str(reference["table"])
                column = str(reference["column"])
                if table not in counts or column not in {"snapshot_path", "recording_path"}:
                    continue
                cursor = connection.execute(
                    f"UPDATE {table} SET {column} = '' WHERE id = ? AND {column} = ?",
                    (int(reference["id"]), str(reference["path"])),
                )
                counts[table] += max(0, cursor.rowcount)
        return {
            "event_media_references_cleared": counts["events"],
            "motion_sample_references_cleared": counts["motion_audits"],
            "face_media_references_cleared": counts["face_observations"],
            "media_references_skipped": skipped,
        }

    @staticmethod
    def _file_size(path: Path) -> int:
        try:
            return path.stat().st_size
        except OSError:
            return 0

    def _directory_size(self, directory: Path) -> int:
        if not directory.exists():
            return 0
        total = 0
        for index, path in enumerate(directory.rglob("*"), start=1):
            self._raise_if_cancelled()
            if path.is_file():
                total += self._file_size(path)
            if index % 500 == 0:
                self._report("Measuring regenerable cache", index, None)
        return total


class StorageMaintenanceRunner:
    """Run one storage reconciliation job at a time outside request threads."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: dict[str, object] = {"status": "idle"}
        self._cancel_event: threading.Event | None = None
        self._thread: threading.Thread | None = None

    def status(self) -> dict[str, object]:
        with self._lock:
            return copy.deepcopy(self._state)

    def start(
        self,
        factory: Callable[[threading.Event, Callable[[str, int, int | None], None]], StorageReconciler],
        *,
        apply: bool,
        full: bool = False,
        reclaim_orphans: bool = False,
        reclaim_dry_run: bool = True,
        orphan_min_age_seconds: float | None = None,
    ) -> dict[str, object]:
        with self._lock:
            if self._state.get("status") in {"running", "cancelling"}:
                raise RuntimeError("storage maintenance is already running")
            cancel_event = threading.Event()
            self._cancel_event = cancel_event
            self._state = {
                "status": "running",
                "mode": "repair" if apply else "scan",
                "full": full,
                "reclaim_orphans": reclaim_orphans,
                "reclaim_dry_run": reclaim_dry_run,
                "orphan_min_age_seconds": (
                    DEFAULT_ORPHAN_MIN_AGE_SECONDS
                    if orphan_min_age_seconds is None
                    else float(orphan_min_age_seconds)
                ),
                "started_at": _utc_now(),
                "progress": {"phase": "Starting", "current": 0, "total": None},
            }
            thread = threading.Thread(
                target=self._run,
                args=(
                    factory,
                    apply,
                    full,
                    reclaim_orphans,
                    reclaim_dry_run,
                    orphan_min_age_seconds,
                    cancel_event,
                ),
                name="storage-maintenance",
                daemon=True,
            )
            self._thread = thread
            try:
                # Start while holding the state lock so stop() cannot observe a
                # published-but-not-yet-started thread and incorrectly declare
                # the job stopped.
                thread.start()
            except BaseException:
                self._thread = None
                self._cancel_event = None
                self._state = {"status": "idle"}
                raise
        return self.status()

    def cancel(self) -> dict[str, object]:
        with self._lock:
            if self._state.get("status") not in {"running", "cancelling"} or self._cancel_event is None:
                raise RuntimeError("storage maintenance is not running")
            self._cancel_event.set()
            self._state = {**self._state, "status": "cancelling"}
            return copy.deepcopy(self._state)

    def stop(self, timeout: float = 5.0) -> bool:
        """Cancel an active job and wait briefly for cooperative shutdown."""
        with self._lock:
            thread = self._thread
            cancel_event = self._cancel_event
            if thread is None or not thread.is_alive():
                return True
            if cancel_event is not None:
                cancel_event.set()
                self._state = {**self._state, "status": "cancelling"}
        if thread is threading.current_thread():
            return False
        thread.join(timeout=max(0.0, float(timeout)))
        return not thread.is_alive()

    def _update_progress(self, phase: str, current: int, total: int | None) -> None:
        with self._lock:
            if self._state.get("status") not in {"running", "cancelling"}:
                return
            self._state = {
                **self._state,
                "progress": {"phase": phase, "current": max(0, current), "total": total},
            }

    def _run(
        self,
        factory: Callable[[threading.Event, Callable[[str, int, int | None], None]], StorageReconciler],
        apply: bool,
        full: bool,
        reclaim_orphans: bool,
        reclaim_dry_run: bool,
        orphan_min_age_seconds: float | None,
        cancel_event: threading.Event,
    ) -> None:
        min_age = (
            DEFAULT_ORPHAN_MIN_AGE_SECONDS
            if orphan_min_age_seconds is None
            else float(orphan_min_age_seconds)
        )
        try:
            result = factory(cancel_event, self._update_progress).run(
                apply=apply,
                full=full,
                reclaim_orphans=reclaim_orphans,
                reclaim_dry_run=reclaim_dry_run,
                orphan_min_age_seconds=orphan_min_age_seconds,
            )
        except InterruptedError:
            state: dict[str, object] = {
                "status": "cancelled",
                "mode": "repair" if apply else "scan",
                "full": full,
                "reclaim_orphans": reclaim_orphans,
                "reclaim_dry_run": reclaim_dry_run,
                "orphan_min_age_seconds": min_age,
                "finished_at": _utc_now(),
            }
        except BaseException as error:
            LOGGER.exception("Storage maintenance failed")
            state = {
                "status": "failed",
                "mode": "repair" if apply else "scan",
                "full": full,
                "reclaim_orphans": reclaim_orphans,
                "reclaim_dry_run": reclaim_dry_run,
                "orphan_min_age_seconds": min_age,
                "finished_at": _utc_now(),
                "error": str(error),
            }
        else:
            state = {
                "status": "complete",
                "mode": "repair" if apply else "scan",
                "full": full,
                "reclaim_orphans": reclaim_orphans,
                "reclaim_dry_run": reclaim_dry_run,
                "orphan_min_age_seconds": min_age,
                "finished_at": _utc_now(),
                "result": result,
            }
        with self._lock:
            if self._cancel_event is cancel_event:
                self._state = state
                self._cancel_event = None
            if self._thread is threading.current_thread():
                self._thread = None
