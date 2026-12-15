from __future__ import annotations

import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from survng.app.config import SemanticSearchConfig
from survng.app.runtime_monitor import ApplicationRuntimeMonitor
from survng.app.semantic_search import DisabledSemanticSearch, SemanticSearchService, UnavailableSemanticSearch


def runtime_monitor(
    *,
    statuses: list[dict] | None = None,
    sample_interval_seconds: float = 0.01,
) -> tuple[ApplicationRuntimeMonitor, Mock, Mock, Mock]:
    inference = Mock()
    inference.detector.status.return_value = {
        "runtime": {},
        "workers": {},
    }
    inference.status.return_value = {}
    inference.semantic_search.status.return_value = {"state": "disabled"}
    inference.semantic_search.ready_worker_pid.return_value = None
    events = Mock()
    state_events = Mock()
    monitor = ApplicationRuntimeMonitor(
        inference=inference,
        state_events=state_events,
        camera_statuses=Mock(return_value=statuses or []),
        sample_interval_seconds=sample_interval_seconds,
        poll_interval_seconds=0.01,
    )
    return monitor, inference, events, state_events


def test_operational_collector_persists_interval_deltas(tmp_path) -> None:
    from datetime import datetime, timezone

    from survng.app.runtime_monitor import OperationalTelemetryCollector

    collector = OperationalTelemetryCollector()
    sampled_at = datetime(2026, 8, 15, 12, 0, tzinfo=timezone.utc)
    status = {
        "id": "gate",
        "expected_enabled": True,
        "connected": True,
        "last_frame_age_seconds": 0.1,
        "capture_stats": {
            "live": {"fps": 10.0, "read_failures": 4},
            "main": {"fps": 20.0, "open_failures": 1},
        },
        "motion_qualification": {
            "analysis_frames_dropped": 2,
            "analysis_runtime": {"frames_sampled": 100},
            "event_runtime": {"episode": {"decision_counts": {"request_admitted": 3}}},
        },
    }
    _, first = collector.collect(
        [status],
        sampled_at=sampled_at,
        process_memory={},
        worker_memory={},
        system_runtime={},
        detector_runtime={},
    )
    status["capture_stats"]["live"]["read_failures"] = 6
    status["motion_qualification"]["analysis_runtime"]["frames_sampled"] = 125
    status["motion_qualification"]["event_runtime"]["episode"]["decision_counts"]["request_admitted"] = 4
    status["object_tracking"] = {
        "capacity_requests": 4,
        "capacity_waits": 2,
        "capacity_timeouts": 1,
    }
    _, second = collector.collect(
        [status],
        sampled_at=sampled_at,
        process_memory={},
        worker_memory={},
        system_runtime={},
        detector_runtime={},
    )

    assert first[0].capture_interruptions == 0
    assert second[0].capture_interruptions == 2
    assert second[0].ema_frames_sampled == 25
    assert second[0].object_checks_admitted == 1
    assert second[0].tracking_requested == 4
    assert second[0].tracking_delayed == 2
    assert second[0].tracking_skipped == 1


def test_operational_collector_uses_real_detector_runtime_counter_names() -> None:
    from datetime import datetime, timezone

    from survng.app.runtime_monitor import OperationalTelemetryCollector

    collector = OperationalTelemetryCollector()
    sampled_at = datetime(2026, 8, 15, 12, 0, tzinfo=timezone.utc)
    collector.collect(
        [],
        sampled_at=sampled_at,
        process_memory={},
        worker_memory={},
        system_runtime={},
        detector_runtime={"total_inferences": 10, "failed_inferences": 1},
    )
    system, _ = collector.collect(
        [],
        sampled_at=sampled_at,
        process_memory={},
        worker_memory={},
        system_runtime={},
        detector_runtime={
            "total_inferences": 14,
            "failed_inferences": 2,
            "detection_fps": 1.91,
        },
    )

    assert system.detector_requests == 4
    assert system.detector_failures == 1
    assert system.detection_fps == 1.91


def test_operational_collector_handles_one_detector_worker_counter_reset() -> None:
    from datetime import datetime, timezone

    from survng.app.runtime_monitor import OperationalTelemetryCollector

    collector = OperationalTelemetryCollector()
    sampled_at = datetime(2026, 8, 15, 12, 0, tzinfo=timezone.utc)
    common = {
        "sampled_at": sampled_at,
        "process_memory": {},
        "worker_memory": {},
        "system_runtime": {},
    }
    collector.collect(
        [],
        detector_runtime={
            "workers": [
                {"index": 1, "total_inferences": 50, "failed_inferences": 1},
                {"index": 2, "total_inferences": 50, "failed_inferences": 0},
            ]
        },
        **common,
    )
    system, _ = collector.collect(
        [],
        detector_runtime={
            "workers": [
                {"index": 1, "total_inferences": 5, "failed_inferences": 0},
                {"index": 2, "total_inferences": 54, "failed_inferences": 1},
            ]
        },
        **common,
    )

    assert system.detector_requests == 9
    assert system.detector_failures == 1


