"""Zones gate establishment and prolongation, not scene contents or alerts."""
import json
from datetime import datetime, timezone
from itertools import permutations
from types import SimpleNamespace

import numpy as np
import pytest

from survng.app.config import CameraConfig, DetectionZone
from survng.app.events import EventStore
from survng.app.incident_utils import DEFAULT_INCIDENT_GAP_SECONDS
from survng.app.scene_activity_evidence import scene_sample_records
from survng.app.scene_activity import evaluate_scene_activity
from survng.app.motion_pipeline.scene_acquisition import acquire_detection_result
from survng.app.scene_zone_admission import (
    discovery_requires_confirmation,
    establishment_zone_policy,
    evaluate_scene_establishment,
    interpret_establishment_observation,
)
from tests.scene_activity_helpers import add_recorded_looks
from tests.test_manager_lifecycle import manager_with_mocks


def zone(name, behavior, y0, y1, *, classes=None, x0=0.0, x1=1.0, minimum=None, maximum=None, notifications=True):
    return {
        "name": name, "enabled": True, "behavior": behavior, "object_classes": classes or [],
        "points": [{"x": x0, "y": y0}, {"x": x1, "y": y0}, {"x": x1, "y": y1}, {"x": x0, "y": y1}],
        "min_depth_m": minimum, "max_depth_m": maximum, "notifications_enabled": notifications,
    }


def policy(*zones, require=True, confidence_threshold=None, class_confidence_thresholds=None):
    payload = {"version": 1, "require_incident_zone": require, "zones": list(zones)}
    if confidence_threshold is not None:
        payload["confidence_threshold"] = confidence_threshold
    if class_confidence_thresholds:
        payload["class_confidence_thresholds"] = class_confidence_thresholds
    return payload


def box(x, y2, y1=None):
    top = y2 - 20 if y1 is None else y1
    return {"x1": x, "y1": top, "x2": x + 20, "y2": y2}


def physical(labels, boxes, *, confidence=0.3, track="subject", alert=False, zone_names=None):
    samples = []
    for index, (label, item) in enumerate(zip(labels, boxes)):
        observation = {
            "id": f"observation-{index}", "label": label, "confidence": confidence, "box": item,
            "detection_frame_width": 160, "detection_frame_height": 100, "alert_eligible": alert,
            "incident_eligible": alert, "captured_at_epoch": 1000 + index, "scene_track_key": track,
        }
        if zone_names:
            observation["zones"] = zone_names
        samples.append({
            "id": f"sample-{index}", "camera_id": "gate", "captured_epoch": 1000 + index, "status": "complete",
            "observations": [observation], "metadata": {"frame_width": 160, "frame_height": 100, "activity_witnesses": []},
        })
    if len(samples) > 1:
        samples[-1]["metadata"]["activity_witnesses"] = [{
            "kind": "localized_movement", "validated": True, "from_sample_id": samples[-2]["id"],
            "to_sample_id": samples[-1]["id"], "camera_stable": True, "local_change_fraction": 0.2,
            "background_change_fraction": 0.01, "normalized_displacement": 0.05,
            "observation_ids": [samples[-1]["observations"][0]["id"]],
        }]
    return samples


def restricting():
    return policy(zone("NoMotion", "ignore", 0, 0.5), zone("Yard", "incident", 0.5, 1))


def test_ignore_only_movement_is_not_establishment():
    decision = evaluate_scene_establishment(physical(["car", "car"], [box(20, 40), box(40, 40)]), policy=restricting())
    assert decision["status"] == "unsupported"
    assert decision["reason"] == "ignored_zone"
    assert decision["activity_epoch"] is None
    assert decision["physical_evidence"]["status"] == "supported"
    assert decision["zone_interpretation"]["establishment_eligible"] is False


def test_overlap_with_an_eligible_zone_keeps_ignore_precedence():
    overlapped = policy(zone("NoMotion", "ignore", 0, 1), zone("Yard", "incident", 0, 1))
    decision = evaluate_scene_establishment(physical(["car", "car"], [box(20, 80), box(40, 80)]), policy=overlapped)
    assert decision["reason"] == "ignored_zone"
    assert decision["zone_interpretation"]["observations"][-1]["zones"] == ["NoMotion", "Yard"]


def test_notifications_and_confidence_are_not_establishment_filters():
    zones = policy(zone("Road", "incident", 0.5, 1, notifications=False), zone("NoMotion", "ignore", 0, 0.5))
    decision = evaluate_scene_establishment(
        physical(["car", "car"], [box(20, 80), box(40, 80)], confidence=0.2, alert=False), policy=zones)
    assert decision["status"] == "supported"
    assert decision["reason"] == "eligible_zone_activity"
    assert "notifications_enabled" not in json.dumps(decision["zone_interpretation"])


def test_class_rule_and_full_frame_and_required_zone():
    person_ignore = policy(zone("People", "ignore", 0, 1, classes=["person"]), require=False)
    assert evaluate_scene_establishment(physical(["car", "car"], [box(20, 80), box(40, 80)]), policy=person_ignore)["status"] == "supported"
    assert evaluate_scene_establishment(physical(["person", "person"], [box(20, 80), box(40, 80)]), policy=person_ignore)["reason"] == "ignored_zone"
    full = policy(zone("Corner", "incident", 0, 1, x0=0.9), require=False)
    assert evaluate_scene_establishment(physical(["car", "car"], [box(20, 80), box(40, 80)]), policy=full)["zone_interpretation"]["reason"] == "full_frame"
    required = policy(zone("Corner", "incident", 0, 1, x0=0.9), require=True)
    outside = evaluate_scene_establishment(physical(["car", "car"], [box(20, 80), box(40, 80)]), policy=required)
    assert outside["reason"] == "outside_incident_zone"


def test_depth_ignore_does_not_make_depth_an_incident_zone_filter():
    ignored = interpret_establishment_observation({
        "id": "car", "label": "car", "box": box(20, 80), "depth_stats": {"median_m": 4},
    }, policy(zone("Far", "ignore", 0, 1, minimum=2, maximum=8)), frame_width=160, frame_height=100)
    assert ignored["reason"] == "depth_ignore_zone"
    assert ignored["establishment_eligible"] is False
    admitted = interpret_establishment_observation({
        "id": "car", "label": "car", "box": box(20, 80), "depth_stats": {"median_m": 20},
    }, policy(zone("Near", "incident", 0, 1, minimum=2, maximum=8)), frame_width=160, frame_height=100)
    assert admitted["establishment_eligible"] is True


def test_mixed_ignore_and_outside_witnesses_are_not_described_as_ignore_only():
    zones = policy(zone("NoMotion", "ignore", 0, 0.4), zone("Yard", "incident", 0.7, 1))
    ignored = physical(["car", "car"], [box(20, 30), box(40, 30)])
    outside = physical(["truck", "truck"], [box(20, 50), box(40, 55)], track="truck")
    outside[0]["id"] = "sample-out-0"
    outside[0]["captured_epoch"] = 1010
    outside[0]["observations"][0]["id"] = "observation-out-0"
    outside[0]["observations"][0]["captured_at_epoch"] = 1010
    outside[1]["id"] = "sample-out-1"
    outside[1]["captured_epoch"] = 1011
    outside[1]["observations"][0]["id"] = "observation-out-1"
    outside[1]["observations"][0]["captured_at_epoch"] = 1011
    outside[1]["metadata"]["activity_witnesses"][0]["from_sample_id"] = "sample-out-0"
    outside[1]["metadata"]["activity_witnesses"][0]["to_sample_id"] = "sample-out-1"
    outside[1]["metadata"]["activity_witnesses"][0]["observation_ids"] = ["observation-out-1"]
    decision = evaluate_scene_establishment([*ignored, *outside], policy=zones)
    assert decision["physical_evidence"]["status"] == "supported"
    assert decision["status"] == "unsupported"
    assert decision["reason"] == "ineligible_zone"
    assert "only in an ignored zone" not in decision["summary"]


def test_discovery_confirmation_follows_establishment_eligibility():
    zones = restricting()
    ignored = {"label": "car", "box": box(20, 40)}
    eligible = {"label": "person", "box": box(20, 80)}
    assert discovery_requires_confirmation([ignored], zones, frame_width=160, frame_height=100) is False
    assert discovery_requires_confirmation([ignored, eligible], zones, frame_width=160, frame_height=100) is True
    assert discovery_requires_confirmation([ignored], None, frame_width=160, frame_height=100) is True
    assert discovery_requires_confirmation([ignored], zones, frame_width=0, frame_height=0) is True


def test_unaligned_full_frame_review_never_assigns_optional_zones():
    observation = {"label": "person", "box": box(20, 80), "confidence": .85, "frame_geometry_trusted": False}
    for classes in ([], ["car"]):
        zones = [zone("Yard", "incident", 0, 1)]
        if classes:
            zones.append(zone("Road", "ignore", 0, 1, classes=classes))
        result = interpret_establishment_observation(
            observation, policy(*zones, require=False, confidence_threshold=.6), frame_width=160, frame_height=100,
        )
        assert result["establishment_eligible"] and result["confidence_admitted"]
        assert result["reason"] == "full_frame"
        assert result["zones"] == []


def test_untrusted_live_geometry_cannot_establish_or_exclude_a_zoned_subject():
    zones = restricting()
    samples = physical(["person"], [box(20, 80)], confidence=0.9)
    observation = samples[0]["observations"][0]
    observation.update(frame_source="live_fallback", frame_geometry_trusted=False)
    result = evaluate_scene_establishment(samples, policy=zones, notice={"source": "motion", "epoch": 1000})
    assert result["status"] == "unsupported"
    assert result["reason"] == "insufficient_spatial_evidence"
    # A substream box appearing to be in an ignore zone is equally inconclusive.
    observation.update(frame_source="live_discovery", box=box(20, 40))
    assert discovery_requires_confirmation([{"payload": observation}], zones, frame_width=160, frame_height=100)
    observation["frame_geometry_trusted"] = True
    assert not discovery_requires_confirmation([{"payload": observation}], zones, frame_width=160, frame_height=100)


def test_ignore_only_discovery_stays_in_the_ledger_without_confirmation(tmp_path):
    store = EventStore(tmp_path)
    frame = np.zeros((100, 160, 3), dtype=np.uint8)
    ignored = {
        "label": "car", "confidence": 0.8, "box": box(20, 40),
        "detection_frame_width": 160, "detection_frame_height": 100,
    }
    eligible = {**ignored, "label": "person", "box": box(20, 80)}
    result = SimpleNamespace(frame_captured_at_epoch=1000, frame_source="live_discovery")
    acquire_detection_result(
        store, "gate", datetime.fromtimestamp(1000, timezone.utc),
        {"scene_discovery": True, "establishment_zone_policy": restricting()},
        frame, [ignored, {"status": "scene_observations", "observations": [ignored]}],
        result, lambda *_args: "",
    )
    with store._connect() as conn:
        assert conn.execute("select count(*) from acquired_observations").fetchone()[0] == 1
        assert conn.execute("select count(*) from scene_candidate_jobs").fetchone()[0] == 0
    acquire_detection_result(
        store, "gate", datetime.fromtimestamp(1010, timezone.utc),
        {"scene_discovery": True, "establishment_zone_policy": restricting()},
        frame, [eligible, {"status": "scene_observations", "observations": [eligible]}],
        SimpleNamespace(frame_captured_at_epoch=1010, frame_source="live_discovery"),
        lambda *_args: "",
    )
    with store._connect() as conn:
        assert conn.execute("select count(*) from acquired_observations").fetchone()[0] == 2
        assert conn.execute("select count(*) from scene_candidate_jobs").fetchone()[0] == 1


def test_unlocalized_notice_and_measured_motion_cannot_bypass_ignore():
    zones = restricting()
    notice = evaluate_scene_establishment([
        {"id": "bare", "camera_id": "gate", "captured_epoch": 1000, "status": "complete", "observations": [], "metadata": {}},
    ], policy=zones, notice={"source": "camera", "epoch": 1000})
    assert notice["status"] == "unsupported"
    assert notice["reason"] == "insufficient_spatial_evidence"
    measured = evaluate_scene_establishment([
        {"id": "pixels", "camera_id": "gate", "captured_epoch": 1000, "status": "complete", "observations": [],
         "metadata": {"validated_motion": True, "motion_source": "measured_pixels"}},
    ], policy=zones)
    assert measured["status"] == "unsupported"
    assert measured["reason"] == "insufficient_spatial_evidence"
    assert measured["physical_evidence"]["status"] == "supported"
    verified = evaluate_scene_establishment(physical(["car"], [box(20, 80)], alert=False), policy=zones, notice={"source": "motion", "epoch": 1000})
    assert verified["status"] == "supported"
    assert verified["reason"] == "verified_camera_notice"


def bare_sample():
    return [{"id": "bare", "camera_id": "gate", "captured_epoch": 1000, "status": "complete", "observations": [], "metadata": {}}]


def motion_notice(*regions, alignment=None, semantics=None, correlation=False):
    notice = {"source": "camera", "epoch": 1000, "features": {"motion_regions": [list(region) for region in regions]}}
    if alignment is not None or correlation:
        notice["activity_policy"] = {"version": 1, "require_motion_correlation": correlation, "alignment": dict(alignment or {"reliable": True})}
    if semantics:
        notice["camera_semantics"] = {"reports": [{"topic": "RuleEngine/MyRuleDetector/DogCatDetect", "category": semantics}]}
    return notice


