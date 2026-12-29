from datetime import datetime, timezone

import pytest

from survng.app.config import AppConfig, CameraConfig, DetectionZone, ZonePoint
from survng.app.manager import AppManager
from survng.app.state_events import StateEventBroker
from survng.app.zone_occupancy import (
    ZoneOccupancyBook,
    labeled_zone_observations,
    scene_look_publishes,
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


PARKED = (0.3, 0.4, 0.7, 0.8)


def sighting(label="car", zones=("Driveway",), place=PARKED, **extra):
    return {"label": label, "zones": list(zones), "place": place, **extra}


class Looks:
    """Feed looks to one book and report which zones are occupied after each."""

    def __init__(self, gate=None):
        self.book, self.gate, self.zones = ZoneOccupancyBook(), gate or camera(), []

    def at(self, seconds, *objects):
        when = datetime.fromtimestamp(1_800_000_000 + seconds, timezone.utc).isoformat()
        snapshot = self.book.observe(self.gate, look(list(objects), when), fail_safe_seconds=240)
        if snapshot is not None:
            self.zones = names(snapshot)
        return None if snapshot is None else self.zones


def test_each_look_replaces_the_occupied_zones():
    gate, book = camera(), ZoneOccupancyBook()
    parked = book.observe(
        gate, look([{"label": "car", "zones": ["Driveway"], "activity_role": "scene_context"}]),
        fail_safe_seconds=240,
    )
    assert parked == {
        "camera_id": "lower-garage", "timestamp": "2026-10-16T19:34:27+00:00", "fail_safe_seconds": 240,
        "zones": [{"zone": "Driveway", "classes": ["car"]}],
    }
    assert book.observe(gate, look([]), fail_safe_seconds=240)["zones"] == []


def test_notification_disabled_zone_stays_occupied_and_filters_still_apply():
    snapshot = ZoneOccupancyBook().observe(
        camera(),
        look([
            {"label": "car", "zones": ["Driveway", "Grass", "NoMotion"]},
            {"label": "person", "zones": ["Grass"]},
        ]),
        fail_safe_seconds=240,
    )
    assert names(snapshot) == ["Driveway", "Grass"]


@pytest.mark.parametrize("unclear", [
    pytest.param([sighting(zones=())], id="below-confidence"),
    pytest.param([sighting("truck", zones=())], id="other-vehicle-class"),
    pytest.param([sighting(zones=(), zones_unknown=True)], id="stream-not-aligned"),
    pytest.param([], id="missed"),
    pytest.param([sighting("person", ("Grass",), (0.1, 0.1, 0.2, 0.3))], id="missed-beside-a-person"),
])
def test_parked_vehicle_stays_through_an_unclear_look(unclear):
    looks = Looks()
    looks.at(0, sighting())
    looks.at(120, sighting())
    for minute in range(4, 16, 4):
        assert "Driveway" in looks.at(minute * 60, *unclear)
        assert looks.at(minute * 60 + 120, sighting()) == ["Driveway"]


def test_weak_detections_keep_a_parked_vehicle_but_never_occupy_a_zone():
    looks = Looks()
    assert looks.at(0, sighting(zones=())) == []
    assert looks.at(120, sighting(zones=())) == []
    assert looks.at(240, sighting()) == ["Driveway"]
    for number in range(3, 40):
        assert looks.at(number * 120, sighting(zones=())) == ["Driveway"]


def test_departed_vehicle_clears_after_repeated_empty_looks():
    looks = Looks()
    looks.at(0, sighting())
    looks.at(120, sighting())
    # Quick looks while the scene changes do not clear it on their own.
    assert [looks.at(130 + step) for step in range(0, 60, 10)] == [["Driveway"]] * 6
    assert looks.at(190) == []
    assert looks.at(310) == []

    slow = Looks()
    slow.at(0, sighting())
    slow.at(120, sighting())
    assert slow.at(240) == ["Driveway"]
    assert slow.at(360) == []


def test_vehicle_that_did_not_stop_and_people_clear_on_the_next_look():
    passing = Looks()
    passing.at(0, sighting(place=(0.0, 0.4, 0.2, 0.6)))
    assert passing.at(10, sighting(place=(0.6, 0.4, 0.8, 0.6))) == ["Driveway"]
    assert passing.at(20) == []

    person = Looks()
    for seconds in (0, 10, 20):
        assert person.at(seconds, sighting("person", ("Grass",))) == ["Grass"]
    assert person.at(30) == []


def test_vehicle_moved_to_another_zone_does_not_stay_in_the_first_for_long():
    looks = Looks()
    looks.at(0, sighting())
    looks.at(120, sighting())
    road = sighting(zones=("Road",), place=(0.0, 0.0, 0.2, 0.2))
    assert looks.at(130, road) == ["Driveway", "Road"]
    assert looks.at(250, road) == ["Road"]


def test_look_that_cannot_place_an_object_leaves_occupancy_alone():
    looks = Looks()
    looks.at(0, sighting())
    elsewhere = sighting(zones=(), zones_unknown=True, place=(0.0, 0.0, 0.1, 0.1))
    assert looks.at(10, elsewhere) is None
    # No zone counts dogs, and an empty view needs no alignment.
    assert looks.at(20, {**elsewhere, "label": "dog"}) == []


def test_verification_of_an_earlier_moment_does_not_replace_a_later_look():
    looks = Looks()
    looks.at(0, sighting())
    assert looks.at(10) == []
    assert looks.at(0, sighting()) is None
    # The clock was set back: later looks must not be ignored until it catches up.
    assert looks.at(-7200, sighting()) == ["Driveway"]


def test_verification_of_the_same_look_is_not_a_second_sighting_or_a_miss():
    looks = Looks()
    looks.at(0, sighting())
    assert looks.at(0, sighting()) == ["Driveway"]
    assert looks.at(0) == ["Driveway"]
    # Seen at one moment only, so it has not parked.
    assert looks.at(10) == []


def test_vehicle_is_forgotten_once_home_assistant_let_it_expire():
    looks = Looks()
    looks.at(0, sighting())
    looks.at(120, sighting())
    assert looks.at(120 + 240) == []


def test_edited_zone_does_not_keep_a_vehicle_from_its_old_outline():
    looks = Looks()
    looks.at(0, sighting())
    looks.at(120, sighting())
    looks.gate.zones[0].notifications_enabled = True
    assert looks.at(130, sighting(zones=())) == ["Driveway"]
    looks.gate.zones[0].points = [ZonePoint(x=0, y=0), ZonePoint(x=0.1, y=0), ZonePoint(x=0, y=0.1)]
    assert looks.at(140, sighting(zones=())) == []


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


def test_observation_carries_its_place_and_unknown_alignment():
    [observed] = labeled_zone_observations([{
        "label": "car", "zones": [], "fast_geometry_untrusted": True,
        "box": {"x1": 30, "y1": 40, "x2": 70, "y2": 80},
        "detection_frame_width": 100, "detection_frame_height": 100,
    }])
    assert observed == {"label": "car", "zones": [], "place": PARKED, "zones_unknown": True}


def test_manager_publishes_every_scene_look():
    manager = object.__new__(AppManager)
    manager.config = AppConfig()
    manager.config.cameras.append(camera())
    manager.config.detector.scene_discovery_heartbeat_seconds = 120
    manager.state_events = StateEventBroker()
    manager.zone_occupancy = ZoneOccupancyBook()
    for objects in ([{"label": "car", "zones": ["Driveway"]}], []):
        manager.publish_event("zone_occupancy_source", look(objects))
    events = [
        event for event in manager.state_events.events_after(f"{manager.state_events.instance_id}:0")
        if event.type == "zone_occupancy"
    ]
    assert [event.data["zones"] for event in events] == [[{"zone": "Driveway", "classes": ["car"]}], []]
    assert {event.data["fail_safe_seconds"] for event in events} == {240}
