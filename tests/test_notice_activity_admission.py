"""A notice and an unrelated detected object must not manufacture an incident."""
from copy import deepcopy
from datetime import datetime, timezone
import json

import numpy as np
import pytest

from survng.app.events import EventStore
from survng.app.incident_lifecycle import IncidentLifecycle
from survng.app.motion_pipeline import MotionDecisionHandler
from survng.app.motion_pipeline.object_detection import RecordedDetectionResult
from survng.app.scene_zone_admission import evaluate_scene_establishment
from tests.test_scene_zone_admission import box, physical, policy, zone


def evidence(*, movement=0.00383, entry=False, arrival=False, y=80):
    samples = physical(["car"] * 3, [box(20, y)] * 3, confidence=0.93)
    for sample in samples:
        sample["metadata"]["activity_witnesses"] = []
        for item in sample["observations"]:
            item.update(
                incident_eligible=True, activity_role="indeterminate",
                temporal_track_observations=2 if arrival else 3,
                temporal_robust_new_appearance=arrival,
                temporal_zone_entry=entry,
                temporal_motion={"version": 2, "excursion_ratio": movement},
                temporal_center_displacement_ratio=movement,
                temporal_center_path_ratio=movement,
            )
    return samples


# Located motion inside an incident zone establishes on its own (zone motion),
# so tests about object evidence alone place the motion outside the zone.
OUTSIDE_ZONE_REGION = (0.7, 0.1, 0.9, 0.4)


def notice(*, source="motion", region=(0.1, 0.5, 0.4, 0.9)):
    return {"source": source, "epoch": 1001,
            "activity_policy": {"version": 1, "require_motion_correlation": True,
                                "alignment": {"reliable": True}},
            "features": {"motion_regions": [list(region)]}}


@pytest.mark.parametrize("source", ["motion", "camera"])
@pytest.mark.parametrize("restricted", [True, False])
def test_uncorrelated_notice_does_not_establish_even_with_high_confidence(source, restricted):
    samples = evidence()
    original = deepcopy(samples)
    result = evaluate_scene_establishment(
        samples, policy=policy(zone("Entry", "incident", 0.5, 1)) if restricted else policy(require=False),
        notice=notice(source=source, region=OUTSIDE_ZONE_REGION),
    )
    assert result["supporting_observation_ids"] == []
    if restricted:
        # The motion is outside the required incident zone: nothing.
        assert result["status"] == "pending"
        assert result["reason"] == "object_not_motion_correlated"
    else:
        # Full frame: the motion counts, the object did not cause it.
        assert result["status"] == "supported"
        assert result["reason"] == "eligible_zone_motion"
        assert result["incident_kind"] == "motion"
    assert samples == original  # assessment must not rewrite raw acquisitions


@pytest.mark.parametrize("changes", [{"movement": 0.06}, {"entry": True}, {"arrival": True}])
def test_motion_entry_and_arrival_can_establish(changes):
    result = evaluate_scene_establishment(
        evidence(**changes), policy=policy(zone("Entry", "incident", 0.5, 1)), notice=notice(),
    )
    assert result["status"] == "supported"
    assert result["reason"] == "verified_object_activity"
    assert result["evidence_kind"] == "motion_correlated_object"


def test_correlated_object_outside_zone_cannot_use_unrelated_in_zone_box():
    outside = evidence(movement=0.06, y=40)
    inside = evidence()
    for sample in outside:
        for item in sample["observations"]:
            item["id"] += "-outside"
    result = evaluate_scene_establishment(
        outside + inside, policy=policy(zone("Entry", "incident", 0.5, 1)),
        notice=notice(region=OUTSIDE_ZONE_REGION),
    )
    assert result["status"] != "supported"
    assert result["supporting_observation_ids"] == []


def test_independent_localized_evidence_still_establishes():
    samples = physical(["person"] * 2, [box(20, 80), box(40, 80)], confidence=0.9)
    result = evaluate_scene_establishment(
        samples, policy=policy(zone("Entry", "incident", 0.5, 1)), notice=notice(),
    )
    assert result["status"] == "supported"
    assert result["reason"] == "eligible_zone_activity"


