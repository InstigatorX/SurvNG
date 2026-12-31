"""Independent motion decisions can corroborate the same live sighting."""
from datetime import datetime, timezone
import json
import time
from unittest.mock import Mock, patch

import pytest

from survng.app.config import CameraConfig, DetectionZone
from survng.app.detector import objects_to_json
from survng.app.events import EventStore
from survng.app.incident_lifecycle import IncidentLifecycle
from survng.app.motion_pipeline.decision_handler import MotionDecisionHandler
from survng.app.motion_pipeline.object_detection import (
    RecordedDetectionResult, RecordedMotionObjectDetector, TimestampedLiveFrame,
)
from survng.app.object_activity import ObjectActivityAttributor
from tests.test_manager_lifecycle import manager_with_mocks
from tests.test_object_activity import observation
from tests.test_scene_establishment import GENERIC_NOTICE, PERSON_NOTICE, VEHICLE_NOTICE, detection, picture
from tests.test_scene_zone_admission import policy, zone


class LiveCamera:
    """Run the real live detector and store with synthetic camera and model inputs."""

    def __init__(self, store, camera_id="yard"):
        self.camera = CameraConfig(id=camera_id, name="Yard", stream_url="rtsp://example.invalid/main")
        self.detector = RecordedMotionObjectDetector(
            self.camera, Mock(), Mock(), timestamped_live_frame_provider=lambda: self.frame,
        )
        self.detect = self.detector._detect_objects = Mock()
        self.zones = policy(zone("Ignore", "ignore", 0, 0.25), require=False)
        self.handler = MotionDecisionHandler(
            camera_id=camera_id, events=store, object_serializer=objects_to_json,
            initial_evidence_detection_provider=self.detector.detect_initial,
            detection_provider=Mock(side_effect=AssertionError("unexpected recorded work")),
            snapshot_writer=lambda frame, at: "", establishment_zone_policy=lambda: self.zones,
        )

    def send(self, admission, at, captured, received, *, objects=(), generation=1, trusted=True,
             source="camera", regions=(), correlate=False, notices=()):
        self.frame = TimestampedLiveFrame(
            picture(), captured, time.monotonic(), self.detect.call_count + 1, 1, generation,
            geometry_trusted=trusted,
        )
        self.detect.return_value = list(objects)
        semantic = admission.get("trigger_class") == "semantic_camera"
        topic = "RuleEngine/CellMotionDetector/Motion"
        if semantic:
            label = "People" if admission == PERSON_NOTICE else "Vehicle"
            topic = f"RuleEngine/MyRuleDetector/{label}Detect"
        elif source != "camera":
            topic = "adaptive/" + source
        qualification = {
            "trigger_source": source, "trigger_received_at_epoch": received,
            "camera_notice_admission": admission, "features": {"motion_regions": list(regions)},
            "evidence_lifecycle_generation": 1, "motion_episode_sequence": self.frame.sequence,
        }
        if notices:
            qualification["motion_evidence"] = {"camera": list(notices)}
        if semantic:
            qualification["camera_semantics"] = {"reports": [
                {"category": category, "topic": topic} for category in admission["categories"]
            ]}
        with patch("time.time", return_value=max(captured, received) + .1):
            outcome = self.handler.handle(
                topic, "", datetime.fromtimestamp(at, timezone.utc), qualification,
                require_motion_correlation=correlate,
            )
        assert outcome.refinement_pending
        assert outcome.event_id
        return outcome.event_id


def subject(**changes):
    return detection(**{"confidence": .731, "confidence_eligible": True, "incident_eligible": True, **changes})


