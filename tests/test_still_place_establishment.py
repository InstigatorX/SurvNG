"""A parked vehicle that light or snow breaks into odd boxes does not establish activity.

Built from front-door on 2026-12-01: the porch lights went off at 04:00:55Z
and split the parked car's track, and snow at 09:47-09:48Z shortened its box
and made its frame-to-frame change read as arrival and movement. Each of
these established an incident on the parked car alone.
"""
from survng.app.scene_activity import evaluate_scene_activity
from survng.app.scene_zone_admission import evaluate_scene_establishment
from tests.test_scene_zone_admission import policy, zone

WIDTH, HEIGHT = 2560, 1920
CAR = {"x1": 905.3, "y1": 1310.7, "x2": 1262.7, "y2": 1444.0}
# The track split by the light change, with one jumping end frame.
SPLIT = {"x1": 906.7, "y1": 1308.0, "x2": 1254.7, "y2": 1445.3}
# Snow at the lens cut the box short; the memory no longer matched it.
SNOW_CROP = {"x1": 906.7, "y1": 1318.7, "x2": 1153.3, "y2": 1438.7}
# A smaller car parked in the bay after the remembered one left.
SMALLER_CAR = {"x1": 1000.0, "y1": 1380.0, "x2": 1150.0, "y2": 1444.0}

STILL = {"credible_movement": False, "zone_entry": False, "scene_context_memory_sightings": 15,
         "reasons": ["repeated_stable_scene_context"]}
DEPARTURE_GUARD = {"credible_movement": False, "zone_entry": False, "scene_context_memory_sightings": 16,
                   "reasons": ["insufficient_causal_evidence"], "scene_context_jitter_raw_displacement_ratio": 0.0081,
                   "scene_context_jitter_isolated_points_rejected": 1}
UNMATCHED = {"credible_movement": False, "zone_entry": False, "scene_context_memory_sightings": 0,
             "reasons": ["insufficient_causal_evidence"]}
MOVING = {"credible_movement": True, "zone_entry": False, "scene_context_memory_sightings": 16,
          "reasons": ["credible_temporal_movement"]}


def front_door_policy(**values):
    payload = policy(zone("NoMotion", "ignore", 0.0, 0.3), zone("Entry", "incident", 0.3, 1.0))
    payload.update(stationary_subject_presence="ignore", object_activity_attribution="enforce",
                   stationary_person_suppression="exempt")
    payload.update(values)
    return payload


def car(index, box, role, evidence, *, label="car"):
    return {"id": f"observation-{index}", "label": label, "confidence": 0.8, "box": dict(box),
            "detection_frame_width": WIDTH, "detection_frame_height": HEIGHT,
            "incident_eligible": True, "temporal_consensus": True, "captured_at_epoch": 1000 + index,
            "activity_role": role, "activity_evidence": dict(evidence)}


def frames(*entries, witness_at, kind, displacement=0.0, witness_ids=None):
    """Samples one second apart; the witness is on the frame at ``witness_at``."""
    samples = []
    for index, observations in entries:
        samples.append({"id": f"sample-{index}", "camera_id": "front-door", "captured_epoch": 1000 + index,
                        "status": "complete", "observations": observations,
                        "metadata": {"frame_width": WIDTH, "frame_height": HEIGHT, "activity_witnesses": [],
                                     "frame_monochrome": True, "confirmation_complete": True}})
    target = next(s for s in samples if s["captured_epoch"] == 1000 + witness_at)
    previous = max((s for s in samples if s["captured_epoch"] < target["captured_epoch"]),
                   key=lambda s: s["captured_epoch"])
    target["metadata"]["activity_witnesses"] = [{
        "kind": kind, "validated": True, "camera_stable": True,
        "from_sample_id": previous["id"], "to_sample_id": target["id"],
        "local_change_fraction": 0.42, "background_change_fraction": 0.03,
        "normalized_displacement": displacement,
        "observation_ids": witness_ids or [target["observations"][0]["id"]],
    }]
    return samples