@pytest.mark.parametrize("moving", [False, True])
@pytest.mark.parametrize("notifications", [False, True])
def test_handler_and_durable_admission_agree_and_survive_restart(tmp_path, moving, notifications):
    store = EventStore(tmp_path)
    samples = evidence(movement=0.06 if moving else 0.00383)
    observations = [item for sample in samples for item in sample["observations"]]
    cover = deepcopy(observations[1])
    # A notification rejection is not a rejection of physical activity.
    cover["incident_eligible"] = notifications
    if not notifications:
        cover["incident_ineligible_reasons"] = ["notifications_disabled"]
    frame = np.zeros((100, 160, 3), dtype=np.uint8)
    provider = RecordedDetectionResult(
        frame, [cover, {"status": "scene_observations", "observations": observations, "samples": samples}],
        "", {}, frame_captured_at_epoch=1001, frame_source="recorded_main",
    )
    handler = MotionDecisionHandler(
        camera_id="gate", events=store, detection_provider=lambda _at, _qualification=None: provider,
        snapshot_writer=lambda *_: "", object_serializer=json.dumps,
        establishment_zone_policy=lambda: policy(zone("Entry", "incident", 0.5, 1), confidence_threshold=0.7),
    )
    outcome = handler.handle(
        "adaptive/visual_backup", "visual backup", datetime.fromtimestamp(1001, timezone.utc),
        {"trigger_source": "visual_backup", "features": notice(region=OUTSIDE_ZONE_REGION)["features"]},
        require_motion_correlation=True,
    )
    assert outcome.event_id is not None  # raw evidence remains accessible
    assert any(item.get("alert_eligible") for item in outcome.detected_objects) is (moving and notifications)
    assert (store.scene_incident(event_id=outcome.event_id) is not None) is moving
    with store._connect() as conn:
        decision = conn.execute(
            "select d.* from scene_activity_decisions d join scene_event_establishment x on x.decision_id=d.id where x.event_id=?",
            (outcome.event_id,),
        ).fetchone()
        assert decision["reason"] == ("verified_object_activity" if moving else "object_not_motion_correlated")
        assert conn.execute("select count(*) from acquired_observations").fetchone()[0] >= 3
    restarted = EventStore(tmp_path)
    assert (restarted.scene_incident(event_id=outcome.event_id) is not None) is moving


def test_unavailable_evidence_remains_unresolved():
    samples = [{"id": "failed", "camera_id": "gate", "captured_epoch": 1001,
                "status": "failed", "observations": [], "metadata": {}}]
    unplaced = {**notice(), "features": {}}
    result = evaluate_scene_establishment(samples, policy=policy(require=False), notice=unplaced)
    assert result["status"] == "incomplete"
    assert result["reason"] == "source_evidence_unavailable"
    # Validated, placed motion still makes a motion incident while the video
    # check is unavailable; a later object upgrades it.
    placed = evaluate_scene_establishment(samples, policy=policy(require=False), notice=notice())
    assert placed["status"] == "supported"
    assert placed["incident_kind"] == "motion"


def test_full_frame_measured_activity_remains_sufficient():
    samples = [{"id": "motion", "camera_id": "gate", "captured_epoch": 1001,
                "status": "complete", "observations": [],
                "metadata": {"validated_motion": True, "motion_source": "measured_pixels"}}]
    result = evaluate_scene_establishment(samples, policy=policy(require=False), notice=notice())
    assert result["status"] == "supported"
    assert result["incident_kind"] == "motion"
    legacy = evaluate_scene_establishment(samples, policy=None, notice=notice())
    assert legacy["reason"] == "measured_motion"
    assert legacy["incident_kind"] == "motion"


