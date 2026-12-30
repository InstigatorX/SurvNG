"""A live-only object joins the recorded object seen in its place at that moment."""
import json
from datetime import datetime, timezone
from itertools import permutations

import pytest

from survng.app.event_store.live_links import Look, live_links, same_live_look
from survng.app.event_store.scenes import _overlap, _ProjectedObservations
from survng.app.events import EventStore
from survng.app.object_classes.model import SIGLIP2_GENERATION

BASE = 1800000000


def look(second, x, key="", *, y=100, label="car", **extra):
    source = "recorded_main" if key else "live_discovery"
    return {"label": label, "confidence": .9, "captured_at_epoch": BASE + second, "frame_source": source,
            "detection_frame_width": 1000, "detection_frame_height": 500,
            "box": {"x1": x, "y1": y, "x2": x + 100, "y2": y + 60},
            **({"scene_track_key": key, "frame_timestamp_exact": True, "recording_path": "recordings/yard.mp4"} if key
               else {"frame_geometry_trusted": True}), **extra}


def again(live, **extra):
    """The same thing in the same live frame, found by the other check of it."""
    return {**live, "frame_source": "live_fast_path", **extra}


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
        return self.store.add_event("yard", "motion", created_at=datetime.fromtimestamp(BASE, timezone.utc).isoformat(),
                                    objects_json=json.dumps([{"status": "scene_observations", "observations": observations}]))["id"]

    @property
    def incident(self):
        return self.store.scene_incident(event_id=self.event)

    @property
    def episode(self):
        with self.store._connect() as conn:
            return conn.execute("select episode_id from scene_observations where event_id=? limit 1", (self.event,)).fetchone()[0]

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


@pytest.mark.parametrize("live_first", [True, False])
def test_a_corrected_track_takes_no_live_look_of_its_own_batch(scene, live_first):
    recorded = track("R", PASSING)
    scene.add(recorded[:2])
    incident = scene.incident
    scene.store.correct_scene_incident(incident["id"], incident["revision"], {
        "operation": "label", "object_id": incident["scene_objects"][0]["id"], "label": "van"})
    live = [look(0, 100)]
    scene.add(live + recorded[2:] if live_first else recorded[2:] + live)
    assert sorted(scene.objects()) == [["R"] * 5, ["live"]]


def test_an_ignored_object_stays_ignored(scene):
    recorded = track("R", PASSING)
    scene.add([look(0, 100)], recorded[:2])
    live = next(item["id"] for item in scene.incident["scene_objects"] if item["observations"][0]["frame_source"] == "live_discovery")
    assert scene.store.set_object_class_ignored("delivery_vehicle", live, True)
    scene.add(recorded[2:])
    (subject,) = scene.incident["scene_objects"]
    assert subject["id"] != live
    # The live ID survives as an empty alias after the join. Late actions
    # against it must fail instead of writing an invisible decision.
    assert not scene.store.set_object_class_ignored("delivery_vehicle", live, True)
    assert not scene.store.set_object_class_ignored("delivery_vehicle", live, False)
    with scene.store._connect() as conn:
        assert [row[0] for row in conn.execute("select object_id from object_classifier_ignored")] == [subject["id"]]


def ignore(scene, object_id, *, legacy):
    if legacy:
        # A previous release recorded only the object, without provenance.
        with scene.store._connect() as conn:
            conn.execute("insert into object_classifier_ignored select id, ?, 'now' from object_classifiers "
                         "where key='delivery_vehicle'", (object_id,))
    else:
        assert scene.store.set_object_class_ignored("delivery_vehicle", object_id, True)


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("live_first", [False, True])
def test_separating_later_sightings_keeps_only_the_original_ignored_evidence(scene, live_first, legacy):
    live, recorded = [look(0, 100)], track("R", PASSING)
    first, later = (live, recorded) if live_first else (recorded, live)
    scene.add(first)
    original = scene.incident["scene_objects"][0]["id"]
    ignore(scene, original, legacy=legacy)
    # A direct attachment can bypass an explicit two-object join entirely.
    scene.add(later)
    incident = scene.incident
    (subject,) = incident["scene_objects"]
    live_id = next(o["id"] for o in subject["observations"] if o["frame_source"].startswith("live"))
    separated = scene.store.correct_scene_incident(incident["id"], incident["revision"], {
        "operation": "separate", "observation_ids": [live_id]})
    expected = next(obj["id"] for obj in separated["scene_objects"]
                    if obj["observations"][0]["frame_source"].startswith("live") == live_first)
    with scene.store._connect() as conn:
        assert [row[0] for row in conn.execute("select object_id from object_classifier_ignored")] == [expected]