def test_direct_report_keeps_the_alert_decision_on_the_exact_live_box(tmp_path):
    store = EventStore(tmp_path)
    camera = LiveCamera(store)
    t = int(time.time()) - 5
    event = camera.send(PERSON_NOTICE, t, t + .93, t + 1.05, objects=[
        subject(), subject(x=90, incident_eligible=False, confidence_eligible=False, confidence=.4),
    ])
    [pending] = store.scene_pending_notifications()
    [decision] = pending["payload"]["alert_decisions"]
    assert decision["event_id"] == event
    [item] = [o for o in decision["objects"] if o["eligible"]]
    with store._connect() as conn:
        row = conn.execute("select captured_epoch,payload_json from scene_observations where id=?",
                           (item["observation_id"],)).fetchone()
    assert row["captured_epoch"] == t + .93
    assert json.loads(row["payload_json"])["box"]["x1"] == 20


def test_direct_person_report_refreshes_the_event_that_already_owns_the_frame(tmp_path):
    store = EventStore(tmp_path)
    camera = LiveCamera(store)
    manager = manager_with_mocks()
    manager.config.cameras = [camera.camera]
    manager.config.integration_notifications.exclude_motion = True
    published = []
    lifecycle = IncidentLifecycle(store, published.append)
    t = int(time.time()) - 5
    anchor = camera.send(GENERIC_NOTICE, t, t + .1, t + .2, regions=[[.1, .5, .3, .8]])
    assert lifecycle.run_once() == 1
    camera.send(GENERIC_NOTICE, t + 1, t + 1.1, t + 1.2, objects=[subject()])
    assert lifecycle.run_once() == 0
    camera.send(PERSON_NOTICE, t + 1.2, t + 1.1, t + 1.3, objects=[subject()])
    assert lifecycle.run_once() == 1
    assert published[-1]["kind"] == "object"
    assert manager.incident_notification_allowed(published[-1])
    assert [entry["event_id"] for entry in published[-1]["alert_decisions"] if entry["eligible"]] == [anchor]


@pytest.mark.parametrize("direct", [True, False])
def test_reused_live_frame_respects_muted_zones_even_when_motion_notifications_are_on(tmp_path, direct):
    manager = manager_with_mocks()
    store = EventStore(tmp_path, zone_alert_rules=manager._zone_alert_rules)
    camera = LiveCamera(store)
    drive = zone("Drive", "incident", .45, 1, notifications=False)
    camera.zones = policy(drive)
    camera.camera.zones = [DetectionZone(**drive)]
    manager.config.cameras = [camera.camera]
    manager.config.integration_notifications.exclude_motion = False
    t = int(time.time()) - 5
    owner = camera.send(PERSON_NOTICE, t, t + .1, t + .2, objects=[subject(zones=["Drive"])])
    camera.send(GENERIC_NOTICE, t + 1, t + 1.1, t + 1.2, objects=[subject(zones=["Drive"])])
    camera.send(PERSON_NOTICE, t + 1.2, t + (1.1 if direct else 1.3), t + 1.4,
                objects=[subject(zones=["Drive"])] if direct else [])
    published = []
    assert IncidentLifecycle(EventStore(tmp_path), published.append).run_once() == 1
    [payload] = published
    assert payload["kind"] == "object"
    assert not manager.incident_notification_allowed(payload)
    assert [entry["event_id"] for entry in payload["alert_decisions"]] == [owner]
    camera.camera.zones[0].notifications_enabled = True
    assert manager.incident_notification_allowed(payload)


@pytest.mark.parametrize("intervening", [GENERIC_NOTICE, VEHICLE_NOTICE])
def test_unrelated_notices_do_not_hide_a_recent_person_claim(tmp_path, intervening):
    store = EventStore(tmp_path)
    camera = LiveCamera(store)
    t = int(time.time()) - 5
    camera.send(PERSON_NOTICE, t, t + .05, t + .1)
    for at in (t + .5, t + 1, t + 1.5, t + 2):
        camera.send(intervening, at, at + .05, at + .1)
    camera.send(GENERIC_NOTICE, t + 2.5, t + 2.55, t + 2.6, objects=[subject()])
    [pending] = store.scene_pending_notifications()
    assert pending["payload"]["kind"] == "object"