@pytest.mark.parametrize("entry", [False, True])
def test_recorded_scene_retains_arrival_and_entry_evidence(entry, monkeypatch):
    import time
    from types import SimpleNamespace
    from survng.app.config import CameraConfig
    from survng.app.motion_pipeline.object_detection import (
        RecordedMotionObjectDetector, _RecordedDetectionSample, _temporal_consensus,
    )
    samples = []
    for index, offset in enumerate((-2.0, -1.0, 0.0, 0.5)):
        objects = []
        if entry or offset >= 0:
            objects = [{"label": "car", "confidence": 0.95, "box": box(20, 80),
                        "incident_eligible": True, "detection_frame_width": 160,
                        "detection_frame_height": 100,
                        "spatial_zones": ["Entry"] if index >= 2 else []}]
        samples.append(_RecordedDetectionSample(offset, np.zeros((100, 160, 3), dtype=np.uint8), objects, ""))
    selected, objects = _temporal_consensus(samples, 2)
    expected = "temporal_zone_entry" if entry else "temporal_robust_new_appearance"
    assert objects[0][expected] is True
    backend = RecordedMotionObjectDetector(
        CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
        SimpleNamespace(config=SimpleNamespace()), SimpleNamespace(), lambda: None,
    )
    monkeypatch.setattr(backend, "_enrich_depth", lambda frame, objects, offset, timing: objects)
    result = backend._recorded_result(selected, objects, samples, {}, time.monotonic(),
                                      refinement_pending=False, event_epoch=1001)
    batch = next(item for item in result.objects if item.get("status") == "scene_observations")
    assert all(item[expected] is True for item in batch["observations"])
    assessment = evaluate_scene_establishment(batch["samples"], policy=policy(require=False), notice=notice())
    assert assessment["status"] == "supported"


def test_pending_evidence_can_establish_later_without_noise_prolonging_it(tmp_path):
    store = EventStore(tmp_path)

    def objects_at(epoch, movement):
        samples = evidence(movement=movement)
        for sample in samples:
            sample["id"] += f"-{epoch}"
            sample["captured_epoch"] += epoch - 1001
            for item in sample["observations"]:
                item["id"] += f"-{epoch}"
                item["captured_at_epoch"] += epoch - 1001
        return json.dumps([
            {"status": "scene_observations", "samples": samples,
             "observations": [item for sample in samples for item in sample["observations"]]},
            {"status": "motion_qualification", "motion_qualification": {
                "trigger_source": "visual_backup", "features": notice(region=OUTSIDE_ZONE_REGION)["features"],
                "notice_activity_policy": notice()["activity_policy"],
                "establishment_zone_policy": policy(zone("Entry", "incident", 0.5, 1)),
            }},
        ])

    event = store.add_event("gate", "motion", created_at=datetime.fromtimestamp(1001, timezone.utc).isoformat(),
                            objects_json=objects_at(1001, 0.00383))
    assert store.scene_incident(event_id=event["id"]) is None
    store.refine_event_evidence(event["id"], snapshot_path="", recording_path="", objects_json=objects_at(1004, 0.06))
    incident = store.scene_incident(event_id=event["id"])
    assert incident is not None
    with store._connect() as conn:
        before = conn.execute("select last_activity_epoch from scene_episodes where incident_id=?", (incident["id"],)).fetchone()[0]
    noise = store.add_event("gate", "motion", created_at=datetime.fromtimestamp(1007, timezone.utc).isoformat(),
                            objects_json=objects_at(1007, 0.00383))
    with store._connect() as conn:
        after = conn.execute("select last_activity_epoch from scene_episodes where incident_id=?", (incident["id"],)).fetchone()[0]
        assert after == before
        verdict = conn.execute("select d.verdict from scene_activity_decisions d join scene_event_establishment x on x.decision_id=d.id where x.event_id=?", (noise["id"],)).fetchone()[0]
        assert verdict != "supported"


def zone_alert_detection(epoch, name, *, eligible=True, frame_source="live_fast_path"):
    detected = evidence(movement=0.06)[1]["observations"][0]
    return {**detected, "captured_at_epoch": epoch, "frame_source": frame_source,
            "alert_eligible": eligible, "zones": [name]}


def zone_alert_objects(detected, *, historical=False):
    qualification = {
        "trigger_source": "visual_backup",
        "features": notice()["features"],
        "notice_activity_policy": notice()["activity_policy"],
        "establishment_zone_policy": policy(zone(detected["zones"][0], "incident", 0.5, 1)),
        "historical": historical,
    }
    return json.dumps([
        detected, {"status": "scene_observations", "observations": [detected]},
        {"status": "motion_qualification", "motion_qualification": qualification},
    ])