def test_located_motion_in_an_eligible_zone_establishes_an_unlabeled_incident():
    decision = evaluate_scene_establishment(bare_sample(), policy=restricting(), notice=motion_notice([0.3, 0.6, 0.5, 0.9], semantics="animal"))
    assert decision["status"] == "supported"
    assert decision["reason"] == "eligible_zone_motion"
    assert decision["evidence_kind"] == "zone_located_motion"
    assert decision["supporting_observation_ids"] == []
    assert decision["activity_epoch"] == 1000
    assert decision["camera_claim"] == {"category": "animal"}
    assert "animal motion" in decision["summary"]
    assert decision["zone_interpretation"]["establishment_eligible"] is True
    assert decision["zone_interpretation"]["reason"] == "incident_zone"
    assert decision["zone_interpretation"]["motion_regions"][0]["zones"] == ["Yard"]
    unnamed = evaluate_scene_establishment(bare_sample(), policy=restricting(), notice=motion_notice([0.3, 0.6, 0.5, 0.9]))
    assert unnamed["reason"] == "eligible_zone_motion"
    assert "camera_claim" not in unnamed


def test_located_motion_outside_an_eligible_zone_stays_unconfirmed_with_its_zone_reason():
    ignored = evaluate_scene_establishment(bare_sample(), policy=restricting(), notice=motion_notice([0.3, 0.1, 0.5, 0.4]))
    assert ignored["status"] == "unsupported"
    assert ignored["reason"] == "ignored_zone"
    outside = evaluate_scene_establishment(
        bare_sample(), policy=policy(zone("Corner", "incident", 0, 1, x0=0.9), require=True), notice=motion_notice([0.3, 0.6, 0.5, 0.9]),
    )
    assert outside["status"] == "unsupported"
    assert outside["reason"] == "outside_incident_zone"
    mixed = evaluate_scene_establishment(bare_sample(), policy=policy(zone("NoMotion", "ignore", 0, 0.4), zone("Yard", "incident", 0.7, 1)),
                                         notice=motion_notice([0.3, 0.1, 0.5, 0.3], [0.3, 0.45, 0.5, 0.6]))
    assert mixed["reason"] == "ineligible_zone"
    # The pending branch for a correlation policy without boxes also establishes.
    pending = evaluate_scene_establishment(bare_sample(), policy=restricting(), notice=motion_notice([0.3, 0.6, 0.5, 0.9], correlation=True))
    assert pending["reason"] == "eligible_zone_motion"


def test_unverified_alignment_and_class_limited_zones_do_not_place_motion():
    unaligned = evaluate_scene_establishment(
        bare_sample(), policy=restricting(), notice=motion_notice([0.3, 0.6, 0.5, 0.9], alignment={"reliable": False, "mode": "untrusted"}),
    )
    assert unaligned["status"] == "unsupported"
    assert unaligned["reason"] == "insufficient_spatial_evidence"
    assert unaligned["zone_interpretation"]["motion_alignment_reliable"] is False
    shifted = evaluate_scene_establishment(
        bare_sample(), policy=restricting(),
        notice=motion_notice([0.3, 0.1, 0.5, 0.4], alignment={"reliable": True, "scale_x": 1.0, "scale_y": 1.0, "offset_x": 0.0, "offset_y": 0.5}),
    )
    assert shifted["reason"] == "eligible_zone_motion"
    # Motion counts in an incident zone whatever classes it lists.
    cars_only = policy(zone("Driveway", "incident", 0.5, 1, classes=["car"]), require=True)
    assert evaluate_scene_establishment(bare_sample(), policy=cars_only, notice=motion_notice([0.3, 0.6, 0.5, 0.9]))["reason"] == "eligible_zone_motion"
    people_ignore = policy(zone("People", "ignore", 0, 1, classes=["person"]), require=False)
    assert evaluate_scene_establishment(bare_sample(), policy=people_ignore, notice=motion_notice([0.3, 0.6, 0.5, 0.9]))["reason"] == "eligible_zone_motion"
    malformed = evaluate_scene_establishment(bare_sample(), policy=restricting(), notice=motion_notice([0.5, 0.6, 0.3, 0.9], ["x", 1, 2, 3]))
    assert malformed["reason"] == "insufficient_spatial_evidence"


def test_full_frame_motion_regions_open_a_motion_incident():
    # Without zones the whole frame counts, for motion as for objects. Motion
    # that no qualifying object explains makes a motion incident.
    for zones in (policy(require=False), policy()):
        motion = evaluate_scene_establishment(
            bare_sample(), policy=zones, notice=motion_notice([0.3, 0.6, 0.5, 0.9], correlation=True),
        )
        assert motion["zone_interpretation"]["restricting"] is False
        assert motion["status"] == "supported"
        assert motion["reason"] == "eligible_zone_motion"
        assert motion["incident_kind"] == "motion"
        uncorrelated = evaluate_scene_establishment(
            physical(["car"], [box(20, 80)], confidence=0.9),
            policy=zones, notice=motion_notice([0.7, 0.05, 0.9, 0.3], correlation=True),
        )
        assert uncorrelated["reason"] == "eligible_zone_motion"
        assert uncorrelated["incident_kind"] == "motion"
        assert uncorrelated["supporting_observation_ids"] == []


def test_activity_witnesses_do_not_clobber_eligible_zone_motion():
    # Confirmation samples carry activity witnesses. Those used to overwrite the
    # motion-region placement, so a later located["eligible"] read raised
    # TypeError or skipped the motion incident.
    samples = physical(["car", "car"], [box(20, 40), box(40, 40)], confidence=0.2)
    decision = evaluate_scene_establishment(samples, policy=restricting(), notice=motion_notice([0.3, 0.6, 0.5, 0.9]))
    assert decision["status"] == "supported"
    assert decision["reason"] == "eligible_zone_motion"
    assert samples[-1]["metadata"]["activity_witnesses"]
    admitted = evaluate_scene_establishment(
        physical(["car", "car"], [box(20, 80), box(40, 80)], confidence=0.9),
        policy=restricting(), notice=motion_notice([0.3, 0.1, 0.5, 0.4]),
    )
    assert admitted["reason"] == "eligible_zone_activity"


def test_a_recognized_object_keeps_precedence_over_located_motion():
    verified = evaluate_scene_establishment(
        physical(["car"], [box(20, 80)], alert=False), policy=restricting(), notice=motion_notice([0.3, 0.6, 0.5, 0.9]),
    )
    assert verified["reason"] == "verified_camera_notice"
    assert verified["supporting_observation_ids"] == ["observation-0"]
    # A parked car in the ignore zone does not stop the located motion from establishing.
    around_ignored = evaluate_scene_establishment(
        physical(["car"], [box(20, 40)], alert=False), policy=restricting(), notice=motion_notice([0.7, 0.6, 0.9, 0.95]),
    )
    assert around_ignored["reason"] == "eligible_zone_motion"
    # Boxes that do not explain the motion yield to motion that sits in an eligible zone.
    uncorrelated = evaluate_scene_establishment(
        physical(["car"], [box(20, 80)], alert=False), policy=restricting(), notice=motion_notice([0.7, 0.6, 0.9, 0.95], correlation=True),
    )
    assert uncorrelated["reason"] == "eligible_zone_motion"
    assert uncorrelated["notice_activity"]["supporting_observation_ids"] == []
    still_unexplained = evaluate_scene_establishment(
        physical(["car"], [box(20, 80)], alert=False), policy=restricting(), notice=motion_notice([0.7, 0.1, 0.9, 0.4], correlation=True),
    )
    assert still_unexplained["reason"] == "object_not_motion_correlated"


def test_located_motion_creates_a_motion_incident_without_objects(tmp_path):
    store = EventStore(tmp_path)
    qualification = {
        "trigger_source": "camera", "establishment_zone_policy": restricting(),
        "features": {"motion_regions": [[0.3, 0.6, 0.5, 0.9]]},
        "camera_semantics": {"reports": [{"topic": "RuleEngine/MyRuleDetector/DogCatDetect", "category": "animal", "candidate_model_classes": []}]},
    }
    event = store.add_event("gate", "motion", created_at=datetime.fromtimestamp(1000, timezone.utc).isoformat(), objects_json=json.dumps([
        {"status": "motion_qualification", "motion_qualification": qualification},
    ]))
    incident = store.scene_incident(event_id=event["id"])
    assert incident is not None
    assert incident["establishment"]["status"] == "established"
    assert incident["establishment"]["reason"] == "eligible_zone_motion"
    assert incident["has_objects"] is False
    assert incident["labels"] == []
    assert incident["scene_objects"] == []
    motion_cards = store.list_scene_incident_cards(event_type="motion")
    assert [card["incident_id"] for card in motion_cards] == [incident["incident_id"]]
    assert motion_cards[0]["kind"] == "motion"
    assert store.list_scene_incident_cards(event_type="object") == []
    ignored = {**qualification, "features": {"motion_regions": [[0.3, 0.1, 0.5, 0.4]]}}
    event = store.add_event("gate", "motion", created_at=datetime.fromtimestamp(5000, timezone.utc).isoformat(), objects_json=json.dumps([
        {"status": "motion_qualification", "motion_qualification": ignored},
    ]))
    assert store.scene_incident(event_id=event["id"]) is None
    with store._connect() as conn:
        reasons = {row[0] for row in conn.execute("select reason from scene_activity_decisions")}
    assert reasons == {"eligible_zone_motion", "ignored_zone"}


def _notice_samples(confidences, *, label="car", y2=80, median=None, track="subject"):
    observations = []
    for index, confidence in enumerate(confidences):
        observation = {
            "id": f"observation-{index}", "label": label, "confidence": confidence, "box": box(20 + index * 30, y2),
            "detection_frame_width": 160, "detection_frame_height": 100, "captured_at_epoch": 1000 + index,
            "scene_track_key": track,
        }
        if median is not None:
            observation["semantic_median_confidence"] = median
        observations.append(observation)
    return [{
        "id": "sample-0", "camera_id": "gate", "captured_epoch": 1000, "status": "complete",
        "observations": observations, "metadata": {},
    }]


def test_stationary_box_long_after_a_notice_does_not_advance_its_activity():
    road = policy(zone("Road", "incident", 0, 1), confidence_threshold=0.7)
    samples = _notice_samples([0.9, 0.9])
    samples[0]["observations"][1]["captured_at_epoch"] = 4600
    verified = evaluate_scene_establishment(samples, policy=road, notice={"source": "camera", "epoch": 1000})
    assert verified["reason"] == "verified_camera_notice"
    assert verified["supporting_observation_ids"] == ["observation-0", "observation-1"]
    assert verified["activity_epoch"] == 1000
    only_later = [{**samples[0], "observations": samples[0]["observations"][1:]}]
    later = evaluate_scene_establishment(only_later, policy=road, notice={"source": "camera", "epoch": 1000})
    assert later["reason"] == "verified_camera_notice"
    assert later["activity_epoch"] == 1000


def test_detector_confidence_gates_establishment_without_hiding_the_zone():
    road = policy(zone("Road", "incident", 0, 1), confidence_threshold=0.7)
    notice = {"source": "camera", "epoch": 1000}
    weak = evaluate_scene_establishment(_notice_samples([0.26, 0.43]), policy=road, notice=notice)
    assert weak["status"] == "unsupported"
    assert weak["reason"] == "below_confidence"
    assert weak["supporting_observation_ids"] == []
    assert all(item["establishment_eligible"] for item in weak["zone_interpretation"]["observations"])
    assert all(item["reason"] == "incident_zone" for item in weak["zone_interpretation"]["observations"])
    assert discovery_requires_confirmation(
        [{"label": "car", "confidence": 0.26, "box": box(20, 80)}], road, frame_width=160, frame_height=100,
    ) is True
    same_track = evaluate_scene_establishment(_notice_samples([0.26, 0.43], median=0.3465), policy=road, notice=notice)
    assert same_track["reason"] == "below_confidence"
    admitted = evaluate_scene_establishment(_notice_samples([0.8]), policy=road, notice=notice)
    assert admitted["status"] == "supported"
    assert admitted["reason"] == "verified_camera_notice"
    ignored = evaluate_scene_establishment(
        _notice_samples([0.8], y2=40),
        policy=policy(zone("NoMotion", "ignore", 0, 0.5), zone("Road", "incident", 0.5, 1), confidence_threshold=0.7),
        notice=notice,
    )
    assert ignored["status"] == "unsupported"
    assert ignored["reason"] == "ignored_zone"
    median = evaluate_scene_establishment(_notice_samples([0.62, 0.75, 0.71], median=0.71), policy=road, notice=notice)
    assert median["status"] == "supported"
    assert median["reason"] == "verified_camera_notice"
    movement = evaluate_scene_establishment(
        physical(["car", "car"], [box(20, 80), box(40, 80)], confidence=0.26), policy=road,
    )
    assert movement["status"] == "unsupported"
    assert movement["reason"] == "below_confidence"
    mower = evaluate_scene_establishment(
        _notice_samples([0.75], label="robot_lawnmower"),
        policy=policy(zone("Road", "incident", 0, 1), confidence_threshold=0.7, class_confidence_thresholds={"robot_lawnmower": 0.8}),
        notice=notice,
    )
    assert mower["reason"] == "below_confidence"


