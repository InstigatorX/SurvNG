from __future__ import annotations

import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from fastapi.responses import StreamingResponse

from survng.app.config import AppConfig
from survng.app.event_store.store import TrackingCapacitySample, tracking_capacity_series
from survng.app.system_telemetry import (
    DiagnosticSessionRequest,
    SystemTelemetryDependencies,
    SystemTelemetryService,
    create_system_telemetry_router,
)
from survng.app.tracking_capacity_history import TrackingCapacityHistory


class SystemTelemetryRouterTest(unittest.TestCase):
    @staticmethod
    def _event_store(marker: str) -> SimpleNamespace:
        return SimpleNamespace(
            tracking_capacity_samples=Mock(return_value=[]),
        )

    @staticmethod
    def _telemetry_store(marker: str) -> SimpleNamespace:
        return SimpleNamespace(
            operational_history=Mock(return_value=[{"marker": marker}]),
            memory_history=Mock(return_value=[]),
            sample_times=Mock(return_value=[]),
            lifecycle_events=Mock(return_value=[]),
        )

    def test_persisted_history_cache_is_invalidated_for_new_event_store(self) -> None:
        service = SystemTelemetryService()
        first_store = self._event_store("first")
        second_store = self._event_store("second")
        first_telemetry = self._telemetry_store("first")
        second_telemetry = self._telemetry_store("second")

        first = service.persisted_history(SimpleNamespace(events=first_store, telemetry=first_telemetry), "gate")
        second = service.persisted_history(SimpleNamespace(events=second_store, telemetry=second_telemetry), "gate")

        self.assertEqual(first["runtime"]["short"], [{"marker": "first"}])
        self.assertEqual(second["runtime"]["short"], [{"marker": "second"}])
        self.assertEqual(first_telemetry.operational_history.call_count, 2)
        self.assertEqual(second_telemetry.operational_history.call_count, 2)

    def test_telemetry_request_uses_one_manager_generation_and_its_config(self) -> None:
        first_config = object()
        second_config = object()
        managers = iter(
            (
                SimpleNamespace(config=first_config),
                SimpleNamespace(config=second_config),
            )
        )
        service = Mock()
        service.telemetry.side_effect = ({"generation": 1}, {"generation": 2})
        fallback_config = Mock()
        router = create_system_telemetry_router(
            SystemTelemetryDependencies(
                get_manager=lambda: next(managers),
                get_config=fallback_config,
            ),
            service,
        )
        endpoint = next(
            route.endpoint for route in router.routes if route.path == "/api/telemetry"
        )

        self.assertEqual(endpoint(hours=2, camera_id="gate"), {"generation": 1})
        self.assertEqual(endpoint(hours=24, camera_id=""), {"generation": 2})

        first_call, second_call = service.telemetry.call_args_list
        self.assertIs(first_call.args[1], first_config)
        self.assertEqual(first_call.kwargs, {"hours": 2, "camera_id": "gate"})
        self.assertIs(second_call.args[1], second_config)
        fallback_config.assert_not_called()

    def test_system_status_request_resolves_manager_once(self) -> None:
        active_manager = object()
        get_manager = Mock(return_value=active_manager)
        service = Mock()
        service.system_status.return_value = {"instance_id": "test"}
        router = create_system_telemetry_router(
            SystemTelemetryDependencies(
                get_manager=get_manager,
                get_config=Mock(),
            ),
            service,
        )
        endpoint = next(
            route.endpoint
            for route in router.routes
            if route.path == "/api/system/status"
        )

        self.assertEqual(endpoint(), {"instance_id": "test"})
        get_manager.assert_called_once_with()
        service.system_status.assert_called_once_with(active_manager)

    def test_diagnostic_routes_delegate_to_runtime_monitor(self) -> None:
        runtime_monitor = Mock()
        runtime_monitor.start_diagnostics.return_value = {"id": "session-1"}
        runtime_monitor.stop_diagnostics.return_value = True
        runtime_monitor.export_diagnostics_stream.return_value = iter([b"{}"])
        manager = SimpleNamespace(runtime_monitor=runtime_monitor)
        router = create_system_telemetry_router(
            SystemTelemetryDependencies(get_manager=lambda: manager, get_config=Mock()),
            Mock(),
        )
        routes = {(route.path, tuple(route.methods)): route.endpoint for route in router.routes}

        created = routes[("/api/telemetry/diagnostics", ("POST",))](
            DiagnosticSessionRequest(
                scope="camera", camera_id="gate", duration_seconds=900
            )
        )
        assert created == {"id": "session-1"}
        assert routes[("/api/telemetry/diagnostics/{session_id}", ("DELETE",))]("session-1") == {"stopped": True}
        response = routes[("/api/telemetry/diagnostics/{session_id}", ("GET",))](
            "session-1"
        )
        assert isinstance(response, StreamingResponse)
        assert response.headers["content-disposition"].endswith(
            'survng-diagnostics-session-1.json"'
        )

    def test_availability_route_clamps_hours_and_reads_the_telemetry_store(self) -> None:
        telemetry = SimpleNamespace(camera_availability=Mock(return_value={"gate": []}))
        manager = SimpleNamespace(telemetry=telemetry)
        router = create_system_telemetry_router(
            SystemTelemetryDependencies(get_manager=lambda: manager, get_config=Mock()),
            Mock(),
        )
        routes = {(route.path, tuple(route.methods)): route.endpoint for route in router.routes}
        endpoint = routes[("/api/telemetry/availability", ("GET",))]

        assert endpoint(24) == {"hours": 24, "cameras": {"gate": []}}
        telemetry.camera_availability.assert_called_with(hours=24)
        assert endpoint(5000)["hours"] == 168
        assert endpoint(-3)["hours"] == 1

    def test_system_status_includes_lightweight_cpu_and_application_memory(self) -> None:
        manager = SimpleNamespace(
            storage_dir=Path("/tmp"),
            recorder=SimpleNamespace(
                retention_status=Mock(return_value={
                    "last_plan_at": "2026-08-12T22:00:00+00:00",
                    "plan": {"storage": {
                        "total_bytes": 100,
                        "used_bytes": 60,
                        "free_bytes": 40,
                    }},
                }),
            ),
            statuses=Mock(return_value=[]),
            detector_status=Mock(return_value={}),
            mqtt_status=Mock(return_value={}),
            go2rtc_status=Mock(return_value={}),
            camera_startup_status=Mock(return_value={}),
        )
        service = SystemTelemetryService()

        with (
            patch.object(
                SystemTelemetryService,
                "cgroup_memory_status",
                return_value={"application_bytes": 3_221_225_472},
            ),
            patch("survng.app.system_telemetry.os.cpu_count", return_value=8),
            patch("survng.app.system_telemetry.os.getloadavg", return_value=(2.0, 1.0, 0.5)),
            patch(
                "shutil.disk_usage",
                side_effect=AssertionError("system status must not touch storage"),
            ),
        ):
            status = service.system_status(manager)

        self.assertEqual(status["resources"]["application_memory_bytes"], 3_221_225_472)
        self.assertEqual(status["resources"]["cpu_load_percent"], 25.0)
        self.assertEqual(status["lifecycle"], "running")
        # "version" is the deployment snapshot; the package version has its own key.
        from survng import __version__
        self.assertEqual(status["package_version"], __version__)
        self.assertIsInstance(status["version"], dict)
        self.assertGreaterEqual(status["uptime_seconds"], 0.0)
        self.assertEqual(status["storage"]["free_bytes"], 40)
        self.assertTrue(status["storage"]["available"])

    def test_system_status_counts_only_expected_camera_and_recording_health(self) -> None:
        manager = SimpleNamespace(
            recorder=SimpleNamespace(retention_status=Mock(return_value={"plan": {"storage": {}}})),
            statuses=Mock(return_value=[
                {"expected_enabled": True, "running": True, "recording_configured": True, "recording_enabled": True, "recording": True},
                {"expected_enabled": True, "running": False, "recording_configured": True, "recording_enabled": True, "recording": False},
                {"expected_enabled": False, "running": False, "recording_configured": True, "recording_enabled": True, "recording": False},
                {"expected_enabled": True, "running": True, "recording_configured": True, "recording_enabled": False, "recording": False},
            ]),
            detector_status=Mock(return_value={}),
            mqtt_status=Mock(return_value={}),
            go2rtc_status=Mock(return_value={}),
            camera_startup_status=Mock(return_value={}),
        )

        status = SystemTelemetryService().system_status(manager)

        self.assertEqual(status["cameras"], {
            "total": 4,
            "enabled": 3,
            "online": 2,
            "recording_expected": 2,
            "recording": 1,
        })


    def test_light_system_status_skips_runtime_worker_queries(self) -> None:
        manager = SimpleNamespace(
            recorder=SimpleNamespace(retention_status=Mock(return_value={"plan": {"storage": {}}})),
            statuses=Mock(return_value=[]),
            mqtt_status=Mock(return_value={}),
            detector_status=Mock(side_effect=AssertionError("light status queries workers")),
            go2rtc_status=Mock(side_effect=AssertionError("light status queries go2rtc")),
            camera_startup_status=Mock(side_effect=AssertionError("light status reads startup")),
        )

        status = SystemTelemetryService().system_status(manager, include_runtime_details=False)

        self.assertNotIn("detector", status)
        self.assertIn("resources", status)
        self.assertEqual(status["cameras"]["total"], 0)

