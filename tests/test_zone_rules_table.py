"""The zone rules table: what motion and objects make, zone by zone.

Each zone has two switches: whether motion counts (count; detect only, which
is ``motion_incidents`` false; or ignore, which is ``exclude_from_ema``) and
whether objects count (``behavior``: incident counts, ignore does not). An
incident is an object incident when a qualifying object exists, otherwise a
motion incident when validated motion lands where motion counts, otherwise
nothing. Frames are 160x100; ``box(x, y2)`` has its foot at y2/100, and a
motion region is placed by its bottom centre.
"""
import pytest

from survng.app.scene_zone_admission import evaluate_scene_establishment, incident_kind
from tests.test_scene_zone_admission import box, motion_notice, physical, policy, zone


def kind_of(decision):
    """object / motion / doorbell / speech, or None when nothing is made."""
    return decision.get("incident_kind") if decision["status"] == "supported" else None


def bare():
    return [{"id": "bare", "camera_id": "gate", "captured_epoch": 1000, "status": "complete",
             "observations": [], "metadata": {}}]


def moving(label, y2, *, confidence=0.9):
    """One subject moving along the bottom of a zone at foot height y2."""
    return physical([label, label], [box(20, y2), box(40, y2)], confidence=confidence)


def placed(y2):
    """Validated EMA motion whose bottom centre is at height y2."""
    return motion_notice([0.2, y2 - 0.1, 0.4, y2])


def motion_zone(name, behavior, y0, y1, *, ignore_motion, classes=None, detect_only=False):
    item = zone(name, behavior, y0, y1, classes=classes)
    item["exclude_from_ema"] = ignore_motion
    if detect_only:
        item["motion_incidents"] = False
    return item


FULL_FRAME_IGNORE_PETS = policy(
    motion_zone("NoPets", "ignore", 0.5, 1, ignore_motion=False, classes=["cat", "dog"]), require=False,
)
REQUIRED_YARD = policy(
    motion_zone("Yard", "incident", 0.5, 1, ignore_motion=False), require=True,
)
REQUIRED_PEOPLE_GRASS = policy(
    motion_zone("Grass", "incident", 0.5, 1, ignore_motion=False, classes=["person"]), require=True,
)


# Ignore objects: motion counts, the listed (or all) objects do not.

def test_ignore_objects_zone_motion_alone_is_a_motion_incident():
    assert kind_of(evaluate_scene_establishment(bare(), policy=FULL_FRAME_IGNORE_PETS, notice=placed(0.9))) == "motion"


def test_ignore_objects_zone_ignored_object_makes_a_motion_incident():
    decision = evaluate_scene_establishment(moving("cat", 90), policy=FULL_FRAME_IGNORE_PETS, notice=placed(0.9))
    assert kind_of(decision) == "motion"
    assert decision["supporting_observation_ids"] == []


def test_ignore_objects_zone_unlisted_object_is_an_object_incident():
    decision = evaluate_scene_establishment(moving("person", 90), policy=FULL_FRAME_IGNORE_PETS, notice=placed(0.9))
    assert kind_of(decision) == "object"
    assert decision["supporting_observation_ids"]


# Incident zone: motion counts, listed (or all) objects count.

def test_incident_zone_motion_alone_is_a_motion_incident():
    assert kind_of(evaluate_scene_establishment(bare(), policy=REQUIRED_YARD, notice=placed(0.9))) == "motion"


def test_incident_zone_listed_object_is_an_object_incident():
    assert kind_of(evaluate_scene_establishment(moving("person", 90), policy=REQUIRED_PEOPLE_GRASS, notice=placed(0.9))) == "object"


@pytest.mark.parametrize("require", [True, False])
def test_incident_zone_unlisted_object_is_a_motion_incident(require):
    grass = policy(motion_zone("Grass", "incident", 0.5, 1, ignore_motion=False, classes=["person"]), require=require)
    decision = evaluate_scene_establishment(moving("car", 90), policy=grass, notice=placed(0.9))
    assert kind_of(decision) == "motion"
    assert decision["supporting_observation_ids"] == []


def test_incident_zone_motion_counts_whatever_classes_it_lists():
    assert kind_of(evaluate_scene_establishment(bare(), policy=REQUIRED_PEOPLE_GRASS, notice=placed(0.9))) == "motion"


# Ignore motion: motion does not count, objects do.

IGNORE_MOTION_YARD = policy(motion_zone("Flag", "incident", 0.5, 1, ignore_motion=True), require=True)