def generic_camera_notice():
    return {"source": "camera", "epoch": 1003.0, "features": {},
            "camera_admission": {"version": 1, "trigger_class": "generic_camera", "motion_validated": False}}


def test_a_light_change_that_splits_the_parked_car_s_track_does_not_establish():
    samples = frames(
        (0, [car(0, CAR, "scene_context", STILL)]),
        (2, [car(2, SPLIT, "indeterminate", DEPARTURE_GUARD)]),
        (3, [car(3, SPLIT, "indeterminate", DEPARTURE_GUARD)]),
        (7, [car(7, CAR, "scene_context", STILL)]),
        witness_at=3, kind="localized_motion", displacement=0.0076,
    )
    for notice in (None, generic_camera_notice()):
        decision = evaluate_scene_establishment(samples, policy=front_door_policy(), notice=notice)
        assert decision["status"] != "supported", notice
        assert decision["diagnostics"]["still_place_observation_ids"] == ["observation-2", "observation-3"]
    # Stored observations keep the role they were stamped with.
    assert samples[2]["observations"][0]["activity_role"] == "indeterminate"


def test_a_snow_shortened_box_of_the_parked_car_does_not_establish():
    samples = frames(
        (0, [car(0, CAR, "scene_context", STILL)]),
        (4, [car(4, SNOW_CROP, "indeterminate", UNMATCHED)]),
        (9, [car(9, CAR, "scene_context", STILL)]),
        witness_at=4, kind="localized_movement", displacement=0.021,
    )
    decision = evaluate_scene_establishment(samples, policy=front_door_policy())
    assert decision["status"] != "supported"
    assert decision["diagnostics"]["still_place_observation_ids"] == ["observation-4"]


def test_snow_that_reads_as_arrival_or_movement_on_the_known_car_is_not_activity():
    for kind, displacement in (("localized_arrival", 0.0), ("localized_movement", 0.0119)):
        samples = frames(
            (0, [car(0, SNOW_CROP, "indeterminate", UNMATCHED)]),
            (2, [car(2, CAR, "scene_context", STILL)]),
            witness_at=2, kind=kind, displacement=displacement,
        )
        assert evaluate_scene_activity(samples, ignore_stationary_scene_context=True)["status"] == "unsupported", kind
        assert evaluate_scene_activity(samples)["status"] == "supported", kind


def test_a_car_that_leaves_after_a_jumping_end_frame_still_establishes():
    # No later frame shows it still at its place: the departure guard stands.
    samples = frames(
        (0, [car(0, CAR, "scene_context", STILL)]),
        (2, [car(2, SPLIT, "indeterminate", DEPARTURE_GUARD)]),
        (3, [car(3, SPLIT, "indeterminate", DEPARTURE_GUARD)]),
        witness_at=3, kind="localized_motion", displacement=0.0076,
    )
    decision = evaluate_scene_establishment(samples, policy=front_door_policy(), notice=generic_camera_notice())
    assert decision["status"] == "supported"
    assert "still_place_observation_ids" not in decision["diagnostics"]


def test_a_car_moving_on_its_own_at_the_place_still_establishes():
    samples = frames(
        (0, [car(0, CAR, "scene_context", STILL)]),
        (3, [car(3, SPLIT, "active", MOVING)]),
        (7, [car(7, CAR, "scene_context", STILL)]),
        witness_at=3, kind="localized_movement", displacement=0.02,
    )
    assert evaluate_scene_establishment(samples, policy=front_door_policy())["status"] == "supported"
    undecided = frames(
        (0, [car(0, CAR, "scene_context", STILL)]),
        (3, [car(3, SPLIT, "indeterminate", MOVING)]),
        (7, [car(7, CAR, "scene_context", STILL)]),
        witness_at=3, kind="localized_movement", displacement=0.02,
    )
    assert evaluate_scene_establishment(undecided, policy=front_door_policy())["status"] == "supported"


