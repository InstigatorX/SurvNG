from __future__ import annotations

import unittest
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from survng.app.config import AppConfig, CameraConfig, DepthConfig, DetectorConfig, ObjectTrackingConfig
from survng.app.config_application import (
    DEPTH_ENGINE_FIELDS,
    DEPTH_HOT_POLICY_FIELDS,
    DETECTOR_FACE_ENGINE_FIELDS,
    DETECTOR_HOT_POLICY_FIELDS,
    DETECTOR_OBJECT_ENGINE_FIELDS,
    DETECTOR_OBJECT_TRACKING_RESET_FIELDS,
    DETECTOR_SHARED_ENGINE_FIELDS,
    TRACKING_REID_ENGINE_FIELDS,
    TRACKING_SESSION_FIELDS,
    TRACKING_VISIT_POLICY_FIELDS,
)
from survng.app import main
from survng.app.manager import ManagerShutdownIncompleteError
from survng.app.camera_fleet import CameraFleetOperationError, CameraFleetFailure


class ConfigReloadTest(unittest.TestCase):
    def setUp(self) -> None:
        self.previous_config = main.config
        self.previous_manager = main.manager
        main.APPLICATION_STOPPING.clear()

    def tearDown(self) -> None:
        main.APPLICATION_STOPPING.clear()
        main.config = self.previous_config
        main.manager = self.previous_manager

    def test_concurrent_manager_reloads_retire_the_published_generation(self) -> None:
        preferences = {
            "recording_enabled": {},
            "detection_enabled": {},
            "camera_enabled": {},
        }
        active = Mock()
        active.runtime_preferences.return_value = preferences
        candidate_a = Mock()
        candidate_a.runtime_preferences.return_value = preferences
        candidate_b = Mock()
        first_start_entered = threading.Event()
        release_first_start = threading.Event()
        errors: list[BaseException] = []

        def block_first_start() -> None:
            first_start_entered.set()
            release_first_start.wait(timeout=2.0)

        candidate_a.start_all.side_effect = block_first_start
        main.config = AppConfig(base_path="/old")
        main.manager = active

        def reload(value: AppConfig) -> None:
            try:
                main.reload_manager(value, persist=False)
            except BaseException as error:
                errors.append(error)

        with (
            patch("survng.app.main.AppManager", side_effect=[candidate_a, candidate_b]) as factory,
            patch.object(main, "_active_storage_tasks", return_value=[]),
            patch.object(main, "_active_ai_operations", return_value={}),
            patch.object(main, "_start_face_observation_sync"),
            patch.object(main._recording_media_runtime, "prewarmer_running", return_value=False),
            patch.object(main._recording_media_runtime, "_stop_recording_prewarmer"),
            patch.object(main._recording_media_runtime, "rebind_media_exports"),
            patch.object(main._recording_media_runtime, "clear_runtime_caches"),
        ):
            first = threading.Thread(
                target=reload,
                args=(AppConfig(base_path="/a"),),
            )
            second = threading.Thread(
                target=reload,
                args=(AppConfig(base_path="/b"),),
            )
            first.start()
            self.assertTrue(first_start_entered.wait(timeout=1.0))
            second.start()
            time.sleep(0.05)
            self.assertEqual(factory.call_count, 1)
            release_first_start.set()
            first.join(timeout=2.0)
            second.join(timeout=2.0)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        active.stop_all_with_runtime_preferences.assert_called_once_with()
        candidate_a.stop_all_with_runtime_preferences.assert_called_once_with()
        candidate_b.stop_all_with_runtime_preferences.assert_not_called()
        self.assertIs(main.manager, candidate_b)
        self.assertEqual(main.config.base_path, "/b")

    def test_targeted_config_publication_remains_inside_generation_lock(self) -> None:
        active = Mock()
        active.config = AppConfig(base_path="/old")
        main.config = active.config
        main.manager = active
        first_unpack_entered = threading.Event()
        release_first_unpack = threading.Event()
        observed_currents: list[str] = []
        errors: list[BaseException] = []

        class ApplyResult:
            def __init__(self, incoming: AppConfig) -> None:
                self.incoming = incoming

            def __iter__(self):
                yield self.incoming
                if self.incoming.base_path == "/a":
                    first_unpack_entered.set()
                    release_first_unpack.wait(timeout=2.0)
                yield {"apply_mode": "hot"}

        def apply(_application, current, incoming, runtime, *, persist):
            del persist
            observed_currents.append(current.base_path)
            runtime.config = incoming
            return ApplyResult(incoming)

        def update(value: AppConfig) -> None:
            try:
                main.apply_config_update(value, persist=False)
            except BaseException as error:
                errors.append(error)

        with patch(
            "survng.app.main.TargetedConfigApplication.apply",
            autospec=True,
            side_effect=apply,
        ):
            first = threading.Thread(
                target=update,
                args=(AppConfig(base_path="/a"),),
            )
            second = threading.Thread(
                target=update,
                args=(AppConfig(base_path="/b"),),
            )
            first.start()
            self.assertTrue(first_unpack_entered.wait(timeout=1.0))
            second.start()
            time.sleep(0.05)
            self.assertEqual(observed_currents, ["/old"])
            release_first_unpack.set()
            first.join(timeout=2.0)
            second.join(timeout=2.0)

        self.assertEqual(errors, [])
        self.assertEqual(observed_currents, ["/old", "/a"])
        self.assertEqual(main.config.base_path, "/b")
        self.assertEqual(active.config.base_path, "/b")

    def test_detector_reload_classification_covers_each_setting_once(self) -> None:
        detector_groups = (
            DETECTOR_HOT_POLICY_FIELDS,
            DETECTOR_OBJECT_ENGINE_FIELDS,
            DETECTOR_FACE_ENGINE_FIELDS,
            DETECTOR_SHARED_ENGINE_FIELDS,
            frozenset({"tracking"}),
            frozenset({"depth"}),
        )
        tracking_groups = (
            TRACKING_SESSION_FIELDS,
            TRACKING_REID_ENGINE_FIELDS,
            TRACKING_VISIT_POLICY_FIELDS,
        )
        depth_groups = (
            DEPTH_ENGINE_FIELDS,
            DEPTH_HOT_POLICY_FIELDS,
        )

        self.assertEqual(
            set().union(*detector_groups),
            set(DetectorConfig.model_fields),
        )
        self.assertEqual(
            sum(len(group) for group in detector_groups),
            len(set().union(*detector_groups)),
        )
        self.assertEqual(
            set().union(*tracking_groups),
            set(ObjectTrackingConfig.model_fields),
        )
        self.assertEqual(
            sum(len(group) for group in tracking_groups),
            len(set().union(*tracking_groups)),
        )
        self.assertEqual(
            set().union(*depth_groups),
            set(DepthConfig.model_fields),
        )
        self.assertEqual(
            sum(len(group) for group in depth_groups),
            len(set().union(*depth_groups)),
        )
        self.assertLessEqual(
            DETECTOR_OBJECT_TRACKING_RESET_FIELDS,
            DETECTOR_OBJECT_ENGINE_FIELDS,
        )

    def test_embedding_profile_restarts_only_face_engine(self) -> None:
        active = Mock()
        current = AppConfig()
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.detector.face_embedding_profile = "adaface"
        with patch("survng.app.main.reload_manager") as reload, patch("survng.app.main.save_config"):
            effective, result = main.apply_config_update(incoming)
        reload.assert_not_called()
        active.reconfigure_inference.assert_called_once_with(effective.detector, {"face"}, refresh_tracking=False)
        self.assertEqual(result["subsystems_restarted"], ["face_inference"])

    def test_visit_policy_does_not_restart_active_tracking_sessions(self) -> None:
        active = Mock()
        current = AppConfig()
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.detector.tracking.visit_match_threshold = .95
        with patch("survng.app.main.reload_manager") as reload, patch("survng.app.main.save_config"):
            effective, result = main.apply_config_update(incoming)
        reload.assert_not_called()
        active.reconfigure_object_tracking.assert_not_called()
        active.reconfigure_inference.assert_not_called()
        active.reconfigure_detector_policy.assert_called_once_with(effective)
        self.assertEqual(result["apply_mode"], "hot")

    def test_manager_reload_is_refused_during_shutdown(self) -> None:
        active = Mock()
        main.config = AppConfig(base_path="/old")
        main.manager = active
        main.APPLICATION_STOPPING.set()

        with patch("survng.app.main.AppManager") as manager_factory:
            with self.assertRaisesRegex(RuntimeError, "shutting down"):
                main.reload_manager(AppConfig(base_path="/new"))

        manager_factory.assert_not_called()
        active.stop_all_with_runtime_preferences.assert_not_called()

    def test_manager_reload_is_refused_while_ai_uses_active_manager(self) -> None:
        active = Mock()
        main.config = AppConfig(base_path="/old")
        main.manager = active

        with (
            patch.object(main, "_active_ai_operations", return_value={"assistant": 1}),
            patch("survng.app.main.AppManager") as manager_factory,
            self.assertRaises(main.AiOperationsActiveError),
        ):
            main.reload_manager(AppConfig(base_path="/new"))

        manager_factory.assert_not_called()
        active.stop_all_with_runtime_preferences.assert_not_called()

    def test_manager_reload_is_refused_without_stopping_active_storage_work(self) -> None:
        active = Mock()
        active.recorder.retention_status.return_value = {"state": "idle"}
        main.config = AppConfig(base_path="/old")
        main.manager = active

        with (
            patch.object(
                main.STORAGE_MAINTENANCE,
                "status",
                return_value={"status": "running", "mode": "repair"},
            ),
            patch.object(main.STORAGE_MAINTENANCE, "stop") as stop,
            patch("survng.app.main.AppManager") as manager_factory,
        ):
            with self.assertRaisesRegex(main.StorageTasksActiveError, "storage repair"):
                main.reload_manager(AppConfig(base_path="/new"))

        stop.assert_not_called()
        manager_factory.assert_not_called()
        active.stop_all_with_runtime_preferences.assert_not_called()
        self.assertIs(main.manager, active)
        self.assertEqual(main.config.base_path, "/old")

    def test_bounded_retention_cleanup_does_not_block_manager_reload(self) -> None:
        active = Mock()
        active.recorder.retention_status.return_value = {"state": "cleaning"}

        with patch.object(
            main.STORAGE_MAINTENANCE,
            "status",
            return_value={"status": "idle"},
        ):
            tasks = main._active_storage_tasks(active)

        self.assertEqual(tasks, [])

    def test_active_media_export_blocks_manager_reload(self) -> None:
        active = Mock()
        exports = Mock()
        exports.active_jobs.return_value = [{"kind": "timelapse", "status": "running"}]

        with (
            patch.object(main.STORAGE_MAINTENANCE, "status", return_value={"status": "idle"}),
            patch.object(main._recording_media_runtime, "media_exports", exports),
        ):
            tasks = main._active_storage_tasks(active)

        self.assertEqual(tasks, ["media timelapse export"])

    def test_active_media_export_blocks_ffmpeg_hot_reconfiguration(self) -> None:
        active = Mock()
        exports = Mock()
        exports.active_jobs.return_value = [{"kind": "recording", "status": "running"}]
        main.config = AppConfig(ffmpeg_path="/old/ffmpeg")
        main.manager = active

        with (
            patch.object(main._recording_media_runtime, "media_exports", exports),
            patch.object(main, "save_config") as save,
            self.assertRaisesRegex(main.StorageTasksActiveError, "media recording export"),
        ):
            main.apply_config_update(AppConfig(ffmpeg_path="/new/ffmpeg"))

        save.assert_not_called()
        active.reconfigure_recorders.assert_not_called()
        self.assertEqual(main.config.ffmpeg_path, "/old/ffmpeg")

    def test_ffmpeg_reconfiguration_reloads_capture_and_invalidates_probe_cache(self) -> None:
        active = Mock()
        current = AppConfig(ffmpeg_path="/old/ffmpeg")
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(update={"ffmpeg_path": "/new/ffmpeg"})

        with (
            patch("survng.app.main.save_config"),
            patch("survng.app.main.reload_manager", return_value=incoming) as reload,
            patch.object(
                main._recording_media_runtime,
                "clear_hardware_probe_caches",
            ) as clear,
        ):
            effective, result = main.apply_config_update(incoming)

        clear.assert_called_once_with()
        reload.assert_called_once_with(incoming, assign_ids=False, persist=True, keep_unapplied=False)
        active.reconfigure_recorders.assert_not_called()
        self.assertTrue(result["camera_workers_restarted"])

    def test_hardware_probe_cache_is_keyed_by_ffmpeg_path(self) -> None:
        runtime = main._recording_media_runtime
        previous_qsv = runtime._qsv_cache
        current = AppConfig(ffmpeg_path="/first/ffmpeg")
        main.config = current
        try:
            runtime._qsv_cache = None
            with (
                patch.object(runtime, "_dri_render_devices", return_value=[]),
                patch.object(runtime, "_run_ffmpeg_list", return_value="") as probe,
            ):
                runtime._ffmpeg_qsv_info()
                main.config = current.model_copy(update={"ffmpeg_path": "/second/ffmpeg"})
                runtime._ffmpeg_qsv_info()

            self.assertEqual(probe.call_count, 6)
            self.assertTrue(all(
                call.kwargs.get("ffmpeg_path") == "/first/ffmpeg"
                for call in probe.call_args_list[:3]
            ))
            self.assertTrue(all(
                call.kwargs.get("ffmpeg_path") == "/second/ffmpeg"
                for call in probe.call_args_list[3:]
            ))
        finally:
            runtime._qsv_cache = previous_qsv

    def test_recording_cache_status_reuses_bounded_inventory(self) -> None:
        runtime = main._recording_media_runtime
        previous_at = runtime.recording_cache_status_cached_at
        previous_inventory = runtime.recording_cache_status_cached_inventory
        try:
            runtime.recording_cache_status_cached_at = 0.0
            with patch.object(
                runtime,
                "_recording_cache_inventory",
                return_value=(7, 4096),
            ) as inventory:
                first = runtime.cache_status()
                second = runtime.cache_status()

            inventory.assert_called_once_with()
            self.assertEqual(first["entries"], 7)
            self.assertEqual(second["bytes"], 4096)
        finally:
            runtime.recording_cache_status_cached_at = previous_at
            runtime.recording_cache_status_cached_inventory = previous_inventory

    def test_failed_replacement_restores_previous_manager_without_persisting(self) -> None:
        active = Mock()
        active.runtime_preferences.return_value = {
            "recording_enabled": {"gate": False},
            "detection_enabled": {"gate": True},
            "camera_enabled": {"gate": True},
        }
        active.stop_all_with_runtime_preferences.return_value = {
            "recording_enabled": {},
            "detection_enabled": {},
        }
        candidate = Mock()
        candidate.start_all.side_effect = RuntimeError("startup failed")
        recovery = Mock()
        main.config = AppConfig(base_path="/old")
        main.manager = active

        with (
            patch("survng.app.main.AppManager", side_effect=[candidate, recovery]),
            patch("survng.app.main._recording_media_runtime._stop_recording_prewarmer"),
            patch("survng.app.main._recording_media_runtime._start_recording_prewarmer"),
            patch("survng.app.main.save_config") as save,
        ):
            with self.assertRaisesRegex(RuntimeError, "previous configuration was restored"):
                main.reload_manager(AppConfig(base_path="/new"))

        active.stop_all_with_runtime_preferences.assert_called_once_with()
        candidate.stop_all.assert_called_once_with()
        recovery.start_all.assert_called_once_with()
        recovery.apply_runtime_preferences.assert_called_once_with(
            active.runtime_preferences.return_value,
            persist=True,
        )
        save.assert_not_called()
        self.assertIs(main.manager, recovery)
        self.assertEqual(main.config.base_path, "/old")

    def test_incomplete_previous_shutdown_never_starts_overlapping_recovery(self) -> None:
        active = Mock()
        active.runtime_preferences.return_value = {
            "recording_enabled": {},
            "detection_enabled": {},
            "camera_enabled": {"gate": True},
        }
        fleet_error = CameraFleetOperationError(
            "shutdown",
            [CameraFleetFailure("gate", RuntimeError("still stopping"))],
            residual_camera_ids=["gate"],
        )
        active.stop_all_with_runtime_preferences.side_effect = (
            ManagerShutdownIncompleteError(fleet_error)
        )
        candidate = Mock()
        main.config = AppConfig(base_path="/old")
        main.manager = active

        with (
            patch("survng.app.main.AppManager", return_value=candidate) as factory,
            patch("survng.app.main._recording_media_runtime._stop_recording_prewarmer"),
            self.assertRaisesRegex(RuntimeError, "restart SurvNG"),
        ):
            main.reload_manager(AppConfig(base_path="/new"))

        factory.assert_called_once()
        candidate.start_all.assert_not_called()
        candidate.stop_all.assert_called_once_with()
        self.assertIs(main.manager, active)
        self.assertEqual(main.config.base_path, "/old")

    def test_successful_replacement_starts_before_atomic_persistence_and_swap(self) -> None:
        actions: list[str] = []
        active = Mock()
        active.runtime_preferences.return_value = {
            "recording_enabled": {},
            "detection_enabled": {},
            "camera_enabled": {},
        }
        active.stop_all_with_runtime_preferences.side_effect = lambda: (
            actions.append("old-stop")
            or {"recording_enabled": {}, "detection_enabled": {}}
        )
        candidate = Mock()
        candidate.start_all.side_effect = lambda: actions.append("new-start")
        main.config = AppConfig(base_path="/old")
        main.manager = active

        with (
            patch("survng.app.main.AppManager", return_value=candidate),
            patch("survng.app.main._recording_media_runtime._stop_recording_prewarmer"),
            patch("survng.app.main._recording_media_runtime._start_recording_prewarmer"),
            patch(
                "survng.app.main.save_config",
                side_effect=lambda *_args, **_kwargs: actions.append("save"),
            ),
        ):
            effective = main.reload_manager(AppConfig(base_path="/new"))

        self.assertEqual(actions, ["old-stop", "new-start", "save"])
        candidate.wait_for_camera_startup.assert_not_called()
        self.assertIs(main.manager, candidate)
        self.assertIs(main.config, effective)
        self.assertEqual(main.config.base_path, "/new")

    def test_persistence_failure_stops_candidate_and_restores_previous_manager(self) -> None:
        active = Mock()
        active.runtime_preferences.return_value = {
            "recording_enabled": {"removed": False},
            "detection_enabled": {"removed": False},
            "camera_enabled": {"removed": False},
        }
        active.stop_all_with_runtime_preferences.return_value = {
            "recording_enabled": {},
            "detection_enabled": {},
        }
        candidate = Mock()
        recovery = Mock()
        main.config = AppConfig(base_path="/old")
        main.manager = active

        with (
            patch("survng.app.main.AppManager", side_effect=[candidate, recovery]),
            patch("survng.app.main._recording_media_runtime._stop_recording_prewarmer"),
            patch("survng.app.main._recording_media_runtime._start_recording_prewarmer"),
            patch("survng.app.main.save_config", side_effect=OSError("disk full")),
        ):
            with self.assertRaisesRegex(RuntimeError, "previous configuration was restored"):
                main.reload_manager(AppConfig(base_path="/new"))

        candidate.start_all.assert_called_once_with()
        candidate.stop_all.assert_called_once_with()
        recovery.start_all.assert_called_once_with()
        recovery.apply_runtime_preferences.assert_called_once_with(
            active.runtime_preferences.return_value,
            persist=True,
        )
        self.assertIs(main.manager, recovery)
        self.assertEqual(main.config.base_path, "/old")

    def test_app_only_settings_hot_apply_without_restarting_cameras(self) -> None:
        active = Mock()
        current = AppConfig(base_path="/old", recording_cache_max_gb=5)
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(update={
            "base_path": "/new",
            "recording_cache_max_gb": 10,
            "event_clip_before_seconds": 8,
        })

        with (
            patch("survng.app.main.reload_manager") as reload,
            patch("survng.app.main.save_config") as save,
        ):
            effective, result = main.apply_config_update(incoming)

        reload.assert_not_called()
        save.assert_called_once_with(effective, assign_ids=False)
        active.reconfigure_mqtt.assert_not_called()
        active.reconfigure_recording_retention.assert_not_called()
        active.reconfigure_image_storage.assert_not_called()
        self.assertEqual(result["apply_mode"], "hot")
        self.assertFalse(result["camera_workers_restarted"])
        self.assertIs(main.config, effective)
        self.assertIs(active.config, effective)

    def test_speech_changes_replace_speech_alone_without_a_manager_reload(self) -> None:
        active = Mock()
        current = AppConfig.model_validate({
            "speech": {"enabled": True},
            "cameras": [{"id": "foyer", "name": "Foyer", "stream_url": "rtsp://example.invalid/foyer",
                         "speech": {"enabled": True}}],
        })
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.cameras[0].speech.enabled = False

        with (
            patch("survng.app.main.reload_manager") as reload,
            patch("survng.app.main.save_config"),
        ):
            effective, result = main.apply_config_update(incoming)

        reload.assert_not_called()
        active.reconfigure_speech.assert_called_once_with(effective)
        active.reconfigure_motion.assert_not_called()
        self.assertFalse(result["camera_workers_restarted"])
        self.assertIn("speech", result["subsystems_restarted"])

    def test_a_reload_this_process_cannot_finish_reports_the_change_saved(self) -> None:
        from survng.app.manager_reload import ManagerReloadRestartPending

        active = Mock()
        current = AppConfig(base_path="/old")
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(update={"capture_rtsp_transport": "udp"})
        pending = ManagerReloadRestartPending("stuck; restarting", persisted=True)

        with patch("survng.app.main.reload_manager", side_effect=pending) as reload:
            _effective, result = main.apply_config_update(incoming, allow_restart_pending=True)

        self.assertTrue(reload.call_args.kwargs["keep_unapplied"])
        self.assertEqual(result["apply_mode"], "restart_pending")
        self.assertTrue(result["persisted"])
        self.assertFalse(result["applied"])
        self.assertEqual(result["instance_id"], main.PROCESS_INSTANCE_ID)

        # Without a supervisor the saved change waits for a manual restart.
        manual = ManagerReloadRestartPending("stuck", persisted=True, restarting=False)
        with patch("survng.app.main.reload_manager", side_effect=manual):
            _effective, result = main.apply_config_update(incoming, allow_restart_pending=True)
        self.assertEqual(result["apply_mode"], "restart_required")

        self.assertTrue(main.RESTART_REQUIRED.is_set())
        main.RESTART_REQUIRED.clear()

        # Callers that cannot report it never ask for the change to be kept.
        unsaved = ManagerReloadRestartPending("stuck; restarting", persisted=False)
        with (
            patch("survng.app.main.reload_manager", side_effect=unsaved) as reload,
            self.assertRaises(ManagerReloadRestartPending),
        ):
            main.apply_config_update(incoming)
        self.assertFalse(reload.call_args.kwargs["keep_unapplied"])
        self.assertFalse(main.RESTART_REQUIRED.is_set())

        # Unsaved and no supervisor: still frozen until a manual restart.
        stranded = ManagerReloadRestartPending("stuck", persisted=False, restarting=False)
        try:
            with (
                patch("survng.app.main.reload_manager", side_effect=stranded),
                self.assertRaises(ManagerReloadRestartPending),
            ):
                main.apply_config_update(incoming)
            self.assertTrue(main.RESTART_REQUIRED.is_set())
        finally:
            main.RESTART_REQUIRED.clear()

    def test_camera_save_busy_with_requests_is_a_clean_retryable_refusal(self) -> None:
        """A save refused because API requests held the manager changes nothing.

        Production: live-view snapshot requests held the active generation past
        the drain period; PUT /api/config/cameras answered 500.
        """
        from fastapi.testclient import TestClient

        from survng.app.config import save_config as real_save_config

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            current = AppConfig(
                storage_dir=str(Path(directory) / "storage"),
                cameras=[CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main")],
            )
            real_save_config(current, path, assign_ids=False)
            on_disk = path.read_text(encoding="utf-8")
            active = Mock()
            active.config = current
            active.runtime_preferences.return_value = {"camera_enabled": {}}
            replacement = Mock()
            main.config = current
            main.manager = active
            changes_before = main.CONFIG_CHANGE_LOG.recent(100)
            update = {"cameras": [{
                "id": "gate",
                "name": "Gate",
                "stream_url": "rtsp://camera/replacement",
            }]}

            def save_to_test_file(value, *_args, assign_ids=True, **_kwargs):
                real_save_config(value, path, assign_ids=assign_ids)

            with (
                patch("survng.app.main.AppManager", return_value=replacement) as factory,
                patch.object(main, "save_config", side_effect=save_to_test_file),
                patch.object(main, "MANAGER_ACCESS_DRAIN_SECONDS", 0.05),
                patch.object(main, "prepare_bootstrap_token"),
                patch.object(main, "_active_storage_tasks", return_value=[]),
                patch.object(main, "_active_ai_operations", return_value={}),
                patch.object(main, "_start_face_observation_sync"),
                patch.object(main._recording_media_runtime, "prewarmer_running", return_value=True),
                patch.object(main._recording_media_runtime, "_stop_recording_prewarmer") as stop_prewarmer,
                patch.object(main._recording_media_runtime, "_start_recording_prewarmer") as start_prewarmer,
                patch.object(main._recording_media_runtime, "rebind_media_exports"),
                patch.object(main._recording_media_runtime, "clear_runtime_caches"),
            ):
                client = TestClient(main.app, raise_server_exceptions=False)
                # A request (a live-view snapshot) still uses the active manager.
                with main.MANAGER_ACCESS.lease(main.MANAGER_RELOAD_LOCK, main.get_manager):
                    refused = client.put("/api/config/cameras", json=update)

                self.assertEqual(refused.status_code, 503, refused.text)
                self.assertEqual(refused.headers.get("Retry-After"), "5")
                detail = refused.json()["detail"]
                self.assertIn("Nothing was saved or changed", detail)
                self.assertIn("try again", detail)
                self.assertTrue(refused.json()["retryable"])
                self.assertNotIn("Traceback", refused.text)
                self.assertNotIn("RuntimeError", refused.text)
                # Nothing changed: file, history, active generation, prewarmer.
                self.assertEqual(path.read_text(encoding="utf-8"), on_disk)
                self.assertEqual(main.CONFIG_CHANGE_LOG.recent(100), changes_before)
                self.assertIs(main.manager, active)
                self.assertIs(main.config, current)
                active.stop_all_with_runtime_preferences.assert_not_called()
                active.apply_runtime_preferences.assert_not_called()
                replacement.start_all.assert_not_called()
                replacement.stop_all.assert_called_once_with()
                stop_prewarmer.assert_called_once_with()
                start_prewarmer.assert_called_once_with()
                self.assertFalse(main.APPLICATION_STOPPING.is_set())

                # The same save succeeds once the request has finished.
                accepted = client.put("/api/config/cameras", json=update)

            self.assertEqual(accepted.status_code, 200, accepted.text)
            self.assertEqual(accepted.json()["apply_mode"], "manager_reload")
            self.assertEqual(factory.call_count, 2)
            self.assertIs(main.manager, replacement)
            active.stop_all_with_runtime_preferences.assert_called_once_with()
            self.assertIn("rtsp://camera/replacement", path.read_text(encoding="utf-8"))
            self.assertEqual(main.config.cameras[0].stream_url, "rtsp://camera/replacement")

    def test_camera_save_succeeds_while_a_live_snapshot_waits_on_go2rtc(self) -> None:
        """Production: snapshot polling held the manager across go2rtc fetches."""
        from fastapi.testclient import TestClient

        current = AppConfig(cameras=[CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main")])
        fetching, release = threading.Event(), threading.Event()

        def slow_go2rtc(_camera, _source="live"):
            fetching.set()
            assert release.wait(5.0)
            return b"\xff\xd8frame"

        active = Mock()
        active.config = current
        active.runtime_preferences.return_value = {"camera_enabled": {}}
        active.workers = {"gate": SimpleNamespace(status=lambda: {"running": True}, snapshot=Mock())}
        active.camera = lambda camera_id: current.cameras[0] if camera_id == "gate" else None
        active.go2rtc.snapshot.side_effect = slow_go2rtc
        replacement = Mock()
        main.config = current
        main.manager = active
        update = {"cameras": [{"id": "gate", "name": "Gate", "stream_url": "rtsp://camera/replacement"}]}
        snapshot: dict = {}
        with (
            patch("survng.app.main.AppManager", return_value=replacement),
            patch.object(main, "save_config"),
            patch.object(main, "MANAGER_ACCESS_DRAIN_SECONDS", 0.5),
            patch.object(main, "prepare_bootstrap_token"),
            patch.object(main, "_active_storage_tasks", return_value=[]),
            patch.object(main, "_active_ai_operations", return_value={}),
            patch.object(main, "_start_face_observation_sync"),
            patch.object(main._recording_media_runtime, "prewarmer_running", return_value=False),
            patch.object(main._recording_media_runtime, "_stop_recording_prewarmer"),
            patch.object(main._recording_media_runtime, "rebind_media_exports"),
            patch.object(main._recording_media_runtime, "clear_runtime_caches"),
        ):
            client = TestClient(main.app, raise_server_exceptions=False)
            poller = threading.Thread(
                target=lambda: snapshot.update(response=client.get("/api/cameras/gate/snapshot.jpg")),
                daemon=True,
            )
            poller.start()
            try:
                self.assertTrue(fetching.wait(2.0))
                saved = client.put("/api/config/cameras", json=update)
            finally:
                release.set()
                poller.join(5.0)

        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["apply_mode"], "manager_reload")
        self.assertIs(main.manager, replacement)
        self.assertFalse(poller.is_alive())
        self.assertEqual(snapshot["response"].status_code, 200)
        self.assertEqual(snapshot["response"].content, b"\xff\xd8frame")

    def test_camera_save_succeeds_while_an_event_clip_transcodes(self) -> None:
        """An ffmpeg clip build (up to 600 s) no longer holds the manager."""
        from fastapi.testclient import TestClient

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            segment = root / "segment.mp4"
            segment.write_bytes(b"recorded")
            clip = root / "clip.mp4"
            current = AppConfig(cameras=[CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main")])
            building, release = threading.Event(), threading.Event()

            def slow_transcode(_event, *, output_path, **_kwargs):
                building.set()
                assert release.wait(5.0)
                output_path.write_bytes(b"transcoded")

            active = Mock()
            active.config = current
            active.runtime_preferences.return_value = {"camera_enabled": {}}
            active.media_sessions = None
            active.events.get.return_value = {
                "id": 7, "camera_id": "gate", "created_at": "1970-01-01T00:02:30+00:00", "objects_json": "[]"}
            active.recorder.recording_rows_between.return_value = [{
                "path": str(segment), "start_epoch": 140.0, "end_epoch": 170.0, "duration_seconds": 30.0}]
            replacement = Mock()
            main.config = current
            main.manager = active
            runtime = main._recording_media_runtime
            update = {"cameras": [{"id": "gate", "name": "Gate", "stream_url": "rtsp://camera/replacement"}]}
            fetched: dict = {}
            with (
                patch("survng.app.main.AppManager", return_value=replacement),
                patch.object(main, "save_config"),
                patch.object(main, "MANAGER_ACCESS_DRAIN_SECONDS", 0.5),
                patch.object(main, "prepare_bootstrap_token"),
                patch.object(main, "_active_storage_tasks", return_value=[]),
                patch.object(main, "_active_ai_operations", return_value={}),
                patch.object(main, "_start_face_observation_sync"),
                patch.object(runtime, "prewarmer_running", return_value=False),
                patch.object(runtime, "_stop_recording_prewarmer"),
                patch.object(runtime, "rebind_media_exports"),
                patch.object(runtime, "clear_runtime_caches"),
                patch.object(runtime, "_event_clip_path", return_value=clip),
                patch.object(runtime, "_build_event_clip", side_effect=slow_transcode),
            ):
                client = TestClient(main.app, raise_server_exceptions=False)
                viewer = threading.Thread(
                    target=lambda: fetched.update(response=client.get("/api/events/7/clip.mp4")),
                    daemon=True,
                )
                viewer.start()
                try:
                    self.assertTrue(building.wait(2.0))
                    saved = client.put("/api/config/cameras", json=update)
                finally:
                    release.set()
                    viewer.join(5.0)

            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertIs(main.manager, replacement)
            self.assertFalse(viewer.is_alive())
            self.assertEqual(fetched["response"].status_code, 200, fetched["response"].text)
            self.assertEqual(fetched["response"].content, b"transcoded")

    def test_camera_save_that_needs_a_restart_still_reports_restart_pending(self) -> None:
        from fastapi.testclient import TestClient

        from survng.app.manager_reload import ManagerReloadRestartPending

        current = AppConfig(cameras=[CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main")])
        active = Mock()
        active.config = current
        main.config = current
        main.manager = active
        update = {"cameras": [{"id": "gate", "name": "Gate", "stream_url": "rtsp://camera/replacement"}]}
        client = TestClient(main.app, raise_server_exceptions=False)
        saved = ManagerReloadRestartPending("stuck; restarting", persisted=True)
        with patch("survng.app.main.reload_manager", side_effect=saved):
            response = client.put("/api/config/cameras", json=update)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["apply_mode"], "restart_pending")
        self.assertTrue(response.json()["persisted"])

        # Not saved and the process is restarting: a server fault, never a retry.
        unsaved = ManagerReloadRestartPending("stuck; restarting", persisted=False)
        with patch("survng.app.main.reload_manager", side_effect=unsaved):
            response = client.put("/api/config/cameras", json=update)
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("Retry-After", response.headers)

    def test_no_change_is_applied_while_surviving_a_restart_to_apply_a_saved_one(self) -> None:
        from fastapi import HTTPException

        active = Mock()
        current = AppConfig(base_path="/old")
        active.config = current
        main.config = current
        main.manager = active
        main.APPLICATION_STOPPING.set()
        try:
            with (
                patch("survng.app.main.save_config") as save,
                self.assertRaises(HTTPException) as raised,
            ):
                main.apply_config_update(current.model_copy(update={"base_path": "/new"}))
        finally:
            main.APPLICATION_STOPPING.clear()
        self.assertEqual(raised.exception.status_code, 503)
        save.assert_not_called()

    def test_image_storage_change_hot_applies_without_restarting_cameras(self) -> None:
        active = Mock()
        current = AppConfig()
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.image_storage.quality = 90

        with (
            patch("survng.app.main.reload_manager") as reload,
            patch("survng.app.main.save_config"),
        ):
            effective, result = main.apply_config_update(incoming)

        reload.assert_not_called()
        active.reconfigure_image_storage.assert_called_once_with(effective.image_storage)
        active.reconfigure_mqtt.assert_not_called()
        active.reconfigure_recording_retention.assert_not_called()
        self.assertEqual(result["apply_mode"], "hot")
        self.assertFalse(result["camera_workers_restarted"])

    def test_live_view_framing_saves_without_restarting_cameras(self) -> None:
        active = Mock()
        current = AppConfig(cameras=[CameraConfig(
            id="gate",
            name="Gate",
            stream_url="rtsp://camera/main",
        )])
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.cameras[0].live_view.live.focal_x = 72
        incoming.cameras[0].live_view.live.zoom = 1.4

        with (
            patch("survng.app.main.reload_manager") as reload,
            patch("survng.app.main.save_config") as save,
        ):
            effective, result = main.apply_config_update(incoming)

        reload.assert_not_called()
        save.assert_called_once_with(effective, assign_ids=False)
        active.reconfigure_motion.assert_not_called()
        self.assertEqual(result["apply_mode"], "unchanged")
        self.assertFalse(result["camera_workers_restarted"])
        self.assertEqual(effective.cameras[0].live_view.live.focal_x, 72)

    def test_detector_policy_change_hot_applies_without_restarting_cameras(self) -> None:
        active = Mock()
        current = AppConfig()
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.detector.confidence_threshold = 0.61
        incoming.detector.event_confirmation_frames = 3
        incoming.detector.event_class_confidence_thresholds = {"car": 0.7}
        incoming.detector.face_match_threshold = 0.55
        incoming.detector.face_max_observations = 1500

        with (
            patch("survng.app.main.reload_manager") as reload,
            patch("survng.app.main.save_config"),
        ):
            effective, result = main.apply_config_update(incoming)

        reload.assert_not_called()
        active.reconfigure_detector_policy.assert_called_once_with(effective)
        self.assertEqual(result["apply_mode"], "hot")
        self.assertIn("detector_policy", result["hot_updated"])
        self.assertFalse(result["camera_workers_restarted"])

    def test_camera_scene_context_policy_hot_applies_without_restarting_cameras(self) -> None:
        active = Mock()
        current = AppConfig.model_validate({
            "cameras": [{
                "id": "gate",
                "name": "Gate",
                "stream_url": "rtsp://example.invalid/main",
            }],
        })
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.cameras[0].object_activity_attribution = "shadow"
        incoming.cameras[0].stationary_subject_presence = "activity"

        with (
            patch("survng.app.main.reload_manager") as reload,
            patch("survng.app.main.save_config"),
        ):
            effective, result = main.apply_config_update(incoming)

        reload.assert_not_called()
        active.reconfigure_detector_policy.assert_called_once_with(effective)
        self.assertEqual(result["apply_mode"], "hot")
        self.assertFalse(result["camera_workers_restarted"])

    def test_stationary_person_suppression_hot_applies_globally_and_per_camera(self) -> None:
        for change in ("detector", "camera"):
            with self.subTest(change=change):
                active = Mock()
                current = AppConfig(cameras=[
                    CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main"),
                ])
                active.config = current
                main.config = current
                main.manager = active
                incoming = current.model_copy(deep=True)
                if change == "detector":
                    incoming.detector.stationary_person_suppression = "suppress"
                else:
                    incoming.cameras[0].stationary_person_suppression = "suppress"

                with (
                    patch("survng.app.main.reload_manager") as reload,
                    patch("survng.app.main.save_config"),
                ):
                    effective, result = main.apply_config_update(incoming)

                reload.assert_not_called()
                active.reconfigure_detector_policy.assert_called_once_with(effective)
                self.assertEqual(result["apply_mode"], "hot")
                self.assertFalse(result["camera_workers_restarted"])

    def test_parked_double_check_hot_applies_globally_and_per_camera(self) -> None:
        for change in ("detector", "camera"):
            with self.subTest(change=change):
                active = Mock()
                current = AppConfig(cameras=[
                    CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main"),
                ])
                active.config = current
                main.config = current
                main.manager = active
                incoming = current.model_copy(deep=True)
                if change == "detector":
                    incoming.detector.parked_double_check_seconds = 10
                else:
                    incoming.cameras[0].parked_double_check_seconds = 0

                with (
                    patch("survng.app.main.reload_manager") as reload,
                    patch("survng.app.main.save_config"),
                ):
                    effective, result = main.apply_config_update(incoming)

                reload.assert_not_called()
                active.reconfigure_detector_policy.assert_called_once_with(effective)
                self.assertEqual(result["apply_mode"], "hot")
                self.assertFalse(result["camera_workers_restarted"])

    def test_a_camera_worker_hot_applies_person_suppression_to_its_attributor(self) -> None:
        from types import SimpleNamespace

        from survng.app.camera import CameraWorker
        from survng.app.config import DetectorConfig
        from survng.app.object_activity import ObjectActivityAttributor
        from survng.app.motion_pipeline.decision_handler import MotionDecisionHandler

        attributor = ObjectActivityAttributor("enforce", person_suppression="exempt")
        handler = SimpleNamespace(activity_attributor=attributor)
        handler.reconfigure_activity_attribution = (
            lambda mode: MotionDecisionHandler.reconfigure_activity_attribution(handler, mode)
        )
        handler.reconfigure_stationary_person_suppression = (
            lambda value: MotionDecisionHandler.reconfigure_stationary_person_suppression(handler, value)
        )
        camera = CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main")
        worker = SimpleNamespace(camera=camera.model_copy(deep=True), motion_decision_handler=handler)
        worker.reconfigure_object_activity_attribution = (
            lambda mode: CameraWorker.reconfigure_object_activity_attribution(worker, mode)
        )
        updated = camera.model_copy(deep=True)
        updated.stationary_person_suppression = "suppress"

        CameraWorker.reconfigure_stationary_subject_policy(worker, updated, DetectorConfig())

        self.assertEqual(worker.camera.stationary_person_suppression, "suppress")
        self.assertEqual(attributor.person_suppression, "suppress")
        updated.stationary_person_suppression = "inherit"
        CameraWorker.reconfigure_stationary_subject_policy(
            worker, updated, DetectorConfig(stationary_person_suppression="exempt"),
        )
        self.assertEqual(attributor.person_suppression, "exempt")

    def test_camera_motion_scalar_tuning_hot_applies_without_worker_restart(self) -> None:
        active = Mock()
        current = AppConfig(cameras=[
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main"),
        ])
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.cameras[0].motion_qualification.visual_backup_min_score = 0.76

        with (
            patch("survng.app.main.reload_manager") as reload,
            patch("survng.app.main.save_config"),
        ):
            effective, result = main.apply_config_update(incoming)

        reload.assert_not_called()
        active.reconfigure_motion.assert_called_once_with(
            effective,
            restart_camera_ids=set(),
            hot_camera_ids={"gate"},
        )
        self.assertEqual(result["apply_mode"], "hot")
        self.assertIn("motion_policy", result["hot_updated"])
        self.assertFalse(result["camera_workers_restarted"])

    def test_motion_analysis_capacity_hot_applies_without_worker_restart(self) -> None:
        active = Mock()
        current = AppConfig(cameras=[
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main"),
        ])
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.motion_qualification.max_concurrent_analysis = 4

        with (
            patch("survng.app.main.reload_manager") as reload,
            patch("survng.app.main.save_config"),
        ):
            effective, result = main.apply_config_update(incoming)

        reload.assert_not_called()
        active.reconfigure_motion.assert_called_once_with(
            effective,
            restart_camera_ids=set(),
            hot_camera_ids={"gate"},
        )
        self.assertEqual(result["apply_mode"], "hot")
        self.assertIn("motion_analysis_capacity", result["hot_updated"])
        self.assertIn("motion_policy", result["hot_updated"])
        self.assertFalse(result["camera_workers_restarted"])

    def test_camera_motion_structural_change_restarts_only_affected_camera(self) -> None:
        active = Mock()
        current = AppConfig(cameras=[
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main"),
            CameraConfig(id="yard", name="Yard", stream_url="rtsp://camera/yard"),
        ])
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.cameras[0].motion_qualification.frame_width = 640

        with (
            patch("survng.app.main.reload_manager") as reload,
            patch("survng.app.main.save_config"),
        ):
            effective, result = main.apply_config_update(incoming)

        reload.assert_not_called()
        active.reconfigure_motion.assert_called_once_with(
            effective,
            restart_camera_ids={"gate"},
            hot_camera_ids=set(),
        )
        self.assertEqual(result["subsystems_restarted"], ["camera:gate"])
        self.assertTrue(result["camera_workers_restarted"])

    def test_global_motion_tuning_hot_applies_only_to_inheriting_camera(self) -> None:
        gate = CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main")
        yard = CameraConfig(id="yard", name="Yard", stream_url="rtsp://camera/yard")
        yard.motion_qualification.visual_backup_min_score = 0.82
        active = Mock()
        current = AppConfig(cameras=[gate, yard])
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.motion_qualification.visual_backup_min_score = 0.78

        with (
            patch("survng.app.main.reload_manager") as reload,
            patch("survng.app.main.save_config"),
        ):
            effective, _result = main.apply_config_update(incoming)

        reload.assert_not_called()
        active.reconfigure_motion.assert_called_once_with(
            effective,
            restart_camera_ids=set(),
            hot_camera_ids={"gate"},
        )

    def test_detector_engine_change_restarts_only_object_inference(self) -> None:
        active = Mock()
        current = AppConfig()
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.detector.device = "GPU"
        with (
            patch("survng.app.main.reload_manager") as reload,
            patch("survng.app.main.save_config"),
        ):
            effective, result = main.apply_config_update(incoming)

        reload.assert_not_called()
        active.reconfigure_inference.assert_called_once_with(
            effective.detector,
            {"object"},
            refresh_tracking=False,
        )
        active.reconfigure_detector_policy.assert_not_called()
        self.assertEqual(result["subsystems_restarted"], ["object_inference"])
        self.assertFalse(result["camera_workers_restarted"])

    def test_detector_worker_count_restarts_only_object_inference(self) -> None:
        active = Mock()
        current = AppConfig()
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.detector.object_worker_count = 3

        with (
            patch("survng.app.main.reload_manager") as reload,
            patch("survng.app.main.save_config"),
        ):
            effective, result = main.apply_config_update(incoming)

        reload.assert_not_called()
        active.reconfigure_inference.assert_called_once_with(
            effective.detector,
            {"object"},
            refresh_tracking=False,
        )
        self.assertEqual(result["subsystems_restarted"], ["object_inference"])
        self.assertFalse(result["camera_workers_restarted"])

    def test_tracking_sample_rate_change_reloads_capture_processes(self) -> None:
        active = Mock()
        current = AppConfig()
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.detector.tracking.sample_fps = 3.0

        with (
            patch(
                "survng.app.main.reload_manager",
                return_value=incoming,
            ) as reload,
            patch("survng.app.main.save_config"),
        ):
            effective, result = main.apply_config_update(incoming)

        reload.assert_called_once_with(incoming, assign_ids=False, persist=True, keep_unapplied=False)
        active.reconfigure_object_tracking.assert_not_called()
        self.assertIs(effective, incoming)
        self.assertEqual(result["apply_mode"], "manager_reload")
        self.assertTrue(result["camera_workers_restarted"])

    def test_other_tracking_session_changes_rebuild_only_tracking_sessions(self) -> None:
        active = Mock()
        current = AppConfig()
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.detector.tracking.max_active_cameras = 4

        with (
            patch("survng.app.main.reload_manager") as reload,
            patch("survng.app.main.save_config"),
        ):
            effective, result = main.apply_config_update(incoming)

        reload.assert_not_called()
        active.reconfigure_object_tracking.assert_called_once_with(effective.detector)
        active.reconfigure_detector_policy.assert_not_called()
        self.assertEqual(result["apply_mode"], "targeted")
        self.assertEqual(result["subsystems_restarted"], ["tracking_sessions"])
        self.assertFalse(result["camera_workers_restarted"])

    def test_tracking_engine_change_restarts_reid_and_tracking_sessions(self) -> None:
        active = Mock()
        current = AppConfig()
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.detector.tracking.reid_device = "GPU"
        with (
            patch("survng.app.main.reload_manager") as reload,
            patch("survng.app.main.save_config"),
        ):
            effective, result = main.apply_config_update(incoming)

        reload.assert_not_called()
        active.reconfigure_inference.assert_called_once_with(
            effective.detector,
            {"reid"},
            refresh_tracking=True,
        )
        active.reconfigure_object_tracking.assert_not_called()
        self.assertEqual(
            result["subsystems_restarted"],
            ["tracking_sessions", "reid_inference"],
        )
        self.assertFalse(result["camera_workers_restarted"])

    def test_disabling_each_reid_switch_refreshes_all_tracking_owners(self) -> None:
        for field in ("reid_enabled", "vehicle_reid_enabled"):
            with self.subTest(field=field):
                active = Mock()
                current = AppConfig()
                current.detector.tracking.reid_model_path = "person.xml"
                current.detector.tracking.vehicle_reid_model_path = "vehicle.xml"
                setattr(current.detector.tracking, field, True)
                active.config = current
                main.config = current
                main.manager = active
                incoming = current.model_copy(deep=True)
                setattr(incoming.detector.tracking, field, False)
                with patch("survng.app.main.save_config"):
                    effective, _ = main.apply_config_update(incoming)
                active.reconfigure_inference.assert_called_once_with(
                    effective.detector, {"reid"}, refresh_tracking=True,
                )

    def test_enabling_reid_or_changing_vehicle_labels_refreshes_worker_and_tracking(self) -> None:
        changes = (
            {"reid_enabled": True},
            {"vehicle_reid_enabled": True},
            {"reid_enabled": True, "vehicle_reid_enabled": True},
            {"vehicle_reid_labels": ["car", "truck", "bus", "motorcycle", "bicycle"]},
        )
        for change in changes:
            with self.subTest(change=change):
                active = Mock()
                current = AppConfig()
                current.detector.tracking.reid_model_path = "person.xml"
                current.detector.tracking.vehicle_reid_model_path = "vehicle.xml"
                if "vehicle_reid_labels" in change:
                    current.detector.tracking.vehicle_reid_enabled = True
                active.config = current
                main.config = current
                main.manager = active
                incoming = current.model_copy(deep=True)
                for field, value in change.items():
                    setattr(incoming.detector.tracking, field, value)
                with patch("survng.app.main.save_config"):
                    effective, _ = main.apply_config_update(incoming)
                active.reconfigure_inference.assert_called_once_with(
                    effective.detector, {"reid"}, refresh_tracking=True,
                )

    def test_shared_inference_cache_change_restarts_all_inference_roles(self) -> None:
        active = Mock()
        current = AppConfig()
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.detector.cache_dir = "/tmp/new-openvino-cache"

        with (
            patch("survng.app.main.reload_manager") as reload,
            patch("survng.app.main.save_config"),
        ):
            effective, result = main.apply_config_update(incoming)

        reload.assert_not_called()
        active.reconfigure_inference.assert_called_once_with(
            effective.detector,
            {"object", "face", "reid", "depth"},
            refresh_tracking=False,
        )
        self.assertEqual(result["apply_mode"], "targeted")
        self.assertEqual(
            result["subsystems_restarted"],
            [
                "object_inference",
                "face_inference",
                "reid_inference",
                "depth_inference",
            ],
        )
        self.assertFalse(result["camera_workers_restarted"])

    def test_depth_policy_change_restarts_depth_worker_and_refreshes_policy(self) -> None:
        active = Mock()
        current = AppConfig()
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.detector.depth.max_distance_m = 90.0

        with (
            patch("survng.app.main.reload_manager") as reload,
            patch("survng.app.main.save_config"),
        ):
            effective, result = main.apply_config_update(incoming)

        reload.assert_not_called()
        active.reconfigure_inference.assert_called_once_with(
            effective.detector,
            {"depth"},
            refresh_tracking=False,
        )
        active.reconfigure_detector_policy.assert_called_once_with(effective)
        self.assertEqual(result["subsystems_restarted"], ["depth_inference"])
        self.assertIn("detector_policy", result["hot_updated"])

    def test_model_change_restarts_object_inference_and_tracking_sessions(self) -> None:
        active = Mock()
        current = AppConfig()
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.detector.model_path = "/models/replacement.xml"

        with (
            patch("survng.app.main.reload_manager") as reload,
            patch("survng.app.main.save_config"),
        ):
            effective, result = main.apply_config_update(incoming)

        reload.assert_not_called()
        active.reconfigure_inference.assert_called_once_with(
            effective.detector,
            {"object"},
            refresh_tracking=True,
        )
        self.assertEqual(
            result["subsystems_restarted"],
            ["tracking_sessions", "object_inference"],
        )
        self.assertFalse(result["camera_workers_restarted"])

    def test_failed_tracking_session_apply_rolls_back_runtime(self) -> None:
        active = Mock()
        current = AppConfig()
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.detector.tracking.lost_timeout_seconds = 4.0
        active.reconfigure_object_tracking.side_effect = [
            RuntimeError("tracking failed"),
            None,
        ]

        with patch("survng.app.main.save_config") as save:
            with self.assertRaisesRegex(RuntimeError, "tracking failed"):
                main.apply_config_update(incoming)

        self.assertEqual(active.reconfigure_object_tracking.call_args_list, [
            unittest.mock.call(incoming.detector),
            unittest.mock.call(current.detector),
        ])
        self.assertEqual(save.call_count, 2)
        self.assertIs(main.config, current)
        self.assertIs(active.config, current)

    def test_failed_detector_policy_hot_apply_rolls_back_runtime_and_persistence(self) -> None:
        active = Mock()
        current = AppConfig()
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.detector.require_incident_zone = False
        active.reconfigure_detector_policy.side_effect = [RuntimeError("policy failed"), None]

        with patch("survng.app.main.save_config") as save:
            with self.assertRaisesRegex(RuntimeError, "policy failed"):
                main.apply_config_update(incoming)

        self.assertEqual(active.reconfigure_detector_policy.call_args_list, [
            unittest.mock.call(incoming),
            unittest.mock.call(current),
        ])
        self.assertEqual(save.call_count, 2)
        self.assertIs(main.config, current)
        self.assertIs(active.config, current)

    def test_mqtt_change_restarts_only_mqtt(self) -> None:
        active = Mock()
        current = AppConfig()
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.mqtt.host = "broker.local"
        incoming.mqtt.enabled = True

        with (
            patch("survng.app.main.reload_manager") as reload,
            patch("survng.app.main.save_config"),
        ):
            _effective, result = main.apply_config_update(incoming)

        reload.assert_not_called()
        active.reconfigure_mqtt.assert_called_once_with(incoming.mqtt)
        active.reconfigure_recording_retention.assert_not_called()
        self.assertEqual(result["subsystems_restarted"], ["mqtt"])
        self.assertFalse(result["camera_workers_restarted"])

    def test_classification_change_does_not_reload_the_manager(self) -> None:
        active = Mock()
        current = AppConfig()
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.classification.enabled = True
        incoming.classification.data_dir = "/var/lib/survng/classification"

        with (
            patch("survng.app.main.reload_manager") as reload,
            patch("survng.app.main.save_config"),
        ):
            _effective, result = main.apply_config_update(incoming)

        reload.assert_not_called()
        active.reconfigure_classification.assert_called_once_with(incoming.classification)
        self.assertFalse(result["camera_workers_restarted"])
        self.assertNotIn("manager", result["subsystems_restarted"])
        self.assertEqual(result["apply_mode"], "hot")
        self.assertIn("classification", result["hot_updated"])

    def test_semantic_search_change_restarts_only_semantic_search(self) -> None:
        active = Mock()
        current = AppConfig()
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.semantic_search.enabled = True
        incoming.semantic_search.model_dir = "/models/mobileclip2"

        with (
            patch("survng.app.main.reload_manager") as reload,
            patch("survng.app.main.save_config"),
        ):
            effective, result = main.apply_config_update(incoming)

        reload.assert_not_called()
        active.reconfigure_semantic_search.assert_called_once_with(
            effective.semantic_search
        )
        self.assertEqual(result["subsystems_restarted"], ["semantic_search"])
        self.assertFalse(result["camera_workers_restarted"])

    def test_camera_retention_override_hot_applies_only_retention(self) -> None:
        active = Mock()
        camera = CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main")
        current = AppConfig(cameras=[camera])
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.cameras[0].retention.main_days = 14

        with (
            patch("survng.app.main.reload_manager") as reload,
            patch("survng.app.main.save_config"),
        ):
            effective, result = main.apply_config_update(incoming)

        reload.assert_not_called()
        active.reconfigure_mqtt.assert_not_called()
        active.reconfigure_recording_retention.assert_called_once_with(effective)
        self.assertIn("retention", result["hot_updated"])
        self.assertFalse(result["camera_workers_restarted"])

    def test_database_retention_change_hot_applies_without_manager_reload(self) -> None:
        active = Mock()
        current = AppConfig()
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.database_retention.dry_run = False

        with (
            patch("survng.app.main.reload_manager") as reload,
            patch("survng.app.main.save_config"),
        ):
            effective, result = main.apply_config_update(incoming)

        reload.assert_not_called()
        active.reconfigure_database_retention.assert_called_once_with(effective)
        active.reconfigure_recording_retention.assert_not_called()
        self.assertFalse(effective.database_retention.dry_run)
        self.assertIn("database_retention", result["hot_updated"])
        self.assertFalse(result["camera_workers_restarted"])

    def test_camera_owned_change_uses_full_manager_reload(self) -> None:
        active = Mock()
        current = AppConfig()
        active.config = current
        main.config = current
        main.manager = active
        replacement = current.model_copy(update={"storage_dir": "/new/storage"})
        effective = replacement.model_copy(deep=True)

        with patch("survng.app.main.reload_manager", return_value=effective) as reload:
            result_config, result = main.apply_config_update(replacement)

        reload.assert_called_once_with(effective, assign_ids=False, persist=True, keep_unapplied=False)
        self.assertIs(result_config, effective)
        self.assertEqual(result["apply_mode"], "manager_reload")
        self.assertTrue(result["camera_workers_restarted"])

    def test_recorder_setting_restarts_only_recorders(self) -> None:
        active = Mock()
        current = AppConfig(recording_segment_seconds=10)
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(update={"recording_segment_seconds": 30})

        with (
            patch("survng.app.main.reload_manager") as reload,
            patch("survng.app.main.save_config"),
        ):
            effective, result = main.apply_config_update(incoming)

        reload.assert_not_called()
        active.reconfigure_recorders.assert_called_once_with(effective)
        active.reconfigure_mqtt.assert_not_called()
        self.assertEqual(result["subsystems_restarted"], ["recorders"])
        self.assertFalse(result["camera_workers_restarted"])

    def test_hot_apply_persistence_failure_rolls_runtime_back(self) -> None:
        active = Mock()
        current = AppConfig()
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.retention.main_days = 3
        incoming.mqtt.host = "new-broker.local"
        active.reconfigure_mqtt.side_effect = [RuntimeError("mqtt failed"), None]

        with patch("survng.app.main.save_config") as save:
            with self.assertRaisesRegex(RuntimeError, "mqtt failed"):
                main.apply_config_update(incoming)

        self.assertEqual(active.reconfigure_mqtt.call_args_list, [
            unittest.mock.call(incoming.mqtt),
            unittest.mock.call(current.mqtt),
        ])
        active.reconfigure_recording_retention.assert_not_called()
        self.assertEqual(save.call_count, 2)
        self.assertEqual(save.call_args_list[0].args[0], incoming)
        self.assertIs(save.call_args_list[1].args[0], current)
        self.assertIs(main.config, current)
        self.assertIs(active.config, current)

    def test_hot_apply_persistence_failure_does_not_touch_runtime(self) -> None:
        active = Mock()
        current = AppConfig()
        active.config = current
        main.config = current
        main.manager = active
        incoming = current.model_copy(deep=True)
        incoming.mqtt.host = "new-broker.local"

        with patch("survng.app.main.save_config", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                main.apply_config_update(incoming)

        active.reconfigure_mqtt.assert_not_called()
        active.reconfigure_recording_retention.assert_not_called()
        self.assertIs(main.config, current)
        self.assertIs(active.config, current)

    def test_start_does_not_revive_a_prewarmer_that_is_still_stopping(self) -> None:
        runtime = main._recording_media_runtime
        original_thread = runtime.recording_prewarm_thread
        original_stop_state = runtime.recording_prewarm_stop.is_set()
        active = Mock()
        active.is_alive.return_value = True
        runtime.recording_prewarm_thread = active
        runtime.recording_prewarm_stop.set()
        try:
            main._recording_media_runtime._start_recording_prewarmer()
            self.assertTrue(runtime.recording_prewarm_stop.is_set())
            active.start.assert_not_called()
        finally:
            runtime.recording_prewarm_thread = original_thread
            if original_stop_state:
                runtime.recording_prewarm_stop.set()
            else:
                runtime.recording_prewarm_stop.clear()

    def test_media_exports_rebind_to_replacement_manager_generation(self) -> None:
        runtime = main._recording_media_runtime
        previous_value = runtime.media_exports
        previous = Mock()
        previous.is_running.return_value = True
        previous.stop.return_value = True
        replacement = Mock()
        try:
            runtime.media_exports = previous
            with patch.object(
                runtime,
                "_new_media_export_manager",
                return_value=replacement,
            ):
                rebound = runtime.rebind_media_exports()

            self.assertTrue(rebound)
            previous.stop.assert_called_once_with(timeout=10.0)
            replacement.start.assert_called_once_with()
            self.assertIs(runtime.media_exports, replacement)
        finally:
            runtime.media_exports = previous_value

    def test_media_exports_rebind_when_only_media_locations_change(self) -> None:
        runtime = main._recording_media_runtime
        previous_value = runtime.media_exports
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            previous = Mock()
            previous.storage_dir = root
            previous.database_dir = root
            previous.media_storage = object()
            previous.is_running.return_value = False
            previous.stop.return_value = True
            replacement = Mock()
            manager = SimpleNamespace(
                storage_dir=root,
                database_dir=root,
                media_storage=object(),
            )
            try:
                runtime.media_exports = previous
                with (
                    patch.object(main, "manager", manager),
                    patch.object(
                        runtime,
                        "_new_media_export_manager",
                        return_value=replacement,
                    ) as factory,
                ):
                    rebound = runtime.rebind_media_exports()

                self.assertTrue(rebound)
                factory.assert_called_once_with(manager)
                self.assertIs(runtime.media_exports, replacement)
            finally:
                runtime.media_exports = previous_value

    def test_failed_media_export_rebind_restores_previous_worker(self) -> None:
        runtime = main._recording_media_runtime
        previous_value = runtime.media_exports
        previous = Mock()
        previous.is_running.return_value = True
        previous.stop.return_value = True
        try:
            runtime.media_exports = previous
            with patch.object(
                runtime,
                "_new_media_export_manager",
                side_effect=OSError("storage unavailable"),
            ):
                rebound = runtime.rebind_media_exports()

            self.assertFalse(rebound)
            previous.start.assert_called_once_with()
            self.assertIs(runtime.media_exports, previous)
        finally:
            runtime.media_exports = previous_value

    def test_stop_reports_a_prewarmer_that_cannot_be_reaped(self) -> None:
        runtime = main._recording_media_runtime
        original_thread = runtime.recording_prewarm_thread
        original_stop_state = runtime.recording_prewarm_stop.is_set()
        active = Mock()
        active.is_alive.return_value = True
        runtime.recording_prewarm_thread = active
        try:
            with patch.object(runtime, "recording_prewarm_process", None):
                with self.assertRaisesRegex(RuntimeError, "did not stop"):
                    main._recording_media_runtime._stop_recording_prewarmer()
        finally:
            runtime.recording_prewarm_thread = original_thread
            if original_stop_state:
                runtime.recording_prewarm_stop.set()
            else:
                runtime.recording_prewarm_stop.clear()


if __name__ == "__main__":
    unittest.main()