@pytest.mark.parametrize("ignored,legacy", [({"R"}, False), ({"S"}, False), ({"R", "S"}, False), ({"S"}, True)])
def test_manual_merge_and_separation_carry_the_original_ignores(scene, ignored, legacy, tmp_path):
    recorded = track("R", {0: 100, .4: 101}) + track("S", {0: 600, .4: 601})
    scene.add(recorded)
    objects = {obj["observations"][0]["scene_track_key"]: obj["id"] for obj in scene.incident["scene_objects"]}
    for key in ignored:
        ignore(scene, objects[key], legacy=legacy)

    def assert_ignored(expected):
        with scene.store._connect() as conn:
            marked = {row[0] for row in conn.execute("select object_id from object_classifier_ignored")}
        subjects = scene.incident["scene_objects"]
        assert marked == {obj["id"] for obj in subjects if obj["observations"][0]["scene_track_key"] in expected}
        assert list(scene.store.object_class_ignored_visits().values()) == [1]

    incident = scene.incident
    merged = scene.store.correct_scene_incident(incident["id"], incident["revision"], {
        "operation": "associate", "object_ids": [objects["R"], objects["S"]]})
    assert len(merged["scene_objects"]) == 1
    assert_ignored({"R", "S"})
    scene.store = EventStore(tmp_path)
    moved = [item["id"] for item in merged["scene_objects"][0]["observations"] if item["scene_track_key"] == "S"]
    scene.store.correct_scene_incident(merged["id"], merged["revision"], {
        "operation": "separate", "observation_ids": moved})
    assert_ignored(ignored)
    scene.add(recorded, track("R", {.6: 102}) + track("S", {.6: 602}))
    assert scene.objects() == [["R"] * 3, ["S"] * 3]
    assert_ignored(ignored)


@pytest.mark.parametrize("tag_first", [False, True])
def test_a_tag_supersedes_the_ignore_on_the_other_manually_joined_object(scene, tag_first):
    scene.add([look(0, 100, "R"), look(0, 600, "S")])
    incident = scene.incident
    tagged, ignored = incident["scene_objects"]
    assert scene.store.set_object_class_ignored("delivery_vehicle", ignored["id"], True)
    sample = {"observation_id": tagged["observations"][0]["id"], "camera_id": "yard",
              "captured_epoch": BASE, "embedding_blob": b"example"}
    assert scene.store.tag_scene_object_class(
        incident["id"], incident["revision"], tagged["id"], "delivery_vehicle", "", [sample], SIGLIP2_GENERATION,
    )[0] == "ok"
    keys = [tagged["id"], ignored["id"]]
    merged = scene.store.correct_scene_incident(incident["id"], scene.incident["revision"], {
        "operation": "associate", "object_ids": keys if tag_first else keys[::-1]})
    assert scene.store.object_class_tag("delivery_vehicle", merged["scene_objects"][0]["id"]) == ""
    with scene.store._connect() as conn:
        assert not conn.execute("select * from object_classifier_ignored").fetchall()
        assert not conn.execute("select * from object_classifier_ignore_origins").fetchall()