def test_policy_snapshot_records_the_detector_threshold_without_alert_settings():
    camera = CameraConfig(
        id="gate", name="Gate", stream_url="rtsp://example.invalid/main",
        zones=[DetectionZone(
            name="Road", behavior="incident", confidence_threshold=0.2, notifications_enabled=False,
            points=[{"x": 0, "y": 0}, {"x": 1, "y": 0}, {"x": 0, "y": 1}],
        )],
    )
    stamped = establishment_zone_policy(
        camera, confidence_threshold=0.7, class_confidence_thresholds={"Robot_Lawnmower": 0.8},
    )
    assert stamped["confidence_threshold"] == 0.7
    assert stamped["class_confidence_thresholds"] == {"robot_lawnmower": 0.8}
    assert "notifications_enabled" not in json.dumps(stamped)
    # The zone's own threshold and motion switch are part of admission.
    assert stamped["zones"][0]["confidence_threshold"] == 0.2
    assert stamped["zones"][0]["exclude_from_ema"] is False
    assert "confidence_threshold" not in establishment_zone_policy(camera)


def commit(store, camera, at, frames, zones, *, label="person", track="subject", alert=False, named=None, confirmation=True, confidence=0.3, include_policy=True, snapshot="", presentation=None, trigger_at=None, exact_timestamp=True):
    observed = []
    recorded = []
    for index, boxes in enumerate(frames):
        items = []
        for item_index, (item_label, item_box) in enumerate(boxes):
            item = {
                "label": item_label, "confidence": confidence, "alert_eligible": alert, "incident_eligible": alert,
                "box": item_box, "detection_frame_width": 160, "detection_frame_height": 100,
                "scene_track_key": track if item_index == 0 else f"{track}-{item_index}",
                "captured_at_epoch": at + index, "frame_source": "recorded_main",
            }
            if named and item_index == 0:
                item["zones"] = named
            items.append(item)
            observed.append(item)
        frame = np.zeros((100, 160, 3), dtype=np.uint8)
        for item in items:
            bounds = item["box"]
            frame[int(bounds["y1"]):int(bounds["y2"]), int(bounds["x1"]):int(bounds["x2"])] = 220
        recorded.append(SimpleNamespace(offset=at + index, frame=frame, objects=items, recording_path="main.mp4", exact_timestamp=exact_timestamp))
    samples = scene_sample_records(recorded, observed, 0, camera, source="recorded_main")
    qualification = {"trigger_source": "camera"}
    if include_policy:
        qualification["establishment_zone_policy"] = zones
    if confirmation:
        qualification["scene_confirmation"] = True
    event = store.add_event(
        camera, "motion", created_at=datetime.fromtimestamp(at if trigger_at is None else trigger_at, timezone.utc).isoformat(),
        snapshot_path=snapshot,
        objects_json=json.dumps([{**observed[-1], **(presentation or {})}, {"status": "scene_observations", "observations": observed, "samples": samples},
                                 {"status": "motion_qualification", "motion_qualification": qualification}]),
    )
    return event, samples


@pytest.mark.parametrize("case", ["gate", "locked", "context", "outside", "reverse"])
def test_delayed_activity_overlaps_quiet_window(tmp_path, case):
    store = EventStore(tmp_path)

    def motion(at, y=80):
        event, _ = commit(store, "gate", at, [[("car", box(x, y))] for x in (20, 50)], restricting())
        return store.scene_incident(event_id=event["id"])

    # First activity ends at 1001. The next trigger misses the deadline by 1.02s.
    if case == "reverse":
        late = motion(1045.5)
        first = motion(1000)
        assert store.scene_incident_version(late["incident_id"])["id"] == first["incident_id"]
        return
    first = motion(1000)
    second = motion(1047.02)
    older, newer = first["incident_id"], second["incident_id"]
    assert older != newer
    if case == "locked":
        with store._connect() as conn:
            conn.execute("update scene_episodes set boundary_locked=1 where incident_id=?", (older,))
    # A delayed sequence begins before expiry and qualifies after it.
    motion(1046.1 if case == "outside" else 1045.5, 40 if case == "context" else 80)
    assert store.scene_incident_version(newer)["id"] == (older if case == "gate" else newer)
    with store._connect() as conn:
        assert conn.execute("select max(last_activity_epoch) from scene_episodes").fetchone()[0] == pytest.approx(1048.02)
    if case == "gate":
        assert motion(1092)["incident_id"] == older


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("positions", [(20, 35, 50), (20, 35, 50, 65)])
def test_earlier_frames_connect_without_advancing_activity(tmp_path, reverse, positions):
    store = EventStore(tmp_path)
    frames = [[("car", box(x, 80))] for x in (20, 50)]
    if not reverse:
        first, _ = commit(store, "gate", 1000, frames, restricting())
    second, _ = commit(store, "gate", 1047.5, frames, restricting())
    newer = store.scene_incident(event_id=second["id"])["incident_id"]
    samples = recorded_frames("gate", 1045.5, [[("car", box(x, 80))] for x in positions])
    later_looks(store, second, samples, restricting())
    if reverse:
        store = EventStore(tmp_path)
        first, _ = commit(store, "gate", 1000, frames, restricting())
    older = store.scene_incident(event_id=first["id"])["incident_id"]
    assert older != newer
    assert store.scene_incident_version(newer)["id"] == older
    with store._connect() as conn:
        assert conn.execute("select max(last_activity_epoch) from scene_episodes").fetchone()[0] == 1048.5


def test_refinement_past_newer_incident_keeps_original_id(tmp_path):
    store = EventStore(tmp_path)
    frames = [[("car", box(x, 80))] for x in (20, 50)]
    first, _ = commit(store, "gate", 1000, frames, restricting())
    second, _ = commit(store, "gate", 1046.5, frames, restricting())
    older, newer = [store.scene_incident(event_id=e["id"])["incident_id"] for e in (first, second)]
    assert older != newer
    samples = recorded_frames("gate", 1045.5, [[("car", box(x, 80))] for x in (20, 35, 50, 65)])
    later_looks(store, first, samples, restricting())
    for link in (older, newer):
        assert store.scene_incident_version(link)["id"] == older


def test_overlap_after_episode_rollover(tmp_path, monkeypatch):
    from survng.app.event_store import scenes

    monkeypatch.setattr(scenes, "MAX_SCENE_EPISODE_SECONDS", 60)
    store = EventStore(tmp_path)
    frames = [[("car", box(x, 80))] for x in (20, 50)]
    def motion(at):
        event, _ = commit(store, "gate", at, frames, restricting())
        return store.scene_incident(event_id=event["id"])

    older = motion(1000)["incident_id"]
    motion(1040)
    assert len(motion(1080)["episodes"]) == 2
    newer = motion(1127)["incident_id"]
    assert newer != older
    assert motion(1125.5)["incident_id"] == older
    assert store.scene_incident_version(newer)["id"] == older


def test_long_activity_links_each_sample_to_one_decision_and_its_start(tmp_path):
    store = EventStore(tmp_path)
    event, _ = commit(store, "gate", 1000, [[("car", box(x, 80))] for x in (20, 50)], restricting())
    # Each save overlaps the last one. The first
    # shows the activity starting before the event's own two samples.
    for step in range(25):
        frames = [[("car", box(20 + (step * 2 + i) * 15 % 90, 80))] for i in range(3)]
        samples = recorded_frames("gate", 999 + step * 2, frames)
        later_looks(store, event, samples, restricting())
    with store._connect() as conn:
        links = [row[0] for row in conn.execute(
            "select count(*) from scene_decision_samples group by decision_id")]
        newest = conn.execute(
            "select d.* from scene_activity_decisions d join scene_event_establishment e on e.decision_id=d.id"
        ).fetchone()
        captured = [row[0] for row in conn.execute(
            "select s.captured_epoch from scene_decision_samples d join acquired_samples s on s.id=d.sample_id "
            "where d.decision_id=? order by s.captured_epoch", (newest["id"],))]
        unlinked = conn.execute("select count(*) from acquired_samples s where not exists("
                                "select 1 from acquired_sample_events e where e.sample_id=s.id)").fetchone()[0]
    assert len(links) > 20
    # Three samples of this save, two of the event and the one at the start.
    assert max(links) <= 6
    assert json.loads(newest["evidence_json"])["start_epoch"] == captured[0] == 999
    assert captured[-1] == 1049
    assert not unlinked


@pytest.mark.parametrize("failed_id", ["sample-0", "sample-~"])
def test_activity_start_is_carried_by_completed_captures(tmp_path, failed_id):
    store = EventStore(tmp_path)
    # The first look shows the activity starting before the event's own samples.
    event, _ = commit(store, "gate", 1000, [[("car", box(x, 80))] for x in (20, 50)], restricting())
    opening = recorded_frames("gate", 999, [[("car", box(x, 80))] for x in (80, 20, 50)])
    # Discovery also saw that moment. Another recorded read of it failed, and
    # the failed read's ID can sort on either side.
    second = {**opening[0], "id": "sample-second", "observations": [], "metadata": {"source": "live_discovery"}}
    failed = {**second, "id": failed_id, "status": "failed",
              "metadata": {"source": "recorded_main", "reason": "recorded_frame_unavailable"}}
    later = recorded_frames("gate", 1001, [[("car", box(x, 80))] for x in (50, 80, 20)])
    starts = []
    for samples in ([*opening, second, failed], later):
        later_looks(store, event, samples, restricting())
        with store._connect() as conn:
            decision = conn.execute(
                "select d.* from scene_activity_decisions d join scene_event_establishment e on e.decision_id=d.id "
                "where e.event_id=?", (event["id"],)).fetchone()
            assert json.loads(decision["evidence_json"])["start_epoch"] == 999
            starts.append({(row["id"], row["status"]) for row in conn.execute(
                "select s.id,s.status from scene_decision_samples l join acquired_samples s on s.id=l.sample_id "
                "where l.decision_id=? and s.captured_epoch=999", (decision["id"],))})
    complete = {(sample_id, status) for sample_id, status in starts[0] if status == "complete"}
    assert len(complete) == 2
    assert starts == [complete | {(failed_id, "failed")}, complete]


def test_late_overlap_does_not_reopen_expired_incident(tmp_path):
    store = EventStore(tmp_path)
    frames = [[("car", box(x, 80))] for x in (20, 50)]
    later, _ = commit(store, "gate", 1045.5, frames, restricting())
    store.settle_scene_incidents(1100)
    earlier, _ = commit(store, "gate", 1000, frames, restricting())
    result = store.scene_incident(event_id=later["id"])
    assert result["incident_id"] == store.scene_incident(event_id=earlier["id"])["incident_id"]
    assert result["state"] == "complete"


@pytest.mark.parametrize("confirmation", ["deadline", "later_pass"])
def test_overlap_rechecked_when_held_activity_is_confirmed(tmp_path, monkeypatch, confirmation):
    from survng.app.event_store import scene_admission
    from tests.test_parked_double_check_store import HELD

    store = EventStore(tmp_path)
    frames = [[("car", box(x, 80))] for x in (20, 50)]
    first, _ = commit(store, "gate", 1000, frames, restricting())
    second, _ = commit(store, "gate", 1047, frames, restricting())
    prior = scene_admission.evaluate_scene_establishment
    held = dict(HELD, support_epoch=1046.5, deadline_epoch=1055)
    monkeypatch.setattr(scene_admission, "evaluate_scene_establishment",
                        lambda *a, **kw: dict(prior(*a, **kw), provisional=held))
    bridge, samples = commit(store, "gate", 1045.5, frames, restricting())
    older, newer = [store.scene_incident(event_id=e["id"])["incident_id"] for e in (first, second)]
    assert older != newer
    if confirmation == "deadline":
        store.settle_scene_incidents(1056)
    else:
        monkeypatch.setattr(scene_admission, "resolve_provisional_support", lambda *_: "confirm")
        later_looks(store, bridge, samples, None)
    assert store.scene_incident_version(newer)["id"] == older


def test_ignore_only_physical_movement_is_retained_without_an_incident(tmp_path):
    store = EventStore(tmp_path)
    zones = restricting()
    event, _ = commit(store, "gate", 1000, [[("car", box(20, 40))], [("car", box(40, 40))]], zones, label="car", track="car")
    assert store.scene_incident(event_id=event["id"]) is None
    with store._connect() as conn:
        assert conn.execute("select count(*) from acquired_observations").fetchone()[0] >= 2
        assert conn.execute("select count(*) from scene_incidents").fetchone()[0] == 0
        decision = conn.execute("select reason,verdict from scene_activity_decisions").fetchone()
    assert decision["verdict"] == "unsupported" and decision["reason"] == "ignored_zone"
    restarted = EventStore(tmp_path)
    with restarted._connect() as conn:
        assert conn.execute("select count(*) from scene_incidents").fetchone()[0] == 0
        assert conn.execute("select count(*) from acquired_observations").fetchone()[0] >= 2


