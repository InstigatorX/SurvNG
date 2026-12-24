"""A live-only object joins the recorded object seen in its place at that moment."""
import json
from datetime import datetime, timezone

import pytest

from survng.app.event_store.live_links import Look, live_links
from survng.app.event_store.scenes import _overlap
from survng.app.events import EventStore

BASE = 1800000000


def look(second, x, key="", *, y=100, label="car", **extra):
    source = "recorded_main" if key else "live_discovery"
    return {"label": label, "confidence": .9, "captured_at_epoch": BASE + second, "frame_source": source,
            "detection_frame_width": 1000, "detection_frame_height": 500,
            "box": {"x1": x, "y1": y, "x2": x + 100, "y2": y + 60},
            **({"scene_track_key": key, "frame_timestamp_exact": True, "recording_path": "recordings/gate.mp4"} if key
               else {"frame_geometry_trusted": True}), **extra}


def track(key, places, **extra):
    return [look(second, x, key, **extra) for second, x in places.items()]


# A car that moves one length a second: only the frame nearest to the live look at 0 shows it in the same place.
PASSING = {-1: 0, -.5: 50, .02: 102, .5: 150, 1: 200}


class Scene:
    def __init__(self, path):
        self.store, self.event = EventStore(path), None

    def add(self, *batches):
        for observations in batches:
            if self.event is None:
                self.event = self.event_with(observations)
            else:
                self.store.record_scene_observations(self.event, observations)
        return self

    def event_with(self, observations):
        return self.store.add_event("gate", "motion", created_at=datetime.fromtimestamp(BASE, timezone.utc).isoformat(),
                                    objects_json=json.dumps([{"status": "scene_observations", "observations": observations}]))["id"]

    @property
    def incident(self):
        return self.store.scene_incident(event_id=self.event)

    def objects(self):
        """What each object was seen as, in time order."""
        return sorted(["live" if item["frame_source"].startswith("live") else item["scene_track_key"]
                       for item in subject["observations"]] for subject in self.incident["scene_objects"])


@pytest.fixture
def scene(tmp_path):
    return Scene(tmp_path)


@pytest.mark.parametrize("live_first", [True, False])
def test_a_moving_object_is_one_object_whichever_arrives_first(scene, live_first):
    live, recorded = [look(0, 100)], track("R", PASSING)
    scene.add(*((live, recorded) if live_first else (recorded, live)))
    assert scene.objects() == [["R", "R", "live", "R", "R", "R"]]


@pytest.mark.parametrize("live_first", [True, False])
def test_both_may_arrive_together(scene, live_first):
    live, recorded = [look(0, 100)], track("R", PASSING)
    scene.add(live + recorded if live_first else recorded + live)
    assert scene.objects() == [["R", "R", "live", "R", "R", "R"]]


def test_a_track_from_before_does_not_take_the_sighting_of_the_next(scene):
    # The first car was where the live look is, a second earlier. Its track
    # ends there, so only the other track shows whose place it is at 0.
    scene.add([look(0, 100)], track("Q", {-1: 100, -.9: 110}) + track("R", {-.5: 0, .02: 102}))
    assert scene.objects() == [["Q", "Q"], ["R", "live", "R"]]


@pytest.mark.parametrize("live_first", [True, False])
def test_a_track_seen_elsewhere_at_that_moment_is_not_linked(scene, live_first):
    live, recorded = [look(0, 100)], track("R", {-1: 100, .02: 300})
    scene.add(*((live, recorded) if live_first else (recorded, live)))
    assert sorted(scene.objects()) == [["R", "R"], ["live"]]


@pytest.mark.parametrize("milliseconds", [0, 4, 9, 11, 240])
def test_sightings_of_one_moment_are_linked_however_close_they_are(scene, milliseconds):
    scene.add([look(0, 100)], track("R", {-.5: 0, milliseconds / 1000: 102}))
    assert [sorted(seen) for seen in scene.objects()] == [["R", "R", "live"]]


def test_the_deciding_frame_may_come_in_a_later_batch(scene):
    recorded = track("R", PASSING)
    scene.add([look(0, 100)], recorded[:2])
    assert len(scene.objects()) == 2
    scene.add(recorded[2:])
    assert scene.objects() == [["R", "R", "live", "R", "R", "R"]]
    revision = scene.incident["revision"]
    scene.add(recorded)
    assert scene.incident["revision"] == revision


def test_a_frame_of_another_moment_does_not_link(scene):
    # The next car is where the first one was, 0.3 s later.
    scene.add([look(0, 100)], track("R", {.3: 100, .8: 150}, y=130))
    assert len(scene.objects()) == 2