def test_ignore_motion_zone_motion_alone_makes_nothing():
    assert kind_of(evaluate_scene_establishment(bare(), policy=IGNORE_MOTION_YARD, notice=placed(0.9))) is None


def test_ignore_motion_zone_object_found_by_other_motion_is_an_object_incident():
    assert kind_of(evaluate_scene_establishment(moving("person", 90), policy=IGNORE_MOTION_YARD, notice=placed(0.9))) == "object"


# Detect only: motion there helps find objects but opens no motion incident.

DETECT_ONLY_GRASS = policy(
    motion_zone("Grass", "incident", 0.5, 1, ignore_motion=False, classes=["person"], detect_only=True),
    motion_zone("Road", "incident", 0, 0.5, ignore_motion=False), require=True,
)


def test_detect_only_zone_motion_alone_makes_nothing():
    decision = evaluate_scene_establishment(bare(), policy=DETECT_ONLY_GRASS, notice=placed(0.9))
    assert kind_of(decision) is None
    assert decision["reason"] == "ignored_zone"


def test_detect_only_zone_listed_object_found_by_its_own_motion_is_an_object_incident():
    decision = evaluate_scene_establishment(moving("person", 90), policy=DETECT_ONLY_GRASS, notice=placed(0.9))
    assert kind_of(decision) == "object"
    assert decision["supporting_observation_ids"]


def test_detect_only_zone_unlisted_object_makes_nothing():
    assert kind_of(evaluate_scene_establishment(moving("car", 90), policy=DETECT_ONLY_GRASS, notice=placed(0.9))) is None


def test_motion_beside_a_detect_only_zone_still_counts():
    assert kind_of(evaluate_scene_establishment(bare(), policy=DETECT_ONLY_GRASS, notice=placed(0.4))) == "motion"


def test_overlapping_detect_only_wins_for_motion_only():
    # A "No effect" Detect only patch over a light inside an Incident zone.
    lit = policy(motion_zone("Light", "none", 0.5, 1, ignore_motion=False, detect_only=True),
                 motion_zone("Yard", "incident", 0, 1, ignore_motion=False), require=True)
    assert kind_of(evaluate_scene_establishment(bare(), policy=lit, notice=placed(0.9))) is None
    assert kind_of(evaluate_scene_establishment(moving("person", 90), policy=lit, notice=placed(0.9))) == "object"
    assert kind_of(evaluate_scene_establishment(bare(), policy=lit, notice=placed(0.4))) == "motion"


def test_the_detect_only_switch_is_snapshotted_from_config():
    from survng.app.config import CameraConfig, DetectionZone
    from survng.app.scene_zone_admission import establishment_zone_policy, interpret_motion_region

    square = [{"x": 0, "y": 0}, {"x": 1, "y": 0}, {"x": 1, "y": 1}, {"x": 0, "y": 1}]
    camera = CameraConfig(id="yard", name="Yard", stream_url="rtsp://example.invalid/main",
                          zones=[DetectionZone(name="Grass", points=square, motion_incidents=False)])
    snapshot = establishment_zone_policy(camera)
    assert snapshot["zones"][0]["motion_incidents"] is False
    assert interpret_motion_region([0.2, 0.5, 0.4, 0.9], snapshot)["reason"] == "motion_detect_only_zone"
    # A snapshot taken before the switch existed counts motion as before.
    del snapshot["zones"][0]["motion_incidents"]
    assert interpret_motion_region([0.2, 0.5, 0.4, 0.9], snapshot)["reason"] == "incident_zone"


# Ignore motion & objects: nothing in it counts, except objects it does not list.

def test_ignore_motion_and_objects_zone_makes_nothing():
    no_motion = policy(motion_zone("NoMotion", "ignore", 0.5, 1, ignore_motion=True), require=False)
    assert kind_of(evaluate_scene_establishment(bare(), policy=no_motion, notice=placed(0.9))) is None
    assert kind_of(evaluate_scene_establishment(moving("person", 90), policy=no_motion, notice=placed(0.9))) is None


def test_ignore_motion_and_objects_zone_keeps_objects_it_does_not_list():
    parked = policy(motion_zone("Parked Car", "ignore", 0.5, 1, ignore_motion=True, classes=["car"]), require=False)
    assert kind_of(evaluate_scene_establishment(moving("car", 90), policy=parked, notice=placed(0.9))) is None
    assert kind_of(evaluate_scene_establishment(moving("person", 90), policy=parked, notice=placed(0.9))) == "object"