def test_ignore_follows_the_camera_when_manually_associated_episodes_split(scene):
    scene.add([look(0, 100, "R")])
    left = scene.incident
    event = scene.store.add_event("drive", "motion", created_at=datetime.fromtimestamp(BASE, timezone.utc).isoformat(),
                                  objects_json=json.dumps([{"status": "scene_observations",
                                                            "observations": [look(0, 600, "S")]}]))
    right = scene.store.scene_incident(event_id=event["id"])
    origin = right["scene_objects"][0]["id"]
    assert scene.store.set_object_class_ignored("delivery_vehicle", origin, True)
    merged = scene.store.correct_scene_incident(left["id"], left["revision"], {
        "operation": "merge", "incident_ids": [right["id"]], "expected_revisions": {right["id"]: right["revision"]}})
    combined = scene.store.correct_scene_incident(left["id"], merged["revision"], {
        "operation": "associate", "object_ids": [left["scene_objects"][0]["id"], origin]})
    scene.store.correct_scene_incident(left["id"], combined["revision"], {
        "operation": "split", "episode_ids": [right["episodes"][0]["id"]]})
    moved = scene.store.scene_incident(event_id=event["id"])["scene_objects"][0]["id"]
    assert moved != origin
    with scene.store._connect() as conn:
        assert [row[0] for row in conn.execute("select object_id from object_classifier_ignored")] == [moved]
    assert scene.store.set_object_class_ignored("delivery_vehicle", moved, False)
    with scene.store._connect() as conn:
        assert not conn.execute("select * from object_classifier_ignore_origins").fetchall()


@pytest.mark.parametrize("tag_live", [True, False])
def test_a_tag_clears_the_other_objects_ignore_in_either_direction(scene, tag_live):
    recorded = track("R", PASSING)
    scene.add([look(0, 100)], recorded[:2])
    incident = scene.incident
    live, main = sorted(incident["scene_objects"], key=lambda item: len(item["observations"]))
    tagged, ignored = (live, main) if tag_live else (main, live)
    assert scene.store.set_object_class_ignored("delivery_vehicle", ignored["id"], True)
    samples = [{"observation_id": tagged["observations"][0]["id"], "camera_id": "yard",
                "captured_epoch": BASE, "embedding_blob": b"example"}]
    assert scene.store.tag_scene_object_class(
        incident["id"], incident["revision"], tagged["id"], "delivery_vehicle", "ups", samples, SIGLIP2_GENERATION,
    )[0] == "ok"
    scene.add(recorded[2:])
    merged = scene.incident
    (subject,) = merged["scene_objects"]
    assert scene.store.object_class_tag("delivery_vehicle", subject["id"]) == "ups"
    assert scene.store.tag_scene_object_class(
        merged["id"], merged["revision"], subject["id"], "delivery_vehicle", None, [], SIGLIP2_GENERATION,
    )[0] == "ok"
    assert scene.store.object_class_ignored_visits() == {}


def test_join_skips_unrelated_classifier_history(scene):
    scene.add([look(0, 100)], track("R", PASSING)[:2])
    first, second = [obj["id"] for obj in scene.incident["scene_objects"]]
    with scene.store._connect() as conn:
        classifier = conn.execute("select id from object_classifiers where key='delivery_vehicle'").fetchone()[0]
        conn.executemany("insert into object_classifier_ignored values(?, ?, 'now')",
                         ((classifier, f"other-{i}") for i in range(5000)))
        conn.execute("insert into object_classifier_ignored values(?, ?, 'now')", (classifier, first))
        conn.execute("insert into object_classifier_samples(classifier_id, class_key, observation_id, camera_id, "
                     "captured_epoch, model_fingerprint, preprocessing_fingerprint, embedding_blob, created_at) "
                     "select classifier_id, 'ups', object_id, 'yard', 1, '', '', x'01', created_at from object_classifier_ignored")
        # Neither a scan of all ignores nor a scan of every tag for this classifier.
        steps = []
        conn.set_progress_handler(lambda: steps.append(1), 100)
        assert EventStore._scene_join_subjects(conn, first, second)
        conn.set_progress_handler(None, 0)
        assert len(steps) < 50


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


@pytest.mark.parametrize("order", ["LRS", "RLS", "RSL"])
def test_a_live_look_does_not_tie_two_tracks_together(scene, order):
    # The next car comes to where the live look was, not to where the first
    # track ended.
    batches = {"L": [look(.2, 117)], "R": track("R", {-1: 0, -.5: 50, 0: 100}), "S": track("S", {.7: 134, 1.2: 150})}
    scene.add(*(batches[name] for name in order))
    assert sorted(scene.objects()) == [["R", "R", "R", "live"], ["S", "S"]]