if __name__ == "__main__":
    unittest.main()


class _Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class PersistedHistoryCacheTest(unittest.TestCase):
    """The Health page polls every 10 seconds; history rebuilds stay off it."""

    def setUp(self) -> None:
        self.clock = _Clock()
        patcher = patch("survng.app.system_telemetry.time.monotonic", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.service = SystemTelemetryService()
        self.addCleanup(self.service.close)
        self.generation = 1
        self.block_builds = threading.Event()
        self.release = threading.Event()
        self.build_started = threading.Event()
        self.manager = self._manager()

    def _manager(self) -> SimpleNamespace:
        def tracking(**_kwargs):
            if self.block_builds.is_set():
                self.build_started.set()
                self.assertTrue(self.release.wait(5.0))
            return []

        return SimpleNamespace(
            events=SimpleNamespace(tracking_capacity_samples=Mock(side_effect=tracking)),
            telemetry=SimpleNamespace(
                operational_history=Mock(
                    side_effect=lambda **_kwargs: [{"generation": self.generation}]
                ),
                memory_history=Mock(return_value=[]),
                sample_times=Mock(return_value=[]),
                lifecycle_events=Mock(return_value=[]),
            ),
        )

    def _history(self, manager: SimpleNamespace | None = None) -> int:
        value = self.service.persisted_history(manager or self.manager, "gate")
        return value["runtime"]["short"][0]["generation"]

    def _builds(self, manager: SimpleNamespace | None = None) -> int:
        # Each history build reads the runtime history twice.
        return (manager or self.manager).telemetry.operational_history.call_count // 2

    def _wait_for_refresh(self) -> None:
        deadline = time.perf_counter() + 5.0  # time.monotonic is patched
        while any(
            thread.name.endswith("-refresh") and thread.is_alive()
            for thread in threading.enumerate()
        ):
            self.assertLess(time.perf_counter(), deadline)
            time.sleep(0.01)

    def test_due_history_is_served_while_one_background_refresh_runs(self) -> None:
        self.assertEqual(self._history(), 1)
        self.clock.now += 60.0
        self.generation = 2
        self.block_builds.set()

        # Every poll returns the last value at once and starts no second refresh.
        self.assertEqual(self._history(), 1)
        self.assertTrue(self.build_started.wait(5.0))
        self.assertEqual(self._history(), 1)
        self.assertEqual(self._history(), 1)
        self.release.set()
        self._wait_for_refresh()

        self.assertEqual(self._history(), 2)
        self.assertEqual(self._builds(), 2)

    def test_history_left_idle_is_rebuilt_before_it_is_shown(self) -> None:
        self.assertEqual(self._history(), 1)
        self.clock.now += 600.0
        self.generation = 2

        self.assertEqual(self._history(), 2)
        self.assertEqual(self._builds(), 2)

    def test_concurrent_cold_requests_share_one_build(self) -> None:
        self.block_builds.set()
        results: list[int] = []
        first = threading.Thread(target=lambda: results.append(self._history()))
        first.start()
        self.assertTrue(self.build_started.wait(5.0))
        second = threading.Thread(target=lambda: results.append(self._history()))
        second.start()
        second.join(0.2)
        self.assertTrue(second.is_alive())
        self.release.set()
        first.join(5.0)
        second.join(5.0)

        self.assertEqual(results, [1, 1])
        self.assertEqual(self._builds(), 1)

    def test_refresh_failure_is_logged_and_keeps_serving_previous_history(self) -> None:
        self.assertEqual(self._history(), 1)
        self.clock.now += 60.0
        self.manager.events.tracking_capacity_samples.side_effect = RuntimeError(
            "database busy"
        )

        with self.assertLogs("survng.app.system_telemetry", "ERROR") as logs:
            self.assertEqual(self._history(), 1)
            self._wait_for_refresh()
        self.assertIn("could not refresh persisted telemetry history", logs.output[0])

        # A failed refresh waits a full interval before trying again.
        self.assertEqual(self._history(), 1)
        self._wait_for_refresh()
        # One read for the first build, then the one that failed.
        self.assertEqual(self.manager.events.tracking_capacity_samples.call_count, 2)

    def test_refresh_for_replaced_store_never_replaces_new_history(self) -> None:
        self.assertEqual(self._history(), 1)
        self.clock.now += 60.0
        self.generation = 2
        self.block_builds.set()
        self.assertEqual(self._history(), 1)
        self.assertTrue(self.build_started.wait(5.0))

        self.block_builds.clear()
        self.generation = 3
        replacement = self._manager()
        self.assertEqual(self._history(replacement), 3)
        self.release.set()
        self._wait_for_refresh()

        self.assertEqual(self._history(replacement), 3)
        self.assertEqual(self._builds(replacement), 1)

    def test_late_request_for_replaced_store_does_not_reset_new_history(self) -> None:
        self.assertEqual(self._history(), 1)
        self.generation = 2
        replacement = self._manager()
        self.assertEqual(self._history(replacement), 2)

        # A request that picked up the old manager before the reload.
        self.generation = 3
        self.assertEqual(self._history(), 3)
        self.assertEqual(self._history(replacement), 2)
        self.assertEqual(self._builds(replacement), 1)

    def test_closed_service_starts_no_background_refresh(self) -> None:
        self.assertEqual(self._history(), 1)
        self.service.close()
        self.clock.now += 60.0
        self.generation = 2

        self.assertEqual(self._history(), 1)
        self._wait_for_refresh()
        self.assertEqual(self._builds(), 1)

    def test_cache_is_bounded(self) -> None:
        for index in range(40):
            self.service.persisted_history(self.manager, f"camera-{index}")
        self.assertLessEqual(len(self.service._persisted_cache._entries), 32)

    def test_event_activity_is_reused_between_polls(self) -> None:
        events = SimpleNamespace(telemetry_activity=Mock(return_value={"hours": 24}))
        manager = SimpleNamespace(events=events)

        self.assertEqual(self.service.event_activity(manager, hours=24), {"hours": 24})
        self.clock.now += 10.0
        self.assertEqual(self.service.event_activity(manager, hours=24), {"hours": 24})
        self.service.event_activity(manager, hours=999)

        self.assertEqual(
            events.telemetry_activity.call_args_list,
            [call(hours=24), call(hours=168)],
        )


class TelemetryStorageTest(unittest.TestCase):
    @staticmethod
    def _manager(storage_dir: Path, retention: dict) -> SimpleNamespace:
        return SimpleNamespace(
            storage_dir=storage_dir,
            database_dir=storage_dir.parent,
            statuses=Mock(return_value=[]),
            detector_status=Mock(return_value={}),
            semantic_search_status=Mock(return_value={}),
            recorder=SimpleNamespace(retention_status=Mock(return_value=retention)),
            runtime_monitor=SimpleNamespace(diagnostic_status=Mock(return_value={})),
            events=SimpleNamespace(
                telemetry_activity=Mock(return_value={"by_camera": {}}),
                tracking_capacity_samples=Mock(return_value=[]),
            ),
            telemetry=SimpleNamespace(
                operational_history=Mock(return_value=[]),
                memory_history=Mock(return_value=[]),
                sample_times=Mock(return_value=[]),
                lifecycle_events=Mock(return_value=[]),
                operational_event_history=Mock(return_value=[]),
            ),
        )

    def _telemetry(self, retention: dict) -> tuple[dict, Path]:
        with tempfile.TemporaryDirectory() as tmpdir:
            storage_dir = Path(tmpdir) / "recordings"
            service = SystemTelemetryService()
            self.addCleanup(service.close)
            with patch(
                "shutil.disk_usage", side_effect=AssertionError("recording volume stat")
            ):
                payload = service.telemetry(
                    self._manager(storage_dir, retention),
                    AppConfig(),
                    hours=24,
                    camera_id="",
                )
            self.assertFalse(storage_dir.exists())
        return payload, storage_dir

    def test_storage_totals_come_from_retention_plan_without_touching_volume(self) -> None:
        payload, storage_dir = self._telemetry({
            "plan": {"storage": {"total_bytes": 1000, "used_bytes": 750, "free_bytes": 250}},
        })

        self.assertEqual(payload["system"]["storage"], {
            "path": str(storage_dir),
            "total_bytes": 1000,
            "used_bytes": 750,
            "free_bytes": 250,
            "used_percent": 75.0,
        })
        self.assertEqual(payload["history"][-1]["storage_used_percent"], 75.0)

    def test_storage_reads_zero_before_first_retention_plan(self) -> None:
        payload, storage_dir = self._telemetry({"plan": None})

        self.assertEqual(payload["system"]["storage"], {
            "path": str(storage_dir),
            "total_bytes": 0,
            "used_bytes": 0,
            "free_bytes": 0,
            "used_percent": 0.0,
        })
        self.assertEqual(payload["history"][-1]["storage_used_percent"], 0.0)


class TrackingCapacityHistoryTest(unittest.TestCase):
    """Health's tracking history re-reads only recent events after the first load."""

    NOW = datetime(2026, 8, 7, 12, 30, tzinfo=timezone.utc)

    @staticmethod
    def _sample(minutes_ago: float, *, camera: str = "gate", wait: float = 0.5,
                skipped: bool = False) -> TrackingCapacitySample:
        created = TrackingCapacityHistoryTest.NOW - timedelta(minutes=minutes_ago)
        return TrackingCapacitySample(
            created_at=created.isoformat(), camera_id=camera,
            epoch=created.timestamp(), wait_seconds=wait, skipped=skipped,
        )

    def _store(self, samples: list[TrackingCapacitySample]) -> SimpleNamespace:
        def read(*, since: str, camera_id: str = "") -> list[TrackingCapacitySample]:
            return [
                sample for sample in store.samples
                if sample.created_at >= since and (not camera_id or sample.camera_id == camera_id)
            ]

        store = SimpleNamespace(samples=list(samples))
        store.tracking_capacity_samples = Mock(side_effect=read)
        return store

    def _expected(self, store: SimpleNamespace, camera_id: str = "") -> dict:
        def series(hours: int, bucket_minutes: int) -> list[dict]:
            since = (self.NOW - timedelta(hours=hours)).isoformat()
            return tracking_capacity_series(
                [s for s in store.samples if s.created_at >= since
                 and (not camera_id or s.camera_id == camera_id)],
                hours=hours, bucket_minutes=bucket_minutes, now=self.NOW,
            )

        return {"short": series(2, 1), "long": series(168, 15)}

    def test_series_match_a_direct_read_for_every_camera_scope(self) -> None:
        store = self._store([
            self._sample(5), self._sample(30, camera="yard", wait=3.0),
            self._sample(200, skipped=True), self._sample(60 * 100, camera="yard"),
            self._sample(60 * 170),  # outside the seven-day window
        ])
        history = TrackingCapacityHistory()

        for camera_id in ("", "gate", "yard", "missing"):
            with self.subTest(camera_id=camera_id):
                self.assertEqual(
                    history.series(store, camera_id=camera_id, now=self.NOW),
                    self._expected(store, camera_id),
                )
        # One week read; every later call read only the overlap window.
        first, *later = store.tracking_capacity_samples.call_args_list
        self.assertEqual(
            first.kwargs["since"], (self.NOW - timedelta(hours=168)).isoformat()
        )
        self.assertEqual(
            {call.kwargs["since"] for call in later},
            {(self.NOW - timedelta(hours=2)).isoformat()},
        )

    def test_overlap_window_picks_up_new_and_late_updated_attempts(self) -> None:
        store = self._store([self._sample(60), self._sample(60 * 30)])
        history = TrackingCapacityHistory()
        history.series(store, now=self.NOW)

        # A tracking status written late for a recent event, a new event, and
        # an older event removed by retention (seen only after a re-scan).
        store.samples = [
            self._sample(60, wait=9.0), self._sample(1, camera="yard"),
        ]
        later = history.series(store, now=self.NOW)

        self.assertEqual(later["short"], self._expected(store)["short"])
        long_attempts = sum(point["attempts"] for point in later["long"])
        self.assertEqual(long_attempts, 3)

    def test_due_rescan_runs_in_background_and_replaces_older_samples(self) -> None:
        clock = _Clock(0.0)
        store = self._store([self._sample(60), self._sample(60 * 30)])
        history = TrackingCapacityHistory(rescan_seconds=3600.0, clock=clock)
        history.series(store, now=self.NOW)
        store.samples = [self._sample(60)]

        clock.now = 3601.0
        history.series(store, now=self.NOW)
        _wait_for_threads("survng-tracking-history-rescan")
        after = history.series(store, now=self.NOW)

        self.assertEqual(after, self._expected(store))

    def test_failed_rescan_is_logged_and_keeps_current_samples(self) -> None:
        clock = _Clock(0.0)
        store = self._store([self._sample(60), self._sample(60 * 30)])
        history = TrackingCapacityHistory(rescan_seconds=3600.0, clock=clock)
        before = history.series(store, now=self.NOW)
        clock.now = 3601.0

        def fail_full_scan(*, since: str, camera_id: str = ""):
            if since < (self.NOW - timedelta(hours=3)).isoformat():
                raise RuntimeError("database busy")
            return [s for s in store.samples if s.created_at >= since]

        store.tracking_capacity_samples.side_effect = fail_full_scan
        with self.assertLogs("survng.app.tracking_capacity_history", "ERROR"):
            history.series(store, now=self.NOW)
            _wait_for_threads("survng-tracking-history-rescan")

        self.assertEqual(history.series(store, now=self.NOW), before)

    def test_replaced_event_store_starts_a_new_history(self) -> None:
        first = self._store([self._sample(10)])
        second = self._store([self._sample(20, camera="yard"), self._sample(60 * 50)])
        history = TrackingCapacityHistory()
        history.series(first, now=self.NOW)

        self.assertEqual(history.series(second, now=self.NOW), self._expected(second))
        self.assertEqual(second.tracking_capacity_samples.call_count, 1)


def _wait_for_threads(name: str) -> None:
    deadline = time.perf_counter() + 5.0
    while any(thread.name == name and thread.is_alive() for thread in threading.enumerate()):
        if time.perf_counter() > deadline:
            raise AssertionError(f"{name} did not finish")
        time.sleep(0.01)
