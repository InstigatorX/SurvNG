from survng.app.config import AppConfig, CameraConfig, DetectionZone
from survng.app.manager import AppManager
from survng.app.state_events import StateEventBroker
from survng.app.zone_occupancy import (
    labeled_zone_observations,
    scene_look_publishes,
    zone_occupancy_snapshot,
)


def camera() -> CameraConfig:
    return CameraConfig(
        id="lower-garage",
        name="Lower garage",
        stream_url="rtsp://camera/main",
        zones=[
            DetectionZone(name="Driveway", object_classes=["car"], notifications_enabled=False),
            DetectionZone(name="Road", object_classes=["car"]),
            DetectionZone(name="Grass", object_classes=["person"]),
            DetectionZone(name="NoMotion", behavior="ignore", object_classes=["car"]),
        ],
    )


def look(objects, timestamp="2026-10-16T19:34:27+00:00"):
    return {
        "camera_id": "lower-garage",
        "timestamp": timestamp,
        "objects": objects,
    }


def names(snapshot):
    return [item["zone"] for item in snapshot["zones"]]


def test_each_look_replaces_the_occupied_zones():
    gate = camera()
    parked = zone_occupancy_snapshot(
        gate, look([{"label": "car", "zones": ["Driveway"], "activity_role": "scene_context"}]),
        fail_safe_seconds=240,
    )
    assert parked == {
        "camera_id": "lower-garage", "timestamp": "2026-10-16T19:34:27+00:00", "fail_safe_seconds": 240,
        "zones": [{"zone": "Driveway", "classes": ["car"]}],
    }
    assert zone_occupancy_snapshot(gate, look([]), fail_safe_seconds=240)["zones"] == []


def test_notification_disabled_zone_stays_occupied_and_filters_still_apply():
    snapshot = zone_occupancy_snapshot(
        camera(),
        look([
            {"label": "car", "zones": ["Driveway", "Grass", "NoMotion"]},
            {"label": "person", "zones": ["Grass"]},
        ]),
        fail_safe_seconds=240,
    )
    assert names(snapshot) == ["Driveway", "Grass"]


def test_scene_verdict_gates_occupancy_publication():
    assert scene_look_publishes("pending", detection_completed=True)
    assert scene_look_publishes("supported", detection_completed=True)
    assert scene_look_publishes(None, detection_completed=True)
    assert not scene_look_publishes("unsupported", detection_completed=True)
    assert not scene_look_publishes("incomplete", detection_completed=True)
    assert not scene_look_publishes("pending", detection_completed=False)


def test_scene_observations_keep_their_zones():
    objects = labeled_zone_observations([
        {"status": "scene_observations", "observations": [
            {"payload": {"label": "car", "zones": ["Driveway"], "activity_role": "scene_context"}},
        ]},
    ])
    assert objects == [{"label": "car", "zones": ["Driveway"]}]


def test_manager_publishes_every_scene_look():
    manager = object.__new__(AppManager)
    manager.config = AppConfig()
    manager.config.cameras.append(camera())
    manager.config.detector.scene_discovery_heartbeat_seconds = 120
    manager.state_events = StateEventBroker()
    for objects in ([{"label": "car", "zones": ["Driveway"]}], []):
        manager.publish_event("zone_occupancy_source", look(objects))
    events = [
        event for event in manager.state_events.events_after(f"{manager.state_events.instance_id}:0")
        if event.type == "zone_occupancy"
    ]
    assert [event.data["zones"] for event in events] == [[{"zone": "Driveway", "classes": ["car"]}], []]
    assert {event.data["fail_safe_seconds"] for event in events} == {240}