# Outside every zone.

def test_outside_zones_in_full_frame_mode():
    corner = policy(motion_zone("Corner", "incident", 0, 1, ignore_motion=False), require=False)
    corner["zones"][0]["points"] = [{"x": 0.9, "y": 0}, {"x": 1, "y": 0}, {"x": 1, "y": 1}, {"x": 0.9, "y": 1}]
    assert kind_of(evaluate_scene_establishment(bare(), policy=corner, notice=placed(0.9))) == "motion"
    assert kind_of(evaluate_scene_establishment(moving("car", 90), policy=corner, notice=placed(0.9))) == "object"


def test_outside_zones_when_an_incident_zone_is_required_makes_nothing():
    top = policy(motion_zone("Top", "incident", 0, 0.3, ignore_motion=False), require=True)
    assert kind_of(evaluate_scene_establishment(bare(), policy=top, notice=placed(0.9))) is None
    assert kind_of(evaluate_scene_establishment(moving("car", 90), policy=top, notice=placed(0.9))) is None


def test_a_camera_without_zones_is_one_full_frame_area():
    assert kind_of(evaluate_scene_establishment(bare(), policy=policy(require=True), notice=placed(0.9))) == "motion"
    assert kind_of(evaluate_scene_establishment(moving("car", 90), policy=policy(require=True))) == "object"


# Overlaps, mixtures, thresholds and triggers.

def test_overlapping_ignore_wins_for_objects_and_motion():
    objects = policy(motion_zone("NoCars", "ignore", 0, 1, ignore_motion=False, classes=["car"]),
                     motion_zone("Yard", "incident", 0, 1, ignore_motion=False), require=True)
    assert kind_of(evaluate_scene_establishment(moving("car", 90), policy=objects, notice=placed(0.9))) == "motion"
    motion = policy(motion_zone("Tree", "none", 0, 1, ignore_motion=True),
                    motion_zone("Yard", "incident", 0, 1, ignore_motion=False), require=True)
    assert kind_of(evaluate_scene_establishment(bare(), policy=motion, notice=placed(0.9))) is None


def test_an_ignored_mover_does_not_hide_a_qualifying_object():
    # A car moves in the ignore zone while a person stands in the yard. The
    # notice is verified by the person; before, the car's movement blocked it.
    zones = policy(motion_zone("Road", "ignore", 0, 0.5, ignore_motion=False),
                   motion_zone("Yard", "incident", 0.5, 1, ignore_motion=False), require=True)
    samples = physical(["car", "car"], [box(20, 40), box(40, 40)])
    samples[-1]["observations"].append({
        "id": "person-walking", "label": "person", "confidence": 0.9, "box": box(100, 90),
        "detection_frame_width": 160, "detection_frame_height": 100, "captured_at_epoch": 1001,
        "scene_track_key": "visitor", "activity_role": "active",
    })
    decision = evaluate_scene_establishment(samples, policy=zones, notice={"source": "motion", "epoch": 1000})
    assert kind_of(decision) == "object"
    assert decision["supporting_observation_ids"] == ["person-walking"]


def test_an_ignored_mover_does_not_lend_its_movement_to_a_parked_box():
    # The car moving on the ignored road is not the parked car's activity.
    zones = policy(motion_zone("Road", "ignore", 0, 0.5, ignore_motion=False),
                   motion_zone("Driveway", "incident", 0.5, 1, ignore_motion=False), require=True)
    samples = physical(["car", "car"], [box(20, 40), box(40, 40)])
    for sample in samples:
        sample["observations"].append({
            "id": f"parked-{sample['id']}", "label": "car", "confidence": 0.9, "box": box(100, 90),
            "detection_frame_width": 160, "detection_frame_height": 100,
            "captured_at_epoch": sample["captured_epoch"], "scene_track_key": "parked",
        })
    for notice in ({"source": "motion", "epoch": 1000},
                   {"source": "camera", "epoch": 1000, "camera_admission": {
                       "version": 1, "trigger_class": "generic_camera", "motion_validated": True}}):
        assert kind_of(evaluate_scene_establishment(samples, policy=zones, notice=notice)) is None


def test_an_object_below_its_threshold_counts_as_no_object():
    yard = {**REQUIRED_YARD, "confidence_threshold": 0.7}
    decision = evaluate_scene_establishment(moving("car", 90, confidence=0.355), policy=yard, notice=placed(0.9))
    assert kind_of(decision) == "motion"