def test_eligible_movement_contains_ignored_uncertain_and_stationary_objects(tmp_path):
    store = EventStore(tmp_path)
    zones = restricting()
    frames = [
        [("person", box(20, 80)), ("car", box(20, 40))],
        [("person", box(50, 80)), ("car", box(20, 40))],
    ]
    event, samples = commit(store, "gate", 1000, frames, zones, confidence=0.2, alert=False)
    incident = store.scene_incident(event_id=event["id"])
    assert incident["establishment"]["status"] == "established"
    assert incident["establishment"]["reason"] == "eligible_zone_activity"
    assert {item["label"] for item in incident["scene_objects"]} == {"person", "car"}
    assert not any(decision["eligible"] for item in incident["alert_decisions"] for decision in item["objects"])
    assert incident["establishment"]["zone_interpretation"]["ignored_observation_ids"]
    before = [tuple(row) for row in store._connect().execute("select id,captured_epoch,payload_json from acquired_observations order by id")]
    add_recorded_looks(store, event["id"], [], samples)
    with store._connect() as conn:
        assert [tuple(row) for row in conn.execute("select id,captured_epoch,payload_json from acquired_observations order by id")] == before
        assert conn.execute("select count(*) from scene_incidents").fetchone()[0] == 1
        assert conn.execute("select count(distinct object_id) from scene_observations").fetchone()[0] == 2


def test_ignored_movement_does_not_prolong_past_the_inactivity_grace(tmp_path):
    store = EventStore(tmp_path)
    zones = restricting()
    first, _ = commit(store, "gate", 1000, [[("person", box(20, 80))], [("person", box(50, 80))]], zones)
    incident = store.scene_incident(event_id=first["id"])
    activity = datetime.fromisoformat(incident["episodes"][0]["last_activity_at"]).timestamp()
    ignored, _ = commit(store, "gate", activity + 20, [[("car", box(20, 40))], [("car", box(50, 40))]], zones, label="car", track="car")
    during = store.scene_incident(event_id=first["id"])
    assert datetime.fromisoformat(during["episodes"][0]["last_activity_at"]).timestamp() == pytest.approx(activity)
    assert "car" in {item["label"] for item in during["scene_objects"]}
    assert store.scene_incident(event_id=ignored["id"]) is None
    store.settle_scene_incidents(activity + DEFAULT_INCIDENT_GAP_SECONDS + 1)
    assert store.scene_incident(event_id=first["id"])["state"] == "complete"
    late, _ = commit(store, "gate", activity + DEFAULT_INCIDENT_GAP_SECONDS + 30, [[("truck", box(20, 40))], [("truck", box(50, 40))]], zones, label="truck", track="truck")
    settled = store.scene_incident(event_id=first["id"])
    assert settled["state"] == "complete"
    assert "truck" not in {item["label"] for item in settled["scene_objects"]}
    assert store.scene_incident(event_id=late["id"]) is None
    with store._connect() as conn:
        assert conn.execute("select count(*) from acquired_observations where payload_json like '%truck%'").fetchone()[0] >= 2


def test_track_crossing_from_ignore_to_eligible_keeps_one_identity(tmp_path):
    store = EventStore(tmp_path)
    event, _ = commit(
        store, "gate", 1000,
        [[("person", box(20, 40))], [("person", box(20, 80))]],
        restricting(), track="walker",
    )
    incident = store.scene_incident(event_id=event["id"])
    assert len(incident["scene_objects"]) == 1
    assert len(incident["scene_objects"][0]["observations"]) == 2
    corrected = store.correct_scene_incident(incident["id"], incident["revision"], {
        "operation": "label", "object_id": incident["scene_objects"][0]["id"], "label": "resident",
    })
    assert corrected["scene_objects"][0]["label"] == "resident"
    assert len(store.scene_incident(event_id=event["id"])["scene_objects"][0]["observations"]) == 2


def test_disabled_zone_notifications_still_establish_and_do_not_notify(tmp_path):
    store = EventStore(tmp_path)
    zones = policy(zone("Road", "incident", 0.5, 1, notifications=False))
    event, _ = commit(store, "gate", 1000, [[("car", box(20, 80))], [("car", box(50, 80))]], zones, label="car", track="car", alert=True, named=["Road"], confidence=0.8)
    incident = store.scene_incident(event_id=event["id"])
    assert incident["establishment"]["status"] == "established"
    manager = manager_with_mocks()
    manager.config.cameras[0].zones = [DetectionZone(name="Road", behavior="incident", notifications_enabled=False, points=[
        {"x": 0, "y": 0.5}, {"x": 1, "y": 0.5}, {"x": 1, "y": 1}, {"x": 0, "y": 1},
    ])]
    manager.config.integration_notifications.enabled = True
    manager.config.mqtt.enabled = True
    manager.config.mqtt.incident_events_enabled = True
    payload = {
        "schema_version": 3, "historical": False, "camera_id": "gate", "incident_id": incident["id"],
        "events": [{"id": event["id"], "camera_id": "gate"}],
        "alert_decisions": incident["alert_decisions"],
    }
    assert manager.incident_notification_allowed(payload) is False
    manager._publish_incident_notification(payload)
    assert manager.mqtt.publish.called is False


def test_cross_camera_identity_requires_eligible_activity_on_the_admitted_camera(tmp_path):
    store = EventStore(tmp_path)
    eligible = policy(zone("Yard", "incident", 0.5, 1))
    ignored = policy(zone("NoMotion", "ignore", 0, 1))
    first, _ = commit(store, "gate", 1000, [[("person", box(20, 80))], [("person", box(50, 80))]], eligible)
    second, _ = commit(store, "yard", 1010, [[("person", box(20, 40))], [("person", box(50, 40))]], ignored)
    identity = [{"identity_id": 7, "status": "confirmed", "name": "Resident"}]
    store.update_scene_identities(first["id"], identity)
    store.update_scene_identities(second["id"], identity)
    assert store.scene_incident(event_id=second["id"]) is None
    assert store.scene_incident(event_id=first["id"])["camera_ids"] == ["gate"]
    third, _ = commit(store, "yard", 1020, [[("person", box(20, 80))], [("person", box(50, 80))]], eligible, track="other")
    store.update_scene_identities(third["id"], identity)
    assert set(store.scene_incident(event_id=first["id"])["camera_ids"]) == {"gate", "yard"}


def test_camera_notice_without_a_box_does_not_establish_when_zones_restrict(tmp_path):
    store = EventStore(tmp_path)
    event = store.add_event("gate", "motion", created_at=datetime.fromtimestamp(1000, timezone.utc).isoformat(), objects_json=json.dumps([
        {"status": "motion_qualification", "motion_qualification": {"trigger_source": "camera", "establishment_zone_policy": restricting()}},
    ]))
    assert store.scene_incident(event_id=event["id"]) is None
    with store._connect() as conn:
        decision = conn.execute("select reason from scene_activity_decisions").fetchone()
        assert decision["reason"] == "insufficient_spatial_evidence"
        assert conn.execute("select count(*) from acquired_samples").fetchone()[0] == 1


def recorded_frames(camera, at, frames, *, track="subject"):
    observed = []
    recorded = []
    for index, boxes in enumerate(frames):
        items = []
        for item_index, (item_label, item_box) in enumerate(boxes):
            item = {
                "label": item_label, "confidence": 0.8, "alert_eligible": False, "incident_eligible": False,
                "box": item_box, "detection_frame_width": 160, "detection_frame_height": 100,
                "scene_track_key": track if item_index == 0 else f"{track}-{item_index}",
                "captured_at_epoch": at + index, "frame_source": "recorded_main",
            }
            items.append(item)
            observed.append(item)
        frame = np.zeros((100, 160, 3), dtype=np.uint8)
        for item in items:
            bounds = item["box"]
            frame[int(bounds["y1"]):int(bounds["y2"]), int(bounds["x1"]):int(bounds["x2"])] = 220
        recorded.append(SimpleNamespace(offset=at + index, frame=frame, objects=items, recording_path="main.mp4", exact_timestamp=True))
    return scene_sample_records(recorded, observed, 0, camera, source="recorded_main")


def later_looks(store, event, samples, zones):
    add_recorded_looks(store, event["id"], [item for sample in samples for item in sample["observations"]],
                       samples, zone_policy=zones)


def test_later_looks_in_an_ignored_zone_do_not_prolong_activity(tmp_path):
    store = EventStore(tmp_path)
    zones = restricting()
    event, _ = commit(
        store, "gate", 1000, [[("car", box(20, 40))], [("car", box(40, 40))]], zones,
        label="car", track="car", include_policy=False,
    )
    incident = store.scene_incident(event_id=event["id"])
    assert incident["establishment"]["reason"] == "video_verified_activity"
    activity = datetime.fromisoformat(incident["episodes"][0]["last_activity_at"]).timestamp()
    samples = recorded_frames("gate", activity + 20, [[("car", box(20, 40))], [("car", box(50, 40))]], track="later")
    assert evaluate_scene_activity(samples)["status"] == "supported"
    assert evaluate_scene_establishment(samples, policy=zones)["status"] == "unsupported"
    later_looks(store, event, samples, zones)
    during = store.scene_incident(event_id=event["id"])
    assert datetime.fromisoformat(during["episodes"][0]["last_activity_at"]).timestamp() == pytest.approx(activity)
    assert during["establishment"]["reason"] == "video_verified_activity"
    with store._connect() as conn:
        stored = json.loads(conn.execute("select objects_json from events where id=?", (event["id"],)).fetchone()[0])
        qualification = next(item["motion_qualification"] for item in stored if item.get("status") == "motion_qualification")
        retained = conn.execute("select count(*) from acquired_observations").fetchone()[0]
    assert qualification["establishment_zone_policy"]["zones"][0]["name"] == "NoMotion"
    assert retained >= 4
    later_looks(store, event, samples, zones)
    with store._connect() as conn:
        assert conn.execute("select count(*) from acquired_observations").fetchone()[0] == retained
        assert conn.execute("select count(*) from scene_incidents").fetchone()[0] == 1
    store.settle_scene_incidents(activity + DEFAULT_INCIDENT_GAP_SECONDS + 1)
    assert store.scene_incident(event_id=event["id"])["state"] == "complete"


def test_priority_follows_supporting_subject_and_peak_across_cameras(tmp_path):
    store = EventStore(tmp_path)
    road_rule = {"label": "car", "priority": "low", "targets": [
        {"camera_id": camera, "zone": "Road"} for camera in ("back-left", "back-middle", "back-right")]}
    drive_rule = {"label": "car", "priority": "high", "targets": [
        {"camera_id": camera, "zone": "Driveway"} for camera in ("gate", "lower-garage")]}
    for rule in (road_rule, drive_rule):
        store.save_incident_priority_rule(rule)

    road = policy(zone("Road", "incident", 0, 1, notifications=False))
    driveway = policy(zone("Driveway", "incident", 0, 1))
    cars = [[("car", box(10, 80))], [("car", box(55, 80))]]
    # A car parked beside the moving person remains in the incident's roster.
    walker = [[("person", box(10, 70)), ("car", box(110, 90))],
              [("person", box(55, 70)), ("car", box(110, 90))]]
    def observed(camera, at, frames, zones):
        event, _ = commit(store, camera, at, frames, zones, confidence=0.85)
        incident = store.scene_incident(event_id=event["id"])
        assert store.incident_priority_for_event(event["id"]) == incident["priority"]
        return incident

    passing = observed("back-left", 1000, cars, road)
    driveway_car = observed("gate", 1001, cars, driveway)
    passing_person = observed("back-right", 1200, walker, road)
    driveway_person = observed("lower-garage", 1250, walker, driveway)
    assert passing["priority"] == "low" and "Road" in passing["priority_reason"]
    assert driveway_car["priority"] == "high" and "gate" in driveway_car["priority_reason"]
    for incident in (passing_person, driveway_person):
        assert incident["priority"] == "normal"
        assert {o["label"] for o in incident["scene_objects"]} == {"person", "car"}
        assert {c["label"] for c in incident["priority_candidates"]} == {"person"}
    assert [c["id"] for c in store.list_scene_incident_cards(priority="high", limit=1)] == [driveway_car["id"]]
    assert store.count_scene_incidents(priority="normal") == 2
    assert [r["incident_id"] for r in store.preview_incident_priority(drive_rule)["matches"]] == [driveway_car["id"]]

    merged = store.correct_scene_incident(passing["id"], passing["revision"], {
        "operation": "merge", "incident_ids": [driveway_car["id"]],
        "expected_revisions": {driveway_car["id"]: driveway_car["revision"]}})
    assert merged["priority"] == "high"
    assert store.incident_priority_for_event(passing["representative_event_id"]) == "high"
    again = EventStore(tmp_path)
    notification = next(item for item in again.list_scene_incident_notifications() if item["id"] == merged["id"])
    assert notification["priority"] == "high" and "Driveway" in notification["priority_reason"]
    assert "priority_candidates" not in notification
    split = again.correct_scene_incident(merged["id"], merged["revision"], {
        "operation": "split", "episode_ids": [p["id"] for p in merged["episodes"] if p["camera_id"] == "gate"]})
    assert split["priority"] == "low"
    assert again.incident_priority_for_event(passing["representative_event_id"]) == "low"
    assert len(again.list_scene_incident_cards(priority="high")) == 1


