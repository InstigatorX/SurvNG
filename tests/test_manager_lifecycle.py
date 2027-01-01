from __future__ import annotations

import json
import threading
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote
from unittest.mock import Mock, patch

from survng.app.config import (
    AppConfig, CameraConfig, DetectionZone, MediaStorageConfig,
    MediaStorageLocationConfig, primary_media_storage,
)
from survng.app.camera_fleet import CameraFleetLifecycle
from survng.app.camera_control import CameraControlService
from survng.app.camera_startup import CameraStartupCoordinator
from survng.app.manager import AppManager
from survng.app.detection_watch import RouteDetectionWatch
from survng.app.event_store import EventStore
from survng.app.incident_lifecycle import IncidentLifecycle
from survng.app.mqtt_lifecycle import MqttLifecycle
from survng.app.recording_lifecycle import RecordingLifecycle
from survng.app.runtime_monitor import ApplicationRuntimeMonitor


def person(**extra) -> dict:
    """One detected subject as the motion pipeline stores it on an event."""
    return {"label": "person", "confidence": 0.8, "incident_eligible": True,
            "alert_eligible": True, "captured_at_epoch": 1000, "frame_source": "recorded_main",
            "track_id": 7, "box": {"x1": 10, "y1": 10, "x2": 30, "y2": 70}, **extra}