def test_a_zone_threshold_applies_to_admission():
    yard = {**REQUIRED_YARD, "confidence_threshold": 0.7}
    yard["zones"] = [{**yard["zones"][0], "confidence_threshold": 0.3}]
    assert kind_of(evaluate_scene_establishment(moving("car", 90, confidence=0.355), policy=yard, notice=placed(0.9))) == "object"


def test_a_bare_camera_motion_report_makes_nothing():
    unvalidated = {**placed(0.9), "camera_admission": {"version": 1, "trigger_class": "generic_camera",
                                                     "motion_validated": False}}
    for zones in (REQUIRED_YARD, policy(require=False)):
        assert kind_of(evaluate_scene_establishment(bare(), policy=zones, notice=unvalidated)) is None


def test_doorbell_and_speech_keep_their_own_kinds():
    doorbell = evaluate_scene_establishment(bare(), policy=REQUIRED_YARD, notice={"source": "doorbell", "epoch": 1000})
    assert kind_of(doorbell) == "doorbell"
    speech = evaluate_scene_establishment(bare(), policy=REQUIRED_YARD, notice={"source": "speech", "epoch": 1000})
    assert kind_of(speech) == "speech"


def test_stored_decisions_are_classified_by_reason():
    assert incident_kind("eligible_zone_motion") == "motion"
    assert incident_kind("admitted_camera_notice") is None  # pre-zone: falls back to labels
    assert incident_kind("admitted_speech_notice") == "speech"
    assert incident_kind("admitted_doorbell_press") == "doorbell"
    assert incident_kind("admitted_doorbell_press", {"supporting_observation_ids": ["visitor"]}) == "object"
    assert incident_kind("eligible_zone_activity") == "object"
    assert incident_kind("speech_with_subject") == "object"


# The two incidents that started this.

def test_downstairs_cats_in_nopets_make_a_motion_incident():
    # Only ignore zones; the cats' own motion established an unlabeled incident
    # that read as "no recognized object". It is now a motion incident.
    downstairs = policy(motion_zone("NoMotion", "ignore", 0, 0.3, ignore_motion=True),
                        motion_zone("NoPets", "ignore", 0.3, 1, ignore_motion=False, classes=["cat", "dog"]),
                        require=False)
    decision = evaluate_scene_establishment(moving("cat", 57), policy=downstairs, notice=placed(0.57))
    assert kind_of(decision) == "motion"


def test_back_middle_weak_distant_car_makes_a_motion_incident():
    back_middle = policy(motion_zone("NoMotion", "ignore", 0, 0.1, ignore_motion=True),
                         motion_zone("Road", "incident", 0.1, 0.2, ignore_motion=False),
                         require=True, confidence_threshold=0.7)
    decision = evaluate_scene_establishment(moving("car", 16, confidence=0.355), policy=back_middle, notice=placed(0.145))
    assert kind_of(decision) == "motion"


# The kind reaches the incident, its filter and its notification.

def test_a_motion_incident_beside_an_ignored_object_is_motion_everywhere(tmp_path):
    import json
    from datetime import datetime, timezone

    from survng.app.events import EventStore
    from tests.test_manager_lifecycle import manager_with_mocks
    from tests.test_scene_zone_admission import restricting

    store = EventStore(tmp_path)
    qualification = {"trigger_source": "camera", "establishment_zone_policy": restricting(),
                     "features": {"motion_regions": [[0.3, 0.6, 0.5, 0.9]]}}
    parked = {"label": "car", "confidence": 0.9, "box": box(20, 40), "detection_frame_width": 160,
              "detection_frame_height": 100, "captured_at_epoch": 1000}
    event = store.add_event("gate", "motion", created_at=datetime.fromtimestamp(1000, timezone.utc).isoformat(),
                            objects_json=json.dumps([parked, {"status": "motion_qualification",
                                                              "motion_qualification": qualification}]))
    incident = store.scene_incident(event_id=event["id"])
    assert incident["establishment"]["reason"] == "eligible_zone_motion"
    assert incident["kind"] == "motion"
    cards = store.list_scene_incident_cards(event_type="motion")
    assert [card["incident_id"] for card in cards] == [incident["incident_id"]]
    assert cards[0]["kind"] == "motion"
    assert store.list_scene_incident_cards(event_type="object") == []

    manager = manager_with_mocks()
    published = {**incident, "schema_version": 3, "historical": False}
    manager.config.integration_notifications.exclude_motion = True
    assert manager.incident_notification_allowed(published) is False
    manager.config.integration_notifications.exclude_motion = False
    assert manager.incident_notification_allowed(published) is True


