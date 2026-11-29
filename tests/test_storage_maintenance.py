from __future__ import annotations

import errno
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from survng.app.events import EventStore
from survng.app.faces import FaceStore
from survng.app.manager import AppManager
from survng.app.operations_routes import (
    OperationsRouteDependencies,
    StorageMaintenanceRequest,
    create_operations_router,
)
from survng.app.recorder import Recorder
from survng.app import storage_maintenance
from survng.app.storage_maintenance import (
    DEFAULT_ORPHAN_MIN_AGE_SECONDS,
    StorageMaintenanceRunner,
    StorageReconciler,
)
from survng.app.config import (
    AppConfig,
    MediaStorageConfig,
    MediaStorageLocationConfig,
    primary_media_location,
)
from survng.app.media_storage import MediaStorageRegistry
from survng.app.volume_identity import WITNESS_NAME


class StorageReconcilerTest(unittest.TestCase):
    def test_full_scan_includes_external_snapshot_and_motion_roots(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            storage = root / "media"
            external = root / "external"
            storage.mkdir()
            external.mkdir()
            registry = MediaStorageRegistry(
                storage,
                MediaStorageConfig(locations=[MediaStorageLocationConfig(
                    id="archive",
                    path=str(external),
                    roles=["snapshots", "motion_audits"],
                )]),
            )
            events = EventStore(storage, database_dir=root / "database", media_storage=registry)
            recorder = Recorder(
                "ffmpeg",
                storage,
                segment_seconds=10,
                index_dir=root / "recording-index",
            )
            referenced = external / "snapshots" / "gate" / "known.webp"
            referenced.parent.mkdir(parents=True)
            referenced.write_bytes(b"image")
            events.add_event("gate", "object", snapshot_path=str(referenced))
            orphan = external / "motion_samples" / "gate" / "orphan.webp"
            orphan.parent.mkdir(parents=True)
            orphan.write_bytes(b"orphan")
            old = time.time() - 120
            os.utime(orphan, (old, old))

            summary = StorageReconciler(
                storage,
                events.db_path,
                recorder,
                media_storage=registry,
            ).run(full=True)["summary"]

            self.assertEqual(summary["missing_event_snapshots"], 0)
            self.assertEqual(summary["orphan_media_files"], 1)
            self.assertEqual(summary["orphan_media_samples"], [
                "archive:motion_samples/gate/orphan.webp"
            ])
            self.assertEqual(summary["media_locations"][0]["id"], "archive")

    def test_scan_and_repair_preserve_history_and_reconcile_recording_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            storage = root / "media"
            database = root / "database"
            index = root / "recording-index"
            storage.mkdir()
            events = EventStore(storage, database_dir=database)
            FaceStore(storage, start_recognition=False, database_dir=database)
            recorder = Recorder("ffmpeg", storage, segment_seconds=10, index_dir=index)

            known_snapshot = storage / "snapshots" / "gate" / "known.jpg"
            known_snapshot.parent.mkdir(parents=True)
            known_snapshot.write_bytes(b"image")
            orphan_snapshot = storage / "snapshots" / "gate" / "orphan.jpg"
            orphan_snapshot.write_bytes(b"orphan")
            old = time.time() - 120
            orphan_snapshot.touch()
            orphan_snapshot.chmod(0o600)
            os.utime(orphan_snapshot, (old, old))

            missing_snapshot = storage / "snapshots" / "gate" / "deleted.jpg"
            missing_recording = storage / "recordings" / "gate" / "main" / "deleted.mp4"
            event_id = events.add_event(
                "gate", "object", snapshot_path=str(missing_snapshot),
                recording_path=str(missing_recording),
            )["id"]
            events.add_event("gate", "object", snapshot_path=str(known_snapshot))
            with sqlite3.connect(events.db_path) as connection:
                connection.execute(
                    "INSERT INTO motion_audits(camera_id, snapshot_path, created_at, mode, sensitivity, score, threshold, reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    ("gate", str(storage / "motion_samples" / "missing.jpg"), "2026-01-01T00:00:00+00:00", "audit", "balanced", 0.1, 0.5, "test"),
                )
                connection.execute(
                    "INSERT INTO face_observations(event_id, object_index, camera_id, snapshot_path, box_json, observed_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (event_id, 0, "gate", str(missing_snapshot), "{}", "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
                )

            hour = storage / "recordings" / "gate" / "main" / "2026-01-01" / "00"
            hour.mkdir(parents=True)
            unindexed = hour / "20260101-000000.mp4"
            unindexed.write_bytes(b"segment")
            stale = hour / "20260101-000010.mp4"
            stale.write_bytes(b"gone")
            recorder._store_recording_rows("gate", "main", recorder._recording_rows_for_files("gate", "main", [stale]))
            stale.unlink()

            reconciler = StorageReconciler(storage, events.db_path, recorder)
            scan = reconciler.run(full=True)
            summary = scan["summary"]
            self.assertEqual(summary["missing_event_snapshots"], 1)
            self.assertEqual(summary["missing_event_recordings"], 1)
            self.assertEqual(summary["missing_motion_snapshots"], 1)
            self.assertEqual(summary["missing_face_snapshots"], 1)
            self.assertEqual(summary["orphan_media_files"], 1)
            self.assertEqual(summary["missing_index_rows"], 1)
            self.assertEqual(summary["unindexed_recording_files"], 1)
            self.assertEqual(summary["missing_index_samples"], ["recordings/gate/main/2026-01-01/00/20260101-000010.mp4"])
            self.assertEqual(summary["unindexed_samples"], ["recordings/gate/main/2026-01-01/00/20260101-000000.mp4"])

            with patch.object(recorder, "storage_index_health", wraps=recorder.storage_index_health) as health:
                repaired = reconciler.run(apply=True, full=True)
            self.assertEqual(health.call_count, 1)
            self.assertEqual(repaired["repairs"]["stale_index_rows_removed"], 1)
            self.assertEqual(repaired["repairs"]["recordings_reindexed"], 1)
            self.assertEqual(repaired["repairs"]["event_media_references_cleared"], 2)
            self.assertEqual(repaired["repairs"]["motion_sample_references_cleared"], 1)
            self.assertEqual(repaired["repairs"]["face_media_references_cleared"], 1)
            self.assertEqual(repaired["summary"]["missing_index_rows"], 0)
            self.assertEqual(repaired["summary"]["unindexed_recording_files"], 0)
            self.assertTrue(repaired["summary"]["recording_snapshot_reused"])
            with sqlite3.connect(events.db_path) as connection:
                row = connection.execute(
                    "SELECT snapshot_path, recording_path FROM events WHERE id = ?", (event_id,)
                ).fetchone()
                self.assertEqual(row, ("", ""))
                self.assertEqual(connection.execute("SELECT count(*) FROM events").fetchone()[0], 2)
            with recorder._index_connection() as connection:
                paths = {str(row[0]) for row in connection.execute("SELECT path FROM recordings")}
            self.assertEqual(paths, {str(unindexed)})
            self.assertTrue(orphan_snapshot.is_file())

    def test_runner_rejects_overlapping_jobs(self) -> None:
        runner = StorageMaintenanceRunner()
        blocker = __import__("threading").Event()

        class BlockingReconciler:
            def run(self, *, apply: bool = False, full: bool = False, **_kwargs) -> dict[str, object]:
                blocker.wait(1)
                return {"mode": "repair" if apply else "scan"}

        factory = lambda _cancel, _progress: BlockingReconciler()
        runner.start(factory, apply=False)
        with self.assertRaisesRegex(RuntimeError, "already running"):
            runner.start(factory, apply=True)
        blocker.set()
        deadline = time.time() + 1
        while runner.status()["status"] == "running" and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(runner.status()["status"], "complete")

    def test_runner_cancels_active_job(self) -> None:
        runner = StorageMaintenanceRunner()

        class CancellableReconciler:
            def __init__(self, cancelled) -> None:
                self.cancelled = cancelled

            def run(self, *, apply: bool = False, full: bool = False, **_kwargs) -> dict[str, object]:
                while not self.cancelled.wait(0.01):
                    pass
                raise InterruptedError("cancelled")

        runner.start(lambda cancelled, _progress: CancellableReconciler(cancelled), apply=False, full=True)
        state = runner.cancel()
        self.assertEqual(state["status"], "cancelling")
        deadline = time.time() + 1
        while runner.status()["status"] == "cancelling" and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(runner.status()["status"], "cancelled")

    def test_runner_stop_cancels_and_joins_active_job(self) -> None:
        runner = StorageMaintenanceRunner()

        class CancellableReconciler:
            def __init__(self, cancelled) -> None:
                self.cancelled = cancelled

            def run(self, *, apply: bool = False, full: bool = False, **_kwargs) -> dict[str, object]:
                self.cancelled.wait(1)
                raise InterruptedError("cancelled")

        runner.start(
            lambda cancelled, _progress: CancellableReconciler(cancelled),
            apply=False,
        )

        self.assertTrue(runner.stop(timeout=1.0))
        self.assertEqual(runner.status()["status"], "cancelled")

    def test_runner_status_does_not_expose_mutable_internal_progress(self) -> None:
        runner = StorageMaintenanceRunner()
        blocker = threading.Event()

        class BlockingReconciler:
            def run(self, *, apply: bool = False, full: bool = False, **_kwargs) -> dict[str, object]:
                blocker.wait(1)
                return {}

        runner.start(lambda _cancel, _progress: BlockingReconciler(), apply=False)
        state = runner.status()
        state["progress"]["phase"] = "tampered"

        self.assertEqual(runner.status()["progress"]["phase"], "Starting")
        blocker.set()
        self.assertTrue(runner.stop(timeout=1.0))

    def test_runner_start_failure_restores_idle_state(self) -> None:
        runner = StorageMaintenanceRunner()
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("no thread")):
            with self.assertRaisesRegex(RuntimeError, "no thread"):
                runner.start(lambda _cancel, _progress: object(), apply=False)

        self.assertEqual(runner.status(), {"status": "idle"})
        self.assertTrue(runner.stop())

    def test_repair_reports_unindexable_recording_as_still_unindexed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            storage = root / "media"
            database = root / "database"
            index = root / "recording-index"
            storage.mkdir()
            events = EventStore(storage, database_dir=database)
            recorder = Recorder("ffmpeg", storage, segment_seconds=10, index_dir=index)
            hour = storage / "recordings" / "gate" / "main" / "2026-01-01" / "00"
            hour.mkdir(parents=True)
            malformed = hour / "not-a-segment.mp4"
            malformed.write_bytes(b"segment")
            old = time.time() - 120
            os.utime(malformed, (old, old))

            repaired = StorageReconciler(storage, events.db_path, recorder).run(
                apply=True,
                full=True,
            )

        self.assertEqual(repaired["repairs"]["recordings_reindexed"], 0)
        self.assertEqual(repaired["summary"]["unindexed_recording_files"], 1)

    def test_repair_then_fresh_scan_stays_clean_after_confirmed_fixes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            storage = root / "media"
            database = root / "database"
            index = root / "recording-index"
            storage.mkdir()
            events = EventStore(storage, database_dir=database)
            recorder = Recorder("ffmpeg", storage, segment_seconds=10, index_dir=index)

            missing_snapshot = storage / "snapshots" / "gate" / "deleted.jpg"
            event_id = events.add_event(
                "gate", "object", snapshot_path=str(missing_snapshot),
            )["id"]
            hour = storage / "recordings" / "gate" / "main" / "2026-01-01" / "00"
            hour.mkdir(parents=True)
            unindexed = hour / "20260101-000000.mp4"
            unindexed.write_bytes(b"segment")
            stale = hour / "20260101-000010.mp4"
            stale.write_bytes(b"gone")
            recorder._store_recording_rows(
                "gate", "main", recorder._recording_rows_for_files("gate", "main", [stale])
            )
            stale.unlink()

            reconciler = StorageReconciler(storage, events.db_path, recorder)
            repaired = reconciler.run(apply=True, full=True)
            fresh = reconciler.run(full=True)

            self.assertEqual(repaired["summary"]["missing_index_rows"], 0)
            self.assertEqual(repaired["summary"]["unindexed_recording_files"], 0)
            self.assertEqual(fresh["summary"]["missing_index_rows"], 0)
            self.assertEqual(fresh["summary"]["unindexed_recording_files"], 0)
            self.assertEqual(fresh["summary"]["missing_event_snapshots"], 0)
            with sqlite3.connect(events.db_path) as connection:
                row = connection.execute(
                    "SELECT snapshot_path FROM events WHERE id = ?", (event_id,)
                ).fetchone()
                self.assertEqual(row[0], "")

    def test_full_scan_does_not_report_present_media_omitted_from_walk(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            storage = root / "media"
            database = root / "database"
            storage.mkdir()
            events = EventStore(storage, database_dir=database)
            recorder = Recorder("ffmpeg", storage, segment_seconds=10, index_dir=root / "index")
            present = storage / "snapshots" / "gate" / "present.jpg"
            present.parent.mkdir(parents=True)
            present.write_bytes(b"image")
            events.add_event("gate", "object", snapshot_path=str(present))

            reconciler = StorageReconciler(storage, events.db_path, recorder)
            real_rglob = Path.rglob

            def hide_present(self, pattern):
                for path in real_rglob(self, pattern):
                    if path == present:
                        continue
                    yield path

            with patch.object(Path, "rglob", hide_present):
                summary = reconciler.run(full=True)["summary"]
                repaired = reconciler.run(apply=True, full=True)

            self.assertEqual(summary["missing_event_snapshots"], 0)
            self.assertEqual(repaired["repairs"]["event_media_references_cleared"], 0)
            with sqlite3.connect(events.db_path) as connection:
                row = connection.execute("SELECT snapshot_path FROM events").fetchone()
                self.assertTrue(row[0])
                self.assertTrue(str(row[0]).endswith("snapshots/gate/present.jpg"))

    def test_repair_skips_clearing_when_media_location_is_offline(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            storage = root / "media"
            external = root / "external"
            storage.mkdir()
            external.mkdir()
            registry = MediaStorageRegistry(
                storage,
                MediaStorageConfig(locations=[MediaStorageLocationConfig(
                    id="archive",
                    path=str(external),
                    roles=["snapshots"],
                )]),
            )
            events = EventStore(storage, database_dir=root / "database", media_storage=registry)
            recorder = Recorder(
                "ffmpeg",
                storage,
                segment_seconds=10,
                index_dir=root / "index",
            )
            missing = external / "snapshots" / "gate" / "gone.jpg"
            events.add_event("gate", "object", snapshot_path=str(missing))
            offline = registry.status("archive")
            offline_status = type(offline)(
                **{
                    **{field: getattr(offline, field) for field in offline.__dataclass_fields__},
                    "state": "not_mounted",
                    "error": "required mount is absent",
                }
            )

            with patch.object(registry, "status", return_value=offline_status):
                repaired = StorageReconciler(
                    storage,
                    events.db_path,
                    recorder,
                    media_storage=registry,
                ).run(apply=True, full=True)

            self.assertEqual(repaired["repairs"]["event_media_references_cleared"], 0)
            self.assertGreaterEqual(repaired["repairs"]["media_references_skipped"], 1)
            with sqlite3.connect(events.db_path) as connection:
                row = connection.execute("SELECT snapshot_path FROM events").fetchone()
                self.assertEqual(row[0], str(missing))

    def test_orphan_reclaim_dry_run_counts_without_deleting(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            storage = root / "media"
            storage.mkdir()
            events = EventStore(storage, database_dir=root / "database")
            recorder = Recorder(
                "ffmpeg", storage, segment_seconds=10, index_dir=root / "index"
            )
            known = storage / "snapshots" / "gate" / "known.jpg"
            known.parent.mkdir(parents=True)
            known.write_bytes(b"image")
            events.add_event("gate", "object", snapshot_path=str(known))
            orphan = storage / "snapshots" / "gate" / "orphan.jpg"
            orphan.write_bytes(b"orphan")
            old = time.time() - DEFAULT_ORPHAN_MIN_AGE_SECONDS - 60
            os.utime(orphan, (old, old))

            result = StorageReconciler(storage, events.db_path, recorder).run(
                apply=True,
                full=True,
                reclaim_orphans=True,
                reclaim_dry_run=True,
            )

            self.assertEqual(result["repairs"]["orphan_media_reclaim_candidates"], 1)
            self.assertEqual(result["repairs"]["orphan_media_deleted"], 0)
            self.assertTrue(orphan.is_file())
            self.assertIn("dry-run", result["note"])

    def test_orphan_reclaim_deletes_only_old_unreferenced_incident_media(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            storage = root / "media"
            storage.mkdir()
            events = EventStore(storage, database_dir=root / "database")
            recorder = Recorder(
                "ffmpeg", storage, segment_seconds=10, index_dir=root / "index"
            )
            known = storage / "snapshots" / "gate" / "known.jpg"
            known.parent.mkdir(parents=True)
            known.write_bytes(b"image")
            events.add_event("gate", "object", snapshot_path=str(known))
            old_orphan = storage / "snapshots" / "gate" / "old-orphan.jpg"
            old_orphan.write_bytes(b"old")
            young_orphan = storage / "motion_samples" / "gate" / "young.webp"
            young_orphan.parent.mkdir(parents=True)
            young_orphan.write_bytes(b"young")
            recording_orphan = (
                storage / "recordings" / "gate" / "main" / "2026-01-01" / "00" / "loose.mp4"
            )
            recording_orphan.parent.mkdir(parents=True)
            recording_orphan.write_bytes(b"segment")
            old = time.time() - 3600
            young = time.time() - 120
            os.utime(old_orphan, (old, old))
            os.utime(young_orphan, (young, young))
            os.utime(recording_orphan, (old, old))

            result = StorageReconciler(storage, events.db_path, recorder).run(
                apply=True,
                full=True,
                reclaim_orphans=True,
                reclaim_dry_run=False,
                orphan_min_age_seconds=600,
            )

            self.assertEqual(result["repairs"]["orphan_media_deleted"], 1)
            self.assertFalse(old_orphan.exists())
            self.assertTrue(known.is_file())
            self.assertTrue(young_orphan.is_file())
            self.assertTrue(recording_orphan.is_file())
            self.assertEqual(result["summary"]["orphan_media_files"], 1)

    def test_orphan_reclaim_keeps_scene_gallery_and_acquisition_snapshots(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            storage = root / "media"
            storage.mkdir()
            events = EventStore(storage, database_dir=root / "database")
            recorder = Recorder(
                "ffmpeg", storage, segment_seconds=10, index_dir=root / "index"
            )
            cover = storage / "snapshots" / "gate" / "cover.jpg"
            cover.parent.mkdir(parents=True)
            cover.write_bytes(b"cover")
            event_id = events.add_event("gate", "object", snapshot_path=str(cover))["id"]
            gallery = storage / "snapshots" / "gate" / "gallery.jpg"
            asset = storage / "snapshots" / "gate" / "supporting.jpg"
            acquired = storage / "snapshots" / "gate" / "acquired.jpg"
            pending_cover = storage / "snapshots" / "gate" / "pending-cover.jpg"
            orphan = storage / "snapshots" / "gate" / "orphan.jpg"
            for path, payload in (
                (gallery, b"gallery"),
                (asset, b"asset"),
                (acquired, b"acquired"),
                (pending_cover, b"pending"),
                (orphan, b"orphan"),
            ):
                path.write_bytes(payload)
            old = time.time() - 3600
            for path in (gallery, asset, acquired, pending_cover, orphan):
                os.utime(path, (old, old))
            with sqlite3.connect(events.db_path) as connection:
                connection.execute(
                    "INSERT INTO scene_evidence_images("
                    "id, event_id, frame_key, captured_epoch, snapshot_path, payload_json, state"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("gallery-1", event_id, "frame-1", old, str(gallery), "{}", "ready"),
                )
                connection.execute(
                    "INSERT INTO scene_snapshot_assets("
                    "snapshot_path, camera_id, created_at, snapshot_size_bytes"
                    ") VALUES (?, ?, ?, ?)",
                    (str(asset), "gate", "2026-01-01T00:00:00+00:00", asset.stat().st_size),
                )
                connection.execute(
                    "INSERT INTO acquired_samples("
                    "id, camera_id, captured_epoch, source, status, metadata_json, "
                    "snapshot_path, recording_path, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "sample-1", "gate", old, "test", "complete", "{}",
                        str(acquired), "", old,
                    ),
                )
                connection.execute(
                    "INSERT INTO event_cover_requirements("
                    "event_id, state, deadline_epoch, available_at_epoch, payload_json, "
                    "created_at, updated_at"
                    ") VALUES (?, 'pending', ?, ?, json_object('snapshot_path', ?), ?, ?)",
                    (event_id, old + 86400, old, str(pending_cover), old, old),
                )

            result = StorageReconciler(storage, events.db_path, recorder).run(
                apply=True,
                full=True,
                reclaim_orphans=True,
                reclaim_dry_run=False,
                orphan_min_age_seconds=600,
            )

            self.assertEqual(result["repairs"]["orphan_media_deleted"], 1)
            self.assertFalse(orphan.exists())
            self.assertTrue(cover.is_file())
            self.assertTrue(gallery.is_file())
            self.assertTrue(asset.is_file())
            self.assertTrue(acquired.is_file())
            self.assertTrue(pending_cover.is_file())

    def test_orphan_reclaim_skips_when_media_location_is_offline(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            storage = root / "media"
            external = root / "external"
            storage.mkdir()
            external.mkdir()
            registry = MediaStorageRegistry(
                storage,
                MediaStorageConfig(locations=[MediaStorageLocationConfig(
                    id="archive",
                    path=str(external),
                    roles=["snapshots", "motion_audits"],
                )]),
            )
            events = EventStore(
                storage, database_dir=root / "database", media_storage=registry
            )
            recorder = Recorder(
                "ffmpeg", storage, segment_seconds=10, index_dir=root / "index"
            )
            orphan = external / "snapshots" / "gate" / "orphan.jpg"
            orphan.parent.mkdir(parents=True)
            orphan.write_bytes(b"orphan")
            old = time.time() - 3600
            os.utime(orphan, (old, old))
            offline = registry.status("archive")
            offline_status = type(offline)(
                **{
                    **{field: getattr(offline, field) for field in offline.__dataclass_fields__},
                    "state": "not_mounted",
                    "error": "required mount is absent",
                }
            )

            with patch.object(registry, "status", return_value=offline_status):
                result = StorageReconciler(
                    storage,
                    events.db_path,
                    recorder,
                    media_storage=registry,
                ).run(
                    apply=True,
                    full=True,
                    reclaim_orphans=True,
                    reclaim_dry_run=False,
                    orphan_min_age_seconds=600,
                )

            self.assertEqual(result["repairs"]["orphan_media_deleted"], 0)
            self.assertGreaterEqual(result["repairs"]["orphan_media_reclaim_skipped"], 1)
            self.assertTrue(orphan.is_file())

    def test_orphan_reclaim_requires_apply_and_full(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            storage = root / "media"
            storage.mkdir()
            events = EventStore(storage, database_dir=root / "database")
            recorder = Recorder(
                "ffmpeg", storage, segment_seconds=10, index_dir=root / "index"
            )
            orphan = storage / "snapshots" / "gate" / "orphan.jpg"
            orphan.parent.mkdir(parents=True)
            orphan.write_bytes(b"orphan")
            old = time.time() - DEFAULT_ORPHAN_MIN_AGE_SECONDS - 60
            os.utime(orphan, (old, old))

            scan = StorageReconciler(storage, events.db_path, recorder).run(
                reclaim_orphans=True,
                reclaim_dry_run=False,
                full=True,
            )
            self.assertEqual(scan["repairs"]["orphan_media_deleted"], 0)
            self.assertTrue(orphan.is_file())
            self.assertIn("requires apply=true and full=true", scan["note"])


class StorageRepairProductionWiringTest(unittest.TestCase):
    """Repair through the admin route with a real manager's recorder and registry.

    The manager owns one MediaStorageRegistry shared by the recorder's volume
    gate and the reconciler. Each case puts the archive location into one
    failure mode and requires that neither reference clearing nor orphan
    reclaim acts on it; the healthy case must still repair.
    """

    def _repair_through_route(
        self,
        mode: str,
    ) -> tuple[dict[str, object], Path, Path, str]:
        root = Path(tempfile.mkdtemp(dir=self._tmp.name)).resolve()
        media = root / "media"
        external = root / "external"
        media.mkdir()
        external.mkdir()
        archive_path = str(external)
        if mode == "not_mounted_via_symlink":
            (root / "archive-link").symlink_to(external, target_is_directory=True)
            archive_path = str(root / "archive-link")
        manager = AppManager(AppConfig(
            storage_dir=str(media),
            database_dir=str(root / "database"),
            recording_index_dir=str(root / "recording-index"),
            media_storage=MediaStorageConfig(locations=[
                primary_media_location(str(media)),
                MediaStorageLocationConfig(
                    id="archive",
                    path=archive_path,
                    # A location that also records is the kind production
                    # enrolls (Recorder.start -> note_mounted).
                    roles=(
                        ["recordings", "snapshots", "motion_audits"]
                        if mode in {"identity_mismatch", "empty_filesystem"}
                        else ["snapshots", "motion_audits"]
                    ),
                    enabled=mode != "disabled",
                    require_mount=mode.startswith("not_mounted"),
                ),
            ]),
        ))
        self.addCleanup(manager.stop_all)
        missing = external / "snapshots" / "gate" / "gone.jpg"
        manager.events.add_event("gate", "object", snapshot_path=str(missing))
        orphan = external / "snapshots" / "gate" / "orphan.jpg"
        orphan.parent.mkdir(parents=True)
        orphan.write_bytes(b"orphan")
        old = time.time() - 3600
        os.utime(orphan, (old, old))
        if mode in {"identity_mismatch", "empty_filesystem"}:
            # Enroll the archive as production does when a recorder starts on
            # a mounted volume, then mount a different disk (other witness) or
            # an empty one (no witness).
            store = manager.recorder._volume_gate().store
            with patch("survng.app.volume_identity._mounted", return_value=True):
                store.note_mounted(external)
            self.assertIsNotNone(store.get(external))
            if mode == "identity_mismatch":
                (external / WITNESS_NAME).write_text("another-disk")
            else:
                (external / WITNESS_NAME).unlink()

        runner = StorageMaintenanceRunner()
        router = create_operations_router(OperationsRouteDependencies(
            get_manager=lambda: manager,
            manager_lock=threading.RLock(),
            log_rows=lambda: (),
            storage_maintenance=runner,
            request_server_restart=lambda: {},
            product_update=None,  # type: ignore[arg-type]
        ))
        start = next(
            route.endpoint for route in router.routes
            if route.path == "/api/maintenance/storage" and "POST" in route.methods
        )
        request = StorageMaintenanceRequest(
            apply=True,
            full=True,
            reclaim_orphans=True,
            reclaim_dry_run=False,
            orphan_min_age_seconds=600,
        )
        with ExitStack() as stack:
            if mode.startswith("not_mounted"):
                # Nothing below the archive is a mountpoint any more.
                stack.enter_context(patch(
                    "survng.app.media_storage.MediaStorageRegistry._has_mounted_ancestor",
                    return_value=False,
                ))
                stack.enter_context(patch("survng.app.volume_identity._mounted", return_value=False))
            if mode == "read_only":
                real_access = os.access

                def archive_not_writable(path, *args, **kwargs):
                    if Path(path) == external:
                        return False
                    return real_access(path, *args, **kwargs)

                stack.enter_context(patch("os.access", archive_not_writable))
            if mode == "low_space":
                stack.enter_context(patch(
                    "survng.app.media_storage.shutil.disk_usage",
                    return_value=SimpleNamespace(total=1000, used=900, free=100),
                ))
            if mode == "reappeared":
                # The first stat saw the referenced file missing; it is back
                # (or the stat was wrong) by the time the volume gate looks.
                real_presence = storage_maintenance.path_presence
                missing.parent.mkdir(parents=True, exist_ok=True)
                missing.write_bytes(b"back")
                stack.enter_context(patch.object(
                    storage_maintenance, "path_presence",
                    lambda path: "missing" if str(path) == str(missing) else real_presence(path),
                ))
            if mode == "transient_error":
                # The referenced file errors throughout; the orphan errors
                # only after a walk has nominated it, so the reclaim guard
                # itself sees the EIO. (An EIO during the walk aborts the
                # job before any deletion; that is covered by fail-closed
                # job status, not by this case.)
                real_stat = os.stat
                walk = StorageReconciler._walk_incident_media_files

                def stat_with_eio(path, *args, **kwargs):
                    if str(path) == str(missing) or (str(path) == str(orphan) and walked.is_set()):
                        raise OSError(errno.EIO, "Input/output error", str(path))
                    return real_stat(path, *args, **kwargs)

                def walk_then_fail(reconciler):
                    walked.clear()
                    files = walk(reconciler)
                    walked.set()
                    return files

                walked = threading.Event()
                stack.enter_context(patch("os.stat", stat_with_eio))
                stack.enter_context(patch.object(
                    StorageReconciler, "_walk_incident_media_files", walk_then_fail
                ))
            start(request)
            deadline = time.monotonic() + 30
            while runner.status()["status"] == "running":
                self.assertLess(time.monotonic(), deadline, "storage repair did not finish")
                time.sleep(0.02)
        state = runner.status()
        self.assertEqual(state["status"], "complete", state)
        with sqlite3.connect(manager.events.db_path) as connection:
            stored = connection.execute("SELECT snapshot_path FROM events").fetchone()[0]
        return state["result"]["repairs"], missing, orphan, stored

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def _assert_preserved(self, mode: str) -> None:
        repairs, missing, orphan, stored = self._repair_through_route(mode)
        self.assertEqual(repairs["event_media_references_cleared"], 0)
        self.assertGreaterEqual(repairs["media_references_skipped"], 1)
        self.assertEqual(stored, str(missing))
        self.assertEqual(repairs["orphan_media_deleted"], 0)
        if mode != "transient_error":
            # A stat error drops the file from the candidate list before the
            # reclaim guard, so it is preserved without a skip count.
            self.assertGreaterEqual(repairs["orphan_media_reclaim_skipped"], 1)
        self.assertTrue(orphan.is_file())

    def test_required_mount_absent_preserves_media(self) -> None:
        self._assert_preserved("not_mounted")

    def test_required_mount_absent_preserves_media_when_configured_through_symlink(self) -> None:
        self._assert_preserved("not_mounted_via_symlink")

    def test_disabled_location_preserves_media(self) -> None:
        self._assert_preserved("disabled")

    def test_wrong_disk_at_mountpoint_preserves_media(self) -> None:
        self._assert_preserved("identity_mismatch")

    def test_empty_filesystem_at_mountpoint_preserves_media(self) -> None:
        self._assert_preserved("empty_filesystem")

    def test_transient_os_error_preserves_media(self) -> None:
        self._assert_preserved("transient_error")

    def test_read_only_location_preserves_media(self) -> None:
        self._assert_preserved("read_only")

    def test_reference_is_kept_when_the_gate_finds_the_file_present(self) -> None:
        repairs, missing, _orphan, stored = self._repair_through_route("reappeared")
        self.assertEqual(repairs["event_media_references_cleared"], 0)
        self.assertGreaterEqual(repairs["media_references_skipped"], 1)
        self.assertEqual(stored, str(missing))
        self.assertTrue(missing.is_file())

    def test_healthy_location_still_repairs(self) -> None:
        for mode in ("healthy", "low_space"):
            with self.subTest(mode=mode):
                repairs, _missing, orphan, stored = self._repair_through_route(mode)
                self.assertEqual(repairs["event_media_references_cleared"], 1)
                self.assertEqual(stored, "")
                self.assertEqual(repairs["orphan_media_deleted"], 1)
                self.assertFalse(orphan.exists())


if __name__ == "__main__":
    unittest.main()