def test_two_parked_cars_that_overlap_do_not_multiply(scene):
    # Each covers over half of the other, so every live look fits both.
    scene.add([look(0, 100), look(0, 130)])
    for index in range(8):
        now = index * 20
        cars = [look(now, 100), look(now, 130)] if index else []
        seen = [now - .5, now + .02, now + .5]
        scene.store.record_scene_observations(scene.event, cars, activity=False)
        scene.store.record_scene_observations(
            scene.event, track(f"A{index}", dict.fromkeys(seen, 100)) + track(f"B{index}", dict.fromkeys(seen, 130)), activity=False)
    assert len(scene.objects()) == 2


# A live frame may be checked twice, which stores what it shows twice.
TWICE = {"both checks, recording": "LMR", "recording, both checks": "RLM", "recording between": "LRM", "one batch": ["LMR"],
         "checks in one batch": ["LM", "R"], "after the recording": ["R", "LM"], "with the recording": ["L", "MR"]}


@pytest.mark.parametrize("order", TWICE.values(), ids=TWICE)
def test_a_live_frame_that_was_checked_twice_is_linked(scene, order):
    parts = {"L": [look(0, 100)], "M": [again(look(0, 100))], "R": track("R", PASSING)}
    scene.add(*(sum((parts[name] for name in batch), []) for batch in order))
    assert [sorted(seen) for seen in scene.objects()] == [["R"] * 5 + ["live"] * 2]


@pytest.mark.parametrize("order", TWICE.values(), ids=TWICE)
def test_two_people_who_overlap_and_were_checked_twice_stay_two(scene, order):
    people = [look(0, 100), look(0, 138)]
    parts = {"L": people, "M": [again(person) for person in people],
             "R": track("R", {-.5: 98, .09: 101, .5: 100}) + track("S", {-.5: 140, .09: 139, .5: 138})}
    scene.add(*(sum((parts[name] for name in batch), []) for batch in order))
    assert sorted(sorted(seen) for seen in scene.objects()) == [["R"] * 3 + ["live"] * 2, ["S"] * 3 + ["live"] * 2]


@pytest.mark.parametrize("order", list(permutations("LMR")), ids="-".join)
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("decision", ["tag", "ignore"])
def test_competing_tracks_cannot_take_a_live_answer(scene, order, reverse, decision):
    live = look(0, 120)
    records = [track(key, {-.5: x, .09: x, .5: x}) for key, x in (("R", 100), ("S", 140))]
    parts = {"L": [live], "M": [again(live)], "R": sum(records[::-1] if reverse else records, [])}
    original = None
    for name in order:
        scene.add(parts[name])
        if name != "R" and original is None:
            incident = scene.incident
            subject, sighting = next((obj, obs) for obj in incident["scene_objects"] for obs in obj["observations"]
                                     if obs["frame_source"].startswith("live"))
            original = subject["id"]
            if decision == "ignore":
                assert scene.store.set_object_class_ignored("delivery_vehicle", original, True)
            else:
                sample = {"observation_id": sighting["id"], "camera_id": "yard",
                          "captured_epoch": BASE, "embedding_blob": b"example"}
                assert scene.store.tag_scene_object_class(
                    incident["id"], incident["revision"], original, "delivery_vehicle", "ups", [sample], SIGLIP2_GENERATION,
                )[0] == "ok"
    before = scene.incident
    assert scene.objects() == [["R"] * 3, ["S"] * 3, ["live"] * 2]
    scene.add(*(parts[name] for name in order))
    assert scene.incident["scene_objects"] == before["scene_objects"]
    with scene.store._connect() as conn:
        ignored = {row[0] for row in conn.execute("select object_id from object_classifier_ignored")}
    assert ignored == ({original} if decision == "ignore" else set())
    for obj in before["scene_objects"]:
        assert (obj["id"] == original) == all(o["frame_source"].startswith("live") for o in obj["observations"])
        assert scene.store.object_class_tag("delivery_vehicle", obj["id"]) == (
            "ups" if decision == "tag" and obj["id"] == original else None)