def published_incident(objects: list[dict], *, camera_id: str = "gate") -> dict:
    """The payload production publishes for one event's incident.

    A real EventStore builds the scene incident and its alert decisions, and
    IncidentLifecycle replays it through canonical_incident_payload, exactly
    as AppManager wires them.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        store = EventStore(Path(tmpdir))
        store.add_event(camera_id, "motion",
                        created_at=datetime.fromtimestamp(1000, timezone.utc).isoformat(),
                        objects_json=json.dumps(objects))
        published: list[dict] = []
        IncidentLifecycle(store, published.append).run_once()
    assert len(published) == 1, published
    return published[0]


def manager_with_mocks() -> AppManager:
    manager = object.__new__(AppManager)
    camera = CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main")
    manager.config = AppConfig(cameras=[camera])
    manager._lifecycle_lock = threading.RLock()
    manager._stopping = False
    manager._started = False
    manager._closed = False
    manager._startup_services_ready = False
    manager._startup_timings = {}
    camera_startup = CameraStartupCoordinator(
        readiness_timeout_seconds=0.01,
        recorder_settle_seconds=0.0,
        poll_interval_seconds=0.01,
    )
    manager.detector = Mock()
    manager.inference = Mock()
    manager.inference.detector = manager.detector
    manager.inference.semantic_search = Mock()
    manager.inference.status.return_value = {}
    manager._motion_analysis_limiter = Mock()
    manager.evidence_projection = Mock()
    manager.motion_object_detector_factory = Mock()
    manager.motion_object_detector_factory.decode_budget.status.return_value = {}
    manager.recorder = Mock()
    manager.recorder.ffmpeg_path = manager.config.ffmpeg_path
    manager.recorder.hardware_acceleration = manager.config.hardware_acceleration
    manager.recorder.segment_seconds = manager.config.recording_segment_seconds
    manager.recording = RecordingLifecycle(
        config=manager.config,
        storage_dir=Path("."),
        protected_recording_paths=set,
        recorder=manager.recorder,
    )
    manager.mqtt = Mock()
    manager.incidents = Mock()
    manager.state_events = Mock()
    manager.detection_watch = Mock()
    manager.detection_watch.observe_incident.return_value = ()
    manager.detection_watch.status.return_value = {}
    manager.workers = {"gate": Mock()}
    manager.workers["gate"].live_capture_ready.return_value = True
    manager.workers["gate"].wait_stopped.return_value = True
    manager.workers["gate"].wait_onvif_stopped.return_value = True
    manager.workers["gate"].active_workers.return_value = []
    manager.runtime_monitor = Mock()
    manager.ema_route_candidates = Mock()
    manager.ema_route_candidates.status.return_value = {}
    manager.camera_fleet = CameraFleetLifecycle(
        cameras=[camera],
        workers=manager.workers,
        recorder=manager.recorder,
        startup=camera_startup,
        state_publisher=manager.mqtt,
    )
    manager.camera_controls = CameraControlService(
        cameras=[camera],
        workers=manager.workers,
        recording=manager.recording,
        fleet=manager.camera_fleet,
        mqtt=manager.mqtt,
        runtime_monitor=manager.runtime_monitor,
        state_path=Path("runtime_state.json"),
    )
    manager.camera_controls._persist_locked = Mock()
    return manager


class ManagerLifecycleTest(unittest.TestCase):
    def test_reload_parks_only_active_detection_before_listener_release(self) -> None:
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                manager = manager_with_mocks()
                manager.camera_controls.apply({"detection_enabled": {"gate": enabled}})
                manager.push_continuity = Mock()
                worker = manager.workers["gate"]
                order = []
                manager.push_continuity.park.side_effect = lambda item: order.append(("park", item))
                worker.request_onvif_stop.side_effect = lambda: order.append(("stop", worker))
                manager.stop_all()
                self.assertEqual(order, ([("park", worker)] if enabled else []) + [("stop", worker)])


    def test_first_recording_plan_depends_on_admission_not_retention_state(self) -> None:
        manager = manager_with_mocks()
        manager.wait_for_camera_startup = Mock(return_value=False)
        self.assertFalse(manager._startup_cameras_ready())
        manager._startup_services_ready = True
        self.assertFalse(manager._startup_cameras_ready())
        manager.wait_for_camera_startup.assert_called_once_with(0)
        manager.wait_for_camera_startup.return_value = True
        self.assertTrue(manager._startup_cameras_ready())
        manager.recorder.retention_status.assert_not_called()
        manager._stopping = True
        self.assertFalse(manager._startup_cameras_ready())

    def test_startup_reads_follow_admission_and_first_cleanup_with_bounded_waits(self) -> None:
        manager = manager_with_mocks()
        manager.speech = Mock(initial_retention_pending=True)
        manager.semantic_index = Mock(initial_warm_pending=True)
        manager._startup_services_ready = True
        manager._startup_read_deadline = 120.0
        manager.wait_for_camera_startup = Mock(return_value=False)
        manager.recorder.retention_status.return_value = {"state": "idle"}
        with patch("survng.app.manager.time.monotonic", return_value=10.0) as clock:
            self.assertFalse(manager._startup_retention_ready())
            manager.wait_for_camera_startup.assert_called_once_with(0)
            manager.wait_for_camera_startup.return_value = True
            for state in ("queued", "planning", "cleaning", "waiting"):
                manager.recorder.retention_status.return_value = {"state": state}
                self.assertFalse(manager._startup_retention_ready())
            manager.recorder.retention_status.return_value = {"state": "idle"}
            self.assertTrue(manager._startup_retention_ready())
            self.assertFalse(manager._startup_cache_ready())
            manager.speech.initial_retention_pending = False
            self.assertTrue(manager._startup_cache_ready())
            self.assertFalse(manager._startup_prune_ready())
            manager.semantic_index.initial_warm_pending = False
            self.assertTrue(manager._startup_prune_ready())
            # A busy recorder, absent listener or failed warm cannot starve the next job.
            manager.wait_for_camera_startup.return_value = False
            manager.speech.initial_retention_pending = True
            manager.semantic_index.initial_warm_pending = True
            clock.return_value = 120.0
            self.assertTrue(manager._startup_retention_ready())
            self.assertFalse(manager._startup_cache_ready())
            clock.return_value = 150.0
            self.assertTrue(manager._startup_cache_ready())
            self.assertFalse(manager._startup_prune_ready())
            clock.return_value = 210.0
            self.assertTrue(manager._startup_prune_ready())

    def test_startup_retention_keeps_reconciling_until_first_scheduled_read(self) -> None:
        for state in ("running", "disabled"):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as directory:
                manager = manager_with_mocks()
                manager.database_dir = Path(directory)
                manager._startup_retention_ready = Mock(side_effect=[False, False, True])
                speech = manager._build_speech(manager.config)
                speech._state = state
                speech._reconcile = Mock()
                speech.store = Mock()
                reads = []
                ticks = iter(range(5))

                def wait(seconds):
                    self.assertEqual(seconds, 5)
                    return next(ticks) == 4

                def candidates(*args, **kwargs):
                    reads.append(speech._stop.wait.call_count)
                    return []

                speech.store.retention_candidates.side_effect = candidates
                with patch.object(speech._stop, "wait", side_effect=wait):
                    speech._run()
                self.assertEqual(reads, [3])
                self.assertEqual(speech._reconcile.call_count, 4 if state == "running" else 0)
                self.assertEqual(manager._startup_retention_ready.call_count, 3)

    def test_restart_reconstructs_unexpired_route_watch_from_incident_store(self) -> None:
        now = datetime.now(timezone.utc)
        manager = object.__new__(AppManager)
        manager.config = AppConfig(
            cameras=[
                CameraConfig(id="gate", name="Gate", stream_url="rtsp://gate/main"),
                CameraConfig(
                    id="back-left",
                    name="Back Left",
                    stream_url="rtsp://back-left/main",
                ),
            ],
            detector={"camera_transition_routes": [{
                "from_camera": "gate",
                "to_camera": "back-left",
                "max_seconds": 30,
            }]},
        )
        routes = manager.config.detector.camera_transition_routes
        manager.detection_watch = RouteDetectionWatch(routes)
        manager._restored_detection_watches = []
        manager.events = Mock()
        manager.events.route_watch_consumed.return_value = False
        manager.events.between.return_value = [{
            "id": 88,
            "camera_id": "gate",
            "created_at": (now - timedelta(seconds=5)).isoformat(),
            "objects_json": json.dumps([{
                "label": "car",
                "incident_eligible": True,
            }]),
        }]

        manager._restore_detection_watches()

        assert manager.detection_watch.match("back-left", now.timestamp()) is not None

    def test_restart_does_not_restore_consumed_route_watch(self) -> None:
        now = datetime.now(timezone.utc)
        manager = object.__new__(AppManager)
        manager.config = AppConfig(
            cameras=[
                CameraConfig(id="gate", name="Gate", stream_url="rtsp://gate/main"),
                CameraConfig(
                    id="back-left",
                    name="Back Left",
                    stream_url="rtsp://back-left/main",
                ),
            ],
            detector={"camera_transition_routes": [{
                "from_camera": "gate",
                "to_camera": "back-left",
                "max_seconds": 30,
            }]},
        )
        manager.detection_watch = RouteDetectionWatch(
            manager.config.detector.camera_transition_routes
        )
        manager._restored_detection_watches = []
        manager.events = Mock()
        manager.events.route_watch_consumed.return_value = True
        manager.events.between.return_value = [{
            "id": 88,
            "camera_id": "gate",
            "created_at": (now - timedelta(seconds=5)).isoformat(),
            "objects_json": json.dumps([{
                "label": "car",
                "incident_eligible": True,
            }]),
        }]

        manager._restore_detection_watches()

        assert manager.detection_watch.match("back-left", now.timestamp()) is None

    def test_restart_does_not_replay_durably_admitted_origin_target(self) -> None:
        now = datetime.now(timezone.utc)
        manager = object.__new__(AppManager)
        manager.config = AppConfig(
            cameras=[
                CameraConfig(id="gate", name="Gate", stream_url="rtsp://gate/main"),
                CameraConfig(
                    id="back-left",
                    name="Back Left",
                    stream_url="rtsp://back-left/main",
                ),
            ],
            detector={"camera_transition_routes": [{
                "from_camera": "gate",
                "to_camera": "back-left",
                "max_seconds": 30,
            }]},
        )
        manager.detection_watch = RouteDetectionWatch(
            manager.config.detector.camera_transition_routes
        )
        manager._restored_detection_watches = []
        manager.events = Mock()
        manager.events.route_target_admitted.return_value = True
        manager.events.route_watch_consumed.return_value = False
        manager.events.between.return_value = [{
            "id": 88,
            "camera_id": "gate",
            "created_at": (now - timedelta(seconds=5)).isoformat(),
            "objects_json": json.dumps([{
                "label": "car",
                "incident_eligible": True,
            }]),
        }]

        manager._restore_detection_watches()

        assert manager.detection_watch.match("back-left", now.timestamp()) is None
        manager.events.route_target_admitted.assert_called_once_with(
            "gate", 88, "back-left"
        )

    def test_restart_preserves_route_lineage_and_does_not_reopen_ancestor(self) -> None:
        now = datetime.now(timezone.utc)
        manager = object.__new__(AppManager)
        manager.config = AppConfig(
            cameras=[
                CameraConfig(id="gate", name="Gate", stream_url="rtsp://gate/main"),
                CameraConfig(
                    id="lower-garage",
                    name="Lower Garage",
                    stream_url="rtsp://lower/main",
                ),
                CameraConfig(
                    id="upper-garage",
                    name="Upper Garage",
                    stream_url="rtsp://upper/main",
                ),
            ],
            detector={"camera_transition_routes": [
                {
                    "from_camera": "gate",
                    "to_camera": "lower-garage",
                    "bidirectional": True,
                },
                {
                    "from_camera": "lower-garage",
                    "to_camera": "upper-garage",
                    "bidirectional": True,
                },
                {
                    "from_camera": "gate",
                    "to_camera": "upper-garage",
                    "bidirectional": True,
                },
            ]},
        )
        manager.detection_watch = RouteDetectionWatch(
            manager.config.detector.camera_transition_routes
        )
        manager._restored_detection_watches = []
        manager.events = Mock()
        manager.events.route_watch_consumed.return_value = False
        manager.events.between.return_value = [{
            "id": 90,
            "camera_id": "upper-garage",
            "created_at": (now - timedelta(seconds=5)).isoformat(),
            "objects_json": json.dumps([{
                "label": "car",
                "incident_eligible": True,
            }, {
                "status": "motion_qualification",
                "motion_qualification": {"features": {
                    "route_detection_watch": {
                        "route_path": ["gate", "lower-garage", "upper-garage"],
                    },
                }},
            }]),
        }]

        manager._restore_detection_watches()

        assert manager.detection_watch.status(now.timestamp())["active"] == 0

    def _restored_route_watch(self, manager, *, delay=0):
        from survng.app.config import CameraTransitionRoute
        manager.detection_watch = RouteDetectionWatch([CameraTransitionRoute(
            from_camera="gate", to_camera="back-left", min_seconds=delay, max_seconds=30,
        )])
        return manager.detection_watch.observe_incident(
            camera_id="gate", event_id=88, event_at=time.time(), objects=[person()],
        )[0]

    def test_restored_route_stops_retrying_when_identity_is_inactive(self) -> None:
        for action in ("consume", "reconfigure", "during_replay"):
            with self.subTest(action=action):
                manager = object.__new__(AppManager)
                watch = self._restored_route_watch(manager)
                manager._restored_detection_watches = [watch]
                worker = Mock()
                manager.workers = {"back-left": worker}
                manager._schedule_restored_watch_retry = Mock()

                def consume(*args):
                    manager.detection_watch.consume_origin("back-left", "gate", 88)
                    return False

                if action == "consume":
                    consume()
                elif action == "reconfigure":
                    manager.detection_watch.reconfigure([])
                else:
                    worker.consider_route_detection_watch.side_effect = consume
                manager._replay_restored_detection_watches()
                self.assertEqual(manager._restored_detection_watches, [])
                manager._schedule_restored_watch_retry.assert_not_called()
                self.assertEqual(worker.consider_route_detection_watch.call_count, int(action == "during_replay"))

    def test_startup_replays_restored_watch_into_target_worker(self) -> None:
        manager = object.__new__(AppManager)
        watch = self._restored_route_watch(manager)
        target = Mock()
        target.consider_route_detection_watch.return_value = True
        manager._restored_detection_watches = [watch]
        manager.workers = {"back-left": target}

        manager._replay_restored_detection_watches()

        target.consider_route_detection_watch.assert_called_once_with(watch)
        assert manager._restored_detection_watches == []

    def test_withdrawn_route_replays_the_original_watch_once(self) -> None:
        manager = object.__new__(AppManager)
        watch = self._restored_route_watch(manager)
        manager._restored_detection_watches = []
        manager._restored_watch_retry_lock = threading.Lock()
        manager.events = Mock()
        target = Mock()
        target.consider_route_detection_watch.return_value = True
        manager.workers = {"back-left": target}
        manager.events.route_target_admitted.return_value = True
        assert manager._route_target_admitted("back-left", "gate", 88)
        manager.events.route_target_admitted.return_value = False
        manager._route_target_released("back-left", "gate", 88)
        manager._route_target_released("back-left", "gate", 88)
        assert not manager._route_target_admitted("back-left", "gate", 88)
        manager.events.mark_route_watch_consumed.assert_called_once()
        target.consider_route_detection_watch.assert_called_once_with(watch)
        assert manager.detection_watch.is_active(watch, time.time())

    def test_withdrawal_retires_only_watches_from_the_rejected_hop(self) -> None:
        from survng.app.config import CameraTransitionRoute

        manager = manager_with_mocks()
        watches = manager.detection_watch = RouteDetectionWatch([
            CameraTransitionRoute(from_camera="front", to_camera="gate"),
            CameraTransitionRoute(from_camera="front", to_camera="yard"),
            CameraTransitionRoute(from_camera="gate", to_camera="yard"),
            CameraTransitionRoute(from_camera="gate", to_camera="drive"),
        ])
        manager._restored_detection_watches = []
        manager._restored_watch_retry_lock = threading.Lock()
        with tempfile.TemporaryDirectory() as root:
            store = manager.events = EventStore(Path(root), route_released=manager._route_target_released)
            now = time.time()
            inbound, direct = watches.observe_incident(
                camera_id="front", event_id=88, event_at=now - 2, objects=[person()],
            )
            event = store.add_event(
                "gate", "motion", detection_intent_id="route:gate:front:88",
                route_origin_camera_id="front", route_origin_event_id=88,
            )
            assert manager._route_target_admitted("gate", "front", 88)
            child, consumed = watches.observe_incident(
                camera_id="gate", event_id=event["id"], event_at=now - 1, objects=[person()],
                origin_camera_id="front", origin_event_id=88, route_path=inbound.route_path,
            )
            assert watches.match("yard", now) is child
            assert watches.consume_origin("drive", "front", 88) == (consumed,)
            with store._connect() as conn:
                store._release_route_admission(conn, event["id"])
            assert store.finish_released_route_watches() == 1
            assert watches.match("gate", now) is inbound
            assert watches.match("yard", now) is direct
            assert not watches.is_active(child, now)
            assert not watches.reopen_origin("drive", "front", 88, now=now)

    def test_restart_preserves_next_hop_window_after_earlier_confirmation(self) -> None:
        from survng.app.config import CameraTransitionRoute

        manager = manager_with_mocks()
        routes = [CameraTransitionRoute(from_camera="gate", to_camera="yard", max_seconds=10)]
        manager.config.detector.camera_transition_routes = routes
        manager.detection_watch = RouteDetectionWatch(routes)
        manager._restored_detection_watches = []
        manager._refresh_incident_notification = Mock()
        with tempfile.TemporaryDirectory() as root:
            store = manager.events = EventStore(Path(root))
            at = datetime.now(timezone.utc) - timedelta(seconds=1)
            obj = person(captured_at_epoch=at.timestamp())
            origin = dict(camera_id="gate", kind="motion", route_origin_camera_id="front", route_origin_event_id=88)
            watch = {"source_camera_id": "front", "source_event_id": 88, "route_path": ["front", "gate"]}
            qualification = {"motion_qualification": {"features": {"route_detection_watch": watch}}}
            event = store.add_event(**origin, created_at=at.isoformat(), objects_json=json.dumps([obj, qualification]))
            manager.publish_event("object", {
                "camera_id": "gate", "event_id": event["id"], "objects": [obj], "timestamp": at.isoformat(),
            })
            earlier = at - timedelta(seconds=11)
            extension = store.add_event(**origin, created_at=earlier.isoformat(), route_confirmation=earlier)
            assert extension["route_start_extended"]
            live = manager.detection_watch.match("yard", time.time())
            assert live is not None
            manager.events = EventStore(Path(root))
            manager.detection_watch = RouteDetectionWatch(routes)
            manager._restore_detection_watches()
            assert manager.detection_watch.match("yard", time.time()) == live

    def test_late_consumption_cannot_recreate_a_released_watch_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            manager = object.__new__(AppManager)
            watch = self._restored_route_watch(manager)
            manager._restored_detection_watches = []
            manager._restored_watch_retry_lock = threading.Lock()
            manager.events = EventStore(Path(root))
            manager.workers = {"back-left": Mock()}
            other = EventStore(Path(root), route_released=manager._route_target_released)
            event = manager.events.add_event(
                "back-left", "motion", detection_intent_id="route:back-left:gate:88",
                route_origin_camera_id="gate", route_origin_event_id=88,
            )
            consume = manager.detection_watch.consume_origin

            def pause_before_consumption(*args):
                with other._connect() as conn:
                    other._release_route_admission(conn, event["id"])
                assert other.finish_released_route_watches() == 1
                return consume(*args)

            with patch.object(manager.detection_watch, "consume_origin", pause_before_consumption):
                assert not manager._route_target_admitted("back-left", "gate", 88)
            assert not other.route_watch_consumed("back-left", 88)
            assert manager.detection_watch.is_active(watch, time.time())

    def test_rejected_route_observation_cannot_open_the_next_hop_on_restart(self) -> None:
        from survng.app.config import CameraTransitionRoute

        manager = object.__new__(AppManager)
        routes = [CameraTransitionRoute(from_camera="gate", to_camera="back-left")]
        manager.config = AppConfig(
            cameras=[
                CameraConfig(id="gate", name="Gate", stream_url="rtsp://gate/main"),
                CameraConfig(id="back-left", name="Back left", stream_url="rtsp://back-left/main"),
            ],
            detector={"camera_transition_routes": routes},
        )
        manager.detection_watch = RouteDetectionWatch(routes)
        manager._restored_detection_watches = []
        manager.events = Mock()
        manager.events.route_event_admitted.return_value = False
        manager.events.between.return_value = [{
            "id": event_id, "camera_id": "gate", "created_at": datetime.now(timezone.utc).isoformat(),
            "objects_json": json.dumps([person(), {"status": "motion_qualification", "motion_qualification": {
                "features": {"route_detection_watch": watch},
            }}]),
        } for event_id, watch in (
            (90, {"route_path": ["front", "gate"]}), (91, {"source_camera_id": "front", "source_event_id": 22}),
        )]
        manager._restore_detection_watches()
        assert [call.args[0] for call in manager.events.route_event_admitted.call_args_list] == [90, 91]
        assert manager.detection_watch.status(time.time())["active"] == 0

    def test_startup_route_replay_retries_false_and_exception_until_success(self) -> None:
        manager = object.__new__(AppManager)
        # A future eligibility window is still active and must remain retryable.
        watch = self._restored_route_watch(manager, delay=5)
        target = Mock()
        target.consider_route_detection_watch.side_effect = [
            False,
            RuntimeError("temporary candidate read failure"),
            True,
        ]
        manager._restored_detection_watches = [watch]
        manager._restored_watch_retry_lock = threading.Lock()
        manager._restored_watch_retry_timer = None
        manager._started = False
        manager._stopping = False
        manager._closed = False
        manager.workers = {"back-left": target}

        manager._replay_restored_detection_watches()
        assert manager._restored_detection_watches == [watch]
        manager._replay_restored_detection_watches()
        assert manager._restored_detection_watches == [watch]
        manager._replay_restored_detection_watches()

        assert target.consider_route_detection_watch.call_count == 3
        assert manager._restored_detection_watches == []

    def test_recorded_object_refinement_refreshes_notification_without_reopening(self):
        manager = manager_with_mocks()
        manager._refresh_incident_notification = Mock()
        manager.events = Mock()
        manager.events.get.return_value = None
        manager.publish_event("object", {"camera_id": "gate", "event_id": 41, "objects": [], "incident_objects": []})
        manager._refresh_incident_notification.assert_called_once_with("gate", 41, allow_new=False)

    def test_native_incident_publication_does_not_require_mqtt(self) -> None:
        manager = manager_with_mocks()
        manager.config.mqtt.enabled = False
        payload = published_incident([person()])
        incident_path = f"/incidents/{quote(payload['incident_id'], safe='')}"
        expected = {**payload, "notifications_enabled": True, "camera_name": "Gate",
                    "incident_path": incident_path,
                    "event_url": f"{manager.config.base_path}{incident_path}"}
        manager._publish_incident_notification(payload)
        manager.state_events.publish.assert_called_once_with("incident_lifecycle", expected)
        manager.mqtt.publish.assert_not_called()
        manager.config.mqtt.enabled = True
        manager.config.mqtt.incident_events_enabled = True
        manager._publish_incident_notification(payload)
        manager.mqtt.publish.assert_called_once_with("events/incidents", expected, retain=False, confirm=True)

    def test_notification_link_stays_stable_when_representative_changes(self):
        manager = manager_with_mocks()
        manager.config.integration_notifications.base_url = "https://ha.example/survng"
        for event_id in (41, 99):
            payload = manager.incident_notification_payload({
                "incident_id": "incident-gate-41", "representative_event_id": event_id,
            })
            self.assertEqual(payload["event_url"], "https://ha.example/survng/incidents/incident-gate-41")
            self.assertEqual(payload["incident_path"], "/incidents/incident-gate-41")

    def test_public_notification_url_applies_to_mqtt_and_native_payloads(self):
        manager = manager_with_mocks()
        base_url = "https://ha.loebees.com/survng"
        manager.config.integration_notifications.base_url = base_url
        manager.config.mqtt.enabled = True
        manager.config.mqtt.incident_events_enabled = True
        payload = {**published_incident([person()]), "image_available": True}
        manager._publish_incident_notification(payload)
        native = manager.state_events.publish.call_args.args[1]
        mqtt = manager.mqtt.publish.call_args.args[1]
        self.assertEqual(native, mqtt)
        self.assertEqual(native["event_url"], f"{base_url}/incidents/{quote(payload['incident_id'], safe='')}")
        self.assertEqual(native["incidents_url"], f"{base_url}/incidents")
        revision = payload.get("evidence_revision")
        self.assertEqual(native["snapshot_url"],
                         f"{base_url}/api/events/{payload['representative_event_id']}/snapshot.jpg"
                         + (f"?v={int(revision)}" if revision is not None else ""))
        # The public URL builder itself, for payloads without an incident id.
        self.assertEqual(manager.incident_notification_payload({"representative_event_id": 41})["event_url"],
                         f"{base_url}/incidents?event_ids=41")
        self.assertEqual(manager.incident_notification_payload({"representative_event_id": 41})["snapshot_url"],
                         f"{base_url}/api/events/41/snapshot.jpg")
        self.assertEqual(manager.incident_notification_payload({})["event_url"], f"{base_url}/incidents")

    def test_notification_keeps_the_selected_observation_and_no_image_state(self):
        manager = manager_with_mocks()
        manager.config.mqtt.enabled = True
        manager.config.mqtt.incident_events_enabled = True
        path = "/api/incidents/observations/observation-123/snapshot"
        payload = {**published_incident([person()]), "image_available": True,
                   "snapshot_observation_id": "observation-123", "snapshot_url": path}
        self.assertEqual(manager.incident_notification_payload(payload)["snapshot_url"], path)
        base_url = "https://example.test/cameras"
        manager.config.integration_notifications.base_url = base_url
        manager._publish_incident_notification(payload)
        native = manager.state_events.publish.call_args.args[1]
        self.assertEqual(native, manager.mqtt.publish.call_args.args[1])
        self.assertEqual(native["snapshot_url"], base_url + path)
        self.assertEqual(manager.incident_notification_payload(native)["snapshot_url"], base_url + path)
        self.assertEqual(payload["snapshot_url"], path)
        self.assertIsNone(manager.incident_notification_payload({**payload, "image_available": False})["snapshot_url"])

    def test_shared_motion_filter_gates_mqtt_without_disabling_object_updates(self):
        manager = manager_with_mocks()
        manager.config.mqtt.enabled = True
        manager.config.mqtt.incident_events_enabled = True
        motion_only = published_incident([])
        self.assertTrue(manager.incident_notification_allowed(motion_only))
        manager.config.integration_notifications.exclude_motion = True
        for incident, allowed in ((motion_only, False), (published_incident([person()]), True),
                                  (published_incident([person(label="car")]), True)):
            for state in ("new", "updated", "complete"):
                manager.state_events.publish.reset_mock()
                manager.mqtt.publish.reset_mock()
                manager._publish_incident_notification({**incident, "state": state})
                self.assertTrue(manager.state_events.publish.called)
                self.assertEqual(manager.mqtt.publish.called, allowed)

    def test_global_notification_switch_preserves_scene_updates(self):
        manager = manager_with_mocks()
        manager.config.mqtt.enabled = True
        manager.config.mqtt.incident_events_enabled = True
        incident = published_incident([person()])
        for enabled in (False, True):
            manager.config.integration_notifications.enabled = enabled
            for state in ("new", "updated", "complete"):
                manager.state_events.publish.reset_mock()
                manager.mqtt.publish.reset_mock()
                payload = {**incident, "state": state}
                self.assertEqual(manager.incident_notification_allowed(payload), enabled)
                self.assertEqual(manager.incident_notification_payload(payload)["notifications_enabled"], enabled)
                manager._publish_incident_notification(payload)
                self.assertTrue(manager.state_events.publish.called)
                self.assertEqual(manager.mqtt.publish.called, enabled)

    def test_camera_notification_switch_preserves_scene_updates(self):
        manager = manager_with_mocks()
        manager.config.mqtt.enabled = True
        manager.config.mqtt.incident_events_enabled = True
        camera = manager.config.cameras[0]
        incident = published_incident([person()], camera_id=camera.id)
        for enabled in (False, True):
            camera.incident_notifications_enabled = enabled
            for state in ("new", "updated", "complete"):
                manager.state_events.publish.reset_mock()
                manager.mqtt.publish.reset_mock()
                payload = {**incident, "state": state}
                self.assertEqual(manager.incident_notification_allowed(payload), enabled)
                manager._publish_incident_notification(payload)
                self.assertTrue(manager.state_events.publish.called)
                self.assertEqual(manager.mqtt.publish.called, enabled)

    def test_zone_policy_gates_mqtt_but_preserves_native_incidents(self):
        manager = manager_with_mocks()
        manager.config.mqtt.enabled = True
        manager.config.mqtt.incident_events_enabled = True
        manager.config.cameras[0].zones = [
            DetectionZone(name="Porch", notifications_enabled=False),
            DetectionZone(name="Driveway"),
        ]
        for zones, allowed in ((["Porch"], False), (["Porch", "Driveway"], True),
                               ([], True), (["unknown"], True)):
            manager.state_events.publish.reset_mock()
            manager.mqtt.publish.reset_mock()
            manager._publish_incident_notification(published_incident([person(zones=zones)]))
            self.assertTrue(manager.state_events.publish.called)
            self.assertEqual(manager.state_events.publish.call_args.args[1]["notifications_enabled"], allowed)
            self.assertEqual(manager.mqtt.publish.called, allowed)

    def test_confirmed_object_event_opens_route_detection_watch(self) -> None:
        manager = manager_with_mocks()
        manager.events = Mock()
        manager.events.get.return_value = None
        payload = {
            "event_id": 42,
            "camera_id": "gate",
            "timestamp": "2026-08-16T14:44:13+00:00",
            "objects": [{"label": "car", "confidence": 0.96}],
            "incident_objects": [{"label": "car", "confidence": 0.96}],
        }

        manager.publish_event("object", payload)

        manager.detection_watch.observe_incident.assert_called_once_with(
            camera_id="gate",
            event_id=42,
            event_at=datetime.fromisoformat(payload["timestamp"]).timestamp(),
            objects=payload["incident_objects"],
        )

    def test_ineligible_object_event_does_not_open_route_detection_watch(self) -> None:
        manager = manager_with_mocks()
        manager.events = Mock()
        manager.events.get.return_value = None

        manager.publish_event("object", {
            "event_id": 43,
            "camera_id": "gate",
            "timestamp": "2026-08-16T14:44:13+00:00",
            "objects": [{
                "label": "car",
                "confidence": 0.15,
                "incident_eligible": False,
            }],
            "incident_objects": [],
        })

        manager.detection_watch.observe_incident.assert_not_called()

    def test_presentation_update_refreshes_clients_without_reopening_mqtt_incident(self) -> None:
        manager = manager_with_mocks()
        manager.events = Mock()
        event = {"id": 42, "camera_id": "gate", "created_at": "2026-08-15T12:00:00+00:00"}
        manager.events.get.return_value = event

        manager.publish_event("incident_update", {
            "event_id": 42,
            "camera_id": "gate",
            "updated": True,
            "reason": "cover_promoted",
        })

        manager.semantic_search.refresh_event.assert_called_once_with(event)
        manager.state_events.publish.assert_called_once_with(
            "incident",
            {
                "event_id": 42,
                "camera_id": "gate",
                "updated": True,
                "reason": "cover_promoted",
            },
        )
        manager.mqtt.track_incident.assert_not_called()
        manager.mqtt.publish.assert_not_called()

    def test_presentation_refresh_records_faces_without_requeuing_an_acknowledged_incident(self):
        manager = manager_with_mocks()
        with tempfile.TemporaryDirectory() as root:
            store = manager.events = EventStore(Path(root))
            event = store.add_event("gate", "motion", created_at="2026-08-15T12:00:00+00:00", objects_json="[]")
            store.settle_scene_incidents()
            [pending] = store.scene_pending_notifications()
            store.acknowledge_scene_notification(pending["incident_id"], pending["revision"])
            for person_id, extra in [(7, {"reason": "cover_promoted"}), (8, {"updated": True})]:
                with self.subTest(refresh=extra):
                    manager._event_identity_faces = Mock(return_value=[
                        {"identity_id": person_id, "person_id": person_id, "status": "confirmed", "name": "Visitor"},
                    ])
                    manager.publish_event("incident_update", {
                        "camera_id": "gate", "event_id": event["id"], **extra,
                    })
                    self.assertEqual(store.scene_identities_of(event["id"])[0]["identity_id"], person_id)
                    self.assertEqual(store.scene_pending_notifications(), [])

    def test_allocator_trim_is_safe_while_inference_is_idle(self) -> None:
        self.assertTrue(ApplicationRuntimeMonitor.allocator_trim_safe({}))

    def test_allocator_trim_waits_for_inference(self) -> None:
        self.assertFalse(ApplicationRuntimeMonitor.allocator_trim_safe({"queue_depth": 1}))
        self.assertFalse(ApplicationRuntimeMonitor.allocator_trim_safe({"pending_frames": 1}))
        self.assertFalse(ApplicationRuntimeMonitor.allocator_trim_safe({"active_inferences": 1}))

    def test_detector_status_includes_inference_lifecycle_health(self) -> None:
        manager = manager_with_mocks()
        manager.detector.status.return_value = {"enabled": True}
        manager.inference.status.return_value = {"retired_cleanup_pending": 1}
        manager.motion_object_detector_factory.decode_budget.status.return_value = {
            "ffmpeg_attempts": {"hardware": 2, "cpu": 1},
        }

        status = manager.detector_status()

        self.assertTrue(status["enabled"])
        self.assertEqual(status["lifecycle"]["retired_cleanup_pending"], 1)
        self.assertEqual(
            status["recorded_decode"]["ffmpeg_attempts"],
            {"hardware": 2, "cpu": 1},
        )
        recommendation = status["object_worker_recommendation"]
        self.assertIn("recommended", recommendation)
        self.assertIn("current", recommendation)
        self.assertIn("reasons", recommendation)
        self.assertIn("signals", recommendation)
        self.assertGreaterEqual(recommendation["recommended"], 1)
        self.assertLessEqual(recommendation["recommended"], 4)

    def test_mqtt_server_health_accepts_loaded_isolated_detector(self) -> None:
        manager = manager_with_mocks()
        manager.config = AppConfig(
            cameras=manager.config.cameras,
            detector={"enabled": True, "device": "GPU"},
        )
        manager._started = True
        manager._process_started_monotonic = 0.0
        manager._process_started_at = "2026-07-31T12:00:00+00:00"
        manager.statuses = Mock(return_value=[{
            "id": "gate",
            "running": True,
            "recording": True,
            "sub_recording": False,
        }])
        manager.detector_status = Mock(return_value={
            "enabled": True,
            "loaded_backend": "openvino",
            "configured_device": "GPU",
            "openvino_loaded": True,
            "runtime": {"queue_depth": 0},
            "isolation": {"enabled": True, "worker_alive": True},
        })
        manager.recorder.retention_status.return_value = {"state": "idle"}

        server = manager._mqtt_server_status()

        self.assertEqual(server["state"]["health"], "ok")
        self.assertEqual(server["metrics"]["detector_state"], "ready")
        self.assertEqual(server["metrics"]["detector_device"], "GPU")

    def test_mqtt_server_health_faults_when_isolated_detector_worker_is_dead(self) -> None:
        status = {
            "enabled": True,
            "loaded_backend": "openvino",
            "openvino_loaded": True,
            "isolation": {"enabled": True, "worker_alive": False},
        }

        self.assertFalse(AppManager._detector_runtime_ready(status))

    def test_mqtt_server_health_degrades_when_part_of_detector_pool_is_offline(self) -> None:
        manager = manager_with_mocks()
        manager.config = AppConfig(
            cameras=manager.config.cameras,
            detector={"enabled": True, "device": "GPU", "object_worker_count": 2},
        )
        manager._started = True
        manager._process_started_monotonic = time.monotonic()
        manager._process_started_at = "2026-08-08T00:00:00+00:00"
        manager.statuses = Mock(return_value=[])
        manager.detector_status = Mock(return_value={
            "enabled": True,
            "loaded_backend": "openvino",
            "openvino_loaded": True,
            "runtime": {"queue_depth": 1},
            "isolation": {
                "enabled": True,
                "worker_alive": True,
                "configured_workers": 2,
                "alive_workers": 1,
            },
        })
        manager.recorder.retention_status.return_value = {"state": "idle"}

        server = manager._mqtt_server_status()

        self.assertEqual(server["state"]["health"], "degraded")
        self.assertEqual(server["metrics"]["detector_state"], "degraded")
        self.assertEqual(server["metrics"]["object_workers_configured"], 2)
        self.assertEqual(server["metrics"]["object_workers_alive"], 1)

    def test_mqtt_reconfiguration_does_not_touch_camera_workers_or_recorders(self) -> None:
        manager = manager_with_mocks()
        previous = manager.mqtt
        replacement = Mock()
        manager.mqtt = MqttLifecycle(
            manager.config.mqtt,
            lambda _config: replacement,
            service=previous,
        )
        manager.reconfigure_mqtt(manager.config.mqtt)

        previous.stop.assert_called_once_with(
            lifecycle="restarting",
            require_quiesced=True,
        )
        replacement.start.assert_called_once_with(raise_on_failure=True)
        manager.workers["gate"].stop.assert_not_called()
        manager.recorder.stop_all.assert_not_called()

    def test_failed_mqtt_reconfiguration_restores_previous_runtime(self) -> None:
        manager = manager_with_mocks()
        previous = manager.mqtt
        replacement = Mock()
        replacement.start.side_effect = RuntimeError("mqtt start failed")
        manager.mqtt = MqttLifecycle(
            manager.config.mqtt,
            lambda _config: replacement,
            service=previous,
        )
        with self.assertRaisesRegex(RuntimeError, "mqtt start failed"):
            manager.reconfigure_mqtt(manager.config.mqtt)

        self.assertIs(manager.mqtt.service, previous)
        replacement.stop.assert_called_once_with(lifecycle="restarting")
        previous.start.assert_called_once_with(raise_on_failure=True)
        manager.workers["gate"].stop.assert_not_called()

    def test_recorder_reconfiguration_keeps_camera_capture_running(self) -> None:
        manager = manager_with_mocks()
        manager._started = True
        next_config = manager.config.model_copy(update={"recording_segment_seconds": 30})

        manager.reconfigure_recorders(next_config)

        self.assertEqual(manager.recorder.set_camera_enabled.call_args_list, [
            unittest.mock.call("gate", False),
            unittest.mock.call("gate", True),
        ])
        manager.recorder.reconfigure_runtime.assert_called_once_with(
            ffmpeg_path=next_config.ffmpeg_path,
            hardware_acceleration=next_config.hardware_acceleration,
            segment_seconds=30,
        )
        manager.recorder.start.assert_called_once_with(manager.config.cameras[0], "main")
        manager.workers["gate"].stop.assert_not_called()
        manager.workers["gate"].start.assert_not_called()

    def test_inference_cutover_waits_for_detection_stop_without_blocking_status(self) -> None:
        manager = manager_with_mocks()
        joining, release, replacing, replaced = (threading.Event() for _ in range(4))

        def stop(_enabled):
            joining.set()
            assert release.wait(2)

        def reconfigure():
            replacing.set()
            manager.reconfigure_inference(manager.config.detector, {"face"})

        manager.workers["gate"].set_detection_enabled.side_effect = stop
        manager.inference.reconfigure_roles.side_effect = lambda *a, **k: replaced.set()
        with ThreadPoolExecutor(2) as pool:
            off = pool.submit(manager.set_detection, "gate", False)
            try:
                self.assertTrue(joining.wait(1))
                change = pool.submit(reconfigure)
                self.assertTrue(replacing.wait(1))
                self.assertFalse(replaced.wait(0.05))
                self.assertFalse(manager.detection_enabled("gate"))
            finally:
                release.set()
            self.assertTrue(off.result(timeout=1))
            change.result(timeout=1)
            self.assertTrue(replaced.is_set())

    def test_automatic_drain_waits_for_reconfiguration_without_blocking_monitor(self) -> None:
        manager = manager_with_mocks()
        reap = manager.workers["gate"].lifecycle.reap_detection_stop
        entered, release = threading.Event(), threading.Event()

        def replace(*args, **kwargs):
            entered.set()
            assert release.wait(2)

        manager.inference.reconfigure_roles.side_effect = replace
        with ThreadPoolExecutor(2) as pool:
            change = pool.submit(manager.reconfigure_inference, manager.config.detector, {"face"})
            try:
                self.assertTrue(entered.wait(1))
                pool.submit(manager._reap_detection_stops).result(timeout=0.5)
                reap.assert_not_called()
            finally:
                release.set()
            change.result(timeout=1)
        manager._reap_detection_stops()
        reap.assert_called_once_with()
        manager._stopping = True
        manager._reap_detection_stops()
        reap.assert_called_once_with()

    def test_inference_reconfiguration_keeps_camera_capture_running(self) -> None:
        manager = manager_with_mocks()
        manager.detector.config = manager.config.detector
        manager._mqtt_connected = Mock()
        next_detector = manager.config.detector.model_copy(deep=True)
        next_detector.device = "GPU"

        manager.reconfigure_inference(next_detector, {"object"})

        manager.inference.reconfigure_roles.assert_called_once_with(
            next_detector,
            {"object"},
            restore_degraded=False,
        )
        manager.workers["gate"].stop.assert_not_called()
        manager.workers["gate"].start.assert_not_called()
        manager.recorder.stop_all.assert_not_called()
        manager._mqtt_connected.assert_called_once_with()

    def test_failed_face_role_change_leaves_cameras_running(self) -> None:
        manager = manager_with_mocks()
        manager.inference.reconfigure_roles.side_effect = RuntimeError("face worker busy")
        next_detector = manager.config.detector.model_copy(deep=True)
        next_detector.face_capture_enabled = True

        with self.assertRaisesRegex(RuntimeError, "face worker busy"):
            manager.reconfigure_inference(next_detector, {"face"})

        manager.inference.reconfigure_roles.assert_called_once_with(
            next_detector,
            {"face"},
            restore_degraded=False,
        )
        manager.workers["gate"].stop.assert_not_called()

    def test_camera_state_fingerprint_includes_trigger_health_changes(self) -> None:
        status = {
            "id": "gate",
            "onvif_connected": True,
            "onvif_notifications_received": 10,
            "onvif_motion_events_received": 2,
            "onvif_renewals": 1,
            "motion_qualification": {},
        }
        original = ApplicationRuntimeMonitor.camera_state_fingerprint(status)

        self.assertNotEqual(
            original,
            ApplicationRuntimeMonitor.camera_state_fingerprint({
                **status,
                "recording_timestamp_health": {"main": {"upstream_alert": True}},
            }),
        )
        self.assertNotEqual(
            original,
            ApplicationRuntimeMonitor.camera_state_fingerprint({
                **status,
                "onvif_motion_events_received": 3,
            }),
        )
        self.assertNotEqual(
            original,
            ApplicationRuntimeMonitor.camera_state_fingerprint({
                **status,
                "onvif_renewal_errors": 1,
            }),
        )
        self.assertNotEqual(
            original,
            ApplicationRuntimeMonitor.camera_state_fingerprint({
                **status,
                "stream_dimensions": {"live": {"width": 896, "height": 672}},
            }),
        )

    def test_failed_startup_cleanup_remains_retryable(self) -> None:
        manager = manager_with_mocks()
        manager.inference.start_core.side_effect = RuntimeError("startup failed")
        with patch.object(manager, "_shutdown_components", side_effect=[RuntimeError("still alive"), None]) as shutdown:
            with self.assertRaisesRegex(RuntimeError, "startup failed"):
                manager.start_all()
            self.assertFalse(manager._closed)
            with self.assertRaisesRegex(RuntimeError, "stopping"):
                manager.start_all()
            manager.stop_all()
            self.assertEqual(shutdown.call_count, 2)
            self.assertTrue(manager._closed)

    def test_live_capture_stays_software_when_evidence_decode_uses_qsv(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            manager = AppManager(AppConfig(
                storage_dir=tmpdir,
                hardware_acceleration="qsv",
            ))
            try:
                self.assertEqual(
                    manager.capture_backend.options.hardware_acceleration,
                    "off",
                )
                self.assertEqual(manager.recorder.hardware_acceleration, "qsv")
            finally:
                manager.stop_all()

    def test_incident_reads_check_recordings_against_the_recorders_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            manager = AppManager(AppConfig(storage_dir=tmpdir))
            try:
                self.assertEqual(manager.events.deleted_recordings, manager.recorder.deleted_recordings)
            finally:
                manager.stop_all()

    def test_real_empty_manager_starts_and_stops_all_background_threads(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            manager = AppManager(AppConfig(storage_dir=tmpdir))
            manager.start_all()
            self.assertTrue(manager._started)
            self.assertTrue(manager.runtime_monitor.running)
            checkpoint = manager.database_checkpointer._thread
            self.assertTrue(checkpoint.is_alive())
            server = manager._mqtt_server_status()
            self.assertEqual(server["state"]["health"], "ok")
            self.assertEqual(server["metrics"]["cameras_total"], 0)
            self.assertEqual(server["metrics"]["detector_state"], "disabled")

            manager.stop_all()

        self.assertTrue(manager._closed)
        self.assertFalse(manager.runtime_monitor.running)
        self.assertFalse(checkpoint.is_alive())
        self.assertIsNone(manager.recorder._index_thread)
        self.assertIsNone(manager.recorder._watchdog_thread)

    def test_manager_with_camera_starts_below_media_reserve(self) -> None:
        with (
            tempfile.TemporaryDirectory() as temporary,
            patch("survng.app.media_storage.shutil.disk_usage", return_value=SimpleNamespace(total=1000, used=860, free=140)),
        ):
            root = Path(temporary)
            media = root / "media"
            media.mkdir()
            manager = AppManager(AppConfig(
                storage_dir=str(media),
                media_storage=primary_media_storage(str(media)),
                database_dir=str(root / "database"),
                cameras=[CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main", enabled=False)],
            ))
            try:
                manager.start_all()
                self.assertTrue(manager._started)
                self.assertIn("gate", manager.workers)
                self.assertEqual(manager.media_storage.status("primary").path, media.resolve())
                self.assertEqual(manager.media_storage.status("primary").state, "low_space")
                self.assertFalse((media / "snapshots").exists())
            finally:
                manager.stop_all()

    def test_manager_starts_with_full_or_disconnected_external_media(self) -> None:
        for disconnected in (False, True):
            with self.subTest(disconnected=disconnected), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                media = root / "external" / "media"
                if not disconnected:
                    media.mkdir(parents=True)
                config = AppConfig(
                    storage_dir=str(root / "local"),
                    database_dir=str(root / "database"),
                    media_storage=MediaStorageConfig(locations=[MediaStorageLocationConfig(
                        id="external", path=str(media), require_mount=disconnected,
                    )]),
                    cameras=[CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main", enabled=False)],
                )
                with (
                    patch("survng.app.media_storage.shutil.disk_usage", return_value=SimpleNamespace(total=1000, used=1000, free=0)),
                    patch("survng.app.media_storage.os.path.ismount", return_value=False),
                ):
                    manager = AppManager(config)
                    try:
                        manager.start_all()
                        self.assertTrue(manager._started)
                        self.assertEqual(manager.media_storage.status("external").state, "not_mounted" if disconnected else "full")
                        self.assertFalse((media / "recordings").exists())
                        self.assertFalse((media / "snapshots").exists())
                        self.assertFalse((media / "exports").exists())
                        if disconnected:
                            self.assertFalse(media.exists())
                    finally:
                        manager.stop_all()

    def test_constructor_failure_closes_services_created_before_workers(self) -> None:
        inference = Mock()
        inference.detector = Mock()
        recorder = Mock()
        recording = Mock()
        recording.recorder = recorder
        state_events = Mock()
        mqtt = Mock()
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch("survng.app.manager.InferenceLifecycle", return_value=inference),
            patch("survng.app.manager.RecordingLifecycle", return_value=recording),
            patch("survng.app.manager.StateEventBroker", return_value=state_events),
            patch("survng.app.manager.MqttService", return_value=mqtt),
            patch.object(AppManager, "_create_camera_worker", side_effect=RuntimeError("worker failed")),
        ):
            with self.assertRaisesRegex(RuntimeError, "worker failed"):
                AppManager(AppConfig(
                    storage_dir=tmpdir,
                    cameras=[CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main")],
                ))

        mqtt.stop.assert_called_once_with()
        inference.close.assert_called_once_with()
        recording.close.assert_called_once_with()
        state_events.close.assert_called_once_with()

    def test_inference_construction_failure_closes_recorder_and_state_broker(self) -> None:
        recorder = Mock()
        recording = Mock()
        recording.recorder = recorder
        state_events = Mock()
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch("survng.app.manager.RecordingLifecycle", return_value=recording),
            patch("survng.app.manager.StateEventBroker", return_value=state_events),
            patch(
                "survng.app.manager.InferenceLifecycle",
                side_effect=RuntimeError("inference construction failed"),
            ),
            self.assertRaisesRegex(RuntimeError, "inference construction failed"),
        ):
            AppManager(AppConfig(storage_dir=tmpdir, cameras=[]))

        recording.close.assert_called_once_with()
        state_events.close.assert_called_once_with()

    def test_manager_keeps_databases_and_onvif_caches_outside_media_storage(self) -> None:
        with tempfile.TemporaryDirectory() as storage, tempfile.TemporaryDirectory() as database:
            camera = CameraConfig(id="gate", name="Gate", stream_url="rtsp://camera/main")
            manager = AppManager(AppConfig(
                storage_dir=storage,
                database_dir=database,
                cameras=[camera],
            ))

            self.assertEqual(manager.events.db_path, Path(database) / "survng.sqlite3")
            self.assertEqual(manager.database_dir, Path(database))
            self.assertEqual(manager.workers["gate"].onvif._cache_dir, Path(database) / "onvif")
            self.assertEqual(manager._capture_open_limiter.capacity, 2)
            self.assertEqual(manager.camera_fleet.startup.max_concurrency, 2)
            self.assertEqual(
                manager.camera_fleet.startup.readiness_timeout_seconds,
                5.0,
            )
            self.assertEqual(
                manager.camera_fleet.startup.recorder_settle_seconds,
                0.5,
            )

            manager.stop_all()

    def test_quiesced_controls_prevent_late_recorder_launch(self) -> None:
        manager = manager_with_mocks()
        manager.camera_controls.quiesce()

        accepted = manager.set_recording("gate", True)

        self.assertFalse(accepted)
        manager.recorder.start.assert_not_called()

    def test_shutdown_transfers_command_accepted_while_homekit_is_closing(self) -> None:
        manager = manager_with_mocks()
        manager.homekit = Mock()
        # The old generation still accepts MQTT commands before controls quiesce.
        manager.homekit.close.side_effect = lambda: self.assertTrue(manager.set_detection("gate", False))

        preferences = manager.stop_all_with_runtime_preferences()

        self.assertEqual(preferences["detection_enabled"], {"gate": False})
        self.assertFalse(manager.set_detection("gate", True))
        self.assertEqual(manager.stop_all_with_runtime_preferences(), preferences)

    def test_camera_startup_failure_is_isolated_and_reported(self) -> None:
        manager = manager_with_mocks()
        manager.workers["gate"].start.side_effect = RuntimeError("capture failed")

        manager.start_all()
        self.assertTrue(manager.wait_for_camera_startup(timeout=1))

        startup = manager.camera_startup_status()
        self.assertEqual(startup["counts"], {"failed": 1})
        self.assertEqual(startup["cameras"]["gate"]["error"], "capture failed")
        self.assertTrue(manager._started)
        manager.recorder.start.assert_not_called()

        manager.stop_all()

    def test_manager_returns_while_admitted_camera_warms_with_recorder(self) -> None:
        manager = manager_with_mocks()
        frame_ready = threading.Event()
        manager.camera_fleet.startup = CameraStartupCoordinator(
            readiness_timeout_seconds=1.0,
            recorder_settle_seconds=0.0,
            poll_interval_seconds=0.01,
        )
        camera_started = threading.Event()
        manager.workers["gate"].start.side_effect = camera_started.set
        manager.workers["gate"].live_capture_ready.side_effect = frame_ready.is_set

        manager.start_all()

        self.assertTrue(manager._started)
        self.assertTrue(camera_started.wait(timeout=1))
        manager.workers["gate"].start.assert_called_once_with()
        deadline = time.monotonic() + 1
        while not manager.recorder.start.called and time.monotonic() < deadline:
            threading.Event().wait(0.005)
        manager.recorder.start.assert_called_once_with(manager.config.cameras[0], "main")
        self.assertEqual(
            manager.camera_startup_status()["cameras"]["gate"]["phase"],
            "waiting_for_frame",
        )

        frame_ready.set()
        self.assertTrue(manager.wait_for_camera_startup(timeout=1))
        self.assertEqual(
            [call.args[0] for call in manager.mqtt.set_server_lifecycle.call_args_list],
            ["starting", "running"],
        )

        manager.stop_all()

    def test_shutdown_continues_after_one_cleanup_failure(self) -> None:
        manager = manager_with_mocks()
        manager._started = True
        manager.inference.close.side_effect = RuntimeError("face recognition failed")

        with self.assertRaisesRegex(RuntimeError, "inference lifecycle"):
            manager.stop_all()

        manager.inference.close.assert_called_once_with()
        manager.recorder.stop_all.assert_called_once_with()
        manager.state_events.close.assert_called_once_with()
        self.assertFalse(manager._closed)
        manager.inference.close.side_effect = None
        manager.stop_all()
        self.assertTrue(manager._closed)
        self.assertEqual(manager.inference.close.call_count, 2)

    def test_camera_close_runs_even_when_camera_stop_fails(self) -> None:
        manager = manager_with_mocks()
        manager._started = True
        manager.workers["gate"].request_stop.side_effect = RuntimeError("stop failed")

        with self.assertRaisesRegex(RuntimeError, "camera gate"):
            manager.stop_all()

        manager.workers["gate"].close.assert_called_once_with()
        manager.inference.close.assert_called_once_with()
        manager.recorder.stop_all.assert_called_once_with()

    def test_shutdown_aggregate_does_not_chain_secret_bearing_camera_error(self) -> None:
        manager = manager_with_mocks()
        manager._started = True
        manager.workers["gate"].request_stop.side_effect = RuntimeError(
            "rtsp://admin:supersecret@192.0.2.10/live"
        )

        with self.assertRaises(RuntimeError) as raised:
            manager.stop_all()

        self.assertNotIn("supersecret", str(raised.exception))
        self.assertIsNone(raised.exception.__cause__)

    def test_manager_camera_shutdown_deadline_does_not_block_other_cleanup(self) -> None:
        manager = manager_with_mocks()
        manager._started = True
        manager.workers["gate"].wait_stopped.return_value = False
        manager.workers["gate"].active_workers.return_value = ["capture: live"]

        with (
            patch("survng.app.camera_fleet.CAMERA_SHUTDOWN_TIMEOUT_SECONDS", 0.02),
            self.assertRaisesRegex(RuntimeError, "gate"),
        ):
            manager.stop_all()

        manager.workers["gate"].close.assert_not_called()
        manager.inference.close.assert_not_called()
        manager.recorder.stop_all.assert_not_called()
        self.assertFalse(manager._closed)

    def test_onvif_release_deadline_is_bounded(self) -> None:
        manager = manager_with_mocks()
        manager.workers["gate"].wait_onvif_stopped.return_value = False

        with (
            patch("survng.app.camera_fleet.ONVIF_RELEASE_TIMEOUT_SECONDS", 0.02),
            self.assertRaisesRegex(RuntimeError, "gate"),
        ):
            manager.release_onvif_subscriptions()

    def test_onvif_shutdown_residual_keeps_shared_dependencies_alive(self) -> None:
        manager = manager_with_mocks()
        manager._started = True
        manager.workers["gate"].wait_onvif_stopped.return_value = False

        with self.assertRaisesRegex(RuntimeError, "gate"):
            manager.stop_all()

        manager.workers["gate"].request_stop.assert_not_called()
        manager.inference.close.assert_not_called()
        manager.recorder.stop_all.assert_not_called()
        self.assertFalse(manager._closed)

    def test_stuck_startup_admission_prevents_camera_stop_and_shared_teardown(self) -> None:
        manager = manager_with_mocks()
        manager._started = True

        with (
            patch.object(manager.camera_fleet.startup, "cancel", return_value=False),
            self.assertRaisesRegex(RuntimeError, "gate"),
        ):
            manager.stop_all()

        manager.workers["gate"].request_onvif_stop.assert_not_called()
        manager.workers["gate"].request_stop.assert_not_called()
        manager.inference.close.assert_not_called()
        manager.recorder.stop_all.assert_not_called()
        self.assertEqual(
            manager.camera_fleet.status()["shutdown_residual_camera_ids"],
            ["gate"],
        )
        self.assertFalse(manager._closed)

    def test_shutdown_releases_onvif_before_other_camera_components(self) -> None:
        manager = manager_with_mocks()
        manager._started = True
        order: list[str] = []
        manager.workers["gate"].request_onvif_stop.side_effect = (
            lambda: order.append("onvif")
        )
        manager.workers["gate"].request_stop.side_effect = lambda: order.append("camera")
        manager.mqtt.stop.side_effect = lambda: order.append("mqtt")

        manager.stop_all()

        self.assertLess(order.index("onvif"), order.index("mqtt"))
        self.assertLess(order.index("onvif"), order.index("camera"))

    def test_early_onvif_release_keeps_video_worker_running(self) -> None:
        manager = manager_with_mocks()

        manager.release_onvif_subscriptions()

        manager.workers["gate"].request_onvif_stop.assert_called_once_with()
        manager.workers["gate"].request_stop.assert_not_called()
        manager.recorder.stop_all.assert_not_called()

    def test_failed_camera_stop_remains_truthfully_off(self) -> None:
        manager = manager_with_mocks()
        manager.workers["gate"].stop.side_effect = RuntimeError("stop failed")

        with self.assertRaisesRegex(RuntimeError, "stop failed"):
            manager.stop_camera("gate")

        self.assertFalse(manager.camera_controls.camera_enabled("gate"))
        self.assertFalse(manager.camera_fleet.camera_enabled("gate"))
        self.assertEqual(
            manager.recorder.set_camera_enabled.call_args_list,
            [unittest.mock.call("gate", False), unittest.mock.call("gate", False)],
        )
        self.assertEqual(manager.camera_controls._persist_locked.call_count, 1)
        manager.mqtt.publish_camera_state.assert_called_once_with("gate", False)

    def test_camera_power_persistence_failure_does_not_touch_runtime(self) -> None:
        manager = manager_with_mocks()
        manager.camera_controls._persist_locked.side_effect = OSError("disk full")

        with self.assertRaisesRegex(OSError, "disk full"):
            manager.stop_camera("gate")

        self.assertTrue(manager.camera_controls.camera_enabled("gate"))
        self.assertTrue(manager.camera_fleet.camera_enabled("gate"))
        manager.recorder.set_camera_enabled.assert_not_called()
        manager.workers["gate"].stop.assert_not_called()

    def test_start_is_idempotent_and_stop_is_terminal(self) -> None:
        manager = manager_with_mocks()

        manager.start_all()
        manager.start_all()
        self.assertTrue(manager.wait_for_camera_startup(timeout=1))
        manager.stop_all()
        manager.stop_all()

        manager.inference.start_core.assert_called_once_with()
        manager.inference.start_auxiliary.assert_called_once_with()
        manager.evidence_projection.start.assert_called_once_with()
        manager.evidence_projection.stop.assert_called_once_with()
        manager.workers["gate"].start.assert_called_once_with()
        manager.workers["gate"].request_stop.assert_called_once_with()
        manager.inference.close.assert_called_once_with()

    def test_runtime_preferences_are_filtered_for_a_replacement_manager(self) -> None:
        manager = manager_with_mocks()

        manager.apply_runtime_preferences(
            {
                "recording_enabled": {"gate": False, "removed": False},
                "detection_enabled": {"gate": True, "removed": True},
            }
        )

        self.assertEqual(
            manager.runtime_preferences(),
            {
                "recording_enabled": {"gate": False},
                "detection_enabled": {"gate": True},
                "camera_enabled": {"gate": True},
            },
        )

    def test_persisted_runtime_preferences_roll_back_on_write_failure(self) -> None:
        manager = manager_with_mocks()
        previous = manager.runtime_preferences()
        manager.camera_controls._persist_locked.side_effect = OSError("disk full")

        with self.assertRaisesRegex(OSError, "disk full"):
            manager.apply_runtime_preferences(
                {
                    "recording_enabled": {"gate": False},
                    "detection_enabled": {"gate": False},
                    "camera_enabled": {"gate": False},
                },
                persist=True,
            )

        self.assertEqual(manager.runtime_preferences(), previous)

    def test_fresh_process_restores_saved_runtime_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            Path(tmpdir, "runtime_state.json").write_text(
                json.dumps({
                    "recording_enabled": {"gate": False},
                    "detection_enabled": {"gate": False},
                    "camera_enabled": {"gate": False},
                }),
                encoding="utf-8",
            )
            manager = AppManager(AppConfig(
                storage_dir=tmpdir,
                cameras=[CameraConfig(
                    id="gate",
                    name="Gate",
                    stream_url="rtsp://camera/main",
                )],
            ))

            self.assertEqual(
                manager.runtime_preferences(),
                {
                    "recording_enabled": {"gate": False},
                    "detection_enabled": {"gate": False},
                    "camera_enabled": {"gate": False},
                },
            )
            self.assertFalse(manager.recording_enabled("gate"))
            self.assertFalse(manager.detection_enabled("gate"))

            manager.stop_all()

    def test_runtime_preference_write_failure_rolls_back_memory(self) -> None:
        manager = manager_with_mocks()
        manager.camera_controls.apply({"recording_enabled": {"gate": True}})
        manager.camera_controls._persist_locked.side_effect = OSError("disk full")

        with self.assertRaisesRegex(OSError, "disk full"):
            manager.set_recording("gate", False)

        self.assertEqual(
            manager.camera_controls.snapshot()["recording_enabled"],
            {"gate": True},
        )
        manager.recorder.set_camera_enabled.assert_not_called()

    def test_runtime_state_write_is_atomic_and_cleans_failed_temporary_file(self) -> None:
        manager = manager_with_mocks()
        with tempfile.TemporaryDirectory() as tmpdir:
            manager.camera_controls._state_path = Path(tmpdir) / "runtime_state.json"
            manager.camera_controls._state_path.write_text('{"original": true}\n', encoding="utf-8")
            manager.camera_controls._persist_locked = (
                CameraControlService._persist_locked.__get__(manager.camera_controls)
            )
            with patch("survng.app.camera_control.json.dump", side_effect=OSError("disk full")):
                with self.assertRaisesRegex(OSError, "disk full"):
                    manager.camera_controls.persist()
            contents = manager.camera_controls._state_path.read_text(encoding="utf-8")
            temporary_files = list(Path(tmpdir).glob(".runtime_state.json.*.tmp"))

        self.assertEqual(contents, '{"original": true}\n')
        self.assertEqual(temporary_files, [])

    def test_disabled_camera_remains_stopped_during_manager_start(self) -> None:
        manager = manager_with_mocks()
        manager.camera_controls.apply({"camera_enabled": {"gate": False}})

        manager.start_all()
        self.assertTrue(manager.wait_for_camera_startup(timeout=1))

        self.assertEqual(manager.camera_controls._persist_locked.call_count, 1)
        manager.workers["gate"].start.assert_not_called()
        manager.recorder.set_camera_enabled.assert_called_with("gate", False)
        manager.mqtt.publish_camera_state.assert_called_with("gate", False)
        manager.stop_all()

    def test_failed_camera_start_restores_previous_recorder_state(self) -> None:
        manager = manager_with_mocks()
        manager.workers["gate"].start.side_effect = RuntimeError("capture failed")

        with self.assertRaisesRegex(RuntimeError, "capture failed"):
            manager.start_camera("gate")

        self.assertTrue(manager.camera_controls.camera_enabled("gate"))
        self.assertEqual(
            manager.recorder.set_camera_enabled.call_args_list[-1].args,
            ("gate", True),
        )

    def test_motion_reconfiguration_publish_failure_retires_replacement(self) -> None:
        manager = manager_with_mocks()
        camera = manager.config.cameras[0]
        previous = manager.workers["gate"]
        previous.camera = camera
        replacement = Mock()
        replacement.camera = camera
        replacement.close.side_effect = lambda: self.assertTrue(
            replacement.stop.called
        )
        previous_evidence = object()
        replacement_evidence = object()
        manager.motion_evidence = {"gate": previous_evidence}

        def create_replacement(_camera: CameraConfig):
            manager.motion_evidence["gate"] = replacement_evidence
            return replacement

        manager._create_camera_worker = Mock(side_effect=create_replacement)
        manager.camera_fleet.replace_worker = Mock(
            side_effect=[RuntimeError("fleet publication failed"), None]
        )
        manager.camera_controls.replace_worker = Mock()

        with self.assertRaisesRegex(RuntimeError, "fleet publication failed"):
            manager.reconfigure_motion(
                manager.config,
                restart_camera_ids={"gate"},
                hot_camera_ids=set(),
            )

        replacement.start.assert_called_once_with()
        replacement.stop.assert_called_once_with()
        replacement.close.assert_called_once_with()
        previous.start.assert_called_once_with()
        self.assertIs(manager.workers["gate"], previous)
        self.assertIs(manager.motion_evidence["gate"], previous_evidence)
        self.assertEqual(manager.camera_fleet.replace_worker.call_count, 2)
        manager.camera_controls.replace_worker.assert_called_once_with(
            camera,
            previous,
        )

    def test_zone_update_reaches_worker_and_discovery_but_not_the_published_config(self) -> None:
        def zone(name: str) -> DetectionZone:
            return DetectionZone(name=name, points=[{"x": 0, "y": 0}, {"x": 1, "y": 0}, {"x": 1, "y": 1}])

        def discovered_zones(mqtt: Mock) -> list[str]:
            cameras = mqtt.publish_discovery.call_args.args[0]
            return [item["name"] for camera in cameras if camera["id"] == "gate" for item in camera["zones"]]

        with tempfile.TemporaryDirectory() as tmpdir:
            loaded = AppConfig(storage_dir=tmpdir, cameras=[CameraConfig(
                id="gate", name="Gate", stream_url="rtsp://camera/main", enabled=False, zones=[zone("Grass")],
            )])
            manager = AppManager(loaded)
            try:
                with patch.object(manager, "mqtt") as mqtt:
                    # First save after start. The route publishes only after saving.
                    manager.update_camera_zones("gate", [zone("Grass"), zone("Xmas Tree")], [zone("Grass").model_dump(mode="json")])
                    first = discovered_zones(mqtt)
                    published = loaded.model_copy(deep=True)
                    published.cameras[0].zones = [zone("Grass"), zone("Xmas Tree")]
                    manager.config = published
                    manager.update_camera_zones("gate", [zone("Xmas Tree")], [item.model_dump(mode="json") for item in published.cameras[0].zones])
                    second = discovered_zones(mqtt)

                self.assertEqual(first, ["Grass", "Xmas Tree"])
                self.assertEqual(second, ["Xmas Tree"])
                self.assertEqual([item.name for item in manager.workers["gate"].camera.zones], ["Xmas Tree"])
                self.assertEqual([item.name for item in loaded.cameras[0].zones], ["Grass"])
                self.assertEqual([item.name for item in published.cameras[0].zones], ["Grass", "Xmas Tree"])
            finally:
                manager.stop_all()


if __name__ == "__main__":
    unittest.main()


def test_structural_push_change_waits_for_startup_before_stopping_worker():
    from survng.app.onvif_handoff import PushHandoffBusy

    manager = manager_with_mocks()
    camera = manager.config.cameras[0]
    camera.onvif.transport = "push"
    camera.onvif.enabled = True
    manager.camera_fleet.status = Mock(return_value={"complete": False})
    with unittest.TestCase().assertRaises(PushHandoffBusy):
        manager.reconfigure_motion(manager.config, restart_camera_ids={"gate"}, hot_camera_ids=set())
    manager.workers["gate"].stop.assert_not_called()


def test_busy_rollback_keeps_live_replacement_reachable_by_shutdown():
    from survng.app.manager import MotionReconfigurationIncompleteError
    from survng.app.onvif_handoff import PushHandoffBusy

    manager = manager_with_mocks()
    old = manager.workers["gate"]
    old.camera = manager.config.cameras[0]
    replacement = Mock(camera=old.camera)
    manager._create_camera_worker = Mock(return_value=replacement)
    manager.motion_evidence = {"gate": object()}
    manager.camera_fleet.status = Mock(return_value={"complete": True})
    manager.camera_fleet.replace_worker = Mock(side_effect=[RuntimeError("publish"), None])
    manager.camera_controls.replace_worker = Mock()
    with (
        patch("survng.app.manager.PushContinuity.park", side_effect=[None, PushHandoffBusy()]),
        unittest.TestCase().assertRaises(MotionReconfigurationIncompleteError),
    ):
        manager.reconfigure_motion(manager.config, restart_camera_ids={"gate"}, hot_camera_ids=set())
    assert manager.workers["gate"] is replacement
    assert manager.camera_fleet.replace_worker.call_args.args[1] is replacement
    manager.camera_controls.replace_worker.assert_called_once_with(old.camera, replacement)
    old.start.assert_not_called()
    old.close.assert_called_once_with()
    replacement.close.assert_not_called()