def test_a_smaller_car_that_replaced_the_remembered_one_still_establishes():
    # It lies inside the old car's box but is too small a part of it, and no
    # later frame shows the remembered car still there.
    samples = frames(
        (0, [car(0, CAR, "scene_context", STILL)]),
        (3, [car(3, SMALLER_CAR, "indeterminate", UNMATCHED)]),
        (7, [car(7, SMALLER_CAR, "indeterminate", UNMATCHED)]),
        witness_at=3, kind="localized_arrival",
    )
    assert evaluate_scene_establishment(samples, policy=front_door_policy())["status"] == "supported"
    # Even with the remembered car seen whole again later, a box that small
    # is not a part of it.
    samples[-1]["observations"].append(car(8, CAR, "scene_context", STILL))
    assert evaluate_scene_establishment(samples, policy=front_door_policy())["status"] == "supported"


def test_a_person_at_a_parked_car_and_an_exempt_still_person_are_not_taken_as_the_car():
    person = {"x1": 950.0, "y1": 1100.0, "x2": 1050.0, "y2": 1440.0}
    samples = frames(
        (0, [car(0, CAR, "scene_context", STILL)]),
        (3, [car(3, person, "indeterminate", UNMATCHED, label="person")]),
        (7, [car(7, CAR, "scene_context", STILL)]),
        witness_at=3, kind="localized_arrival",
    )
    assert evaluate_scene_establishment(samples, policy=front_door_policy())["status"] == "supported"
    seated = frames(
        (0, [car(0, person, "scene_context", STILL, label="person")]),
        (3, [car(3, person, "indeterminate", UNMATCHED, label="person")]),
        (7, [car(7, person, "scene_context", STILL, label="person")]),
        witness_at=3, kind="localized_motion", displacement=0.002,
    )
    assert evaluate_scene_establishment(seated, policy=front_door_policy())["status"] == "supported"


def test_without_enforced_presence_the_place_changes_nothing():
    samples = frames(
        (0, [car(0, CAR, "scene_context", STILL)]),
        (4, [car(4, SNOW_CROP, "indeterminate", UNMATCHED)]),
        (9, [car(9, CAR, "scene_context", STILL)]),
        witness_at=4, kind="localized_movement", displacement=0.021,
    )
    for values in ({"stationary_subject_presence": "activity"}, {"object_activity_attribution": "off"}):
        decision = evaluate_scene_establishment(samples, policy=front_door_policy(**values))
        assert decision["status"] == "supported", values
        assert "still_place_observation_ids" not in decision["diagnostics"], values


# Independent review: a second vehicle at the parked car's place.
def _scaled(box, factor, *, dy=0.0):
    cx, cy = (box["x1"] + box["x2"]) / 2, (box["y1"] + box["y2"]) / 2 + dy
    w, h = (box["x2"] - box["x1"]) * factor, (box["y2"] - box["y1"]) * factor
    return {"x1": cx - w / 2, "y1": cy - h / 2, "x2": cx + w / 2, "y2": cy + h / 2}


def second(index, box, *, label="car", **evidence):
    item = car(index, box, "indeterminate", {**UNMATCHED, **evidence}, label=label)
    item["id"] = f"second-{index}"
    item["scene_track_key"] = "tracking:e:r:99"
    item["temporal_newly_appeared"] = True
    return item


def test_a_second_car_stopping_in_front_of_the_parked_one_still_establishes():
    # Closer to the camera, so its box is larger and reaches outside the place.
    front = _scaled(CAR, 1.15)
    samples = frames(
        (0, [car(0, CAR, "scene_context", STILL)]),
        (3, [second(3, front), car(30, CAR, "scene_context", STILL)]),
        (5, [second(5, front), car(50, CAR, "scene_context", STILL)]),
        (7, [car(7, CAR, "scene_context", STILL), second(70, front)]),
        witness_at=3, kind="localized_arrival", witness_ids=["second-3"],
    )
    for notice in (None, generic_camera_notice()):
        decision = evaluate_scene_establishment(samples, policy=front_door_policy(), notice=notice)
        assert decision["status"] == "supported", notice
        assert "still_place_observation_ids" not in decision["diagnostics"]