def test_confirmed_zone_alert_is_queued_without_tracking(tmp_path):
    store = EventStore(tmp_path, zone_alert_rules=lambda camera_id: {"Driveway": True})
    at = datetime.fromtimestamp(1001, timezone.utc)
    detected = zone_alert_detection(1001, "Driveway")
    store.add_event("gate", "motion", created_at=at.isoformat(), objects_json=zone_alert_objects(detected))
    [entry] = store.scene_pending_notifications()
    [alert] = entry["payload"]["zone_alerts"]
    assert alert["camera_id"] == "gate"
    assert alert["zone"] == "Driveway"
    assert alert["label"] == "car"
    assert alert["observed_at"] == at.isoformat()
    assert alert["notifications_enabled"] is True
    restarted = EventStore(tmp_path, zone_alert_rules=lambda camera_id: {"Driveway": True})
    assert restarted.scene_pending_notifications()[0]["payload"]["zone_alerts"] == [alert]
    published = []
    lifecycle = IncidentLifecycle(restarted, published.append)
    assert not lifecycle.snapshot()[0].get("zone_alerts")
    assert lifecycle.run_once() == 1
    assert published[0]["zone_alerts"] == [alert]
    assert not restarted.scene_pending_notifications()

    refined = zone_alert_detection(1002, "Driveway", frame_source="recorded_main")
    restarted.refine_event_evidence(entry["payload"]["event_ids"][0], snapshot_path="", recording_path="",
                                   objects_json=zone_alert_objects(refined))
    assert lifecycle.run_once() == 1
    assert "zone_alerts" not in published[1]


def test_automatic_refinement_adds_zone_alert_but_later_observations_and_historical_detection_do_not(tmp_path):
    store = EventStore(tmp_path, zone_alert_rules=lambda camera_id: {"Driveway": True, "Road": True})
    at = datetime.fromtimestamp(1001, timezone.utc)
    detected = zone_alert_detection(1001, "Driveway", eligible=False)
    event = store.add_event("gate", "motion", created_at=at.isoformat(), objects_json=zone_alert_objects(detected))
    [entry] = store.scene_pending_notifications()
    assert "zone_alerts" not in entry["payload"]

    reviewed = zone_alert_detection(1002, "Road", frame_source="recorded_main")
    store.record_scene_observations(event["id"], [reviewed])
    assert "zone_alerts" not in store.scene_pending_notifications()[0]["payload"]

    refined = zone_alert_detection(1003, "Driveway", frame_source="recorded_main")
    store.refine_event_evidence(event["id"], snapshot_path="", recording_path="", objects_json=zone_alert_objects(refined))
    [alert] = store.scene_pending_notifications()[0]["payload"]["zone_alerts"]
    assert alert["zone"] == "Driveway"

    other_at = datetime.fromtimestamp(1100, timezone.utc)
    historical = zone_alert_detection(1100, "Road")
    store.add_event("gate", "motion", created_at=other_at.isoformat(), objects_json=zone_alert_objects(historical, historical=True))
    assert [fact for entry in store.scene_pending_notifications() for fact in entry["payload"].get("zone_alerts", [])] == [alert]


def test_zone_alert_keeps_original_mute_and_id_when_reconfirmed(tmp_path):
    rules = {"Driveway": False}
    store = EventStore(tmp_path, zone_alert_rules=lambda camera_id: rules)
    at = datetime.fromtimestamp(1001, timezone.utc)
    detected = zone_alert_detection(1001, "Driveway")
    event = store.add_event("gate", "motion", created_at=at.isoformat(), objects_json=zone_alert_objects(detected))
    [alert] = store.scene_pending_notifications()[0]["payload"]["zone_alerts"]
    assert alert["notifications_enabled"] is False

    rules["Driveway"] = True
    refined = zone_alert_detection(1002, "Driveway", frame_source="recorded_main")
    store.refine_event_evidence(event["id"], snapshot_path="", recording_path="", objects_json=zone_alert_objects(refined))
    assert store.scene_pending_notifications()[0]["payload"]["zone_alerts"] == [alert]


