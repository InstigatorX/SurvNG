from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from collections import namedtuple
from pathlib import Path
from unittest.mock import Mock, patch

from survng.app.config import (
    CameraConfig,
    MediaStorageConfig,
    MediaStorageLocationConfig,
    RecordingRetentionConfig,
)
from survng.app.media_storage import MediaLocationStatus, MediaStorageRegistry
from survng.app.recording_retention import (
    GIB,
    RETENTION_CLEANUP_INTERVAL_SECONDS,
    RETENTION_PLAN_INTERVAL_SECONDS,
    RecordingRetentionService,
)


DiskUsage = namedtuple("DiskUsage", "total used free")


class RecordingRetentionServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.storage = Path(self.temporary.name)
        self.recordings = self.storage / "recordings"
        self.recordings.mkdir()
        self.database = self.storage / "recordings.sqlite3"
        with self.connection() as connection:
            connection.execute(
                """
                CREATE TABLE recordings (
                    path TEXT PRIMARY KEY, camera_id TEXT NOT NULL, source TEXT NOT NULL,
                    name TEXT NOT NULL, size_bytes INTEGER NOT NULL, modified_at REAL NOT NULL,
                    start_epoch REAL NOT NULL, duration_seconds REAL NOT NULL,
                    end_epoch REAL NOT NULL,
                    location_id TEXT NOT NULL DEFAULT 'default'
                )
                """
            )
            connection.execute(
                "CREATE INDEX recordings_range ON recordings(camera_id, source, start_epoch, end_epoch)"
            )
            connection.execute(
                "CREATE INDEX recordings_retention_expiry ON recordings(camera_id, source, end_epoch)"
            )
            connection.execute(
                "CREATE INDEX recordings_location_retention "
                "ON recordings(location_id, camera_id, source, start_epoch, end_epoch)"
            )

    def connection(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database)
        connection.row_factory = sqlite3.Row
        return connection

    def service(self, **overrides: object) -> RecordingRetentionService:
        config = RecordingRetentionConfig.model_validate({
            "storage_limit_tb": 1,
            "main_days": 7,
            "live_days": 21,
            "cleanup_batch_files": 100,
            **overrides,
        })
        service = RecordingRetentionService(
            self.storage,
            self.recordings,
            self.connection,
            config,
        )
        service._cameras = {
            "gate": CameraConfig(
                id="gate",
                name="Gate",
                stream_url="rtsp://camera/main",
            )
        }
        return service

    def insert_recording(
        self,
        *,
        age_days: int,
        source: str = "main",
        size: int = 10 * GIB,
        path: Path | None = None,
        camera_id: str = "gate",
        location_id: str = "default",
    ) -> Path:
        now = time.time()
        start = now - age_days * 86400
        target = path or (
            self.recordings / camera_id / source / "2026-01-01" / "00" / f"{source}-{age_days}.mp4"
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"recording")
        with self.connection() as connection:
            connection.execute(
                """
                INSERT INTO recordings
                    (path, camera_id, source, name, size_bytes, modified_at,
                     start_epoch, duration_seconds, end_epoch, location_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, 10, ?, ?)
                """,
                (
                    str(target), camera_id, source, target.name, size, start,
                    start, start + 10, location_id,
                ),
            )
        return target

    @patch(
        "survng.app.recording_retention.shutil.disk_usage",
        return_value=DiskUsage(10 * 1024**4, 5 * 1024**4, 5 * 1024**4),
    )
    def test_plan_reports_expired_recordings_without_deleting_them(self, _usage) -> None:
        old = self.insert_recording(age_days=8)
        recent = self.insert_recording(age_days=2)

        plan = self.service().plan()

        self.assertEqual(plan["reclaim"]["expired_files"], 1)
        self.assertEqual(plan["reclaim"]["expired_bytes"], 10 * GIB)
        self.assertIn("age", plan["reclaim"]["reasons"])
        self.assertTrue(old.exists())
        self.assertTrue(recent.exists())

    @patch(
        "survng.app.recording_retention.shutil.disk_usage",
        return_value=DiskUsage(10 * 1024**4, 5 * 1024**4, 5 * 1024**4),
    )
    def test_plan_combines_recording_and_snapshot_usage_by_camera(self, _usage) -> None:
        self.insert_recording(age_days=2, size=1234)
        service = self.service()
        service.snapshot_plan_provider = lambda _cutoff: {
            "file_count": 2,
            "bytes": 567,
            "unindexed_files": 0,
            "expired_files": 0,
            "expired_bytes": 0,
            "per_camera": [{"camera_id": "gate", "file_count": 2, "bytes": 567}],
        }

        plan = service.plan()

        self.assertEqual(plan["policy"]["snapshot_days"], 1095)
        self.assertEqual(plan["snapshots"]["bytes"], 567)
        self.assertEqual(plan["per_camera_storage"], [{
            "camera_id": "gate",
            "recording_bytes": 1234,
            "recording_files": 1,
            "snapshot_bytes": 567,
            "snapshot_files": 2,
        }])

    @patch(
        "survng.app.recording_retention.shutil.disk_usage",
        return_value=DiskUsage(10 * 1024**4, 5 * 1024**4, 5 * 1024**4),
    )
    def test_apply_runs_snapshot_age_cleanup_in_same_bounded_worker(self, _usage) -> None:
        service = self.service(snapshot_days=1095)
        service.snapshot_plan_provider = lambda _cutoff: {
            "file_count": 1,
            "bytes": 321,
            "unindexed_files": 0,
            "expired_files": 1,
            "expired_bytes": 321,
            "per_camera": [{"camera_id": "gate", "file_count": 1, "bytes": 321}],
        }
        cutoffs: list[float] = []
        service.snapshot_cleanup_provider = lambda cutoff, _limit: (
            cutoffs.append(cutoff)
            or {
                "selected_files": 1,
                "deleted_files": 1,
                "missing_files": 0,
                "deleted_bytes": 321,
                "failed_files": 0,
                "batch_saturated": False,
            }
        )

        outcome = service.run_once(apply=True)

        self.assertEqual(outcome["result"]["snapshot_deleted_files"], 1)
        self.assertEqual(outcome["result"]["deleted_bytes"], 321)
        self.assertAlmostEqual(cutoffs[0], time.time() - 1095 * 86400, delta=2)

    @patch(
        "survng.app.recording_retention.shutil.disk_usage",
        return_value=DiskUsage(10 * 1024**4, 5 * 1024**4, 5 * 1024**4),
    )
    def test_apply_removes_only_expired_recording_and_its_index_row(self, _usage) -> None:
        old = self.insert_recording(age_days=8)
        recent = self.insert_recording(age_days=2)

        outcome = self.service().run_once(apply=True)

        self.assertEqual(outcome["result"]["deleted_files"], 1)
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())
        with self.connection() as connection:
            paths = {str(row[0]) for row in connection.execute("SELECT path FROM recordings")}
        self.assertEqual(paths, {str(recent)})

    def test_unmounted_location_keeps_expired_recording_and_index_row(self) -> None:
        evidence = self.storage / "evidence"
        recordings = evidence / "recordings"
        registry = MediaStorageRegistry(
            self.storage / "metadata",
            MediaStorageConfig(locations=[
                MediaStorageLocationConfig(
                    id="evidence",
                    path=str(evidence),
                    roles=["recordings"],
                    require_mount=True,
                ),
            ]),
        )
        self.assertEqual(registry.status("evidence").state, "not_mounted")
        old = self.insert_recording(
            age_days=8,
            path=recordings / "gate" / "main" / "2026-01-01" / "00" / "old.mp4",
            location_id="evidence",
        )
        service = RecordingRetentionService(
            self.storage,
            recordings,
            self.connection,
            RecordingRetentionConfig(
                storage_limit_tb=1, main_days=7, cleanup_batch_files=100
            ),
            media_storage=registry,
        )
        service._cameras = {
            "gate": CameraConfig(
                id="gate", name="Gate", stream_url="rtsp://camera/main"
            ),
        }

        outcome = service.run_once(apply=True)

        self.assertEqual(outcome["result"]["deleted_files"], 0)
        self.assertEqual(outcome["result"]["missing_files"], 0)
        self.assertEqual(outcome["result"]["failed_files"], 1)
        self.assertTrue(old.exists())
        with self.connection() as connection:
            paths = {str(row[0]) for row in connection.execute("SELECT path FROM recordings")}
        self.assertEqual(paths, {str(old)})

    @patch(
        "survng.app.media_storage.shutil.disk_usage",
        return_value=DiskUsage(10 * 1024**4, 5 * 1024**4, 5 * 1024**4),
    )
    def test_missing_file_on_online_location_still_drops_index_row(self, _usage) -> None:
        # Exercise an online volume independently of the host's free capacity.
        registry = MediaStorageRegistry(
            self.storage / "metadata",
            MediaStorageConfig(locations=[
                MediaStorageLocationConfig(
                    id="primary",
                    path=str(self.storage),
                    roles=["recordings"],
                ),
            ]),
        )
        self.assertEqual(registry.status("primary").state, "online")
        old = self.insert_recording(age_days=8, location_id="primary")
        old.unlink()
        service = RecordingRetentionService(
            self.storage,
            self.recordings,
            self.connection,
            RecordingRetentionConfig(
                storage_limit_tb=1, main_days=7, cleanup_batch_files=100
            ),
            media_storage=registry,
        )
        service._cameras = {
            "gate": CameraConfig(
                id="gate", name="Gate", stream_url="rtsp://camera/main"
            ),
        }

        outcome = service.run_once(apply=True)

        self.assertEqual(outcome["result"]["deleted_files"], 0)
        self.assertEqual(outcome["result"]["missing_files"], 1)
        self.assertEqual(outcome["result"]["failed_files"], 0)
        with self.connection() as connection:
            remaining = connection.execute("SELECT count(*) FROM recordings").fetchone()[0]
        self.assertEqual(remaining, 0)

    def test_capacity_pressure_is_reported_per_recording_location(self) -> None:
        second = self.storage / "second"
        second.mkdir()
        registry = MediaStorageRegistry(self.storage / "metadata", MediaStorageConfig(locations=[
            MediaStorageLocationConfig(id="one", path=str(self.storage), roles=["recordings"]),
            MediaStorageLocationConfig(id="two", path=str(second), roles=["recordings"]),
        ]))
        service = RecordingRetentionService(
            self.storage,
            self.recordings,
            self.connection,
            RecordingRetentionConfig(storage_limit_tb=1),
            media_storage=registry,
        )
        statuses = [
            MediaLocationStatus(id="one", name="One", path=self.storage, roles=("recordings",), state="online", total_bytes=1000, free_bytes=500, usable_bytes=500),
            MediaLocationStatus(id="two", name="Two", path=second, roles=("recordings",), state="online", total_bytes=1000, free_bytes=50, usable_bytes=50),
        ]
        with patch.object(registry, "statuses", return_value=statuses):
            plan = service.plan()

        self.assertEqual(plan["reclaim"]["pressured_location_ids"], ["two"])
        self.assertEqual(plan["reclaim"]["free_space_bytes"], 150)
        self.assertEqual(len(plan["storage"]["locations"]), 2)

    def test_age_deletion_on_healthy_disk_does_not_satisfy_pressured_disk(self) -> None:
        second = self.storage / "second"
        second_recordings = second / "recordings"
        second_recordings.mkdir(parents=True)
        registry = MediaStorageRegistry(self.storage, MediaStorageConfig(locations=[
            MediaStorageLocationConfig(id="one", path=str(self.storage), roles=["recordings"]),
            MediaStorageLocationConfig(id="two", path=str(second), roles=["recordings"]),
        ]))
        healthy_expired = self.insert_recording(
            age_days=8, size=200, location_id="one"
        )
        pressured_recent = self.insert_recording(
            age_days=2,
            size=200,
            path=second_recordings / "gate/main/2026-01-01/00/recent.mp4",
            location_id="two",
        )
        statuses = [
            MediaLocationStatus(
                id="one", name="One", path=self.storage,
                roles=("recordings",), state="online", total_bytes=1000,
                free_bytes=500, usable_bytes=500,
            ),
            MediaLocationStatus(
                id="two", name="Two", path=second,
                roles=("recordings",), state="online", total_bytes=1000,
                free_bytes=50, usable_bytes=50,
            ),
        ]
        service = RecordingRetentionService(
            self.storage,
            self.recordings,
            self.connection,
            RecordingRetentionConfig(
                storage_limit_tb=1, main_days=7, cleanup_batch_files=100
            ),
            media_storage=registry,
        )
        service._cameras = {
            "gate": CameraConfig(
                id="gate", name="Gate", stream_url="rtsp://camera/main"
            )
        }
        with patch.object(registry, "statuses", return_value=statuses):
            outcome = service.run_once(apply=True)

        self.assertFalse(healthy_expired.exists())
        self.assertFalse(pressured_recent.exists())
        self.assertEqual(
            outcome["result"]["recording_deleted_bytes_by_location"],
            {"one": 200, "two": 200},
        )

    def test_pressure_selection_filters_current_locations_before_limit(self) -> None:
        second = self.storage / "second"
        second.mkdir()
        registry = MediaStorageRegistry(self.storage, MediaStorageConfig(locations=[
            MediaStorageLocationConfig(id="default", path=str(self.storage), roles=["recordings"]),
            MediaStorageLocationConfig(id="two", path=str(second), roles=["recordings"]),
        ]))
        # More older primary-volume rows than the per-stream candidate limit.
        healthy = [self.insert_recording(
            age_days=3, size=1,
            path=self.recordings / f"healthy-{index}.mp4",
        ) for index in range(201)]
        legacy = self.insert_recording(
            age_days=2, size=100,
            path=second / "recordings" / "older.mp4",
            location_id="two",
        )
        indexed = self.insert_recording(
            age_days=1, size=100, location_id="two",
            path=second / "recordings" / "indexed.mp4",
        )
        protected = self.insert_recording(
            age_days=4, size=100, location_id="two",
            path=second / "recordings" / "protected.mp4",
        )
        service = RecordingRetentionService(
            self.storage, self.recordings, self.connection,
            RecordingRetentionConfig(main_days=7, cleanup_batch_files=100),
            media_storage=registry, protected_paths_provider=lambda: {str(protected)},
        )
        plan = {
            "policy": {"cleanup_batch_files": 100},
            "per_camera": [{"camera_id": "gate", "source": "main", "retention_days": 7}],
            "reclaim": {"quota_bytes": 0, "free_space_bytes": 150,
                        "free_space_by_location": {"two": 150}},
        }
        result = service._apply_plan(
            plan, apply=True, now_epoch=time.time(),
            planned_reclaim_bytes=150, quota_reclaim_bytes=0,
            free_reclaim_by_location={"two": 150},
        )
        self.assertEqual(result["deleted_files"], 2)
        self.assertEqual(result["recording_deleted_bytes_by_location"], {"two": 200})
        self.assertFalse(legacy.exists())
        self.assertFalse(indexed.exists())
        self.assertTrue(protected.exists())
        self.assertTrue(all(path.exists() for path in healthy))
        with self.connection() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM recordings").fetchone()[0], 202)

    def test_snapshot_deletion_never_satisfies_recording_disk_pressure(self) -> None:
        service = self.service()
        service.snapshot_cleanup_provider = lambda _cutoff, _limit: {
            "selected_files": 1,
            "deleted_files": 1,
            "deleted_bytes": 500,
        }
        plan = service.plan()
        plan["reclaim"]["free_space_by_location"] = {"disk-two": 1000}
        plan["reclaim"]["free_space_bytes"] = 1000
        plan["reclaim"]["planned_bytes"] = 1500
        service._set_reclaim_budgets(plan)
        service._planned_reclaim_remaining = 1500

        result = service._run_cached_plan(plan, apply=True)

        self.assertEqual(result["snapshot_deleted_bytes"], 500)
        self.assertEqual(service._free_reclaim_remaining, {"disk-two": 1000})
        self.assertEqual(plan["reclaim"]["free_space_bytes"], 1000)

    def test_location_reserve_is_an_effective_cleanup_watermark(self) -> None:
        registry = MediaStorageRegistry(self.storage, MediaStorageConfig(locations=[
            MediaStorageLocationConfig(
                id="one", path=str(self.storage), roles=["recordings"],
                reserve_percent=30,
            ),
        ]))
        service = RecordingRetentionService(
            self.storage,
            self.recordings,
            self.connection,
            RecordingRetentionConfig(
                storage_limit_tb=1,
                minimum_free_percent=15,
                target_free_percent=20,
            ),
            media_storage=registry,
        )
        status = MediaLocationStatus(
            id="one", name="One", path=self.storage,
            roles=("recordings",), state="low_space", total_bytes=1000,
            free_bytes=250, usable_bytes=0, reserve_percent=30,
        )
        with patch.object(registry, "statuses", return_value=[status]):
            plan = service.plan()

        self.assertEqual(plan["reclaim"]["pressured_location_ids"], ["one"])
        self.assertEqual(plan["reclaim"]["free_space_by_location"], {"one": 60})
        location = plan["storage"]["locations"][0]
        self.assertEqual(location["effective_minimum_free_percent"], 30.0)
        self.assertEqual(location["effective_target_free_percent"], 31.0)

    def test_shared_filesystem_capacity_is_counted_once(self) -> None:
        second = self.storage / "second"
        second.mkdir()
        registry = MediaStorageRegistry(self.storage, MediaStorageConfig(locations=[
            MediaStorageLocationConfig(id="one", path=str(self.storage), roles=["recordings"]),
            MediaStorageLocationConfig(id="two", path=str(second), roles=["recordings"]),
        ]))
        service = RecordingRetentionService(
            self.storage, self.recordings, self.connection,
            RecordingRetentionConfig(storage_limit_tb=1), media_storage=registry,
        )
        statuses = [
            MediaLocationStatus(
                id=location_id, name=location_id, path=path,
                roles=("recordings",), state="online", total_bytes=1000,
                free_bytes=50, usable_bytes=50, filesystem_id="device:7",
            )
            for location_id, path in (("one", self.storage), ("two", second))
        ]
        with patch.object(registry, "statuses", return_value=statuses):
            plan = service.plan()

        self.assertEqual(plan["storage"]["total_bytes"], 1000)
        self.assertEqual(plan["storage"]["free_bytes"], 50)
        self.assertEqual(plan["reclaim"]["free_space_bytes"], 150)
        self.assertEqual(
            plan["reclaim"]["pressure_location_ids"],
            {"device:7": ["one", "two"]},
        )

    def test_unavailable_location_is_reported_without_forcing_pressure(self) -> None:
        registry = MediaStorageRegistry(self.storage, MediaStorageConfig(locations=[
            MediaStorageLocationConfig(id="offline", path=str(self.storage), roles=["recordings"]),
        ]))
        service = RecordingRetentionService(
            self.storage, self.recordings, self.connection,
            RecordingRetentionConfig(storage_limit_tb=1), media_storage=registry,
        )
        status = MediaLocationStatus(
            id="offline", name="Offline", path=self.storage,
            roles=("recordings",), state="unavailable", error="mount absent",
        )
        with patch.object(registry, "statuses", return_value=[status]):
            plan = service.plan()
            below_minimum = service._storage_below_minimum()

        self.assertTrue(plan["storage"]["degraded"])
        self.assertFalse(plan["storage"]["emergency"])
        self.assertEqual(plan["reclaim"]["pressured_location_ids"], [])
        self.assertFalse(below_minimum)

    @patch(
        "survng.app.recording_retention.shutil.disk_usage",
        return_value=DiskUsage(10 * 1024**4, 9 * 1024**4, 1 * 1024**4),
    )
    def test_low_space_reclaims_oldest_even_inside_age_window(self, _usage) -> None:
        oldest = self.insert_recording(age_days=3, size=2 * 1024**4)

        outcome = self.service(storage_limit_tb=9).run_once(apply=True)

        self.assertIn("free_space", outcome["plan"]["reclaim"]["reasons"])
        self.assertEqual(outcome["result"]["deleted_files"], 1)
        self.assertFalse(oldest.exists())

    @patch(
        "survng.app.recording_retention.shutil.disk_usage",
        return_value=DiskUsage(10 * 1024**4, 5 * 1024**4, 5 * 1024**4),
    )
    def test_camera_override_changes_expiration(self, _usage) -> None:
        old = self.insert_recording(age_days=10)
        service = self.service()
        service._cameras["gate"] = CameraConfig(
            id="gate",
            name="Gate",
            stream_url="rtsp://camera/main",
            retention={"main_days": 14},
        )

        plan = service.plan()

        self.assertEqual(plan["per_camera"][0]["retention_days"], 14)
        self.assertEqual(plan["reclaim"]["expired_files"], 0)
        self.assertTrue(old.exists())

    @patch(
        "survng.app.recording_retention.shutil.disk_usage",
        return_value=DiskUsage(10 * 1024**4, 5 * 1024**4, 5 * 1024**4),
    )
    def test_path_outside_recordings_is_never_deleted(self, _usage) -> None:
        outside = self.storage / "important.mp4"
        self.insert_recording(age_days=30, path=outside)

        outcome = self.service().run_once(apply=True)

        self.assertEqual(outcome["result"]["failed_files"], 1)
        self.assertTrue(outside.exists())

    @patch(
        "survng.app.recording_retention.shutil.disk_usage",
        return_value=DiskUsage(10 * 1024**4, 5 * 1024**4, 5 * 1024**4),
    )
    def test_incident_referenced_recording_is_protected(self, _usage) -> None:
        old = self.insert_recording(age_days=30)
        service = self.service()
        service.protected_paths_provider = lambda: {str(old.resolve())}

        outcome = service.run_once(apply=True)

        self.assertEqual(outcome["plan"]["reclaim"]["expired_files"], 0)
        self.assertEqual(outcome["plan"]["reclaim"]["expired_bytes"], 0)
        self.assertEqual(outcome["plan"]["reclaim"]["protected_expired_files"], 1)
        self.assertEqual(
            outcome["plan"]["reclaim"]["protected_expired_bytes"],
            10 * GIB,
        )
        self.assertEqual(outcome["plan"]["reclaim"]["planned_bytes"], 0)
        self.assertEqual(outcome["result"]["deleted_files"], 0)
        self.assertTrue(old.exists())

    @patch(
        "survng.app.recording_retention.shutil.disk_usage",
        return_value=DiskUsage(10 * 1024**4, 5 * 1024**4, 5 * 1024**4),
    )
    def test_protected_paths_are_normalized_once_without_media_resolution(self, _usage) -> None:
        old = self.insert_recording(age_days=30)
        service = self.service()
        relative = old.relative_to(service.storage_dir)
        service.protected_paths_provider = lambda: {f"./redundant/../{relative}"}

        with patch(
            "survng.app.recording_retention.Path.resolve",
            side_effect=AssertionError("retention planning must not resolve media paths"),
        ):
            plan = service.plan()

        self.assertEqual(plan["reclaim"]["expired_files"], 0)
        self.assertEqual(plan["reclaim"]["protected_expired_files"], 1)

    @patch(
        "survng.app.recording_retention.shutil.disk_usage",
        return_value=DiskUsage(10 * 1024**4, 5 * 1024**4, 5 * 1024**4),
    )
    def test_cached_daily_plan_expires_newly_aged_files(self, _usage) -> None:
        recording = self.insert_recording(age_days=6)
        service = self.service()
        plan = service.plan()
        self.assertEqual(plan["reclaim"]["expired_files"], 0)

        result = service._apply_plan(
            plan,
            apply=True,
            now_epoch=time.time() + 2 * 86400,
            quota_reclaim_bytes=0,
            free_reclaim_by_location=plan["reclaim"].get("free_space_by_location", {}),
            planned_reclaim_bytes=0,
        )

        self.assertEqual(result["deleted_files"], 1)
        self.assertFalse(recording.exists())

    @patch(
        "survng.app.recording_retention.shutil.disk_usage",
        return_value=DiskUsage(10 * 1024**4, 5 * 1024**4, 5 * 1024**4),
    )
    def test_capacity_cleanup_stops_after_reaching_batch_byte_budget(self, _usage) -> None:
        oldest = self.insert_recording(age_days=3)
        newer = self.insert_recording(age_days=2)
        service = self.service()
        plan = service.plan()

        result = service._apply_plan(
            plan,
            apply=True,
            now_epoch=time.time(),
            quota_reclaim_bytes=1,
            free_reclaim_by_location=plan["reclaim"].get("free_space_by_location", {}),
            planned_reclaim_bytes=1,
        )

        self.assertEqual(result["selected_files"], 1)
        self.assertFalse(oldest.exists())
        self.assertTrue(newer.exists())

    @patch(
        "survng.app.recording_retention.shutil.disk_usage",
        return_value=DiskUsage(10 * 1024**4, 5 * 1024**4, 5 * 1024**4),
    )
    def test_candidates_merge_per_stream_rows_in_global_age_order(self, _usage) -> None:
        gate = self.insert_recording(age_days=12, camera_id="gate")
        yard = self.insert_recording(age_days=14, camera_id="yard")
        service = self.service()
        service._cameras["yard"] = CameraConfig(
            id="yard",
            name="Yard",
            stream_url="rtsp://camera/yard",
        )
        plan = service.plan()

        candidates = service._candidates(
            plan,
            now_epoch=time.time(),
            quota_reclaim_bytes=0,
            free_reclaim_by_location=plan["reclaim"].get("free_space_by_location", {}),
        )

        self.assertEqual([str(row["path"]) for row in candidates], [str(yard), str(gate)])

    def test_candidates_stop_after_global_batch_and_skip_unexpired_tail(self) -> None:
        now = 2_000_000
        groups = [
            {"camera_id": camera, "source": "main", "retention_days": days}
            for camera, days in (("gate", 7), ("yard", 7), ("shop", 10))
        ]
        segments = []
        for i in range(4_000):
            for offset, camera in enumerate(("gate", "yard", "shop")):
                start = now - 8 * 86400 + 10 * i + offset
                segments.append((f"/{camera}/{i}", camera, start, start + 10))
        with self.connection() as connection:
            connection.executemany(
                """
                INSERT INTO recordings
                    (path, camera_id, source, name, size_bytes, modified_at,
                     start_epoch, duration_seconds, end_epoch)
                VALUES (?, ?, 'main', 'test.mp4', 1, 0, ?, 10, ?)
                """,
                segments,
            )

        # Count actual SQLite work, independent of cache state or machine speed.
        ticks = 0

        def tick() -> int:
            nonlocal ticks
            ticks += 1
            return 0

        def measured_connection() -> sqlite3.Connection:
            connection = self.connection()
            connection.set_progress_handler(tick, 100)
            return connection

        service = self.service()
        service.connection_factory = measured_connection
        service.protected_paths_provider = lambda: {"/gate/0"}
        service._delete_retry_after["/yard/0"] = float("inf")
        rows = service._candidates(
            {"policy": {"cleanup_batch_files": 100}, "per_camera": groups},
            now_epoch=now,
            quota_reclaim_bytes=0,
            free_reclaim_by_location={},
        )
        self.assertEqual(
            [row["path"] for row in rows],
            [f"/{camera}/{i}" for i in range(1, 51) for camera in ("gate", "yard")],
        )
        # No scan over shop's recent history or 400-row fetch per old stream.
        self.assertLess(ticks, 80)

        # Quota and free-space cleanup also stop at the shared byte budget.
        for group in groups:
            group["retention_days"] = 10
        for quota, pressure in ((1, {}), (0, {"default": 1})):
            with self.subTest(quota=quota, pressure=pressure):
                ticks = 0
                rows = service._candidates(
                    {"per_camera": groups},
                    now_epoch=now,
                    quota_reclaim_bytes=quota,
                    free_reclaim_by_location=pressure,
                )
                self.assertEqual([row["path"] for row in rows], ["/shop/0"])
                self.assertLess(ticks, 80)

    def test_candidates_preserve_strict_end_cutoff_and_start_order(self) -> None:
        cutoff = 1_000_000
        with self.connection() as connection:
            connection.executemany(
                """
                INSERT INTO recordings
                    (path, camera_id, source, name, size_bytes, modified_at,
                     start_epoch, duration_seconds, end_epoch)
                VALUES (?, 'gate', 'main', 'test.mp4', 1, 0, ?, ?, ?)
                """,
                [
                    ("/crossing", cutoff - 40, 50, cutoff + 10),
                    ("/boundary", cutoff - 30, 30, cutoff),
                    ("/earlier", cutoff - 20, 19, cutoff - 1),
                    ("/later", cutoff - 10, 5, cutoff - 5),
                ],
            )
        rows = self.service()._candidates(
            {"per_camera": [{"camera_id": "gate", "source": "main", "retention_days": 7}]},
            now_epoch=cutoff + 7 * 86400,
            quota_reclaim_bytes=0,
            free_reclaim_by_location={},
        )
        self.assertEqual([row["path"] for row in rows], ["/earlier", "/later"])

    @patch("survng.app.recording_retention.shutil.disk_usage", return_value=DiskUsage(1000, 500, 500))
    def test_slow_candidate_selection_does_not_starve_bounded_deletion(self, _usage) -> None:
        oldest = self.insert_recording(age_days=10)
        newer = self.insert_recording(age_days=9)
        service = self.service()
        plan = service.plan()
        clock = [100.0]
        select = service._candidates

        def slow_select(*args, **kwargs):
            rows = select(*args, **kwargs)
            clock[0] += 20.0
            return rows

        def slow_delete(path):
            path.unlink()
            clock[0] += 11.0
            return True

        service.delete_recording_provider = slow_delete
        with patch.object(service, "_candidates", side_effect=slow_select), patch(
            "survng.app.recording_retention.time.monotonic", side_effect=lambda: clock[0]
        ):
            result = service._apply_plan(
                plan, apply=True, now_epoch=time.time(),
                quota_reclaim_bytes=0,
                free_reclaim_by_location=plan["reclaim"].get("free_space_by_location", {}),
                planned_reclaim_bytes=plan["reclaim"]["planned_bytes"],
            )

        self.assertEqual(result["deleted_files"], 1)
        self.assertTrue(result["batch_saturated"])
        self.assertFalse(oldest.exists())
        self.assertTrue(newer.exists())
        with self.connection() as connection:
            self.assertEqual(
                [row["path"] for row in connection.execute("SELECT path FROM recordings")],
                [str(newer)],
            )

    def pressure_service(self, *, automatic_cleanup: bool = True) -> tuple[RecordingRetentionService, MediaStorageRegistry]:
        registry = MediaStorageRegistry(self.storage, MediaStorageConfig(locations=[
            MediaStorageLocationConfig(
                id="one", path=str(self.storage), roles=["recordings", "snapshots"],
                reserve_percent=15,
            ),
        ]))
        service = RecordingRetentionService(
            self.storage, self.recordings, self.connection,
            RecordingRetentionConfig(automatic_cleanup=automatic_cleanup),
            media_storage=registry,
        )
        return service, registry

    def wait_until(self, predicate) -> None:
        deadline = time.monotonic() + 2
        while not predicate() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(predicate())

    def first_plan_times(self, *, admitted=120, interrupt="", second=None):
        """Exercise the worker with a local fake wait, including its real wake flags."""
        service = self.service(automatic_cleanup=True)
        now = 0.0
        service._initial_plan_ready = lambda: now >= admitted
        healthy = dict(state="online", total_bytes=100, free_percent=40, reserve_percent=5)
        service._location_usage = Mock(return_value=[healthy, {**healthy, **(second or {})}])
        times = []

        def wait(seconds):
            nonlocal now
            self.assertGreater(seconds, 0)
            if interrupt and now < 7 <= now + seconds:
                now = 7
                if interrupt == "manual":
                    service.request_run()
                elif interrupt == "pressure":
                    service.notify_storage_pressure()
                elif interrupt == "reconfigure":
                    service.reconfigure(service.config, [])
                else:
                    service.stop()
            else:
                now += seconds
            return service._wake.is_set()

        def plan():
            times.append(now)
            service._stop.set()
            raise sqlite3.OperationalError("interrupted")

        with patch("survng.app.recording_retention.time") as clock, \
                patch.object(service._wake, "wait", side_effect=wait), \
                patch.object(service, "plan", side_effect=plan):
            clock.monotonic.side_effect = lambda: now
            service._loop()
        return times

    def test_first_plan_waits_only_while_admission_is_active_and_storage_healthy(self):
        self.assertEqual(self.first_plan_times(admitted=0), [5])
        self.assertEqual(self.first_plan_times(admitted=12), [15])
        self.assertEqual(self.first_plan_times(), [60])
        for issue in ({"state": "offline"}, {"total_bytes": 0}, {"free_percent": 15},
                      {"free_percent": 18, "reserve_percent": 20}):
            with self.subTest(issue=issue):
                self.assertEqual(self.first_plan_times(second=issue), [5])

    def test_first_plan_stays_interruptible_during_admission(self):
        for reason in ("manual", "pressure", "reconfigure"):
            with self.subTest(reason=reason):
                self.assertEqual(self.first_plan_times(interrupt=reason), [7])
        self.assertEqual(self.first_plan_times(interrupt="stop"), [])

    @patch("survng.app.recording_retention.shutil.disk_usage", return_value=DiskUsage(1000, 500, 500))
    def test_registry_pressure_wakes_worker_and_preserves_protected_recording(self, usage) -> None:
        eligible = self.insert_recording(age_days=2, size=100, location_id="one")
        protected = self.insert_recording(age_days=3, size=100, location_id="one")
        service, registry = self.pressure_service()
        service.protected_paths_provider = lambda: {str(protected)}
        service.start([])
        self.addCleanup(service.stop)
        service.request_run()
        self.wait_until(lambda: service.status()["state"] == "idle")
        self.assertTrue(eligible.exists())

        usage.return_value = DiskUsage(1000, 870, 130)
        selected = registry.choose("snapshots", "gate")
        self.assertTrue(selected.writable)
        self.wait_until(lambda: not eligible.exists() and service.status()["state"] == "idle")
        self.assertTrue(protected.exists())
        self.assertFalse(service._requested_apply)

    @patch("survng.app.recording_retention.RETENTION_RETRY_SECONDS", 0.05)
    @patch("survng.app.recording_retention.shutil.disk_usage", return_value=DiskUsage(1000, 500, 500))
    def test_idle_capacity_probe_catches_pressure_without_new_storage_selection(self, usage) -> None:
        eligible = self.insert_recording(age_days=2, size=100, location_id="one")
        service, _registry = self.pressure_service()
        service.start([])
        self.addCleanup(service.stop)
        service.request_run()
        self.wait_until(lambda: service.status()["state"] == "idle")
        usage.return_value = DiskUsage(1000, 870, 130)

        self.wait_until(lambda: not eligible.exists())

    @patch("survng.app.recording_retention.shutil.disk_usage", return_value=DiskUsage(1000, 870, 130))
    def test_pressure_never_enables_automatic_cleanup(self, _usage) -> None:
        eligible = self.insert_recording(age_days=2, size=100, location_id="one")
        service, registry = self.pressure_service(automatic_cleanup=False)
        service._force_plan = False
        registry.choose("snapshots", "gate")
        self.assertFalse(service._wake.is_set())
        self.assertFalse(service._force_plan)
        self.assertFalse(service._requested_apply)
        service.start([])
        self.addCleanup(service.stop)
        service.request_run()
        self.wait_until(lambda: service.status()["state"] == "idle")
        self.assertTrue(eligible.exists())
        self.assertIsNone(service.status()["last_run"])

    @patch("survng.app.recording_retention.shutil.disk_usage", return_value=DiskUsage(1000, 500, 500))
    def test_disabling_automatic_cleanup_stops_followup_automatic_batch(self, _usage) -> None:
        eligible = self.insert_recording(age_days=30, size=100)
        service = self.service(automatic_cleanup=True)
        service._cleanup_active = True
        service.reconfigure(service.config.model_copy(update={"automatic_cleanup": False}), [])
        service.start([])
        self.addCleanup(service.stop)

        self.wait_until(lambda: service.status()["state"] == "idle")

        self.assertTrue(eligible.exists())
        self.assertIsNone(service.status()["last_run"])

    @patch("survng.app.recording_retention.RETENTION_CLEANUP_INTERVAL_SECONDS", 0.05)
    @patch("survng.app.recording_retention.shutil.disk_usage", return_value=DiskUsage(1000, 500, 500))
    def test_scheduled_dry_run_refreshes_pressure_without_deleting(self, usage) -> None:
        eligible = self.insert_recording(age_days=2, size=100, location_id="one")
        service, _registry = self.pressure_service(automatic_cleanup=False)
        service.start([])
        self.addCleanup(service.stop)
        service.request_run()
        self.wait_until(lambda: service.status()["state"] == "idle")
        self.assertEqual(service.status()["plan"]["reclaim"]["free_space_bytes"], 0)

        usage.return_value = DiskUsage(1000, 870, 130)
        self.wait_until(lambda: service.status()["plan"]["reclaim"]["free_space_bytes"] > 0)

        self.assertTrue(eligible.exists())
        self.assertIsNone(service.status()["last_run"])
        self.assertEqual(service.status()["plan"]["storage"]["free_percent"], 13.0)

    @patch("survng.app.recording_retention.RETENTION_RETRY_SECONDS", 0.02)
    @patch("survng.app.recording_retention.shutil.disk_usage", return_value=DiskUsage(1000, 500, 500))
    def test_manual_cleanup_continues_across_batches_with_automatic_cleanup_disabled(self, _usage) -> None:
        recordings = [self.insert_recording(
            age_days=30, size=1,
            path=self.recordings / "gate" / "main" / f"old-{index}.mp4",
        ) for index in range(101)]
        service = self.service(automatic_cleanup=False, cleanup_batch_files=100)
        service.plan = Mock(wraps=service.plan)
        service.start([])
        self.addCleanup(service.stop)
        service.request_run(apply=True)

        self.wait_until(lambda: service.status()["state"] == "idle")

        self.assertTrue(all(not recording.exists() for recording in recordings))
        self.assertEqual(service._cleanup_batches_completed, 2)
        self.assertEqual(service.plan.call_count, 2)  # Initial and final, not between batches.
        self.assertFalse(service._manual_cleanup_active)

    @patch("survng.app.recording_retention.shutil.disk_usage", return_value=DiskUsage(1000, 870, 130))
    def test_restart_after_error_accepts_pressure_and_clears_stale_backoff(self, _usage) -> None:
        eligible = self.insert_recording(age_days=2, size=100, location_id="one")
        service, registry = self.pressure_service()
        original_plan = service.plan
        service.plan = Mock(side_effect=OSError("temporary index failure"))
        service.start([])
        self.addCleanup(service.stop)
        service.request_run()
        self.wait_until(lambda: service.status()["state"] == "error")
        service.stop()
        service._next_pressure_plan_monotonic = time.monotonic() + 900
        service.plan = original_plan
        service.start([])
        registry.choose("snapshots", "gate")

        self.wait_until(lambda: not eligible.exists() and service.status()["state"] == "idle")

        self.assertEqual(service.status()["error"], "")

    def test_pressure_notifications_coalesce_and_keep_batch_retry_delay(self) -> None:
        service = self.service(automatic_cleanup=True)
        service._force_plan = False
        with patch("survng.app.recording_retention.time.monotonic", return_value=100):
            service.notify_storage_pressure()
            for _ in range(20):
                service.notify_storage_pressure()
        self.assertTrue(service._force_plan)
        self.assertEqual(service._next_pressure_plan_monotonic, 110)
        service._wake.clear()
        service._pressure_pending = False
        service._force_plan = False
        service._status["state"] = "idle"
        with patch("survng.app.recording_retention.time.monotonic", return_value=109):
            service.notify_storage_pressure()
        self.assertFalse(service._wake.is_set())
        service._cleanup_active = True
        service._status["state"] = "waiting"
        with patch("survng.app.recording_retention.time.monotonic", return_value=120):
            service.notify_storage_pressure()
        self.assertFalse(service._wake.is_set())
        self.assertFalse(service._force_plan)

    @patch("survng.app.recording_retention.RETENTION_RETRY_SECONDS", 0.02)
    @patch("survng.app.recording_retention.shutil.disk_usage", return_value=DiskUsage(1000, 870, 130))
    def test_unreclaimable_pressure_backs_off_planning_despite_repeated_writes(self, _usage) -> None:
        protected = self.insert_recording(age_days=2, size=100, location_id="one")
        service, registry = self.pressure_service()
        service.protected_paths_provider = lambda: {str(protected)}
        service.plan = Mock(wraps=service.plan)
        registry.choose("snapshots", "gate")
        service.start([])
        self.addCleanup(service.stop)
        self.wait_until(lambda: service.status()["state"] == "idle")
        self.assertGreater(service._next_pressure_plan_monotonic - time.monotonic(), 50)
        plans = service.plan.call_count
        for _ in range(10):
            registry.choose("snapshots", "gate")
            time.sleep(0.01)
        self.assertEqual(service.plan.call_count, plans)
        self.assertTrue(protected.exists())

    def test_retention_uses_daily_plans_and_quarter_hour_cleanup(self) -> None:
        self.assertEqual(RETENTION_PLAN_INTERVAL_SECONDS, 24 * 60 * 60)
        self.assertEqual(RETENTION_CLEANUP_INTERVAL_SECONDS, 15 * 60)

    def test_cleanup_progress_reports_percent_elapsed_and_eta(self) -> None:
        service = self.service()
        service._start_cleanup_progress(planned_bytes=1000, now_epoch=100.0)
        service._cleanup_reclaimed_bytes = 250
        service._cleanup_batches_completed = 2
        service._cleanup_active = True

        progress = service._cleanup_progress(150.0)

        self.assertEqual(progress["percent"], 25.0)
        self.assertEqual(progress["elapsed_seconds"], 50.0)
        self.assertEqual(progress["eta_seconds"], 150)
        self.assertEqual(progress["remaining_bytes"], 750)
        self.assertEqual(progress["average_bytes_per_second"], 5)
        self.assertEqual(progress["batches_completed"], 2)
        self.assertTrue(progress["active"])

    def test_failed_oldest_candidate_is_temporarily_deferred(self) -> None:
        oldest = self.insert_recording(age_days=30)
        newer = self.insert_recording(age_days=20)
        service = self.service()
        plan = service.plan()
        service._record_delete_failure(str(oldest))

        candidates = service._candidates(
            plan,
            now_epoch=time.time(),
            quota_reclaim_bytes=0,
            free_reclaim_by_location=plan["reclaim"].get("free_space_by_location", {}),
        )

        self.assertEqual([str(row["path"]) for row in candidates], [str(newer)])

    @patch(
        "survng.app.recording_retention.shutil.disk_usage",
        return_value=DiskUsage(10 * 1024**4, 5 * 1024**4, 5 * 1024**4),
    )
    def test_delete_guard_rechecks_playback_ownership(self, _usage) -> None:
        recording = self.insert_recording(age_days=30)
        guarded: list[Path] = []
        service = self.service()
        service.delete_recording_provider = lambda path: guarded.append(path) or False

        outcome = service.run_once(apply=True)

        self.assertEqual(guarded, [recording.resolve()])
        self.assertEqual(outcome["result"]["protected_files"], 1)
        self.assertTrue(recording.exists())

    def test_exclusive_cleanup_refreshes_references_after_probes_and_skips_busy_sibling(self) -> None:
        adopted = self.insert_recording(age_days=30)
        busy = self.insert_recording(age_days=29)
        eligible = self.insert_recording(age_days=28)
        service = self.service()
        held, references = set(), set()
        reads = []

        def probe(path):
            self.assertFalse(held)
            if path == eligible:
                references.add(str(adopted))
            return "present"

        def subset(paths):
            if held:
                reads.append(paths.copy())
                paths.clear()  # Even a fallback must refresh under ownership.
                return None
            return paths & references

        def release():
            with self.connection() as db:
                indexed = {row[0] for row in db.execute("SELECT path FROM recordings")}
            self.assertEqual(indexed, {str(adopted), str(busy)})
            held.clear()

        def acquire(paths):
            self.assertIn(str(adopted), references)
            self.assertEqual(set(paths), {str(adopted), str(busy), str(eligible)})
            held.update(set(paths) - {str(busy)})
            return Mock(close=release), held.copy()

        def remove(path):
            self.assertIn(str(path), held)
            self.assertEqual(path, eligible)
            with self.connection() as db:
                db.execute("PRAGMA busy_timeout=0")
                db.execute("BEGIN IMMEDIATE")  # no SQLite writer across media I/O
            path.unlink()
            return True

        service.volume_verdict = probe
        service.protected_paths_provider = lambda: references.copy()
        service.protected_subset_provider = subset
        service.recording_locks = Mock(exclusive_available=acquire)
        service.delete_recording_provider = remove
        result = service.run_once(apply=True)["result"]
        self.assertEqual(reads, [{str(adopted), str(eligible)}])
        self.assertEqual((result["protected_files"], result["deleted_files"]), (2, 1))
        self.assertFalse(held)
        self.assertTrue(adopted.exists() and busy.exists())
        self.assertFalse(eligible.exists())

    def test_media_io_allows_independent_index_commit_and_wal_progress(self) -> None:
        writer = self.connection()
        self.addCleanup(writer.close)
        self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        writer.execute("PRAGMA busy_timeout=0")
        expired = self.insert_recording(age_days=30)
        current = self.insert_recording(age_days=1)
        service = self.service()

        def remove(path):
            self.assertEqual(path, expired.resolve())
            # A writer alone can succeed even with a stalled WAL reader.
            changed = writer.execute(
                "UPDATE recordings SET modified_at=modified_at+1 WHERE path=?", (str(current),),
            )
            self.assertEqual(changed.rowcount, 1)
            writer.commit()
            busy, frames, copied = writer.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            self.assertGreater(frames, 0)
            self.assertEqual((busy, copied), (0, frames))
            path.unlink()
            return True

        service.delete_recording_provider = remove
        result = service._apply_plan(
            {"per_camera": [{"camera_id": "gate", "source": "main", "retention_days": 7}]},
            apply=True, now_epoch=time.time(), planned_reclaim_bytes=0,
            quota_reclaim_bytes=0, free_reclaim_by_location={},
        )
        self.assertEqual(result["deleted_files"], 1)
        self.assertFalse(expired.exists())
        self.assertTrue(current.exists())
        self.assertEqual([r[0] for r in writer.execute("SELECT path FROM recordings")], [str(current)])

    def test_cleanup_refreshes_protection_once_per_bounded_exclusive_chunk(self) -> None:
        for age in range(10, 75):
            self.insert_recording(age_days=age)
        service = self.service()
        held = set()
        checks = []

        def acquire(paths):
            self.assertFalse(held)
            held.update(paths)
            return Mock(close=held.clear), held.copy()

        def subset(paths):
            if held:
                self.assertEqual(paths, held)
                checks.append(len(paths))
            return set()

        service.recording_locks = Mock(exclusive_available=acquire)
        service.protected_subset_provider = subset
        result = service.run_once(apply=True)["result"]
        self.assertEqual(checks, [32, 32, 1])
        self.assertFalse(held)
        self.assertEqual(result["deleted_files"], 65)

    def test_cleanup_bounds_full_history_fallback_under_ownership(self) -> None:
        for age in range(10, 75):
            self.insert_recording(age_days=age)
        service = self.service()
        held = set()
        checks = []

        def acquire(paths):
            held.update(paths)
            return Mock(close=held.clear), held.copy()

        def full():
            if held:
                checks.append(len(held))
            return set()

        service.recording_locks = Mock(exclusive_available=acquire)
        service.protected_subset_provider = lambda paths: None
        service.protected_paths_provider = full
        result = service.run_once(apply=True)["result"]
        self.assertEqual(checks, [32])
        self.assertTrue(result["batch_saturated"])
        self.assertFalse(held)
        self.assertEqual(result["deleted_files"], 32)

    def test_cleanup_rechecks_each_identity_and_keeps_replacement_during_unlink(self) -> None:
        first = self.insert_recording(age_days=30)
        second = self.insert_recording(age_days=29)
        service = self.service()
        lease = Mock()
        service.recording_locks = Mock(exclusive_available=lambda paths: (lease, set(paths)))

        def remove(path):
            self.assertEqual(path, first)
            path.unlink()
            path.write_bytes(b"replacement")
            with self.connection() as db:
                db.execute("PRAGMA busy_timeout=0")
                db.execute("UPDATE recordings SET modified_at=modified_at+1 WHERE path=?", (str(first),))
                db.execute("UPDATE recordings SET end_epoch=end_epoch+1 WHERE path=?", (str(second),))
            return True

        service.delete_recording_provider = remove
        result = service.run_once(apply=True)["result"]
        lease.close.assert_called_once_with()
        self.assertEqual(result["deleted_files"], 1)
        self.assertEqual(result["protected_files"], 1)
        self.assertEqual(first.read_bytes(), b"replacement")
        self.assertTrue(second.exists())
        with self.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM recordings").fetchone()[0], 2)

    def test_busy_oldest_file_does_not_consume_next_pressure_pass(self) -> None:
        first = self.insert_recording(age_days=3)
        second = self.insert_recording(age_days=2)
        service = self.service()

        def acquire(paths):
            if str(first) in paths:
                return None, set()
            return Mock(), set(paths)

        service.recording_locks = Mock(exclusive_available=acquire)
        plan = service.plan()
        for expected in (0, 1):
            result = service._apply_plan(
                plan, apply=True, now_epoch=time.time(), quota_reclaim_bytes=1,
                free_reclaim_by_location={}, planned_reclaim_bytes=1,
            )
            self.assertEqual(result["deleted_files"], expected)
        self.assertTrue(first.exists())
        self.assertFalse(second.exists())

    def test_cancel_or_failure_during_final_recheck_releases_exclusive_lease(self) -> None:
        recording = self.insert_recording(age_days=30)
        for cancel in (True, False):
            with self.subTest(cancel=cancel):
                service = self.service()
                lease = Mock()
                locks = Mock()
                locks.exclusive_available.side_effect = lambda paths: (lease, set(paths))
                service.recording_locks = locks

                def subset(paths):
                    if locks.exclusive_available.called:
                        if not cancel:
                            raise sqlite3.OperationalError("unavailable")
                        service._stop.set()
                    return set()

                service.protected_subset_provider = subset
                if cancel:
                    self.assertTrue(service.run_once(apply=True)["result"]["cancelled"])
                else:
                    with self.assertRaises(sqlite3.OperationalError):
                        service.run_once(apply=True)
                lease.close.assert_called_once_with()
                self.assertTrue(recording.exists())

    @patch("survng.app.recording_retention.shutil.disk_usage")
    def test_completed_cleanup_refreshes_the_operator_plan(self, disk_usage) -> None:
        disk_usage.side_effect = [
            DiskUsage(10 * 1024**4, 7 * 1024**4, 3 * 1024**4),
            DiskUsage(10 * 1024**4, 6 * 1024**4, 4 * 1024**4),
        ]
        recording = self.insert_recording(age_days=30, size=1024)
        service = self.service()
        service.start([service._cameras["gate"]])
        self.addCleanup(service.stop)

        service.request_run(apply=True)
        deadline = time.monotonic() + 2
        status = service.status()
        while status["state"] not in {"idle", "error"} and time.monotonic() < deadline:
            time.sleep(0.01)
            status = service.status()

        self.assertEqual(status["state"], "idle")
        self.assertFalse(recording.exists())
        self.assertTrue(status["last_run"]["plan_refreshed"])
        self.assertEqual(status["plan"]["indexed"]["file_count"], 0)
        self.assertEqual(status["plan"]["storage"]["free_percent"], 40.0)

    @patch(
        "survng.app.recording_retention.shutil.disk_usage",
        return_value=DiskUsage(10 * 1024**4, 5 * 1024**4, 5 * 1024**4),
    )
    def test_shutdown_cancels_remaining_cleanup_batch_without_deleting(self, _usage) -> None:
        recording = self.insert_recording(age_days=30)
        service = self.service()
        plan = service.plan()
        service._stop.set()

        result = service._apply_plan(
            plan,
            apply=True,
            now_epoch=time.time(),
            quota_reclaim_bytes=0,
            free_reclaim_by_location=plan["reclaim"].get("free_space_by_location", {}),
            planned_reclaim_bytes=int(plan["reclaim"]["planned_bytes"]),
        )

        self.assertTrue(result["cancelled"])
        self.assertEqual(result["deleted_files"], 0)
        self.assertTrue(recording.exists())