def test_priority_overlapping_rules_and_unmatched_activity_on_the_same_camera(tmp_path):
    store = EventStore(tmp_path)
    zones = policy(zone("Road", "incident", 0, 1), zone("Driveway", "incident", 0, 1, x0=0.55))
    for name, level in [("Road", "low"), ("Driveway", "high")]:
        store.save_incident_priority_rule({"label": "car", "priority": level,
                                           "targets": [{"camera_id": "gate", "zone": name}]})

    def move(at, label, start, end):
        event, _ = commit(store, "gate", at, [[(label, box(start, 75))], [(label, box(end, 75))]],
                          zones, confidence=0.9)
        return store.scene_incident(event_id=event["id"])

    first = move(1000, "car", 5, 45)
    second = move(1008, "person", 5, 45)
    third = move(1015, "car", 88, 123)
    last = move(1023, "car", 5, 45)
    assert len({i["id"] for i in (first, second, third, last)}) == 1
    assert [i["priority"] for i in (first, second, third, last)] == ["low", "normal", "high", "high"]
    assert last["priority_reason"] == third["priority_reason"]


def pictured_car(store, at, place, *, framed=False, picture=True, camera="gate", **overrides):
    presentation = {"snapshot_primary_subject": True, "snapshot_edge_clearance_ratio": .15 if framed else 0,
                    "snapshot_subject_area_ratio": .2 if framed else .05, **overrides}
    event, _ = commit(store, camera, at, [[("car", box(10, 80))], [("car", box(55, 80))]],
                      policy(zone(place, "incident", 0, 1)), named=[place], alert=True, confidence=.85,
                      snapshot=f"snapshots/{at}.webp" if picture else "", presentation=presentation)
    return event["id"]


def assert_priority_cover(store, event_id, priority, expected):
    detail = store.scene_incident(event_id=event_id)
    card, = store.list_scene_incident_cards(incident_ids=[detail["id"]])
    notice = next(n for n in store.list_scene_incident_notifications() if n["id"] == detail["id"])
    for view in (detail, card, notice):
        assert view["priority"] == priority
        assert view["representative_event_id"] == expected
        assert view.get("snapshot_observation_id") == detail.get("snapshot_observation_id")
        assert view["snapshot_captured_at"] == detail["snapshot_captured_at"]
    return detail


def test_priority_cover_escalates_before_framing_and_survives_rule_changes(tmp_path):
    store = EventStore(tmp_path)
    road_rule = store.save_incident_priority_rule({"label": "car", "priority": "low",
                                                  "targets": [{"camera_id": "gate", "zone": "Road"}]})
    yard_rule = store.save_incident_priority_rule({"label": "car", "priority": "high",
                                                  "targets": [{"camera_id": "gate", "zone": "Yard"}]})
    road = pictured_car(store, 1000, "Road", framed=True)
    assert_priority_cover(store, road, "low", road)
    drive = pictured_car(store, 1008, "Driveway")
    medium = assert_priority_cover(store, road, "normal", drive)
    assert "Driveway" in medium["priority_reason"]
    yard = pictured_car(store, 1016, "Yard")
    assert_priority_cover(store, road, "high", yard)
    pictured_car(store, 1024, "Road", framed=True)
    store.save_incident_priority_rule({**road_rule, "priority": "high"}, road_rule["id"])
    store.delete_incident_priority_rule(yard_rule["id"])
    assert_priority_cover(EventStore(tmp_path), road, "high", yard)
    store.save_incident_priority_rule(yard_rule)
    better = pictured_car(store, 1032, "Yard", framed=True)
    assert_priority_cover(store, road, "high", better)


def test_upgrade_keeps_legacy_peak_and_does_not_infer_old_image_ranks(tmp_path):
    store = EventStore(tmp_path)
    road = pictured_car(store, 1000, "Road", framed=True)
    pictured_car(store, 1008, "Driveway")
    with store._connect() as conn:
        conn.execute("alter table scene_priority_observations drop column priority_rank")
    store.save_incident_priority_rule({"label": "car", "priority": "high",
                                       "targets": [{"camera_id": "gate", "zone": "Driveway"}]})
    upgraded = EventStore(tmp_path)
    assert_priority_cover(upgraded, road, "normal", road)
    with upgraded._connect() as conn:
        assert conn.execute("select count(priority_rank) from scene_priority_observations").fetchone()[0] == 0
    new = pictured_car(upgraded, 1016, "Driveway")
    assert_priority_cover(upgraded, road, "high", new)


@pytest.mark.parametrize("rejection", [
    {"semantic_final_admission": "rejected", "incident_admission_reason": "insufficient_qualifying_confirmations"},
    {"temporal_consensus": False, "incident_ineligible_reasons": ["temporal_unconfirmed"]},
])
def test_final_rejection_vetoes_raw_driveway_activity_for_priority(tmp_path, rejection):
    store = EventStore(tmp_path)
    store.save_incident_priority_rule({"label": "car", "priority": "low",
                                       "targets": [{"camera_id": "gate", "zone": "Road"}]})
    road = pictured_car(store, 1000, "Road")
    rejected = pictured_car(store, 1008, "Driveway", framed=True, incident_eligible=False,
                            alert_eligible=False, **rejection)
    detail = assert_priority_cover(store, road, "low", road)
    assert rejected in detail["event_ids"]
    assert {c["zone"] for c in detail["priority_candidates"]} == {"Road"}
    assert not store.preview_incident_priority({"label": "car", "priority": "high",
                                               "targets": [{"camera_id": "gate", "zone": "Driveway"}]})["matches"]


def test_confirmed_priority_supersedes_provisional_ineligibility(tmp_path):
    store = EventStore(tmp_path)
    store.save_incident_priority_rule({"label": "car", "priority": "low",
                                       "targets": [{"camera_id": "gate", "zone": "Road"}]})
    road = pictured_car(store, 1000, "Road", framed=True)
    drive, _ = commit(store, "gate", 1008, [[("car", box(10, 80))], [("car", box(55, 80))]],
                      policy(zone("Driveway", "incident", 0, 1)), named=["Driveway"], alert=False,
                      confidence=.85, snapshot="snapshots/drive.webp",
                      presentation={"incident_eligible": True, "alert_eligible": True})
    assert_priority_cover(store, road, "normal", drive["id"])


@pytest.mark.parametrize("visible", [True, False])
def test_promoted_image_preserves_its_subjects_priority(tmp_path, visible):
    store = EventStore(tmp_path)
    store.save_incident_priority_rule({"label": "car", "priority": "high",
                                       "targets": [{"camera_id": "gate", "zone": "Driveway"}]})
    road = pictured_car(store, 1000, "Road", framed=True)
    drive = pictured_car(store, 1008, "Driveway", provisional_detection=True, frame_captured_at_epoch=1009,
                         snapshot_visible=visible)
    main = {"label": "car", "confidence": .95, "box": {"x1": 350, "y1": 350, "x2": 650, "y2": 650},
            "temporal_consensus": True}
    assert store.promote_refinement_cover(
        drive, snapshot_path="snapshots/main.webp", recording_path="", captured_at=1009,
        frame_width=1920, frame_height=1080, cover_objects=[main], source="recorded_main", timestamp_exact=True)
    detail = assert_priority_cover(store, road, "high", drive)
    assert not detail.get("snapshot_observation_id")
    assert store.list_scene_incident_cards()[0]["_cover_file"] == "snapshots/main.webp"


def test_rejected_label_outlier_does_not_veto_confirmed_track(tmp_path):
    from survng.app.scene_identity import observation_identity

    # The selected frame called the car a truck. Consensus reports the
    # winning label on both the rejected box and a confirmed off-cover box.
    raw = [dict(label=label, box=box(10 + i, 80), captured_at_epoch=1000 + i,
                scene_track_key="vehicle", snapshot_visible=i == 2)
           for i, label in enumerate(("car", "car", "truck"))]
    rejected = dict(raw[2], label="car", incident_eligible=False, temporal_consensus=False,
                    incident_ineligible_reasons=["temporal_unconfirmed"])
    confirmed = dict(raw[1], incident_eligible=True, temporal_consensus=True)
    vetoes = EventStore(tmp_path)._rejected_priority_sources(
        {"camera_id": "gate", "created_at": 1002},
        [rejected, confirmed, {"status": "scene_observations", "observations": raw}])
    assert observation_identity("gate", 1002, raw[2]) in vetoes
    for item in raw[:2]:
        assert observation_identity("gate", item["captured_at_epoch"], item) not in vetoes


def test_rejected_track_outside_the_cover_does_not_promote_another_car(tmp_path):
    store = EventStore(tmp_path)
    store.save_incident_priority_rule({"label": "car", "priority": "low",
                                       "targets": [{"camera_id": "gate", "zone": "Road"}]})
    road = pictured_car(store, 1000, "Road")
    # Consensus chose the first look as the off-cover detection. The movement
    # decision also uses the second look, linked only by the raw track key.
    commit(store, "gate", 1008, [[("car", box(10, 80))], [("car", box(55, 80))]],
           policy(zone("Driveway", "incident", 0, 1)), alert=True, confidence=.85,
           presentation={"box": box(10, 80), "captured_at_epoch": 1008, "snapshot_visible": False,
                         "scene_track_key": None, "semantic_final_admission": "rejected",
                         "incident_eligible": False, "alert_eligible": False})
    assert_priority_cover(store, road, "low", road)


def test_priority_cover_falls_back_when_highest_has_no_image(tmp_path):
    store = EventStore(tmp_path)
    store.save_incident_priority_rule({"label": "car", "priority": "high",
                                       "targets": [{"camera_id": "gate", "zone": "Yard"}]})
    road = pictured_car(store, 1000, "Road")
    pictured_car(store, 1008, "Yard", picture=False)
    assert_priority_cover(store, road, "high", road)


def test_priority_cover_follows_retained_frame_across_merge_and_split(tmp_path):
    store = EventStore(tmp_path)
    store.save_incident_priority_rule({"label": "car", "priority": "high",
                                       "targets": [{"camera_id": "garage", "zone": "Yard"}]})
    road = pictured_car(store, 1000, "Road", framed=True)
    yard = pictured_car(store, 1001, "Yard", camera="garage")
    # The original image is still retained as evidence after the event picture changes.
    with store._connect() as conn:
        conn.execute("update events set snapshot_path='', objects_json='[]',evidence_revision=7 where id=?", (yard,))
    a, b = (store.scene_incident(event_id=event) for event in (road, yard))
    merged = store.correct_scene_incident(a["id"], a["revision"], {
        "operation": "merge", "incident_ids": [b["id"]], "expected_revisions": {b["id"]: b["revision"]}})
    detail = assert_priority_cover(store, road, "high", yard)
    assert detail["snapshot_observation_id"] and detail["camera_id"] == "garage"
    assert detail["evidence_revision"] == 7
    manager = manager_with_mocks()
    manager.config.integration_notifications.base_url = "https://ha.example/survng"
    notice = manager.incident_notification_payload(store.list_scene_incident_notifications()[0])
    assert notice["snapshot_url"] == (
        f"https://ha.example/survng/api/incidents/observations/{detail['snapshot_observation_id']}/snapshot")
    assert store.list_scene_incident_cards()[0]["_cover_file"] == "snapshots/1001.webp"
    store.correct_scene_incident(merged["id"], merged["revision"], {
        "operation": "split", "episode_ids": [b["episodes"][0]["id"]]})
    assert_priority_cover(store, road, "normal", road)


def test_priority_uses_new_activity_while_preview_can_match_older_evidence(tmp_path):
    store = EventStore(tmp_path)
    places = policy(zone("Driveway", "incident", 0, 1))
    cars = [[("car", box(10, 80))], [("car", box(55, 80))]]
    event, samples = commit(store, "gate", 1000, cars, places)
    rule = {"label": "car", "priority": "high", "targets": [{"camera_id": "gate", "zone": "Driveway"}]}
    store.save_incident_priority_rule(rule)
    original = store.scene_incident(event_id=event["id"])
    assert original["priority"] == "normal"
    assert store.preview_incident_priority(rule)["matches"][0]["incident_id"] == original["id"]
    add_recorded_looks(store, event["id"], [], samples)
    assert store.scene_incident(event_id=event["id"])["priority"] == "normal"
    new, _ = commit(store, "gate", 1200, cars, places)
    assert store.scene_incident(event_id=new["id"])["priority"] == "high"


def test_generic_presence_cannot_raise_a_parked_car_or_lock_in_priority(tmp_path):
    store = EventStore(tmp_path)
    places = policy(zone("Road", "incident", 0, 1))
    store.save_incident_priority_rule({"label": "car", "priority": "low",
                                       "targets": [{"camera_id": "gate", "zone": "Road"}]})
    still = [[("car", box(30, 70))], [("car", box(30, 70))]]
    event, _ = commit(store, "gate", 1000, still, places, confirmation=False)
    opened = store.scene_incident(event_id=event["id"])
    assert opened["establishment"]["reason"] == "verified_camera_notice"
    assert opened["priority"] == "normal" and not opened["priority_candidates"]
    assert opened["priority_reason"].startswith("Medium ")
    assert store.incident_priority_for_event(event["id"]) is None
    moving = [[("car", box(10, 70))], [("car", box(55, 70))]]
    moved, _ = commit(store, "gate", 1010, moving, places)
    later = store.scene_incident(event_id=moved["id"])
    assert later["id"] == opened["id"] and later["priority"] == "low"