@pytest.mark.parametrize("mismatch", [None, "track", "zone", "label", "unconfirmed", "veto", "rounded_veto"])
def test_zone_alert_uses_activity_witness_from_confirmed_track(tmp_path, mismatch):
    from survng.app.scene_identity import observation_identity

    store = EventStore(tmp_path, zone_alert_rules=lambda _: {"Driveway": True, "Road": True})
    cover = dict(zone_alert_detection(1001, "Driveway", frame_source="recorded_main"),
                 incident_eligible=True, temporal_consensus=True, frame_timestamp_exact=True)
    first = dict(cover, scene_track_key="recorded:car")
    del first["alert_eligible"]
    witness = dict(first, captured_at_epoch=1002, snapshot_visible=False, zones=["Driveway", "Road"])
    if mismatch == "track":
        witness["scene_track_key"] = "recorded:other"
    elif mismatch == "zone":
        witness["zones"] = ["Road"]
    elif mismatch == "label":
        witness["label"] = "person"
    elif mismatch == "unconfirmed":
        cover["temporal_consensus"] = False
    elif mismatch in ("veto", "rounded_veto"):
        cover["alert_eligible"] = False
        if mismatch == "rounded_veto":
            cover["captured_at_epoch"] += 0.0000003
    row = {"camera_id": "drive", "created_at": datetime.fromtimestamp(1001, timezone.utc).isoformat()}
    seed = zone_alert_detection(1001, "Driveway", eligible=False)
    store.add_event("drive", "motion", created_at=row["created_at"], objects_json=zone_alert_objects(seed))
    objects = [cover, {"status": "scene_observations", "observations": [first, witness]}]
    support = first if mismatch == "rounded_veto" else witness
    source = observation_identity("drive", support["captured_at_epoch"], support)
    evidence = {"supporting_observation_ids": [source]}
    with store._connect() as conn:
        episode = conn.execute("select id from scene_episodes").fetchone()[0]
        assert store._record_scene_zone_alerts(conn, row, episode, objects, evidence) is (mismatch is None)
        if mismatch is None:
            assert not store._record_scene_zone_alerts(conn, row, episode, objects, evidence)
            [alert] = conn.execute("select zone,label,observed_epoch from scene_zone_alerts")
            assert tuple(alert) == ("Driveway", "car", 1002)


@pytest.mark.parametrize("direct,field,value", [
    (True, "alert_eligible", None),
    (True, "alert_eligible", 1),
    (True, "incident_eligible", 1),
    (False, "alert_eligible", 1),
    (False, "incident_eligible", 1),
    (False, "temporal_consensus", 1),
])
def test_legacy_zone_alert_requires_agreement_in_either_order(tmp_path, direct, field, value):
    from survng.app.scene_identity import observation_identity

    source = dict(zone_alert_detection(1001, "Driveway", frame_source="recorded_main"),
                  incident_eligible=True, scene_track_key="track", frame_timestamp_exact=True)
    del source["alert_eligible"]
    witness = dict(source, captured_at_epoch=1002, snapshot_visible=False)
    valid = dict(source, temporal_consensus=True, alert_eligible=True)
    if direct and (field == "incident_eligible" or value is None):
        del valid["alert_eligible"]  # Only an absent field inherits incident permission.
    other = {**valid, field: value}
    support = source if direct else witness
    evidence = {"supporting_observation_ids": [observation_identity("drive", support["captured_at_epoch"], support)]}
    store = EventStore(tmp_path, zone_alert_rules=lambda _: {"Driveway": True})
    row = {"camera_id": "drive", "created_at": datetime.fromtimestamp(1001, timezone.utc).isoformat()}
    seed = zone_alert_detection(1001, "Driveway", eligible=False)
    store.add_event("drive", "motion", created_at=row["created_at"], objects_json=zone_alert_objects(seed))
    with store._connect() as conn:
        episode = conn.execute("select id from scene_episodes").fetchone()[0]
        observations = {"status": "scene_observations", "observations": [source, witness]}
        for pair in ([valid, other], [other, valid]):
            assert not store._record_scene_zone_alerts(conn, row, episode, [*pair, observations], evidence)
        assert store._record_scene_zone_alerts(conn, row, episode, [valid, valid, observations], evidence)