@pytest.mark.parametrize("live_first", [False, True])
@pytest.mark.parametrize("offset", [.09, .5])
@pytest.mark.parametrize("second_x", [140, 145])
def test_nearby_fallback_requires_a_unique_match_in_both_frames(scene, live_first, offset, second_x):
    # At 145 only one live box exceeds 0.65, but the other still covers 0.60.
    live = [look(0, 100, frame_geometry_trusted=False), look(0, second_x, frame_geometry_trusted=False)]
    recorded = track("R", {offset: 120})
    scene.add(*((live, recorded) if live_first else (recorded, live)))
    assert scene.objects() == [["R"], ["live"], ["live"]]


@pytest.mark.parametrize("live_first", [False, True])
def test_unique_track_ends_do_not_override_a_tie_at_the_live_frame(scene, live_first):
    live = [look(0, 120)]
    recorded = track("R", {-.5: 120, .09: 100, .5: 120}) + track("S", {-.5: 350, .09: 140, .5: 350})
    scene.add(*((live, recorded) if live_first else (recorded, live)))
    assert scene.objects() == [["R"] * 3, ["S"] * 3, ["live"]]


def centered(at, side, key="", *, x=500, **kwargs):
    return look(at, 0, key, box={"x1": x - side / 2, "x2": x + side / 2,
                                "y1": 250 - side / 2, "y2": 250 + side / 2}, **kwargs)


@pytest.mark.parametrize("order", [*permutations("LMR"), "LR", "RL"], ids="-".join)
@pytest.mark.parametrize("side,span,label", [(60, .16, "car"), (70, .5, "person")])
def test_partial_recorded_box_is_supported_by_both_neighbors(scene, order, side, span, label):
    live = centered(0, 100, label=label)
    recorded = [centered(.01617 + dt, 100 if dt else side, "R", label=label) for dt in (-span, 0, span)]
    parts = {"L": [live], "M": [again(live)], "R": recorded}
    scene.add(*(parts[name] for name in order))
    assert [sorted(seen) for seen in scene.objects()] == [["R"] * 3 + ["live"] * (len(order) - 1)]


@pytest.mark.parametrize("order", ["LR", "RL", ["LR"], ["RL"]], ids=["live", "recorded", "together", "reversed"])
@pytest.mark.parametrize("reverse", [False, True])
def test_two_live_subjects_cannot_share_one_partial_track(scene, order, reverse):
    # Both fit the surrounding recorded boxes equally well. Neither has a
    # high raw overlap with the small middle box, including as a rival.
    live = [centered(0, 100, x=x) for x in (492, 508)]
    recorded = [centered(.02 + dt, 100 if dt else 60, "R") for dt in (-.5, 0, .5)]
    parts = {"L": live[::-1] if reverse else live, "R": recorded}
    batches = [sum((parts[name] for name in batch), []) for batch in order]
    scene.add(*batches)
    assert scene.objects() == [["R"] * 3, ["live"], ["live"]]
    before = scene.incident["scene_objects"]
    scene.add(*batches)
    assert scene.incident["scene_objects"] == before


@pytest.mark.parametrize("offset", [0, .01617])
def test_late_support_for_a_partial_box_can_resolve_two_existing_objects(scene, offset):
    live = centered(0, 100)
    recorded = [centered(offset + dt, 100 if dt else 60, "R") for dt in (-.5, 0, .5)]
    scene.add([live], recorded[:2])
    assert len(scene.objects()) == 2
    scene.add(recorded[2:])
    assert [sorted(seen) for seen in scene.objects()] == [["R"] * 3 + ["live"]]