def test_a_van_that_stops_in_front_hiding_the_parked_car_and_leaves_still_establishes():
    van = _scaled(CAR, 1.3, dy=20.0)
    samples = frames(
        (0, [car(0, CAR, "scene_context", STILL)]),
        (3, [second(3, van, label="truck")]),
        (5, [second(5, van, label="truck")]),
        (9, [car(9, CAR, "scene_context", STILL)]),
        witness_at=3, kind="localized_arrival", witness_ids=["second-3"],
    )
    assert evaluate_scene_establishment(samples, policy=front_door_policy())["status"] == "supported"


def test_a_track_seen_beside_the_parked_car_is_another_vehicle_in_every_frame():
    # Inside the place in one frame, but beside the parked car (overlapping,
    # not inside it) in another: the same track is a second vehicle.
    inside = {"x1": 950.0, "y1": 1330.0, "x2": 1200.0, "y2": 1440.0}
    beside = {"x1": 1150.0, "y1": 1320.0, "x2": 1450.0, "y2": 1444.0}
    samples = frames(
        (0, [car(0, CAR, "scene_context", STILL)]),
        (3, [second(3, inside)]),
        (5, [second(5, beside), car(50, CAR, "scene_context", STILL)]),
        (9, [car(9, CAR, "scene_context", STILL)]),
        witness_at=3, kind="localized_arrival", witness_ids=["second-3"],
    )
    assert evaluate_scene_establishment(samples, policy=front_door_policy())["status"] == "supported"


def test_a_duplicate_box_nested_in_the_parked_car_in_the_same_frame_is_that_car():
    # 09:48:05Z: the detector boxed the snowed-on car twice in one frame.
    samples = frames(
        (0, [car(0, CAR, "scene_context", STILL)]),
        (4, [car(4, SNOW_CROP, "indeterminate", UNMATCHED), car(40, CAR, "scene_context", STILL)]),
        (9, [car(9, CAR, "scene_context", STILL)]),
        witness_at=4, kind="localized_movement", displacement=0.013,
    )
    decision = evaluate_scene_establishment(samples, policy=front_door_policy())
    assert decision["status"] != "supported"
    assert decision["diagnostics"]["still_place_observation_ids"] == ["observation-4"]


def test_the_light_change_box_that_reaches_past_the_car_is_still_part_of_it():
    # 04:00:57Z: right edge 1280 against the car's 1262; 91.5% inside.
    split = {"x1": 908.0, "y1": 1320.0, "x2": 1280.0, "y2": 1449.3}
    samples = frames(
        (0, [car(0, CAR, "scene_context", STILL)]),
        (2, [car(2, split, "indeterminate", DEPARTURE_GUARD)]),
        (7, [car(7, CAR, "scene_context", STILL)]),
        witness_at=2, kind="localized_motion", displacement=0.0076,
    )
    assert evaluate_scene_establishment(samples, policy=front_door_policy())["status"] != "supported"


def test_a_robust_new_appearance_at_the_place_keeps_its_role():
    samples = frames(
        (0, [car(0, CAR, "scene_context", STILL)]),
        (4, [car(4, SNOW_CROP, "indeterminate", {**UNMATCHED, "robust_new_appearance": True})]),
        (9, [car(9, CAR, "scene_context", STILL)]),
        witness_at=4, kind="localized_arrival",
    )
    assert evaluate_scene_establishment(samples, policy=front_door_policy())["status"] == "supported"


TRUCK = {"x1": 800.0, "y1": 1100.0, "x2": 1400.0, "y2": 1450.0}
CAR_BEFORE_TRUCK = {"x1": 900.0, "y1": 1200.0, "x2": 1350.0, "y2": 1445.0}