def test_a_later_merged_person_claim_cannot_borrow_the_earlier_trigger_clock(tmp_path):
    store = EventStore(tmp_path)
    camera = LiveCamera(store)
    t = int(time.time()) - 6
    camera.send(GENERIC_NOTICE, t, t + .1, t + .2, objects=[subject()])
    # An earlier vehicle trigger represents both notices. The person claim
    # that joined its queue is outside the live confirmation interval.
    combined = {**VEHICLE_NOTICE, "categories": ["vehicle", "person"],
                "compatible_labels": ["car", "person"]}
    camera.send(combined, t + 2.8, t + 3.65, t + 2.9, notices=[
        {"topic": "RuleEngine/MyRuleDetector/PeopleDetect", "classes": ["person"], "event_at": t + 3.6},
        {"topic": "RuleEngine/MyRuleDetector/VehicleDetect", "classes": ["vehicle"], "event_at": t + 2.8},
    ])
    assert not store.scene_pending_notifications()


@pytest.mark.parametrize("ambiguous", [False, True])
def test_generic_companion_must_leave_the_affirmative_trigger_identifiable(tmp_path, ambiguous):
    store = EventStore(tmp_path)
    camera = LiveCamera(store)
    t = int(time.time()) - 6
    camera.send(GENERIC_NOTICE, t, t + .1, t + .2, objects=[subject()])
    topic = "RuleEngine/MyRuleDetector/PeopleDetect"
    # A camera with a coarse event clock can send several notices in the same second.
    companion = topic if ambiguous else "RuleEngine/CellMotionDetector/Motion"
    camera.send(PERSON_NOTICE, t + 2.8, t + 3.65, t + 2.9, notices=[
        {"topic": topic, "classes": ["person"], "event_at": t + 2.8},
        {"topic": companion, "classes": [], "event_at": t + 2.8},
    ])
    if ambiguous:
        assert not store.scene_pending_notifications()
        return
    [pending] = store.scene_pending_notifications()
    assert pending["payload"]["establishment"]["reason"] == "semantic_camera_notice_confirmed"


def test_parked_vehicle_cannot_confirm_or_block_a_new_vehicle_in_the_same_frame(tmp_path):
    store = EventStore(tmp_path, zone_alert_rules=lambda _: {"Drive": True})
    camera = LiveCamera(store)
    camera.zones = policy(zone("Drive", "incident", .45, 1))
    t = int(time.time()) - 5
    attributor = ObjectActivityAttributor(camera_id="yard", memory=store.scene_context_memory("yard"))
    camera.handler.activity_attributor = attributor
    parked = subject(label="car", zones=["Drive"])
    prior = observation(box=parked["box"], detection_frame_width=160, detection_frame_height=100)
    for i in range(8):
        attributor.admit([prior], {}, event_key=f"prior-{i}", observed_at_epoch=t - 380 + i * 50)
    seen = camera.send(GENERIC_NOTICE, t, t + .1, t + .2,
                       objects=[parked, subject(x=95, label="car", zones=["Drive"])])
    camera.send(VEHICLE_NOTICE, t + 1, t + 1.1, t + 1.2)
    [pending] = store.scene_pending_notifications()
    payload = pending["payload"]
    [decision] = payload["alert_decisions"]
    assert decision["event_id"] == seen
    assert sorted(o["eligible"] for o in decision["objects"]) == [False, True]
    [supported] = payload["establishment"]["supporting_observation_ids"]
    with store._connect() as conn:
        boxes = {key: json.loads(raw)["box"]["x1"] for key, raw in conn.execute(
            "select id,payload_json from acquired_observations")}
    assert sorted(boxes.values()) == [20, 95]
    assert boxes[supported] == 95
    assert len(payload["zone_alerts"]) == 1