@pytest.mark.parametrize("live_first", [True, False])
@pytest.mark.parametrize("side", [60, 80])
@pytest.mark.parametrize("both_live", [True, False])
def test_independent_nested_tracks_are_kept_distinct(scene, live_first, side, both_live):
    live = [centered(0, 100)] + ([centered(0, side)] if both_live else [])
    recorded = [centered(.01617 + dt, size, key) for key, size in (("A", 100), ("B", side)) for dt in (-.5, 0, .5)]
    scene.add(*((live, recorded) if live_first else (recorded, live)))
    assert len(scene.objects()) == 2
    for subject in scene.incident["scene_objects"]:
        assert len({obs["box"]["x2"] - obs["box"]["x1"] for obs in subject["observations"]}) == 1


@pytest.mark.parametrize("problem", ["shifted", "inexact", "unpaired", "other_track", "moved"])
def test_partial_look_needs_independent_support_on_the_same_track(scene, problem):
    first = centered(-.48, 100, "R")
    partial = centered(.02, 60, "R", x=547 if problem == "shifted" else 500,
                       frame_timestamp_exact=problem != "inexact")
    last = centered(.52, 100, "S" if problem == "other_track" else "R", x=700 if problem == "moved" else 500)
    scene.add([centered(0, 100)], [first, partial] + ([] if problem == "unpaired" else [last]))
    assert not any("R" in seen and "live" in seen for seen in scene.objects())


@pytest.mark.parametrize("order", list(permutations("LMR")), ids="-".join)
def test_second_look_at_edge_of_link_window_is_independent_of_arrival(scene, order):
    parts = {
        "L": [look(0, 100, frame_geometry_trusted=False)],
        "M": [again(look(.0005, 100))],
        "R": track("R", {-1: 0, -.5: 50, .25025: 102, .5: 150, 1: 200}),
    }
    scene.add(*(parts[name] for name in order))
    assert [sorted(seen) for seen in scene.objects()] == [["R"] * 5 + ["live"] * 2]


@pytest.mark.parametrize("order", [["LMR"], ["MLR"], ["R", "LM"], ["L", "MR"], ["M", "LR"], *permutations("LMR")], ids="-".join)
def test_one_check_that_trusts_the_live_picture_is_enough(scene, order):
    parts = {"L": [look(0, 100, frame_geometry_trusted=False)], "M": [again(look(0, 100))], "R": track("R", PASSING)}
    scene.add(*(sum((parts[name] for name in batch), []) for batch in order))
    assert [sorted(seen) for seen in scene.objects()] == [["R"] * 5 + ["live"] * 2]


@pytest.mark.parametrize("together", [True, False])
def test_a_live_frame_that_was_checked_twice_shows_each_thing_once(scene, together):
    first = [look(0, 100), look(0, 105)]  # 90 % overlap: not the same box
    second = [again(live) for live in first]
    scene.add(*([first + second] if together else [first, second]))
    assert scene.objects() == [["live", "live"], ["live", "live"]]


def test_the_second_check_of_a_frame_follows_the_first(scene):
    # The object was elsewhere at another moment, so the recorded one is not it.
    scene.add([look(0, 100), look(1, 110)], [again(look(1, 110))] + track("R", {.02: 300, 1.02: 110}))
    assert sorted(scene.objects()) == [["R", "R"], ["live", "live", "live"]]


def test_the_second_check_of_a_frame_does_not_join_a_corrected_object(scene):
    scene.add([look(0, 100)])
    incident = scene.incident
    corrected = incident["scene_objects"][0]["id"]
    scene.store.correct_scene_incident(incident["id"], incident["revision"], {
        "operation": "label", "object_id": corrected, "label": "van"})
    scene.add([again(look(0, 100))] + track("R", PASSING))
    assert [len(subject["observations"]) for subject in scene.incident["scene_objects"] if subject["id"] == corrected] == [1]


@pytest.mark.parametrize("live_first", [True, False])
def test_a_parked_car_whose_track_breaks_within_one_batch_is_one_object(scene, live_first):
    live = [look(0, 100)], [look(2, 100)]
    recorded = track("R", {.05: 100, .5: 100}) + track("S", {1.5: 101, 2.05: 101})
    scene.add(*((*live, recorded) if live_first else (recorded, *live)))
    assert len(scene.objects()) == 1


