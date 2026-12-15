"""A parked vehicle that only looks different waits for a clearer look before an incident.

Built from front-door on 2026-12-01: in falling snow, and when the porch
lights switched off, the parked car's box read as undecided activity and
established incidents on the car alone. Frames a second or more later
showed the car still in its place. A decision resting only on undecided
boxes at a remembered parked subject's place is provisional for the
double-check time: a later look at the subject still in its place withdraws
it, a look at it leaving confirms it, and no look confirms it at the
deadline.
"""
from types import SimpleNamespace

from survng.app.scene_context_memory import SceneContextSnapshot, SceneContextSubject
from survng.app.scene_zone_admission import (
    DEFAULT_PARKED_DOUBLE_CHECK_SECONDS,
    PARKED_DOUBLE_CHECK_ANALYSIS_GRACE_SECONDS,
    PARKED_DOUBLE_CHECK_WITHDRAWN,
    effective_parked_double_check_seconds,
    establishment_zone_policy,
    evaluate_scene_establishment,
    policy_parked_double_check_seconds,
    resolve_provisional_support,
)
from tests.test_still_place_establishment import (
    CAR, HEIGHT, MOVING, SNOW_CROP, SPLIT, STILL, UNMATCHED, WIDTH, car, front_door_policy, frames,
)

# The car parked for an hour, seen in three earlier events.
PARKED = SceneContextSubject(
    label="car",
    box=(CAR["x1"] / WIDTH, CAR["y1"] / HEIGHT, CAR["x2"] / WIDTH, CAR["y2"] / HEIGHT),
    last_seen_epoch=990.0,
    first_seen_epoch=1000.0 - 3600.0,
    stable_event_keys=["earlier-1", "earlier-2", "earlier-3"],
)
MEMORY = SceneContextSnapshot([PARKED])
# Shifted along the drive, as when the car pulls away.
LEAVING = {"x1": CAR["x1"] + 140, "y1": CAR["y1"] + 30, "x2": CAR["x2"] + 140, "y2": CAR["y2"] + 30}
PERSON = {"x1": 600.0, "y1": 1000.0, "x2": 760.0, "y2": 1500.0}


def policy(seconds=5, **values):
    return front_door_policy(parked_double_check_seconds=seconds, **values)


def establish(samples, *, seconds=5, memory=MEMORY, **values):
    return evaluate_scene_establishment(
        samples, policy=policy(seconds, **values), scene_context_memory=memory,
        event_key="this-event", observed_at_epoch=1000.0,
    )


def snow_look(*later, kind="localized_movement"):
    """A snow-cut undecided box of the parked car at 1002 s, then ``later`` frames."""
    return frames((0, []), (2, [car(2, SNOW_CROP, "indeterminate", UNMATCHED)]), *later,
                  witness_at=2, kind=kind, displacement=0.021)


def test_a_shaky_look_with_nothing_after_it_waits_for_a_clearer_one():
    decision = establish(snow_look())
    assert decision["status"] == "supported"
    held = decision["provisional"]
    assert held["support_epoch"] == 1002.0
    assert held["hold_seconds"] == 5
    assert held["deadline_epoch"] == 1002.0 + 5 + PARKED_DOUBLE_CHECK_ANALYSIS_GRACE_SECONDS
    assert held["observation_ids"] == ["observation-2"]
    assert "resolution" not in held


def test_a_later_look_at_the_car_still_in_its_place_withdraws_it():
    for role, evidence in (("scene_context", STILL), ("indeterminate", UNMATCHED), ("", UNMATCHED)):
        decision = establish(snow_look((4, [car(4, CAR, role, evidence)])))
        assert decision["status"] == "unsupported", role
        assert decision["reason"] == PARKED_DOUBLE_CHECK_WITHDRAWN
        assert decision["provisional"]["resolution"] == "withdrawn"
        assert decision["supporting_observation_ids"] == []


def test_a_later_look_at_the_car_leaving_confirms_it():
    for box, role, evidence in ((LEAVING, "indeterminate", UNMATCHED), (CAR, "active", MOVING),
                                (SPLIT, "indeterminate", MOVING)):
        decision = establish(snow_look((4, [car(4, box, role, evidence)])))
        assert decision["status"] == "supported", (box, role)
        assert decision["provisional"]["resolution"] == "confirmed"


def test_leaving_wins_over_a_still_look_in_the_same_window():
    decision = establish(snow_look((3, [car(3, CAR, "scene_context", STILL)]),
                                   (5, [car(5, LEAVING, "indeterminate", UNMATCHED)])))
    assert decision["status"] == "supported"
    assert decision["provisional"]["resolution"] == "confirmed"


def test_a_look_after_the_double_check_time_settles_nothing():
    decision = establish(snow_look((8, [car(8, CAR, "scene_context", STILL)])))
    assert decision["status"] == "supported"
    assert "resolution" not in decision["provisional"]
    # A longer double-check reaches it.
    assert establish(snow_look((8, [car(8, CAR, "scene_context", STILL)])), seconds=10)["status"] == "unsupported"