@pytest.mark.parametrize("live_first", [True, False])
def test_two_cars_side_by_side_keep_their_own_sightings(scene, live_first):
    # A second earlier the car in front was where the one behind is now.
    live = [look(0, 100), look(0, 210)]
    recorded = track("R", PASSING) + track("S", {t: x + 110 for t, x in PASSING.items()})
    scene.add(*((live, recorded) if live_first else (recorded, live)))
    assert scene.objects() == [["R", "R", "live", "R", "R", "R"], ["S", "S", "live", "S", "S", "S"]]
    for subject in scene.incident["scene_objects"]:
        left = {round(item["box"]["x1"] - 100 * (datetime.fromisoformat(item["captured_at"]).timestamp() - BASE))
                for item in subject["observations"]}
        assert max(left) - min(left) <= 1  # one straight line


@pytest.mark.parametrize("corrected_first", ["live", "recorded"])
def test_a_corrected_object_is_left_alone(scene, corrected_first):
    batches = [look(0, 100)], track("R", PASSING)
    first, second = batches if corrected_first == "live" else reversed(batches)
    scene.add(first)
    incident = scene.incident
    scene.store.correct_scene_incident(incident["id"], incident["revision"], {
        "operation": "label", "object_id": incident["scene_objects"][0]["id"], "label": "van"})
    scene.add(second)
    assert len(scene.objects()) == 2


def test_a_separated_sighting_stays_separate(scene):
    recorded = track("R", PASSING)
    scene.add([look(0, 100)], recorded[:3])
    incident = scene.incident
    live = next(item["id"] for item in incident["scene_objects"][0]["observations"] if item["frame_source"] == "live_discovery")
    scene.store.correct_scene_incident(incident["id"], incident["revision"], {"operation": "separate", "observation_ids": [live]})
    scene.add(recorded[3:], [look(.01, 101)])
    assert ["live"] in scene.objects()


def test_an_object_with_recorded_sightings_is_never_moved(scene):
    # The live look sits between two recorded histories. It may join one of
    # them, but it must not make them one.
    scene.add(track("R", {-.8: 100, -.3: 100}), [look(0, 100)], track("S", {-.5: 200, .02: 102}))
    assert [sorted(set(seen) - {"live"}) for seen in scene.objects()] == [["R"], ["S"]]


def test_alerts_of_both_events_name_the_one_object(scene):
    live = look(0, 100, alert_eligible=True, alert_reasons=[], zones=[])
    scene.add([live])
    first, scene.event = scene.event, None
    scene.add(track("R", PASSING, alert_eligible=True, alert_reasons=[], zones=[]))
    incident = scene.incident
    assert incident["event_ids"] == [first, scene.event]
    (subject,) = incident["scene_objects"]
    assert [[(item["object_id"], item["eligible"]) for item in decision["objects"]] for decision in incident["alert_decisions"]] == [
        [(subject["id"], True)]] * 2


# --- The rule alone -----------------------------------------------------------


def links(*looks, movable=("L",)):
    return live_links([Look(object_id, payload["captured_at_epoch"], payload) for object_id, payload in looks], set(movable), _overlap)


def test_the_nearest_frame_of_an_object_decides():
    assert links(("L", look(0, 100)), ("R", look(-.2, 60, "r")), ("R", look(.05, 100, "r"))) == {"L": "R"}
    assert links(("L", look(0, 100)), ("R", look(-.2, 100, "r")), ("R", look(.05, 180, "r"))) == {}


@pytest.mark.parametrize("rival", [
    ("S", look(.1, 115, "s")),  # another recorded object fits
    ("M", look(0, 115)),  # another live object fits the same recorded one
])
def test_whatever_is_unclear_stays_apart(rival):
    pair = ("L", look(0, 100)), ("R", look(.02, 100, "r"))
    assert links(*pair) == {"L": "R"}
    assert links(*pair, rival) == {}


def test_a_live_object_that_was_elsewhere_at_another_moment_is_not_the_recorded_one():
    pair = ("L", look(0, 100)), ("R", look(.02, 100, "r"))
    assert links(*pair, ("L", look(3, 100)), ("R", look(3.02, 110, "r"))) == {"L": "R"}
    assert links(*pair, ("L", look(3, 100)), ("R", look(3.02, 400, "r"))) == {}
    # Two recorded objects at two moments are not made one through it.
    assert links(*pair, ("L", look(3, 100)), ("S", look(3.02, 100, "s"))) == {}


def test_label_overlap_and_picture_must_agree():
    recorded = ("R", look(.02, 100, "r"))
    assert links(("L", look(0, 100, label="truck")), recorded) == {}
    assert links(("L", look(0, 125)), recorded) == {}  # 60 % overlap
    assert links(("L", look(0, 100, frame_geometry_trusted=False)), recorded) == {}
    assert links(("L", look(0, 100)), recorded, movable=()) == {}