@pytest.mark.parametrize("live_first", [True, False])
def test_a_track_that_only_comes_to_the_place_later_is_not_linked(scene, live_first):
    live, recorded = [look(0, 100)], track("R", {.02: 300, 1: 100})
    scene.add(*((live, recorded) if live_first else (recorded, live)))
    assert sorted(scene.objects()) == [["R", "R"], ["live"]]


@pytest.mark.parametrize("together", [True, False])
def test_a_live_look_does_not_follow_another_into_a_track_that_was_elsewhere(scene, together):
    # The second look is near the first, but the first one's car had left by then.
    first, second, recorded = look(0, 100), look(1, 110), track("R", {.02: 100, 1.02: 300})
    scene.add(*([[first, second] + recorded] if together else [[first], [second] + recorded]))
    assert scene.objects() == [["live"], ["live", "R", "R"]]


@pytest.mark.parametrize("live_first", [True, False])
@pytest.mark.parametrize("geometry", [{"frame_geometry_trusted": False}, {"frame_geometry_trusted": None}])
def test_nearby_looks_still_match_while_the_live_picture_is_not_trusted(scene, geometry, live_first):
    live, recorded = [look(0, 100, **geometry)], track("R", {-.5: 100, .02: 100, .5: 100})
    scene.add(*((live, recorded) if live_first else (recorded, live)))
    assert scene.objects() == [["R", "live", "R", "R"]]


def test_live_looks_still_match_each_other_while_one_waits_for_its_track(scene):
    first, second, recorded = look(0, 100), look(1, 112), track("R", {.02: 100, 1.02: 88})
    scene.add([first], [second] + recorded)
    assert scene.objects() == [["live", "R", "live", "R"]]


def test_a_live_look_follows_the_track_it_waits_for_into_an_older_object(scene):
    # Z continues where P ended. The live look was stored before both.
    scene.add([look(0, 100)], track("P", {-1: 0, -.6: 60}), track("Z", {-.4: 60, .02: 102, .5: 150}))
    assert scene.objects() == [["P", "P", "Z", "live", "Z", "Z"]]


@pytest.mark.parametrize("live_first", [True, False])
def test_a_live_look_follows_an_object_that_is_joined_halfway_through_its_batch(scene, live_first):
    # The second event saw the same frame, so its object B turns out to be A.
    scene.add(track("A", {0: 100}))
    first = scene.event
    scene.event = scene.event_with(track("B", {2: 300}))
    scene.event = first
    live, shared = [look(.01, 100)], track("A", {2: 300})
    scene.add(live + shared if live_first else shared + live)
    assert scene.objects() == [["A", "live", "B"]]


def test_another_camera_is_left_alone(scene):
    scene.add([look(0, 100)])
    live = {item["id"] for item in scene.incident["scene_objects"]}
    other = scene.store.add_event("drive", "motion", created_at=datetime.fromtimestamp(BASE, timezone.utc).isoformat(), objects_json=json.dumps(
        [{"status": "scene_observations", "observations": track("R", PASSING)}]))["id"]
    (subject,) = scene.store.scene_incident(event_id=other)["scene_objects"]
    assert len(subject["observations"]) == 5 and subject["id"] not in live


def test_a_long_live_object_costs_no_more_per_look(scene):
    """The lookup reads each object's looks once, not once for each of them."""
    steps = {}
    for looks in (100, 400):
        scene.event = scene.event_with([look(100 + index * .5, 100, label=f"thing {looks}") for index in range(looks)])
        with scene.store._connect() as conn:
            count = [0]
            conn.set_progress_handler(lambda: count.__setitem__(0, count[0] + 1), 100)
            known = _ProjectedObservations(conn, scene.episode, [])
            recorded = [(0, item, item["captured_at_epoch"], "R", f"new-{index}") for index, item in enumerate(track("R", {120: 100, 120.5: 100}))]
            count[0] = 0
            EventStore._scene_live_links(conn, scene.episode, recorded, known)
            conn.set_progress_handler(None, 0)
        steps[looks] = count[0]
    assert steps[400] < steps[100] * 8