def test_generic_live_sighting_then_empty_person_notice_promotes_the_existing_incident(tmp_path):
    store = EventStore(tmp_path)
    camera = LiveCamera(store)
    manager = manager_with_mocks()
    manager.config.cameras = [camera.camera]
    manager.config.integration_notifications.exclude_motion = True
    published = []
    lifecycle = IncidentLifecycle(store, published.append)
    t = int(time.time()) - 5
    first = camera.send(GENERIC_NOTICE, t, t + .93, t + 1.05, objects=[subject()],
                        regions=[[.1, .5, .3, .8]])
    assert lifecycle.run_once() == 1
    assert published[0]["kind"] == "motion"
    assert not manager.incident_notification_allowed(published[0])

    report = camera.send(PERSON_NOTICE, t + 3, t + 3.5, t + 3.62)
    assert camera.detect.call_count == 2
    assert lifecycle.run_once() == 1
    assert published[1]["kind"] == "object"
    assert published[1]["incident_id"] == published[0]["incident_id"]
    assert manager.incident_notification_allowed(published[1])
    with store._connect() as conn:
        decision = conn.execute(
            "select d.* from scene_event_establishment x join scene_activity_decisions d "
            "on d.id=x.decision_id where x.event_id=?", (first,),
        ).fetchone()
        [observed] = conn.execute("select id, captured_epoch from acquired_observations").fetchall()
    evidence = json.loads(decision["evidence_json"])
    assert observed["captured_epoch"] == t + .93
    assert decision["reason"] == "semantic_camera_notice_confirmed"
    assert evidence["supporting_observation_ids"] == [observed["id"]]
    assert evidence["camera_notice_event_id"] == report
    assert len(json.loads(decision["sample_ids_json"])) == 2
    assert not any(o.get("label") for o in json.loads(store.get(report)["objects_json"]))
    restarted = EventStore(tmp_path)
    assert not restarted.scene_pending_notifications()
    assert IncidentLifecycle(restarted, published.append).snapshot()[0]["kind"] == "object"


def test_empty_notice_then_live_detection_without_prior_membership(tmp_path):
    store = EventStore(tmp_path, zone_alert_rules=lambda _: {"Drive": True})
    camera = LiveCamera(store)
    camera.zones = policy(zone("Drive", "incident", .5, 1))
    t = int(time.time()) - 5
    report = camera.send(VEHICLE_NOTICE, t, t + .1, t + .2)
    assert store.scene_incident(event_id=report) is None
    assert not store.scene_pending_notifications()
    seen = camera.send(GENERIC_NOTICE, t + 1, t + 1.1, t + 1.2,
                       objects=[subject(label="car", zones=["Drive"])])
    [pending] = store.scene_pending_notifications()
    assert pending["payload"]["kind"] == "object"
    [alert] = pending["payload"]["zone_alerts"]
    assert (alert["zone"], alert["label"]) == ("Drive", "car")
    assert seen in pending["payload"]["event_ids"]
    published = []
    lifecycle = IncidentLifecycle(store, published.append)
    assert lifecycle.run_once() == 1

    # A normal later confirmation can improve the evidence for the same incident.
    confirmed = subject(label="car", zones=["Drive"], temporal_consensus=True,
                        frame_source="recorded_main", captured_at_epoch=t + 2)
    camera.handler.detection_provider = Mock(return_value=RecordedDetectionResult(
        picture(), [confirmed], "", {}, frame_captured_at_epoch=t + 2, frame_source="recorded_main",
    ))
    refined = camera.handler.refine(
        "RuleEngine/MyRuleDetector/VehicleDetect", "", datetime.fromtimestamp(t, timezone.utc),
        {"trigger_source": "camera", "camera_notice_admission": VEHICLE_NOTICE}, existing_event_id=report,
    )
    assert refined.event_id == report
    assert lifecycle.run_once() == 1
    assert published[1]["incident_id"] == published[0]["incident_id"]
    assert published[1]["kind"] == "object"
    assert not published[1].get("zone_alerts")
    assert len(lifecycle.snapshot()) == 1