class ApplicationRuntimeMonitorTest(unittest.TestCase):
    def test_periodic_reap_runs_independently_of_status_clients(self) -> None:
        reaped = threading.Event()
        monitor, *_ = runtime_monitor()
        monitor._reap_detection_stops = reaped.set
        monitor.start()
        try:
            self.assertTrue(reaped.wait(1.0))
        finally:
            monitor.stop()
        self.assertFalse(monitor.running)

    def test_monitor_owns_periodic_telemetry_and_stops_cleanly(self) -> None:
        status = {
            "id": "gate",
            "running": True,
            "object_tracking": {"active": False, "worker_running": False},
        }
        monitor, inference, events, state_events = runtime_monitor(statuses=[status])

        monitor.start()
        deadline = time.monotonic() + 1.0
        while not inference.maintain.called and time.monotonic() < deadline:
            time.sleep(0.01)
        monitor.stop()

        self.assertFalse(monitor.running)
        inference.maintain.assert_called()
        inference.semantic_search.status.assert_not_called()
        state_events.publish.assert_any_call("camera_state", status)

    def test_start_and_stop_are_idempotent(self) -> None:
        monitor, _inference, _events, _state_events = runtime_monitor()

        monitor.start()
        first_thread = monitor._thread
        monitor.start()
        self.assertIs(monitor._thread, first_thread)
        monitor.stop()
        monitor.stop()

        self.assertFalse(monitor.running)

    def test_diagnostic_failure_does_not_stop_operational_maintenance(self) -> None:
        monitor, inference, _events, _state_events = runtime_monitor(
            statuses=[{"id": "gate", "connected": True}]
        )
        monitor._diagnostics = Mock()
        monitor._diagnostics.observe.side_effect = RuntimeError("diagnostic store busy")

        monitor.start()
        deadline = time.monotonic() + 1.0
        while not inference.maintain.called and time.monotonic() < deadline:
            time.sleep(0.01)
        monitor.stop()

        inference.maintain.assert_called()

    def test_worker_memory_skips_coverage_until_status_is_requested(self) -> None:
        monitor, inference, *_ = runtime_monitor()
        index = Mock(database_path=Path("test.db"))
        index.coverage.return_value = {"evidence_count": 7, "event_count": 3}
        config = SemanticSearchConfig(enabled=True, person_attributes=False)
        service = SemanticSearchService(config, index, Path(), {})
        with patch(
            "survng.app.runtime_monitor.process_memory_status_for_pid", return_value={"rss_bytes": 123}
        ) as read:
            for search in (
                DisabledSemanticSearch(config, index), UnavailableSemanticSearch(config, index, "test"), service,
            ):
                inference.semantic_search = search
                self.assertEqual(monitor.worker_memory_status()["workers"], {})
            service.encoder = Mock(worker_pid=42)
            for state in ("initializing", "recovering", "stopping"):
                service._state = state
                self.assertEqual(monitor.worker_memory_status()["workers"], {})
            service._state = "ready"
            self.assertEqual(monitor.worker_memory_status()["workers"]["semantic"]["rss_bytes"], 123)
            read.assert_called_once_with(42)
        index.coverage.assert_not_called()
        self.assertEqual(service.status()["event_count"], 3)
        index.coverage.assert_called_once_with(service.encoder.identity)

    def test_worker_memory_uses_supplied_semantic_snapshot(self) -> None:
        monitor, inference, *_ = runtime_monitor()
        inference.semantic_search = None
        snapshot = {"state": "ready", "worker_pid": 43}
        with patch("survng.app.runtime_monitor.process_memory_status_for_pid", return_value={}) as read:
            self.assertIn("semantic", monitor.worker_memory_status(semantic_status=snapshot)["workers"])
            self.assertEqual(monitor.worker_memory_status(semantic_status={})["workers"], {})
            read.assert_called_once_with(43)

    def test_worker_memory_deduplicates_shared_worker_pid(self) -> None:
        monitor, inference, _events, _state_events = runtime_monitor()
        inference.semantic_search.status.return_value = {
            "state": "ready",
            "worker_pid": 42,
        }
        inference.semantic_search.ready_worker_pid.return_value = 42
        detector = {
            "workers": {
                "object": {"worker_alive": True, "worker_pid": 42},
                "face": {"worker_alive": True, "worker_pid": 43},
            }
        }

        with patch(
            "survng.app.runtime_monitor.process_memory_status_for_pid",
            side_effect=lambda pid: {
                "rss_bytes": pid * 10,
                "pss_bytes": pid * 5,
                "threads": 2,
                "file_descriptors": 3,
            },
        ) as memory:
            status = monitor.worker_memory_status(detector_status=detector)

        self.assertEqual(memory.call_count, 2)
        self.assertEqual(set(status["workers"]), {"object", "face"})
        self.assertEqual(status["total_rss_bytes"], 850)

    def test_worker_memory_accounts_for_each_object_detector_process(self) -> None:
        monitor, inference, _events, _state_events = runtime_monitor()
        inference.semantic_search.status.return_value = {"state": "disabled"}
        detector = {
            "workers": {
                "object": {
                    "worker_alive": True,
                    "worker_pid": 41,
                    "worker_pids": [41, 42],
                },
            }
        }
        with patch(
            "survng.app.runtime_monitor.process_memory_status_for_pid",
            side_effect=lambda pid: {
                "rss_bytes": pid * 10,
                "pss_bytes": pid * 5,
                "threads": 2,
                "file_descriptors": 3,
            },
        ):
            status = monitor.worker_memory_status(detector_status=detector)

        self.assertEqual(set(status["workers"]), {"object-1", "object-2"})
        self.assertEqual(status["total_rss_bytes"], 830)

    def test_publish_camera_status_uses_one_snapshot(self) -> None:
        status = {"id": "gate", "running": True}
        monitor, _inference, _events, state_events = runtime_monitor(statuses=[status])

        monitor.publish_camera_status("gate")
        monitor.publish_camera_status("missing")

        state_events.publish.assert_called_once_with("camera_state", status)

    def test_camera_diagnostics_reject_unknown_camera(self) -> None:
        monitor, _inference, _events, _state_events = runtime_monitor(
            statuses=[{"id": "gate"}]
        )
        monitor._diagnostics = Mock()

        with self.assertRaisesRegex(ValueError, "unknown diagnostic camera"):
            monitor.start_diagnostics(
                scope="camera", camera_id="missing", duration_seconds=900
            )
        monitor._diagnostics.start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