@pytest.mark.parametrize("upgrade", [False, True])
def test_later_looks_score_only_new_activity_when_priority_rules_change(tmp_path, upgrade):
    store = EventStore(tmp_path)
    driveway = policy(zone("Driveway", "incident", 0, 1))
    def frames(label):
        return [[(label, box(10, 70))], [(label, box(55, 70))]]

    event, _ = commit(store, "gate", 1000, frames("car"), driveway)
    assert store.scene_incident(event_id=event["id"])["priority"] == "normal"
    if upgrade:
        with store._connect() as conn:
            conn.execute("drop table scene_priority_observations")
            conn.execute("drop table scene_episode_priorities")
        store = EventStore(tmp_path)
    rule = {"label": "car", "priority": "high", "targets": [{"camera_id": "gate", "zone": "Driveway"}]}
    store.save_incident_priority_rule(rule)

    def look(at, label):
        samples = recorded_frames("gate", at, frames(label), track=f"{label}-{at}")
        later_looks(store, event, samples, driveway)
        return store.scene_incident(event_id=event["id"])

    # This decision supports both the new person and the earlier car.
    # Only the person first qualifies under the current rule.
    store = EventStore(tmp_path)
    assert look(1006, "person")["priority"] == "normal"
    assert look(1006, "person")["priority"] == "normal"
    assert look(1012, "car")["priority"] == "high"


def test_priority_matches_mixed_case_detector_labels_in_preview_and_assignment(tmp_path):
    store = EventStore(tmp_path)
    rule = {"label": "car", "priority": "high", "targets": [{"camera_id": "gate", "zone": "Driveway"}]}
    store.save_incident_priority_rule(rule)
    event, _ = commit(store, "gate", 1000, [[("Car", box(10, 70))], [("Car", box(55, 70))]],
                      policy(zone("Driveway", "incident", 0, 1)))
    incident = store.scene_incident(event_id=event["id"])
    assert incident["priority"] == "high"
    assert {c["label"] for c in incident["priority_candidates"]} == {"car"}
    assert store.preview_incident_priority(rule)["matches"][0]["incident_id"] == incident["id"]


def test_priority_allows_only_witnessed_exempt_stationary_people():
    from survng.app.event_store.incident_priority import qualifying_zones

    samples = physical(["person", "person"], [box(20, 80), box(20, 80)])
    samples[-1]["metadata"]["activity_witnesses"][0].update(
        kind="localized_motion", normalized_displacement=0.0004,
    )
    for sample in samples:
        sample["observations"][0]["activity_role"] = "scene_context"
        sample["metadata"]["confirmation_complete"] = True
    zones = dict(restricting(), stationary_subject_presence="ignore", object_activity_attribution="enforce",
                 stationary_person_suppression="exempt")
    decision = evaluate_scene_establishment(samples, policy=zones)
    assert decision["status"] == "supported"
    assert qualifying_zones(decision) == {"observation-1": ["Yard"]}
    assert not qualifying_zones({**decision, "physical_evidence": {}})
    zones["stationary_person_suppression"] = "suppress"
    assert not qualifying_zones(evaluate_scene_establishment(samples, policy=zones))


@pytest.mark.parametrize("window_days", [0, 1])
def test_semantic_priority_filters_before_limit(tmp_path, window_days):
    from survng.app.semantic_search import SemanticEvidence, SemanticIndex, SemanticModelIdentity

    store = EventStore(tmp_path)
    index = SemanticIndex(store.db_path)
    index.set_cache_window_days(window_days)
    identity = SemanticModelIdentity("test", "model", "preprocessing", 2)
    frames = [[("car", box(10, 80))], [("car", box(55, 80))]]
    events = {}
    for camera, level, count, vector in [("road", "low", 65, [1., 0.]), ("gate", "high", 1, [.8, .6])]:
        store.save_incident_priority_rule({"label": "car", "priority": level,
                                           "targets": [{"camera_id": camera, "zone": "Lane"}]})
        event, _ = commit(store, camera, 1000, frames, policy(zone("Lane", "incident", 0, 1)))
        events[level] = event["id"]
        records = [SemanticEvidence(event["id"], camera, event["created_at"], "object_crop", str(i),
                                    event["snapshot_path"], "car", evidence_revision=event["evidence_revision"])
                   for i in range(count)]
        index.upsert(records, [vector] * count, identity)

    def search(**filters):
        return [hit.event_id for hit in index.search([1., 0.], identity, limit=60, **filters)]

    assert search() == [events["low"]] * 60
    assert search(priority="high") == [events["high"]]
    assert search(priority="normal") == []
    assert search(priority="normal,high") == [events["high"]]
    assert search(priority="low,high") == [events["low"]] * 60

    # An event inherits the peak across the merged incident, even with a warm index.
    road = store.scene_incident(event_id=events["low"])
    gate = store.scene_incident(event_id=events["high"])
    store.correct_scene_incident(road["id"], road["revision"], {
        "operation": "merge", "incident_ids": [gate["id"]],
        "expected_revisions": {gate["id"]: gate["revision"]}})
    assert search(priority="high") == [events["low"]] * 60
    assert search(priority="low") == []


@pytest.mark.parametrize("order", ["forward", "reverse", "refinement"])
def test_road_motion_and_later_grass_activity_stay_separate(tmp_path, order):
    """Back Middle had a 44.896 s gap, including a motion-only Road tail."""
    store = EventStore(tmp_path, zone_alert_rules=lambda _: {"Road": True, "Grass": True})
    zones = policy(zone("Road", "incident", 0, .5), zone("Grass", "incident", .5, 1))
    crossing = [[("delivery_cart", box(x, 40))] for x in (20, 50)]
    walking = [[("visitor", box(x, 80))] for x in (20, 50)]

    def road():
        car, _ = commit(store, "gate", 990, crossing, zones, confidence=.9, alert=True, named=["Road"])
        qualification = {"trigger_source": "camera", "establishment_zone_policy": zones,
                         "features": {"motion_regions": [[.3, .1, .5, .4]]}}
        tail = store.add_event("gate", "motion", created_at=datetime.fromtimestamp(1000, timezone.utc).isoformat(),
                               objects_json=json.dumps([{"status": "motion_qualification", "motion_qualification": qualification}]))
        assert store.scene_incident(event_id=tail["id"])["incident_id"] == store.scene_incident(event_id=car["id"])["incident_id"]
        return car

    if order != "reverse":
        first = road()
    second, _ = commit(store, "gate", 1045.391 if order == "refinement" else 1044.896,
                       walking, zones, confidence=.9, alert=True, named=["Grass"])
    if order == "reverse":
        first = road()
    if order == "refinement":
        later_looks(store, second, recorded_frames("gate", 1044.896, walking + [[("visitor", box(80, 80))]]), zones)
    first_id, second_id = [store.scene_incident(event_id=event["id"])["incident_id"] for event in (first, second)]
    assert first_id != second_id
    assert store.scene_incident_version(second_id)["id"] == second_id
    alerts = [(entry["incident_id"], alert["zone"], alert["label"])
              for entry in store.scene_pending_notifications() for alert in entry["payload"].get("zone_alerts", [])]
    assert sorted(alerts) == sorted([(first_id, "Road", "delivery_cart"), (second_id, "Grass", "visitor")])


@pytest.mark.parametrize("order", list(permutations((0, 9, 22))))
@pytest.mark.parametrize("passenger", [False, True])
def test_road_and_lawn_activity_is_independent_of_admission_order(tmp_path, order, passenger):
    """A nearby person in the road can be a passenger. A walker on the lawn stays separate."""
    store = EventStore(tmp_path, zone_alert_rules=lambda _: {"Road": True, "Lawn": True})
    zones = policy(zone("Road", "incident", 0, .5), zone("Lawn", "incident", .5, 1))
    events = {}
    for offset in order:
        label = "person" if offset == 9 else "car"
        y, place = (80, "Lawn") if offset == 9 and not passenger else (40, "Road")
        event, _ = commit(store, "gate", 1000 + offset, [[(label, box(x, y))] for x in (20, 50)],
                          zones, confidence=.9, alert=True, named=[place])
        events[offset] = event["id"]

    incidents = {offset: store.scene_incident(event_id=key) for offset, key in events.items()}
    if passenger:
        assert len({incident["id"] for incident in incidents.values()}) == 1
        assert set(incidents[0]["event_ids"]) == set(events.values())
        return
    assert incidents[0]["id"] == incidents[22]["id"] != incidents[9]["id"]
    assert set(incidents[0]["event_ids"]) == {events[0], events[22]}
    assert incidents[9]["event_ids"] == [events[9]]
    alerts = {(entry["incident_id"], alert["zone"]) for entry in store.scene_pending_notifications()
              for alert in entry["payload"].get("zone_alerts", [])}
    assert alerts == {(incidents[0]["id"], "Road"), (incidents[9]["id"], "Lawn")}


@pytest.mark.parametrize("order", list(permutations((0, 9, 18))))
def test_passenger_crossing_zones_after_arrival_uses_both_sides_of_handoff(tmp_path, order):
    store = EventStore(tmp_path)
    zones = policy(zone("Road", "incident", 0, .5), zone("Lawn", "incident", .5, 1))
    events = []
    for offset in order:
        label, y = {0: ("car", 40), 9: ("person", 40), 18: ("person", 80)}[offset]
        event, _ = commit(store, "gate", 1000 + offset, [[(label, box(x, y))] for x in (20, 50)], zones)
        events.append(event["id"])
    incident, = store.list_scene_incidents()
    assert set(incident["event_ids"]) == set(events)


@pytest.mark.parametrize("order", list(permutations(range(3))))
def test_distant_same_zone_activity_cannot_supply_a_passenger_handoff(tmp_path, order):
    store = EventStore(tmp_path, zone_alert_rules=lambda _: {"Lane": True, "Dock": True})
    events = [None] * 3
    sent = []
    # A cart at the far left, then a courier on the right crossing onto the dock.
    for i in order:
        label, y, path = [("cart", 40, (4, 34)), ("courier", 40, (132, 102)), ("courier", 80, (103, 73))][i]
        events[i], _ = commit(store, "gate", 1000 + 9*i, [[(label, box(x, y))] for x in path], two_lanes(),
                              confidence=.95, alert=True, named=["Lane" if i < 2 else "Dock"])
        for pending in store.scene_pending_notifications():
            ids = [a["alert_id"] for a in pending["payload"].get("zone_alerts", ())]
            sent.extend(ids)
            store.acknowledge_scene_notification(pending["incident_id"], pending["revision"], zone_alert_ids=ids)
    reopened = EventStore(tmp_path, zone_alert_rules=lambda _: {"Lane": True, "Dock": True})
    cart, lane, dock = memberships(reopened, *events)
    assert cart != lane == dock
    assert len(sent) == len(set(sent)) == 3
    assert not reopened.scene_pending_notifications()


@pytest.mark.parametrize("order", list(permutations(range(3))))
def test_another_look_cannot_rejoin_disjoint_simultaneous_subjects(tmp_path, order):
    store = EventStore(tmp_path, zone_alert_rules=lambda _: {"Lane": True})
    events = [None] * 3
    for i in order:
        at, path = [(1000, (6, 36)), (1000, (135, 105)), (1004, (105, 90))][i]
        events[i], _ = commit(store, "gate", at, [[("porter", box(x, 40))] for x in path], two_lanes(),
                              confidence=.95, alert=True, named=["Lane"])
    first, second, later = memberships(store, *events)
    assert first != second
    assert later in (first, second)
    alerts = [a["alert_id"] for p in store.scene_pending_notifications() for a in p["payload"].get("zone_alerts", ())]
    assert len(alerts) == len(set(alerts)) == 2


@pytest.mark.parametrize("exact", [(False, True), (True, False), (False, False)])
@pytest.mark.parametrize("second_label,delay", [("porter", 0), ("parcel-cart", 7)])
def test_nominal_seek_times_cannot_split_a_camera_run(tmp_path, exact, second_label, delay):
    store = EventStore(tmp_path, zone_alert_rules=lambda _: {"Lane": True})
    events = [commit(store, "gate", at, [[(label, box(x, 40))] for x in path], two_lanes(),
                     confidence=.95, alert=True, named=["Lane"], exact_timestamp=trusted)[0]
              for trusted, (label, at, path) in zip(exact, [
                  ("porter", 1000, (6, 36)), (second_label, 1000 + delay, (135, 105))])]
    first, second = memberships(store, *events)
    assert first == second
    alerts = [a["alert_id"] for p in store.scene_pending_notifications() for a in p["payload"].get("zone_alerts", ())]
    assert len(alerts) == len(set(alerts)) == len({"porter", second_label})


@pytest.mark.parametrize("exact", [True, False])
def test_another_analysis_of_the_same_box_cannot_change_timing_precision(tmp_path, exact):
    store = EventStore(tmp_path, zone_alert_rules=lambda _: {"Lane": True})
    first, samples = commit(store, "gate", 1000, [[("porter", box(x, 40))] for x in (6, 36)],
                            two_lanes(), confidence=.95, alert=True, named=["Lane"], exact_timestamp=exact)
    store.acquire_scene_sample(sample_id="another-pass", camera_id="gate", captured_epoch=1001,
                               source="recorded_main", status="complete", observations=samples[-1]["observations"],
                               metadata={"frame_timestamp_exact": not exact})
    second, _ = commit(store, "gate", 1000, [[("porter", box(x, 40))] for x in (135, 105)],
                       two_lanes(), confidence=.95, alert=True, named=["Lane"])
    a, b = memberships(store, first, second)
    assert (a != b) is exact