class RecordingRetentionConfigTest(unittest.TestCase):
    def test_defaults_are_dry_run_and_watermarks_are_ordered(self) -> None:
        config = RecordingRetentionConfig()
        self.assertTrue(config.enabled)
        self.assertFalse(config.automatic_cleanup)
        self.assertEqual(config.snapshot_days, 1095)
        self.assertLess(config.emergency_free_percent, config.minimum_free_percent)
        self.assertLess(config.minimum_free_percent, config.target_free_percent)

    def test_invalid_watermarks_are_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "target free"):
            RecordingRetentionConfig(minimum_free_percent=20, target_free_percent=20)
        with self.assertRaisesRegex(ValueError, "emergency free"):
            RecordingRetentionConfig(emergency_free_percent=15)


def test_scan_aborted_by_stop_is_logged_as_cancellation_not_failure(tmp_path, caplog) -> None:
    import logging

    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", lambda: sqlite3.connect(":memory:"),
        RecordingRetentionConfig(),
    )

    def plan(**_kwargs):
        service._stop.set()  # what stop() does while a scan is running
        raise sqlite3.OperationalError("interrupted")

    service.plan = plan  # type: ignore[method-assign]
    with patch("survng.app.recording_retention.RETENTION_INITIAL_DELAY_SECONDS", 0), \
            caplog.at_level(logging.INFO, logger="survng.app.recording_retention"):
        service._loop()

    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("cancelled" in r.getMessage() for r in caplog.records)
    assert service.status()["state"] == "stopped"


def test_a_real_error_while_stopping_is_still_a_failure(tmp_path, caplog) -> None:
    import logging

    service = RecordingRetentionService(
        tmp_path, tmp_path / "recordings", lambda: sqlite3.connect(":memory:"),
        RecordingRetentionConfig(),
    )

    def plan(**_kwargs):
        service._stop.set()
        raise OSError("unlink failed")

    service.plan = plan  # type: ignore[method-assign]
    with patch("survng.app.recording_retention.RETENTION_INITIAL_DELAY_SECONDS", 0), \
            caplog.at_level(logging.INFO, logger="survng.app.recording_retention"):
        service._loop()

    failures = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert failures and failures[0].exc_info is not None
    assert service.status()["state"] == "error"