def test_the_hold_runs_from_the_first_shaky_look_and_more_of_them_mean_still():
    samples = frames((0, []), (2, [car(2, SNOW_CROP, "indeterminate", UNMATCHED)]),
                     (3, [car(3, SNOW_CROP, "indeterminate", UNMATCHED)]),
                     witness_at=3, kind="localized_movement", displacement=0.021,
                     witness_ids=["observation-2", "observation-3"])
    samples[1]["metadata"]["activity_witnesses"] = [dict(samples[2]["metadata"]["activity_witnesses"][0],
                                                        from_sample_id="sample-0", to_sample_id="sample-2",
                                                        observation_ids=["observation-2"])]
    decision = establish(samples)
    assert decision["status"] == "unsupported"
    assert decision["provisional"]["support_epoch"] == 1002.0


def test_off_or_an_old_snapshot_never_holds():
    assert "provisional" not in establish(snow_look(), seconds=0)
    old = front_door_policy()
    assert "parked_double_check_seconds" not in old
    decision = evaluate_scene_establishment(snow_look(), policy=old, scene_context_memory=MEMORY,
                                            event_key="this-event", observed_at_epoch=1000.0)
    assert decision["status"] == "supported" and "provisional" not in decision


def test_people_movement_and_arrivals_are_never_held():
    person = frames((0, []), (2, [car(2, PERSON, "indeterminate", UNMATCHED, label="person")]),
                    witness_at=2, kind="localized_movement", displacement=0.05)
    assert "provisional" not in establish(person)
    moving = frames((0, []), (2, [car(2, SPLIT, "active", MOVING)]), witness_at=2, kind="localized_movement", displacement=0.02)
    assert "provisional" not in establish(moving)
    # A car the memory does not know, or knows too briefly, is an arrival.
    assert "provisional" not in establish(snow_look(), memory=SceneContextSnapshot([]))
    brief = SceneContextSnapshot([SceneContextSubject(label="car", box=PARKED.box, last_seen_epoch=990.0,
                                                      first_seen_epoch=900.0, stable_event_keys=["a", "b", "c"])])
    assert "provisional" not in establish(snow_look(), memory=brief)
    assert "provisional" not in establish(snow_look(), memory=None)


def test_a_person_beside_the_shaky_car_keeps_the_incident_immediate():
    samples = frames((0, []), (2, [car(2, SNOW_CROP, "indeterminate", UNMATCHED),
                          car(20, PERSON, "indeterminate", UNMATCHED, label="person")]),
                     witness_at=2, kind="localized_movement", displacement=0.03,
                     witness_ids=["observation-2", "observation-20"])
    decision = establish(samples)
    assert decision["status"] == "supported"
    assert "provisional" not in decision


def test_a_box_beside_the_place_is_not_the_parked_car():
    # Another car stopping in front: larger and reaching outside the place.
    beside = {"x1": CAR["x1"] - 200, "y1": CAR["y1"] - 40, "x2": CAR["x2"] + 120, "y2": CAR["y2"] + 160}
    samples = frames((0, []), (2, [car(2, beside, "indeterminate", UNMATCHED)]), witness_at=2,
                     kind="localized_movement", displacement=0.03)
    assert "provisional" not in establish(samples)


def test_without_enforced_presence_nothing_is_held():
    for values in ({"object_activity_attribution": "shadow"}, {"stationary_subject_presence": "activity"}):
        decision = establish(snow_look((4, [car(4, CAR, "scene_context", STILL)])), **values)
        assert decision["status"] == "supported", values
        assert "provisional" not in decision


def test_resolution_ignores_frames_outside_the_hold_and_other_labels():
    held = {"support_epoch": 1002.0, "hold_seconds": 5, "places": [{"label": "car", "box": list(PARKED.box)}]}
    assert resolve_provisional_support(held, snow_look((1, [car(1, CAR, "scene_context", STILL)]))) is None
    assert resolve_provisional_support(held, snow_look((4, [car(4, CAR, "scene_context", STILL, label="person")]))) is None
    assert resolve_provisional_support(held, snow_look((4, [car(4, CAR, "scene_context", STILL)]))) == "withdraw"
    assert resolve_provisional_support({"support_epoch": "x"}, []) is None


def test_the_setting_resolves_per_camera_and_is_recorded_in_the_snapshot():
    detector = SimpleNamespace(parked_double_check_seconds=10)
    assert effective_parked_double_check_seconds(SimpleNamespace(parked_double_check_seconds="inherit"), detector) == 10
    assert effective_parked_double_check_seconds(SimpleNamespace(parked_double_check_seconds=0), detector) == 0
    assert effective_parked_double_check_seconds(SimpleNamespace(), None) == DEFAULT_PARKED_DOUBLE_CHECK_SECONDS
    assert effective_parked_double_check_seconds(SimpleNamespace(parked_double_check_seconds=7), detector) == 5
    assert effective_parked_double_check_seconds(SimpleNamespace(parked_double_check_seconds="5"), detector) == 5
    assert policy_parked_double_check_seconds({"parked_double_check_seconds": 3}) == 3
    assert policy_parked_double_check_seconds({}) == 0

    from survng.app.config import CameraConfig, DetectorConfig

    camera = CameraConfig(id="front-door", name="Front Door", stream_url="rtsp://camera.invalid/main")
    assert camera.parked_double_check_seconds == "inherit"
    assert DetectorConfig().parked_double_check_seconds == DEFAULT_PARKED_DOUBLE_CHECK_SECONDS
    snapshot = establishment_zone_policy(camera, detector_config=DetectorConfig(parked_double_check_seconds=3))
    assert snapshot["parked_double_check_seconds"] == 3