@pytest.mark.parametrize("flag", [{"frame_timestamp_exact": False}, {"decoder_damage": True}])
def test_earlier_unreliable_copy_cannot_revoke_exact_timing(tmp_path, flag):
    store = EventStore(tmp_path, zone_alert_rules=lambda _: {"Lane": True})
    frames = [[("porter", box(x, 40))] for x in (6, 36)]
    prior = recorded_frames("gate", 1000, frames)[-1]["observations"]
    prior[-1].update(flag)
    store.acquire_scene_sample(sample_id="earlier-pass", camera_id="gate", captured_epoch=1001,
                               source="recorded_main", status="complete", observations=prior,
                               metadata={"frame_timestamp_exact": True, **flag})
    first, _ = commit(store, "gate", 1000, frames, two_lanes(), confidence=.95, alert=True, named=["Lane"])
    second, _ = commit(store, "gate", 1000, [[("porter", box(x, 40))] for x in (135, 105)],
                       two_lanes(), confidence=.95, alert=True, named=["Lane"])
    a, b = memberships(store, first, second)
    assert a != b
    alerts = [a["alert_id"] for p in store.scene_pending_notifications() for a in p["payload"].get("zone_alerts", ())]
    assert len(alerts) == len(set(alerts)) == 2


@pytest.mark.parametrize("gap,second_path,together", [
    (0, (135, 105), False),   # Two disjoint subjects at the same instant.
    (0, (14, 44), True),      # A second analysis with a slightly different box.
    (13, (135, 105), True),   # A subject can cross the frame while occluded.
    (38, (120, 90), True),    # A turn alone cannot prove departure and return.
])
def test_single_subject_support_needs_compatible_position_at_same_instant(tmp_path, gap, second_path, together):
    store = EventStore(tmp_path, zone_alert_rules=lambda _: {"Lane": True})
    events = [commit(store, "gate", at, [[("porter", box(x, 40))] for x in path], two_lanes(),
                     confidence=.95, alert=True, named=["Lane"])[0]
              for at, path in [(1000, (6, 36)), (1000 + gap, second_path)]]
    first, second = memberships(store, *events)
    assert (first == second) is together
    alerts = [a["alert_id"] for p in store.scene_pending_notifications() for a in p["payload"].get("zone_alerts", ())]
    assert len(alerts) == len(set(alerts)) == (1 if together else 2)


@pytest.mark.parametrize("repeat", [1, 19])
def test_repeated_evidence_on_one_side_does_not_block_a_late_passenger(tmp_path, repeat):
    store = EventStore(tmp_path, zone_alert_rules=lambda _: {"Lane": True, "Dock": True})
    times = [0, 18, repeat, 9]
    events = []
    sent = []
    for t in times:
        events.append(crossing(store, 1000 + t, dock=t >= 18, label="forklift" if t < 9 else "courier"))
        for pending in store.scene_pending_notifications():
            ids = [a["alert_id"] for a in pending["payload"].get("zone_alerts", ())]
            sent.extend(ids)
            store.acknowledge_scene_notification(pending["incident_id"], pending["revision"], zone_alert_ids=ids)
    assert len(set(memberships(store, *events))) == 1
    assert len(sent) == len(set(sent)) == 3
    assert len(store.scene_incident(event_id=events[0]["id"])["playback_episodes"]) == 1


def test_two_people_in_one_zone_cannot_bridge_existing_incidents(tmp_path):
    store = EventStore(tmp_path)
    first = crossing(store, 1000)
    last = crossing(store, 1018, dock=True)
    pair, _ = commit(store, "gate", 1009, [
        [("courier", box(x, 40)), ("courier", box(x+70, 40))] for x in (20, 50)
    ], two_lanes())
    assert len(set(memberships(store, first, pair, last))) == 3


def test_competing_zone_handoffs_and_refinement_cannot_join_existing_incidents(tmp_path):
    store = EventStore(tmp_path)
    zones = policy(zone("Road", "incident", 0, 1))

    def frames(label):
        return [[(label, box(x, 40))] for x in (20, 50)]

    first, _ = commit(store, "gate", 1000, frames("car"), zones)
    second, _ = commit(store, "gate", 1018, frames("person"), zones)
    before = [store.scene_incident(event_id=e["id"])["id"] for e in (first, second)]
    assert len(set(before)) == 2
    later_looks(store, second, recorded_frames("gate", 1009, frames("person")), zones)
    assert [store.scene_incident(event_id=e["id"])["id"] for e in (first, second)] == before
    third, _ = commit(store, "gate", 1009, frames("dog"), zones)
    assert store.scene_incident(event_id=third["id"])["id"] not in before


@pytest.mark.parametrize("gap,label,y,joined", [
    (2, "courier", 80, False),  # Unrelated labels in disjoint named zones.
    (10, "courier", 80, False),
    (10, "courier", 40, True),  # Different subject in the same zone.
    (10.001, "courier", 40, False),
    (10, "forklift", 80, True),  # Same class crossing a zone boundary.
    (10.001, "forklift", 80, False),
    (20, "courier", 40, False),
    (20, "forklift", 80, False),
    (40, "forklift", 40, True),
])
def test_activity_continuity_uses_dynamic_label_and_zone(tmp_path, gap, label, y, joined):
    store = EventStore(tmp_path)
    zones = policy(zone("Lane", "incident", 0, .5), zone("Dock", "incident", .5, 1))
    first, _ = commit(store, "gate", 1000, [[("forklift", box(x, 40))] for x in (20, 50)], zones)
    # The same stationary object in the first zone is background, not a link.
    second, _ = commit(store, "gate", 1000 + gap,
                       [[(label, box(x, y)), ("forklift", box(110, 40))] for x in (20, 50)], zones)
    ids = [store.scene_incident(event_id=event["id"])["incident_id"] for event in (first, second)]
    assert (ids[0] == ids[1]) is joined


def test_returning_subject_does_not_merge_distinct_nearby_incidents(tmp_path):
    store = EventStore(tmp_path)
    zones = policy(zone("Lane", "incident", 0, .5), zone("Dock", "incident", .5, 1))

    def move(at, label, y):
        event, _ = commit(store, "gate", at, [[(label, box(x, y))] for x in (20, 50)], zones)
        return store.scene_incident(event_id=event["id"])["incident_id"]

    lane = move(1000, "forklift", 40)
    dock = move(1020, "courier", 80)
    assert lane != dock
    assert move(1022, "forklift", 40) == lane
    assert store.scene_incident_version(dock)["id"] == dock
    assert move(1024, "courier", 80) == dock


def test_empty_lead_in_cannot_turn_quiet_time_into_a_handoff(tmp_path):
    store = EventStore(tmp_path)
    zones = policy(zone("Lane", "incident", 0, .5), zone("Dock", "incident", .5, 1))
    first, _ = commit(store, "gate", 1000, [[("forklift", box(x, 40))] for x in (20, 50)], zones)
    second, _ = commit(store, "gate", 1020, [[("courier", box(x, 80))] for x in (20, 50)], zones)
    ids = [store.scene_incident(event_id=event["id"])["incident_id"] for event in (first, second)]
    assert ids[0] != ids[1]
    samples = recorded_frames("gate", 1009, [[]] * 10 + [[("courier", box(x, 80))] for x in (20, 50, 80)])
    later_looks(store, second, samples, zones)
    assert store.scene_incident_version(ids[1])["id"] == ids[1]


def two_lanes():
    return policy(zone("Lane", "incident", 0, .5), zone("Dock", "incident", .5, 1))


def lane_notice(store, at):
    qualification = {"trigger_source": "camera", "establishment_zone_policy": two_lanes(),
                     "features": {"motion_regions": [[.3, .1, .5, .4]]}}
    return store.add_event("gate", "motion", created_at=datetime.fromtimestamp(at, timezone.utc).isoformat(),
                           objects_json=json.dumps([{"status": "motion_qualification", "motion_qualification": qualification}]))


def crossing(store, at, *, dock=False, trigger_at=None, label=None):
    label = label or ("courier" if dock else "forklift")
    y, name = (80, "Dock") if dock else (40, "Lane")
    event, _ = commit(store, "gate", at, [[(label, box(x, y))] for x in (20, 50)], two_lanes(),
                      alert=True, confidence=.9, named=[name], trigger_at=trigger_at)
    return event


def memberships(store, *events):
    return [store.scene_incident(event_id=event["id"])["incident_id"] for event in events]


@pytest.mark.parametrize("same_zone", [True, False])
@pytest.mark.parametrize("middle,last,returns,joined", [
    (1009, 1020, False, True),  # The courier continues after a close handoff.
    (1005, 1020, True, True),   # The first subject returns, despite a closer nonmatching sighting.
    (1020, 1040, True, False),  # A separate incident between two sightings.
    (1020, 1022, True, False),  # Returning object outranks a handoff from a different class.
    (1008, 1016, False, True),  # A late arrival between two nearby episodes.
    (1020, 1020, True, True),   # A returning subject and a simultaneous handoff.
])
def test_confirmation_order_preserves_incidents_and_alerts(tmp_path, middle, last, returns, joined, same_zone):
    for order in permutations(range(3)):
        store = EventStore(tmp_path / "".join(map(str, order)), zone_alert_rules=lambda _: {"Lane": True, "Dock": True})
        events = [None] * 3
        for i in order:
            courier = i == 1 or (i == 2 and not returns)
            events[i] = crossing(store, (1000, middle, last)[i], dock=courier and not same_zone,
                                 label="courier" if courier else "forklift")
        first, second, third = memberships(store, *events)
        assert third == (first if returns else second), order
        assert (first == second) == (joined and same_zone), order
        alerts = [alert for item in store.scene_pending_notifications()
                  for alert in item["payload"].get("zone_alerts", [])]
        assert sorted((a["zone"], a["label"]) for a in alerts) == [
            ("Lane" if same_zone else "Dock", "courier"), ("Lane", "forklift")], order


def test_confirmed_handoff_ignores_late_trigger(tmp_path):
    store = EventStore(tmp_path)
    first = crossing(store, 997, trigger_at=1000)
    second = crossing(store, 1009, label="courier")
    before, after = memberships(store, first, second)
    assert before != after  # Last supported activity 998 and 1010, despite the later first notice.
    scene = store.scene_incident(event_id=first["id"])
    assert datetime.fromisoformat(scene["episodes"][0]["last_activity_at"]).timestamp() == 998


def test_late_start_compares_subjects_before_resolving_ambiguity(tmp_path):
    store = EventStore(tmp_path)
    lane = crossing(store, 1000)
    dock = crossing(store, 1020, dock=True)
    delayed = crossing(store, 1047.5)
    earlier, separate, later = memberships(store, lane, dock, delayed)
    assert len({earlier, separate, later}) == 3
    samples = recorded_frames("gate", 1045.5, [[("forklift", box(x, 40))] for x in (20, 35, 50, 65)])
    later_looks(store, delayed, samples, two_lanes())
    assert memberships(store, lane, dock, delayed) == [earlier, separate, earlier]
    assert store.scene_incident_version(later)["id"] == earlier


def test_ambiguous_motion_cannot_treat_two_empty_labels_as_an_object(tmp_path):
    for order in permutations(range(3)):
        store = EventStore(tmp_path / "".join(map(str, order)))
        events = [None] * 3
        for i in order:
            events[i] = crossing(store, 1020, dock=True) if i == 1 else lane_notice(store, 1000 + 20 * i)
        assert len(set(memberships(store, *events))) == 3, order


def test_late_object_replaces_unrelated_motion_continuation(tmp_path):
    store = EventStore(tmp_path)
    first = crossing(store, 1000)
    notice = lane_notice(store, 1020)
    original, initial = memberships(store, first, notice)
    assert original == initial
    store = EventStore(tmp_path)
    samples = recorded_frames("gate", 1020, [[("courier", box(x, 80))] for x in (20, 35, 50)])
    later_looks(store, notice, samples, two_lanes())
    left, right = memberships(store, first, notice)
    assert left == original and right != original
    assert store.scene_incident_version(f"incident-gate-{notice['id']}")["id"] == right
    later_looks(store, notice, samples, two_lanes())
    assert memberships(store, first, notice) == [left, right]


def test_late_confirmation_rechecks_entire_chain_of_handoffs(tmp_path):
    store = EventStore(tmp_path)
    dock = crossing(store, 1020, label="courier")
    returning = crossing(store, 1022)
    third = commit(store, "gate", 1025, [[("cart", box(x, 40))] for x in (20, 50)], two_lanes())[0]
    assert len(set(memberships(store, dock, returning, third))) == 1
    first = crossing(store, 1000)
    lane, separate, again, ambiguous = memberships(store, first, dock, returning, third)
    assert lane == again and len({lane, separate, ambiguous}) == 3