@pytest.mark.parametrize("captured", [999.5, 1000.0, 1001.0])
def test_a_qualifying_object_found_after_motion_makes_it_an_object_incident(tmp_path, captured):
    # Motion establishes the event while its look is pending; the recorded
    # pass then finds the person, even at a time no later than the motion.
    import json
    from datetime import datetime, timezone

    from survng.app.events import EventStore
    from tests.test_scene_zone_admission import restricting

    store = EventStore(tmp_path)
    qualification = {"status": "motion_qualification", "motion_qualification": {
        "trigger_source": "camera", "establishment_zone_policy": restricting(),
        "features": {"motion_regions": [[0.1, 0.6, 0.3, 0.9]]},
        "camera_notice_admission": {"version": 1, "trigger_class": "generic_camera", "motion_validated": True},
    }}
    pending = {"status": "scene_observations", "observations": [], "coverage": {"sampled_frames": 1, "state": "pending"}}
    event = store.add_event("gate", "motion", topic="RuleEngine/CellMotionDetector/Motion",
                            created_at=datetime.fromtimestamp(1000, timezone.utc).isoformat(),
                            objects_json=json.dumps([qualification, pending]))
    assert store.scene_incident(event_id=event["id"])["kind"] == "motion"
    person = {"label": "person", "confidence": 0.9, "box": {"x1": 20, "y1": 60, "x2": 40, "y2": 90},
              "detection_frame_width": 160, "detection_frame_height": 100, "captured_at_epoch": captured,
              "frame_source": "recorded_main", "temporal_consensus": True, "incident_eligible": True}
    finished = {"status": "scene_observations", "observations": [person], "samples": [{
        "id": "sample-finished", "camera_id": "gate", "captured_epoch": captured, "status": "complete",
        "observations": [person], "metadata": {"source": "recorded_main", "frame_width": 160, "frame_height": 100,
                                               "confirmation_complete": True, "activity_witnesses": []}}],
        "coverage": {"sampled_frames": 1, "state": "sampled"}}
    store.update_objects(event["id"], json.dumps([qualification, finished]))
    incident = store.scene_incident(event_id=event["id"])
    assert incident["kind"] == "object"
    assert incident["establishment"]["reason"] != "eligible_zone_motion"


def test_confidence_uses_the_threshold_that_applies_where_the_object_is():
    from survng.app.scene_zone_admission import _confidence_admitted

    car = {"label": "car", "confidence": 0.5}
    base = {"confidence_threshold": 0.7}
    assert _confidence_admitted(car, base) is False
    # The lowest threshold of the zones that take it applies.
    assert _confidence_admitted(car, base, [0.4, 0.9], zone_required=True) is True
    assert _confidence_admitted(car, base, [0.6], zone_required=True) is False
    # A zone without its own threshold uses the base one.
    assert _confidence_admitted(car, base, [None, 0.6], zone_required=True) is False
    # An unknown base threshold admits any score where it applies.
    assert _confidence_admitted(car, {}, [None, 0.8], zone_required=True) is True
    assert _confidence_admitted(car, {}, [0.8], zone_required=False) is True
    assert _confidence_admitted(car, {}, [0.8], zone_required=True) is False


@pytest.mark.parametrize("trigger_class", ["manual", "adaptive", None])
@pytest.mark.parametrize("zoning", ["none", "full_frame_incident", "legacy"])
def test_a_notice_without_placement_opens_an_incident_where_nothing_restricts(trigger_class, zoning):
    # The Motion test button skips motion analysis, so its notice carries no
    # regions; a camera that restricts nothing still opens an incident for it.
    from tests.test_scene_zone_admission import bare_sample

    zones = {"none": policy(require=False), "full_frame_incident": policy(zone("Yard", "incident", 0.5, 1), require=False),
             "legacy": None}[zoning]
    notice = {"source": "camera", "epoch": 1000, "features": {}}
    if trigger_class:
        notice["camera_admission"] = {"version": 1, "trigger_class": trigger_class}
    decision = evaluate_scene_establishment(bare_sample(), policy=zones, notice=notice)
    assert decision["status"] == "supported"
    assert decision["reason"] == "admitted_camera_notice"
    assert "incident_kind" not in decision