def test_a_car_stopping_in_front_of_a_parked_truck_still_establishes():
    # Inside the truck's box and a large part of it, but sharing only its
    # bottom edge: another vehicle, not a part of the truck.
    for with_truck in (True, False):
        def truck(index):
            return car(index, TRUCK, "scene_context", STILL, label="truck")
        samples = frames(
            (0, [truck(0)]),
            (3, [second(3, CAR_BEFORE_TRUCK)] + ([truck(30)] if with_truck else [])),
            (5, [second(5, CAR_BEFORE_TRUCK)] + ([truck(50)] if with_truck else [])),
            (7, [truck(7)]),
            witness_at=3, kind="localized_arrival", witness_ids=["second-3"],
        )
        decision = evaluate_scene_establishment(samples, policy=front_door_policy())
        assert decision["status"] == "supported", with_truck
        assert "still_place_observation_ids" not in decision["diagnostics"]


def test_a_car_that_has_left_its_place_by_the_later_frame_still_establishes():
    # The later scene-context box is not at the place the car held before.
    def shifted(box, fraction):
        dx = (box["x2"] - box["x1"]) * fraction
        return {**box, "x1": box["x1"] + dx, "x2": box["x2"] + dx}
    samples = frames(
        (0, [car(0, CAR, "scene_context", STILL)]),
        (2, [car(2, shifted(CAR, 0.1), "indeterminate", DEPARTURE_GUARD)]),
        (3, [car(3, shifted(CAR, 0.2), "indeterminate", DEPARTURE_GUARD)]),
        (6, [car(6, shifted(CAR, 0.3), "scene_context", STILL)]),
        witness_at=3, kind="localized_movement", displacement=0.02,
    )
    decision = evaluate_scene_establishment(samples, policy=front_door_policy())
    assert decision["status"] == "supported"
    # Nor is a box with no earlier sighting of the subject at its place.
    late = frames(
        (2, [car(2, SNOW_CROP, "indeterminate", UNMATCHED)]),
        (3, [car(3, SNOW_CROP, "indeterminate", UNMATCHED)]),
        (6, [car(6, CAR, "scene_context", STILL)]),
        witness_at=3, kind="localized_movement", displacement=0.02,
    )
    assert evaluate_scene_establishment(late, policy=front_door_policy())["status"] == "supported"


def test_wrapped_observations_are_promoted_without_changing_what_is_stored():
    import copy
    samples = frames(
        (0, [car(0, CAR, "scene_context", STILL)]),
        (4, [car(4, SNOW_CROP, "indeterminate", UNMATCHED)]),
        (9, [car(9, CAR, "scene_context", STILL)]),
        witness_at=4, kind="localized_movement", displacement=0.021,
    )
    for sample in samples:
        sample["observations"] = [{"id": item["id"], "payload": item} for item in sample["observations"]]
    before = copy.deepcopy(samples)
    decision = evaluate_scene_establishment(samples, policy=front_door_policy())
    assert decision["status"] != "supported"
    assert decision["diagnostics"]["still_place_observation_ids"] == ["observation-4"]
    assert samples == before


def test_shadow_mode_records_the_counterfactual_and_keeps_the_incident():
    samples = frames(
        (0, [car(0, CAR, "scene_context", STILL)]),
        (4, [car(4, SNOW_CROP, "indeterminate", UNMATCHED)]),
        (9, [car(9, CAR, "scene_context", STILL)]),
        witness_at=4, kind="localized_movement", displacement=0.021,
    )
    decision = evaluate_scene_establishment(samples, policy=front_door_policy(object_activity_attribution="shadow"))
    assert decision["status"] == "supported"
    assert decision["diagnostics"]["still_place_observation_ids"] == ["observation-4"]
    assert decision["diagnostics"]["stationary_scene_context_counterfactual"] is True