@pytest.mark.parametrize("case", [
    "different_class", "ignore_zone", "uncorrelated_ema", "startup", "reconnect", "later_motion",
])
def test_a_nearby_notice_keeps_existing_admission_limits(tmp_path, case):
    store = EventStore(tmp_path)
    camera = LiveCamera(store)
    t = int(time.time()) - 7
    report = VEHICLE_NOTICE if case == "different_class" else PERSON_NOTICE
    if case == "ignore_zone":
        camera.zones = policy(zone("Ignore", "ignore", 0, 1), require=False)
    camera.send(report, t, t + .1, t + .2)
    if case == "uncorrelated_ema":
        camera.send({"version": 1, "trigger_class": "adaptive"}, t + 1, t + 1.1, t + 1.2,
                    objects=[subject()], source="active_followup", correlate=True, regions=[[.8, .8, .95, .95]])
    else:
        at = t + (5 if case == "later_motion" else 1)
        camera.send(GENERIC_NOTICE, at, at + .1, at + .2, objects=[subject()], trusted=case != "startup",
                    generation=2 if case == "reconnect" else 1, regions=[[.6, .5, .8, .8]])
    assert camera.detect.call_count == 2
    assert all(p["payload"]["kind"] == "motion" for p in store.scene_pending_notifications())
    with store._connect() as conn:
        assert not conn.execute(
            "select 1 from scene_activity_decisions where reason='semantic_camera_notice_confirmed'"
        ).fetchone()


@pytest.mark.parametrize("report_first", [True, False])
def test_unused_context_in_open_motion_incident_can_still_confirm(tmp_path, report_first):
    store = EventStore(tmp_path)
    camera = LiveCamera(store)
    manager = manager_with_mocks()
    manager.config.cameras = [camera.camera]
    manager.config.integration_notifications.exclude_motion = True
    published = []
    lifecycle = IncidentLifecycle(store, published.append)
    t = int(time.time()) - 5
    camera.send(GENERIC_NOTICE, t, t + .1, t + .2, regions=[[.1, .5, .3, .8]])
    assert lifecycle.run_once() == 1
    assert published[0]["kind"] == "motion"
    for first in (True, False):
        at = t + (1 if first else 2)
        if first == report_first:
            camera.send(PERSON_NOTICE, at, at + .1, at + .2)
        else:
            camera.send(GENERIC_NOTICE, at, at + .1, at + .2, objects=[subject()])
        lifecycle.run_once()
    assert published[-1]["kind"] == "object"
    assert published[-1]["incident_id"] == published[0]["incident_id"]
    assert manager.incident_notification_allowed(published[-1])


def test_motion_only_refinement_preserves_live_confirmation_on_earlier_frame(tmp_path):
    store = EventStore(tmp_path)
    camera = LiveCamera(store)
    t = int(time.time()) - 5
    first = camera.send(GENERIC_NOTICE, t, t - .12, t + .08, objects=[subject()],
                        regions=[[.1, .5, .3, .8]])
    camera.send(PERSON_NOTICE, t + .45, t + .66, t + .78)
    assert store.scene_incident(event_id=first)["kind"] == "object"
    row = store.get(first)
    qualification = next(o["motion_qualification"] for o in json.loads(row["objects_json"])
                         if o.get("motion_qualification"))
    camera.handler.detection_provider = Mock(return_value=RecordedDetectionResult(
        picture(), [], "", {}, frame_captured_at_epoch=t + 1.5, frame_source="recorded_main",
    ))
    camera.handler.refine(row["topic"], "", datetime.fromtimestamp(t, timezone.utc), qualification,
                          existing_event_id=first)
    # A busy notification worker may see only the latest, coalesced revision.
    published = []
    restarted = IncidentLifecycle(EventStore(tmp_path), published.append)
    assert restarted.run_once() == 1
    assert published[0]["kind"] == "object"
    manager = manager_with_mocks()
    manager.config.cameras = [camera.camera]
    manager.config.integration_notifications.exclude_motion = True
    assert manager.incident_notification_allowed(published[0])