def test_unrelated_live_instants_do_not_compare_every_pair(scene, monkeypatch):
    from survng.app.event_store import scenes

    scene.add([look(0, 100)])
    calls = 0

    def compare(*args):
        nonlocal calls
        calls += 1
        return same_live_look(*args)

    monkeypatch.setattr(scenes, "same_live_look", compare)
    batch = [(i, look(i / 2, 100), BASE + i / 2, "", f"hit-{i}") for i in range(1, 501)]
    with scene.store._connect() as conn:
        known = _ProjectedObservations(conn, scene.episode, batch)
        EventStore._scene_live_links(conn, scene.episode, batch, known)
    assert calls < len(batch)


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
    return judged(*looks, movable=movable)[0]


def judged(*looks, movable=("L",)):
    return live_links([Look(object_id, payload["captured_at_epoch"], payload) for object_id, payload in looks], set(movable), _overlap)


def test_matching_and_rival_checks_only_compare_local_frames():
    class Instant(float):
        comparisons = 0

        def __sub__(self, other):
            Instant.comparisons += 1
            return float(self) - other

    count = 500
    looks = [Look(key, Instant(i), look(i, 100, track_key)) for i in range(count)
             for key, track_key in [("L", ""), ("R", "r")]]
    # The rival is seen on alternating frames, far away from this car.
    looks.extend(Look("M", Instant(i), look(i, 400)) for i in range(0, count, 2))
    assert live_links(looks, {"L"}, _overlap) == ({"L": "R"}, set())
    assert Instant.comparisons < count * 10


def test_equidistant_frames_keep_input_priority_even_when_received_out_of_order():
    live = ("L", look(0, 100))
    late, early = ("R", look(.25, 100, "r")), ("R", look(-.25, 350, "r"))
    assert links(live, late, early) == {"L": "R"}
    assert links(live, early, late) == {}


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


def test_what_was_judged_is_told_from_what_was_not():
    # Seen elsewhere at one moment is enough.
    assert judged(("L", look(0, 100)), ("R", look(.02, 300, "r"))) == ({}, {("L", "R")})
    assert judged(("L", look(0, 100)), ("L", look(3, 100)), ("R", look(.02, 100, "r")), ("R", look(3.02, 300, "r"))) == ({}, {("L", "R")})
    both = ("R", look(.02, 100, "r")), ("S", look(.1, 115, "s"))
    assert judged(("L", look(0, 100)), both[0], ("S", look(.02, 300, "s"))) == ({"L": "R"}, {("L", "S")})
    # Two that fit, a poor overlap, another moment, or a live picture that is not trusted say nothing.
    assert judged(("L", look(0, 100)), *both) == ({}, set())
    assert judged(("L", look(0, 125)), both[0]) == ({}, set())
    assert judged(("L", look(0, 100)), ("R", look(.26, 300, "r"))) == ({}, set())
    assert judged(("L", look(0, 100, frame_geometry_trusted=False)), ("R", look(.02, 300, "r"))) == ({}, set())


def test_label_overlap_and_picture_must_agree():
    recorded = ("R", look(.02, 100, "r"))
    assert links(("L", look(0, 100, label="truck")), recorded) == {}
    assert links(("L", look(0, 125)), recorded) == {}  # 60 % overlap
    assert links(("L", look(0, 100, frame_geometry_trusted=False)), recorded) == {}
    assert links(("L", look(0, 100)), recorded, movable=()) == {}


def test_two_checks_of_one_live_frame_are_told_by_time_label_and_place():
    def same(one, other):
        return same_live_look(*(Look(payload["box"], payload["captured_at_epoch"], payload) for payload in (one, other)), _overlap)

    live = look(0, 100)
    assert same(live, again(live)) and same(again(live), live)
    assert same(live, again(look(0, 101)))  # 98 % overlap
    assert not same(live, again(look(.002, 100)))
    assert not same(live, again(live, label="truck"))
    assert not same(live, again(look(0, 103)))  # 94 % overlap
    assert not same(live, look(0, 100, "r")) and not same(look(0, 100, "r"), live)