@pytest.mark.parametrize("direct", [True, False])
@pytest.mark.parametrize("change", [
    None, "veto", "insufficient_votes", "weak", "different_model", "damaged", "different_generations",
    "conflicting_copy", "numeric_flag_first", "numeric_flag_last", "null_alert_first", "null_alert_last",
    "auxiliary", "missing_source", "outside_zone", "no_observations",
    "lower_threshold", "missing_threshold", "missing_eligibility",
    "legacy_first", "legacy_last", "legacy_veto", "legacy_with_bad_count",
    "legacy_conflict_first", "legacy_conflict_last",
])
def test_recorded_alert_uses_confirmed_source_instead_of_display_median(tmp_path, direct, change):
    from survng.app.scene_identity import observation_identity

    # A single eligible zone observation can be confirmed outside that
    # zone. Neither a weak track median nor a prettier snapshot is a vote.
    source = dict(
        zone_alert_detection(1001, "Driveway", frame_source="recorded_main"),
        label="parcel_robot", confidence=.89, confidence_threshold=.7, confidence_eligible=True,
        incident_eligible=True, model_version="v1", scene_track_key="track-1", frame_timestamp_exact=True,
    )
    del source["alert_eligible"]
    witness = dict(source, captured_at_epoch=1002, zones=["Driveway", "Road"], snapshot_visible=False)
    cover = dict(
        source, confidence=.6935, semantic_median_confidence=.6935, temporal_consensus=True,
        semantic_tier="standard", temporal_eligible=True, alert_eligible=True,
        temporal_required_observations=3, temporal_confirming_observations=3, temporal_incident_observations=1,
    )
    observations = [source, witness]
    supporting = source if direct else witness
    if change == "weak":
        supporting["confidence"] = .69
    elif change == "different_model":
        supporting["model_version"] = "v2"
    elif change == "damaged":
        supporting["decoder_damage"] = True
    elif change == "different_generations":
        cover["model_version"] = "v2"
    elif change == "conflicting_copy":
        observations.append(dict(source, confidence=.01))
    elif change and change.startswith(("numeric_flag", "null_alert")):
        flags = {"confidence_eligible": 1} if change.startswith("numeric") else {"alert_eligible": None}
        observations.insert(0 if change.endswith("first") else len(observations), {**supporting, **flags})
    elif change == "auxiliary":
        supporting["auxiliary_detection"] = True
    elif change == "missing_source":
        observations.remove(source)
    elif change == "no_observations":
        observations.clear()
        cover.update(confidence=.90, semantic_median_confidence=.90)
    elif change == "lower_threshold":
        supporting.update(confidence=.4, confidence_threshold=.3)
    elif change == "missing_threshold":
        supporting.update(confidence=.4, confidence_threshold=None)
    elif change == "missing_eligibility":
        del supporting["confidence_eligible"]
    elif change == "outside_zone":
        supporting["zones"] = ["Road"]
    elif change == "insufficient_votes":
        cover.update(temporal_confirming_observations=2, confidence=.91, semantic_median_confidence=.91)
    objects = [cover, {"status": "scene_observations", "observations": observations}]
    if change == "veto":
        objects.insert(0, dict(cover, alert_eligible=False, captured_at_epoch=1001.0000003))
    if change and change.startswith("legacy_"):
        legacy = dict(cover, alert_eligible=change != "legacy_veto")
        del legacy["temporal_confirming_observations"]
        if change == "legacy_with_bad_count":
            legacy.update(confidence=.95, semantic_median_confidence=.95)
            cover["temporal_confirming_observations"] = None
        if change.startswith("legacy_conflict"):
            del cover["temporal_confirming_observations"]
            legacy.update(confidence=.95, semantic_median_confidence=.95)
        objects.insert(0 if change.endswith("first") else 1, legacy)
    original = deepcopy(objects)
    identity = observation_identity("drive", supporting["captured_at_epoch"], supporting)
    evidence = {"supporting_observation_ids": [identity]}
    store = EventStore(tmp_path, zone_alert_rules=lambda _: {"Driveway": True, "Road": True})
    row = {"camera_id": "drive", "created_at": datetime.fromtimestamp(1001, timezone.utc).isoformat()}
    seed = zone_alert_detection(1001, "Driveway", eligible=False)
    store.add_event("drive", "motion", created_at=row["created_at"], objects_json=zone_alert_objects(seed))
    with store._connect() as conn:
        episode = conn.execute("select id from scene_episodes").fetchone()[0]
        permitted = change in (None, "legacy_first", "legacy_last")
        assert store._record_scene_zone_alerts(conn, row, episode, objects, evidence) is permitted
        assert not store._record_scene_zone_alerts(conn, row, episode, objects, evidence)
        alerts = conn.execute("select zone,label,observed_epoch from scene_zone_alerts").fetchall()
        expected = [("Driveway", "parcel_robot", supporting["captured_at_epoch"])] if permitted else []
        assert [tuple(alert) for alert in alerts] == expected
    assert objects == original
