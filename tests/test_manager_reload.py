from __future__ import annotations

import threading
import unittest
from dataclasses import replace
from unittest.mock import Mock

from survng.app.config import AppConfig
from survng.app.manager_reload import (
    ManagerGenerationLifecycle,
    ManagerReloadBusy,
    ManagerReloadHooks,
    ManagerReloadRestartPending,
)


class ManagerGenerationLifecycleTest(unittest.TestCase):
    def lifecycle(self, factory: Mock, hooks: ManagerReloadHooks) -> ManagerGenerationLifecycle:
        return ManagerGenerationLifecycle(
            lock=threading.RLock(),
            stopping=threading.Event(),
            manager_factory=factory,
            hooks=hooks,
        )

    def hooks(self) -> ManagerReloadHooks:
        return ManagerReloadHooks(
            active_storage_tasks=lambda _manager: [],
            active_ai_operations=lambda: {},
            prewarmer_running=lambda: False,
            stop_prewarmer=Mock(),
            start_prewarmer=Mock(),
            save_config=Mock(),
            publish_runtime=Mock(),
            refresh_runtime_caches=Mock(),
            storage_error=RuntimeError,
            ai_error=RuntimeError,
        )

    def test_preference_read_failure_closes_unpublished_candidate(self) -> None:
        previous = Mock()
        previous.runtime_preferences.side_effect = RuntimeError("state unavailable")
        candidate = Mock()
        hooks = self.hooks()
        lifecycle = self.lifecycle(Mock(return_value=candidate), hooks)

        with self.assertRaisesRegex(RuntimeError, "before the active manager was stopped"):
            lifecycle.reload(AppConfig(), previous, AppConfig(base_path="/new"), persist=True)

        candidate.stop_all.assert_called_once_with()
        previous.stop_all_with_runtime_preferences.assert_not_called()
        hooks.publish_runtime.assert_not_called()

    def test_success_publishes_only_after_candidate_is_started_and_persisted(self) -> None:
        order: list[str] = []
        previous = Mock()
        previous.runtime_preferences.return_value = {"camera_enabled": {}}
        previous.stop_all_with_runtime_preferences.side_effect = lambda: order.append("stop-old")
        candidate = Mock()
        candidate.start_all.side_effect = lambda: order.append("start-new")
        hooks = self.hooks()
        hooks.save_config.side_effect = lambda *_args, **_kwargs: order.append("save")
        hooks.publish_runtime.side_effect = lambda *_args: order.append("publish")

        self.lifecycle(Mock(return_value=candidate), hooks).reload(
            AppConfig(), previous, AppConfig(base_path="/new"), persist=True
        )

        self.assertEqual(order, ["stop-old", "start-new", "save", "publish"])
        hooks.refresh_runtime_caches.assert_called_once_with()

    def test_active_generation_requests_drain_before_previous_manager_stops(self) -> None:
        order: list[str] = []
        previous = Mock()
        previous.runtime_preferences.return_value = {"camera_enabled": {}}
        previous.stop_all_with_runtime_preferences.side_effect = lambda: order.append("stop-old")
        candidate = Mock()
        wait_for_manager_idle = Mock(
            side_effect=lambda active: order.append("drain-requests") or active is previous
        )
        hooks = replace(
            self.hooks(),
            wait_for_manager_idle=wait_for_manager_idle,
        )

        self.lifecycle(Mock(return_value=candidate), hooks).reload(
            AppConfig(), previous, AppConfig(base_path="/new"), persist=False
        )

        self.assertEqual(order[:2], ["drain-requests", "stop-old"])
        wait_for_manager_idle.assert_called_once_with(previous)

    def test_reload_transfers_preferences_after_leased_control_finishes(self) -> None:
        previous, candidate = Mock(), Mock()
        previous.runtime_preferences.return_value = {"detection_enabled": {"gate": True}}
        final = {"detection_enabled": {"gate": False}}

        def drain(active):
            active.runtime_preferences.return_value = final
            return True

        previous.stop_all_with_runtime_preferences.side_effect = previous.runtime_preferences
        hooks = replace(self.hooks(), wait_for_manager_idle=drain)
        self.lifecycle(Mock(return_value=candidate), hooks).reload(
            AppConfig(), previous, AppConfig(base_path="/new"), persist=False
        )
        candidate.apply_runtime_preferences.assert_called_once_with(final, persist=True)

    def test_reload_transfers_quiesced_preferences_before_candidate_accepts_commands(self) -> None:
        previous, candidate = Mock(), Mock()
        previous.runtime_preferences.return_value = {"detection_enabled": {"gate": True}}
        final = {"detection_enabled": {"gate": False}}
        previous.stop_all_with_runtime_preferences.return_value = final

        def start():
            candidate.apply_runtime_preferences.assert_called_once_with(final, persist=True)

        candidate.start_all.side_effect = start
        self.lifecycle(Mock(return_value=candidate), self.hooks()).reload(
            AppConfig(), previous, AppConfig(base_path="/new"), persist=False
        )
        candidate.start_all.assert_called_once_with()
        # A second application could overwrite commands accepted during startup.
        candidate.apply_runtime_preferences.assert_called_once_with(final, persist=True)

    def test_reload_recovery_uses_quiesced_old_generation_including_removed_cameras(self) -> None:
        previous, candidate, recovery = Mock(), Mock(), Mock()
        final = {
            "camera_enabled": {"gate": True, "removed": False},
            "recording_enabled": {"removed": False},
            "detection_enabled": {"gate": False},
        }
        previous.runtime_preferences.return_value = {**final, "detection_enabled": {"gate": True}}
        previous.stop_all_with_runtime_preferences.return_value = final
        candidate.start_all.side_effect = RuntimeError("candidate failed")
        lifecycle = self.lifecycle(Mock(side_effect=[candidate, recovery]), self.hooks())

        with self.assertRaisesRegex(RuntimeError, "previous configuration was restored"):
            lifecycle.reload(AppConfig(), previous, AppConfig(base_path="/new"), persist=False)

        recovery.apply_runtime_preferences.assert_called_once_with(final, persist=True)

    def test_reload_refuses_to_stop_manager_when_request_drain_times_out(self) -> None:
        previous = Mock()
        previous.runtime_preferences.return_value = {"camera_enabled": {}}
        candidate = Mock()
        hooks = replace(
            self.hooks(),
            wait_for_manager_idle=Mock(return_value=False),
        )

        with self.assertRaises(ManagerReloadBusy):
            self.lifecycle(Mock(return_value=candidate), hooks).reload(
                AppConfig(), previous, AppConfig(base_path="/new"), persist=False
            )

        previous.stop_all_with_runtime_preferences.assert_not_called()
        candidate.stop_all.assert_called_once_with()

    def test_a_request_drain_timeout_is_a_retryable_refusal_that_changes_nothing(self) -> None:
        previous = Mock()
        previous.runtime_preferences.return_value = {"camera_enabled": {}}
        candidate = Mock()
        hooks = replace(
            self.hooks(),
            prewarmer_running=lambda: True,
            wait_for_manager_idle=Mock(return_value=False),
            request_supervisor_restart=Mock(return_value=True),
        )
        lifecycle = self.lifecycle(Mock(return_value=candidate), hooks)

        with self.assertRaises(ManagerReloadBusy) as raised:
            lifecycle.reload(AppConfig(), previous, AppConfig(base_path="/new"), persist=True)

        # Still a RuntimeError for callers that catch the generic failure.
        self.assertIsInstance(raised.exception, RuntimeError)
        self.assertNotIsInstance(raised.exception, ManagerReloadRestartPending)
        self.assertIn("Nothing was saved or changed", str(raised.exception))
        self.assertIn("try again", str(raised.exception))
        previous.stop_all_with_runtime_preferences.assert_not_called()
        previous.apply_runtime_preferences.assert_not_called()
        candidate.start_all.assert_not_called()
        candidate.stop_all.assert_called_once_with()
        hooks.save_config.assert_not_called()
        hooks.publish_runtime.assert_not_called()
        hooks.refresh_runtime_caches.assert_not_called()
        hooks.stop_prewarmer.assert_called_once_with()
        hooks.start_prewarmer.assert_called_once_with()
        hooks.request_supervisor_restart.assert_not_called()
        self.assertFalse(lifecycle._stopping.is_set())

    def test_a_drain_timeout_while_surviving_a_stop_is_not_offered_as_a_retry(self) -> None:
        previous = Mock()
        previous.runtime_preferences.return_value = {}
        stopping = threading.Event()

        def stop_begins_while_waiting(_manager) -> bool:
            stopping.set()
            return False

        hooks = replace(self.hooks(), wait_for_manager_idle=stop_begins_while_waiting)
        lifecycle = ManagerGenerationLifecycle(
            lock=threading.RLock(), stopping=stopping,
            manager_factory=Mock(return_value=Mock()), hooks=hooks,
        )
        with self.assertRaisesRegex(RuntimeError, "before the active manager was stopped") as raised:
            lifecycle.reload(AppConfig(), previous, AppConfig(base_path="/new"), persist=True)
        self.assertNotIsInstance(raised.exception, ManagerReloadBusy)
        previous.stop_all_with_runtime_preferences.assert_not_called()
        hooks.save_config.assert_not_called()

    def test_a_drain_timeout_that_leaves_damage_is_not_reported_as_retryable(self) -> None:
        previous = Mock()
        previous.runtime_preferences.return_value = {}
        # The unpublished replacement could not be closed: restart, not retry.
        candidate = Mock()
        candidate.stop_all.side_effect = RuntimeError("candidate still open")
        hooks = replace(self.hooks(), wait_for_manager_idle=Mock(return_value=False))
        with self.assertRaises(ManagerReloadRestartPending):
            self.lifecycle(Mock(return_value=candidate), hooks).reload(
                AppConfig(), previous, AppConfig(base_path="/new"), persist=True
            )

        # The prewarmer could not be restarted: the failure is reported as is.
        hooks = replace(
            self.hooks(),
            prewarmer_running=lambda: True,
            start_prewarmer=Mock(side_effect=OSError("prewarmer failed")),
            wait_for_manager_idle=Mock(return_value=False),
        )
        with self.assertRaises(OSError):
            self.lifecycle(Mock(return_value=Mock()), hooks).reload(
                AppConfig(), previous, AppConfig(base_path="/new"), persist=True
            )

    def test_failed_candidate_cleanup_prevents_overlapping_recovery(self) -> None:
        previous = Mock()
        previous.runtime_preferences.return_value = {}
        candidate = Mock()
        candidate.stop_all.side_effect = RuntimeError("worker still alive")
        recovery = Mock()
        factory = Mock(side_effect=[candidate, recovery])
        hooks = self.hooks()
        hooks.save_config.side_effect = OSError("configuration disk unavailable")
        lifecycle = self.lifecycle(factory, hooks)
        effective = AppConfig(base_path="/new")
        with self.assertRaisesRegex(RuntimeError, "replacement manager.*restart"):
            lifecycle.reload(AppConfig(), previous, effective, persist=True)
        self.assertEqual(factory.call_count, 1)
        recovery.start_all.assert_not_called()
        hooks.publish_runtime.assert_called_once_with(effective, candidate)
        self.assertTrue(lifecycle._stopping.is_set())

    def test_failed_recovery_is_closed(self) -> None:
        previous = Mock()
        previous.runtime_preferences.return_value = {}
        candidate = Mock()
        candidate.start_all.side_effect = RuntimeError("candidate failed")
        recovery = Mock()
        recovery.start_all.side_effect = RuntimeError("recovery failed")
        hooks = self.hooks()
        lifecycle = self.lifecycle(Mock(side_effect=[candidate, recovery]), hooks)
        with self.assertRaisesRegex(RuntimeError, "could not be restored"):
            lifecycle.reload(AppConfig(), previous, AppConfig(), persist=False)
        recovery.stop_all.assert_called_once_with()
        self.assertTrue(lifecycle._stopping.is_set())

    def test_only_a_preflight_timeout_leaves_the_manager_retryable(self) -> None:
        from survng.app.onvif_handoff import PushHandoffBusy, PushPreflightBusy

        for failure, retryable in ((PushPreflightBusy, True), (PushHandoffBusy, False)):
            previous, candidate = Mock(), Mock()
            previous.stop_all_with_runtime_preferences.side_effect = failure("gate")
            hooks = self.hooks()
            lifecycle = self.lifecycle(Mock(return_value=candidate), hooks)
            with self.assertRaises(ManagerReloadBusy if retryable else RuntimeError) as caught:
                lifecycle.reload(AppConfig(), previous, AppConfig(), persist=True)
            self.assertEqual(isinstance(caught.exception, ManagerReloadBusy), retryable)
            self.assertEqual(lifecycle._stopping.is_set(), not retryable)
            hooks.save_config.assert_not_called()
            candidate.start_all.assert_not_called()
            candidate.stop_all.assert_called_once_with()

    def test_partial_candidate_start_knows_rollback_identity_before_internal_shutdown(self) -> None:
        from survng.app.config import CameraConfig

        camera = CameraConfig(id="gate", name="Gate", stream_url="rtsp://fixture/main")
        before = AppConfig(cameras=[camera])
        after = before.model_copy(deep=True)
        after.cameras[0].onvif.port += 1
        previous, candidate, recovery = Mock(), Mock(), Mock()
        previous.stop_all_with_runtime_preferences.return_value = {}
        seen = []

        def fail_during_start():
            seen.append(candidate.push_continuity.cameras["gate"].onvif.port)
            raise RuntimeError("auxiliary startup failed")

        candidate.start_all.side_effect = fail_during_start
        lifecycle = self.lifecycle(Mock(side_effect=[candidate, recovery]), self.hooks())
        with self.assertRaisesRegex(RuntimeError, "previous configuration was restored"):
            lifecycle.reload(before, previous, after, persist=True)
        self.assertEqual(seen, [camera.onvif.port])

    def test_previous_shutdown_failure_keeps_previous_owner(self) -> None:
        previous = Mock()
        previous.runtime_preferences.return_value = {}
        previous.stop_all_with_runtime_preferences.side_effect = RuntimeError("inference still alive")
        candidate = Mock()
        factory = Mock(return_value=candidate)
        hooks = self.hooks()
        lifecycle = self.lifecycle(factory, hooks)
        original = AppConfig()
        with self.assertRaisesRegex(RuntimeError, "previous manager shutdown"):
            lifecycle.reload(original, previous, AppConfig(), persist=False)
        candidate.start_all.assert_not_called()
        hooks.publish_runtime.assert_called_once_with(original, previous)
        self.assertEqual(factory.call_count, 1)
        self.assertTrue(lifecycle._stopping.is_set())

    def test_failed_recovery_cleanup_preserves_owner_for_final_shutdown(self) -> None:
        previous = Mock()
        previous.runtime_preferences.return_value = {}
        candidate = Mock()
        candidate.start_all.side_effect = RuntimeError("candidate failed")
        recovery = Mock()
        recovery.start_all.side_effect = RuntimeError("recovery failed")
        recovery.stop_all.side_effect = RuntimeError("recovery workers still alive")
        hooks = self.hooks()
        lifecycle = self.lifecycle(Mock(side_effect=[candidate, recovery]), hooks)
        original = AppConfig()
        with self.assertRaisesRegex(RuntimeError, "could not be restored"):
            lifecycle.reload(original, previous, AppConfig(), persist=False)
        hooks.publish_runtime.assert_called_once_with(original, recovery)
        self.assertTrue(lifecycle._stopping.is_set())

    def _dead_end(self, kind: str) -> tuple[Mock, Mock, AppConfig]:
        """A reload that cannot recover in-process; returns (previous, factory, config)."""
        previous = Mock()
        previous.runtime_preferences.return_value = {}
        candidate = Mock()
        recovery = Mock()
        if kind == "previous_shutdown":
            previous.stop_all_with_runtime_preferences.side_effect = RuntimeError("alive")
            return previous, Mock(return_value=candidate), AppConfig()
        if kind == "candidate_cleanup":
            candidate.start_all.side_effect = RuntimeError("candidate failed")
            candidate.stop_all.side_effect = RuntimeError("worker still alive")
            return previous, Mock(side_effect=[candidate, recovery]), AppConfig()
        candidate.start_all.side_effect = RuntimeError("candidate failed")
        recovery.start_all.side_effect = RuntimeError("recovery failed")
        return previous, Mock(side_effect=[candidate, recovery]), AppConfig()

    def test_unrecoverable_reload_requests_a_supervisor_restart_after_publishing(self) -> None:
        for kind, message in (
            ("previous_shutdown", "previous manager shutdown is still active"),
            ("candidate_cleanup", "replacement manager cleanup is incomplete"),
            ("recovery", "previous manager could not be restored"),
        ):
            with self.subTest(kind=kind):
                order: list[str] = []
                hooks = replace(
                    self.hooks(),
                    publish_runtime=Mock(side_effect=lambda *_args: order.append("publish")),
                    request_supervisor_restart=Mock(
                        side_effect=lambda reason: order.append("restart") or True
                    ),
                )
                previous, factory, original = self._dead_end(kind)
                lifecycle = self.lifecycle(factory, hooks)

                with self.assertRaisesRegex(
                    RuntimeError, f"{message}; SurvNG is restarting through its supervisor"
                ):
                    lifecycle.reload(original, previous, AppConfig(base_path="/new"), persist=False)

                hooks.request_supervisor_restart.assert_called_once()
                self.assertIn(message, hooks.request_supervisor_restart.call_args.args[0])
                self.assertTrue(lifecycle._stopping.is_set())
                if "publish" in order:
                    self.assertLess(order.index("publish"), order.index("restart"))

    def test_a_change_the_old_generation_kept_from_running_is_saved_only_when_asked(self) -> None:
        for kind, keep, saved in (
            # The old generation would not stop: the new config never ran.
            ("previous_shutdown", True, True),
            ("previous_shutdown", False, False),
            # The new config ran and failed: nothing is saved either way.
            ("candidate_cleanup", True, False),
            ("recovery", True, False),
        ):
            with self.subTest(kind=kind, keep=keep):
                hooks = replace(self.hooks(), request_supervisor_restart=Mock(return_value=True))
                previous, factory, original = self._dead_end(kind)
                requested = AppConfig(base_path="/new")
                with self.assertRaises(ManagerReloadRestartPending) as raised:
                    self.lifecycle(factory, hooks).reload(
                        original, previous, requested, persist=True, keep_unapplied=keep,
                    )
                self.assertIs(raised.exception.persisted, saved)
                self.assertTrue(raised.exception.restarting)
                if saved:
                    hooks.save_config.assert_called_once_with(requested, assign_ids=False)
                    self.assertIn("to apply the saved configuration", str(raised.exception))
                else:
                    hooks.save_config.assert_not_called()

    def test_a_failed_save_of_the_unapplied_change_is_reported_as_not_saved(self) -> None:
        hooks = replace(self.hooks(), request_supervisor_restart=Mock(return_value=False))
        hooks.save_config.side_effect = OSError("disk full")
        previous, factory, original = self._dead_end("previous_shutdown")
        with self.assertRaises(ManagerReloadRestartPending) as raised:
            self.lifecycle(factory, hooks).reload(
                original, previous, AppConfig(base_path="/new"), persist=True, keep_unapplied=True,
            )
        self.assertFalse(raised.exception.persisted)
        self.assertFalse(raised.exception.restarting)

    def test_without_a_managed_server_the_error_asks_for_a_manual_restart(self) -> None:
        hooks = replace(self.hooks(), request_supervisor_restart=Mock(return_value=False))
        previous, factory, original = self._dead_end("previous_shutdown")
        with self.assertRaisesRegex(RuntimeError, "; restart SurvNG through its supervisor"):
            self.lifecycle(factory, hooks).reload(original, previous, AppConfig(), persist=False)

    def test_a_failing_restart_request_does_not_hide_the_reload_failure(self) -> None:
        hooks = replace(
            self.hooks(), request_supervisor_restart=Mock(side_effect=RuntimeError("no server")),
        )
        previous, factory, original = self._dead_end("previous_shutdown")
        with self.assertRaisesRegex(RuntimeError, "previous manager shutdown is still active"):
            self.lifecycle(factory, hooks).reload(original, previous, AppConfig(), persist=False)

    def test_recoverable_reload_failures_do_not_restart_the_process(self) -> None:
        previous = Mock()
        previous.runtime_preferences.return_value = {}
        candidate = Mock()
        candidate.start_all.side_effect = RuntimeError("candidate failed")
        hooks = replace(self.hooks(), request_supervisor_restart=Mock(return_value=True))
        lifecycle = self.lifecycle(Mock(side_effect=[candidate, Mock()]), hooks)

        with self.assertRaisesRegex(RuntimeError, "previous configuration was restored"):
            lifecycle.reload(AppConfig(), previous, AppConfig(base_path="/new"), persist=False)

        hooks.request_supervisor_restart.assert_not_called()
        self.assertFalse(lifecycle._stopping.is_set())


if __name__ == "__main__":
    unittest.main()