@pytest.mark.parametrize("late_lane", [False, True])
@pytest.mark.parametrize("same_zone", [False, True])
def test_recorded_object_resolves_competing_close_motion_handoff(tmp_path, late_lane, same_zone):
    store = EventStore(tmp_path, zone_alert_rules=lambda _: {"Lane": True, "Dock": True})
    if not late_lane:
        lane = crossing(store, 1000)
    if same_zone:
        other = commit(store, "gate", 1020, [[("cart", box(x, 40))] for x in (20, 50)], two_lanes())[0]
    else:
        other = crossing(store, 1020, dock=True)
    notice = lane_notice(store, 1022)
    if late_lane:
        lane = crossing(store, 1000)
    first, second, _ = memberships(store, lane, other, notice)
    assert first != second
    [entry] = [row for row in store.scene_pending_notifications() if row["incident_id"] == first]
    [original] = entry["payload"]["zone_alerts"]
    store.acknowledge_scene_notification(first, entry["revision"], zone_alert_ids=[original["alert_id"]])
    samples = recorded_frames("gate", 1022, [[("forklift", box(x, 40))] for x in (20, 35, 50)])
    for sample in samples:
        for item in sample["observations"]:
            item.update(alert_eligible=True, incident_eligible=True, zones=["Lane"])
    later_looks(store, notice, samples, two_lanes())
    assert memberships(store, lane, other, notice) == [first, second, first]
    assert not any(a["zone"] == "Lane" for entry in store.scene_pending_notifications()
                   for a in entry["payload"].get("zone_alerts", []))


@pytest.mark.parametrize("reverse", [False, True])
def test_handoffs_play_once_across_gaps_and_stop_at_a_manual_split(tmp_path, reverse):
    store = EventStore(tmp_path)
    if reverse:
        second = crossing(store, 1008, label="courier")
        first = crossing(store, 1000)
    else:
        first = crossing(store, 1000)
        second = crossing(store, 1008, label="courier")
    last = crossing(store, 1020, label="courier" if reverse else "forklift")
    scene = store.scene_incident(event_id=first["id"])
    left, right = scene["episodes"]
    [run] = scene["playback_episodes"]
    assert run["id"] == left["id"] and run["camera_id"] == "gate"
    assert run["event_ids"] == [event["id"] for event in (first, second, last)]
    assert (datetime.fromisoformat(run["start_at"]).timestamp(), datetime.fromisoformat(run["end_at"]).timestamp()) == (1000, 1021)
    clip = store.scene_episode_for_event(first["id"], left["id"])
    assert (clip["start_epoch"], clip["end_epoch"]) == (1000, 1021)
    assert store.scene_episode_for_event(second["id"], left["id"]) is None
    assert store.scene_episode_for_event(second["id"], right["id"])["start_epoch"] == 1008
    assert store.scene_episode_windows([scene["id"]])[scene["id"]] == [("gate", 1000, 1021)]
    assert store.scene_episode_windows_overlapping("gate", 1004, 1005) == [(1000, 1021)]
    assert store.scene_incident_ids_overlapping("gate", 1004, 1005) == [scene["id"]]
    assert not store.scene_incident_ids_overlapping("other", 1004, 1005)
    split = store.correct_scene_incident(scene["id"], scene["revision"],
                                        {"operation": "split", "episode_ids": [right["id"]]})
    assert "playback_episodes" not in split
    assert store.scene_episode_for_event(first["id"], left["id"])["end_epoch"] == (1001 if reverse else 1021)
    assert store.scene_episode_for_event(second["id"], right["id"])["start_epoch"] == 1008
    assert len(set(memberships(store, first, second))) == 2


def test_shared_projection_keeps_episode_evidence_without_duplicating_a_subject(tmp_path):
    store = EventStore(tmp_path)
    first = crossing(store, 1000)
    crossing(store, 1005, label="courier")
    crossing(store, 1020)
    with store._connect() as conn:
        appearances = conn.execute(
            "select count(distinct episode_id),count(distinct object_id) from scene_observations "
            "where captured_epoch between 1005 and 1006 group by source_observation_id").fetchall()
        assert [tuple(row) for row in appearances] == [(2, 1), (2, 1)]
    scene = store.scene_incident(event_id=first["id"])
    assert [s["label"] for s in scene["scene_objects"]].count("courier") == 1


@pytest.mark.parametrize("mode", ["manual", "gate_first", "drive_first"])
def test_projected_passenger_is_one_sighting_for_identity_support(tmp_path, mode):
    store = EventStore(tmp_path)
    zones = policy(zone("Road", "incident", 0, 1))

    def move(camera, at, label):
        return commit(store, camera, at, [[(label, box(x, 40))] for x in (20, 50)], zones)[0]["id"]

    move("gate", 1000, "car")
    passenger = move("gate", 1005, "person")
    move("gate", 1020, "car")
    other = move("drive", 1035, "car" if mode == "manual" else "person")
    gate, drive = [store.scene_incident(event_id=i) for i in (passenger, other)]
    assert len(gate["episodes"]) == 2
    if mode == "manual":
        joined = store.correct_scene_incident(gate["id"], gate["revision"], {
            "operation": "merge", "incident_ids": [drive["id"]],
            "expected_revisions": {drive["id"]: drive["revision"]},
        })
        assert not joined["identity_review_required"]
        return
    for event in ((passenger, other) if mode == "gate_first" else (other, passenger)):
        store.update_scene_identities(event, [{"identity_id": 7, "status": "confirmed"}])
    joined = store.scene_incident(event_id=other)
    assert joined["id"] == gate["id"]
    assert not joined["identity_review_required"]
    store.update_scene_identities(passenger, [], notify=False)
    assert store.scene_incident(event_id=other)["identity_review_required"]


@pytest.mark.parametrize("gap,expected", [(44, True), (45, True), (45.001, False)])
@pytest.mark.parametrize("reverse", [False, True])
def test_identity_window_uses_recorded_person_interval_with_delayed_notice(tmp_path, gap, expected, reverse):
    store = EventStore(tmp_path)
    frames = [[("person", box(x, 40))] for x in (20, 50)]
    first, _ = commit(store, "gate", 1000, frames, two_lanes())
    second, _ = commit(store, "drive", 1001 + gap, frames, two_lanes(), trigger_at=1004 + gap)
    for event in ((second, first) if reverse else (first, second)):
        store.update_scene_identities(event["id"], [{"identity_id": 7, "status": "confirmed"}])
    assert (len(set(memberships(store, first, second))) == 1) is expected


@pytest.mark.parametrize("low,high,allowed", [(15, 30, False), (0, 8, False), (9, 30, True)])
@pytest.mark.parametrize("bidirectional", [True, False])
def test_an_older_face_cannot_bypass_the_immediate_camera_route(tmp_path, low, high, allowed, bidirectional):
    store = EventStore(tmp_path)
    frames = [[("person", box(x, 40))] for x in (20, 50)]
    cameras = ("entry", "drive", "garage")
    start, end = ("garage", "drive") if bidirectional else ("drive", "garage")
    routes = [{"from_camera": start, "to_camera": end, "min_seconds": low, "max_seconds": high,
               "bidirectional": bidirectional}]
    events = []
    for i, camera in enumerate(cameras):
        event, _ = commit(store, camera, 1000 + i * 10, frames, two_lanes())
        store.update_scene_identities(event["id"], [{"identity_id": 7, "status": "confirmed"}], routes=routes)
        events.append(event)
    entry, drive, garage = memberships(store, *events)
    assert entry == drive
    assert (drive == garage) is allowed


def test_handoff_rechecks_recent_members_after_original_anchor_expires(tmp_path):
    store = EventStore(tmp_path)
    first = crossing(store, 1000)
    for at in (1008, 1036, 1060):
        crossing(store, at, label="courier")
    later = crossing(store, 1068)
    earlier = crossing(store, 1048)
    anchor, late, early = memberships(store, first, later, earlier)
    assert anchor != early == late


def test_conflicting_policies_keep_enabled_alert_and_inflight_ack_on_overlap_bridge(tmp_path):
    rules = {"Lane": False}
    store = EventStore(tmp_path, zone_alert_rules=lambda _: rules)
    crossing(store, 1000)
    rules["Lane"] = True
    crossing(store, 1060)
    [enabled] = [entry for entry in store.scene_pending_notifications()
                 if entry["payload"]["zone_alerts"][0]["notifications_enabled"]]
    [fact] = enabled["payload"]["zone_alerts"]
    crossing(store, 1030)
    [survivor] = store.scene_pending_notifications()
    assert fact in survivor["payload"]["zone_alerts"]
    store.acknowledge_scene_notification(enabled["incident_id"], enabled["revision"], zone_alert_ids=[fact["alert_id"]])
    [remaining] = store.scene_pending_notifications()
    assert all(not alert["notifications_enabled"] for alert in remaining["payload"].get("zone_alerts", []))


@pytest.mark.parametrize("reverse", [False, True])
def test_handoff_cover_waits_for_run_and_preserves_member_ownership(tmp_path, reverse):
    store = EventStore(tmp_path)
    first = crossing(store, 1008 if reverse else 1000, label="courier" if reverse else "forklift")
    last = crossing(store, 1000 if reverse else 1008, label="forklift" if reverse else "courier")
    assert store.claim_best_cover("gate", lease_owner="cover", now=1048) is None
    job = store.claim_best_cover("gate", lease_owner="cover", now=1060)
    assert job["event_id"] == first["id"]
    assert (job["episode"]["start_epoch"], job["episode"]["end_epoch"]) == (1000, 1009)
    assert job["episode_member_labels"] == (["forklift"] if reverse else ["courier"])
    assert store.scene_episode_for_event(first["id"], job["episode_id"])
    assert not store.best_cover_job(last["id"])
    assert store.claim_best_cover("gate", lease_owner="other", now=1061) is None


def test_handoff_cover_cannot_promote_after_manual_split(tmp_path):
    import time

    from survng.app.event_store.evidence import EventSnapshotChangedError

    store = EventStore(tmp_path)
    start = int(time.time()) - 100
    first = crossing(store, start)
    crossing(store, start + 8, label="courier")
    job = store.claim_best_cover("gate", lease_owner="cover")
    scene = store.scene_incident(event_id=first["id"])
    store.correct_scene_incident(scene["id"], scene["revision"],
                                 {"operation": "split", "episode_ids": [scene["episodes"][1]["id"]]})
    with pytest.raises(EventSnapshotChangedError):
        store.promote_best_cover(first["id"], snapshot_path="best.webp", captured_at=start + 8,
                                 frame_width=160, frame_height=100, subject={"box": box(20, 40)}, cover_metrics={},
                                 expected_revision=job["event"]["evidence_revision"], expected_scene=job["scene_version"],
                                 lease_owner="cover")


def test_handoff_burst_projects_grace_context_once(tmp_path):
    store = EventStore(tmp_path)
    notices = [lane_notice(store, 1000 + i) for i in range(5)]
    sample = store.acquire_scene_sample(
        sample_id="discovery", camera_id="gate", captured_epoch=1010, source="live_discovery", status="complete",
        observations=[{"label": "visitor", "confidence": .9, "captured_at_epoch": 1010, "box": box(20, 40)}])
    [update] = store.associate_scene_samples([sample["id"]])
    assert [update["incident_id"]] * 5 == memberships(store, *notices)
    with store._connect() as conn:
        assert conn.execute("select count(*) from acquired_sample_episodes where sample_id='discovery'").fetchone()[0] == 1


def test_handoff_upgrade_keeps_identity_and_operator_edits(tmp_path):
    for kind in ("identity", "label"):
        store = EventStore(tmp_path / kind)
        first = crossing(store, 1000)
        dock = crossing(store, 1020, dock=True)
        notice = lane_notice(store, 1022)
        scene = store.scene_incident(event_id=dock["id"])
        lane_id = store.scene_incident(event_id=first["id"])["id"]
        if kind == "label":
            store.correct_scene_incident(scene["id"], scene["revision"],
                                         {"operation": "label", "object_id": scene["scene_objects"][0]["id"], "label": "loader"})
        else:
            store.update_scene_identities(dock["id"], [{"status": "confirmed", "identity_id": 12}])
        samples = recorded_frames("gate", 1022, [[("forklift", box(x, 40))] for x in (20, 35, 50)])
        later_looks(store, notice, samples, two_lanes())
        assert memberships(store, first, dock, notice) == [lane_id, scene["id"], scene["id"]]


def test_handoff_only_bridge_with_two_candidates_preserves_both_incidents(tmp_path):
    store = EventStore(tmp_path)
    first = crossing(store, 1000)
    last = crossing(store, 1016, dock=True)
    middle = commit(store, "gate", 1008, [[("cart", box(x, 40))] for x in (20, 50)], two_lanes())[0]
    assert len(set(memberships(store, first, middle, last))) == 3


def test_earlier_confirmed_start_reopens_only_the_matching_handoff(tmp_path):
    store = EventStore(tmp_path)
    first = crossing(store, 1000)
    dock = crossing(store, 1045, label="courier")
    returning = crossing(store, 1047.5)
    lane_id, dock_id, initial = memberships(store, first, dock, returning)
    assert initial == dock_id != lane_id
    samples = recorded_frames("gate", 1045.5, [[("forklift", box(x, 40))] for x in (20, 35, 50, 65)])
    later_looks(store, returning, samples, two_lanes())
    assert memberships(store, first, dock, returning) == [lane_id, dock_id, lane_id]
