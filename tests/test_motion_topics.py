from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from survng.app.camera_semantics import camera_semantic_reports
from survng.app.config import CameraConfig, MotionQualificationConfig
from survng.app.motion_decisions import MotionDecisionOrchestrator, priority_motion_topic
from survng.app.motion_events import MotionEventCoordinator, MotionTrigger, MotionTriggerBatch
from survng.app.motion_pipeline.context import MotionContext
from survng.app.motion_pipeline.evidence import MotionEvidenceRepository
from survng.app.motion_pipeline.evidence_stages import OnvifEventEvidenceStage
from survng.app.motion_pipeline.runtime import MotionRuntimeState
from survng.app.motion_topics import normalize_motion_topic, semantic_motion_kind
from survng.app.onvif_events import OnvifEventListener


@pytest.mark.parametrize("suffix,kind", [
    ("PeopleDetect", "person"),
    ("VehicleDetect", "vehicle"),
    ("DogCatDetect", "animal"),
    ("FaceDetect", "face"),
    ("SmartMotionHuman", "person"),
    ("SmartMotionVehicle", "vehicle"),
])
def test_vendor_semantics_agree_across_parser_evidence_and_decision(suffix, kind):
    topic = f"tns1:RuleEngine/tns2:MyRuleDetector/{suffix}"
    assert semantic_motion_kind(topic) == kind
    assert priority_motion_topic(topic)
    listener = OnvifEventListener(
        CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid"),
        Mock(),
    )
    assert listener._motion_event_state(topic, '<tt:SimpleItem Name="State" Value="true"/>') is True
    assert listener._motion_event_state(topic, '<tt:SimpleItem Name="State" Value="false"/>') is False

    repository = MotionEvidenceRepository("gate")
    stage = OnvifEventEvidenceStage("onvif", repository)
    context = MotionContext(
        camera_id="gate", captured_at=10.0, original_frame=None,
        configuration={"observation_kind": "motion_event", "event_topic": topic},
        runtime=MotionRuntimeState("gate"),
    )
    evidence = stage.process(context).source_evidence["onvif"]
    assert evidence["semantic_kind"] == kind
    assert evidence["priority"] is True
    assert evidence["score"] == 0.95


def test_dogcat_camera_notice_bypasses_visual_nuisance_qualification():
    qualification = Mock()
    qualification.qualify_burst.side_effect = AssertionError("semantic notice must bypass EMA")
    orchestrator = MotionDecisionOrchestrator(
        camera_id="gate", events=MotionEventCoordinator(queue_size=4, retry_limit=2), audit_recorder=Mock(),
        config=MotionQualificationConfig(mode="camera"), qualification=qualification,
        incidents=Mock(), media=Mock(), analysis=Mock(), state=Mock(),
    )
    now = datetime.now(timezone.utc)
    topic = "tns1:RuleEngine/MyRuleDetector/DogCatDetect"
    result, _ = orchestrator._qualification_result(
        triggers=MotionTriggerBatch((MotionTrigger(topic, "", now, now.timestamp()),)),
        event_at=now, received_at=now.timestamp(), mode="camera", sensitivity="balanced",
        priority=priority_motion_topic(topic), adaptive_only=False,
    )
    assert result.accepted
    assert result.reason == "priority_topic"
    qualification.qualify_burst.assert_not_called()


def test_generic_motion_and_unknown_topics_do_not_gain_semantic_bypass():
    assert normalize_motion_topic(" tns1:RuleEngine/tns2:CellMotionDetector/Motion ") == "ruleengine/cellmotiondetector/motion"
    for topic in ("tns1:VideoSource/MotionAlarm", "tns1:Device/Status", ""):
        assert semantic_motion_kind(topic) is None
        assert not priority_motion_topic(topic)
    assert not priority_motion_topic(
        "RuleEngine/PersonDetect",
        '<SimpleItem Name="State" Value="false"/>',
    )
    assert semantic_motion_kind("manual") == "manual"


def test_generic_alarm_with_explicit_class_is_an_active_semantic_notice():
    listener = OnvifEventListener(
        CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid"),
        Mock(),
    )
    message = "{'Name': 'ObjectType', 'Value': 'dog'}"
    assert listener._motion_event_state("RuleEngine/MyRuleDetector/Alarm", message) is True
    assert priority_motion_topic("RuleEngine/MyRuleDetector/Alarm", message)


def test_custom_evidence_keywords_remain_supported():
    repository = MotionEvidenceRepository("gate")
    stage = OnvifEventEvidenceStage("onvif", repository, priority_keywords=("tripwire",))
    context = MotionContext(
        camera_id="gate", captured_at=10.0, original_frame=None,
        configuration={"observation_kind": "motion_event", "event_topic": "rule/Tripwire"},
        runtime=MotionRuntimeState("gate"),
    )
    evidence = stage.process(context).source_evidence["onvif"]
    assert evidence["priority"] is True
    assert evidence["semantic_kind"] is None


def test_manual_evidence_remains_priority() -> None:
    repository = MotionEvidenceRepository("gate")
    stage = OnvifEventEvidenceStage("onvif", repository)
    context = MotionContext(
        camera_id="gate", captured_at=10.0, original_frame=None,
        configuration={"observation_kind": "motion_event", "event_topic": "manual"},
        runtime=MotionRuntimeState("gate"),
    )
    evidence = stage.process(context).source_evidence["onvif"]
    assert evidence["priority"] is True
    assert evidence["score"] == 0.95


def test_motion_trigger_kind_classifies_survng_and_camera_topics() -> None:
    from survng.app.motion_topics import (
        ADAPTIVE_ACTIVE_FOLLOWUP_TOPIC,
        ADAPTIVE_MOTION_TOPIC,
        ADAPTIVE_VISUAL_BACKUP_TOPIC,
        MANUAL_TEST_TOPIC,
        SPEECH_TOPIC,
        MotionTriggerKind,
        is_manual_topic,
        motion_trigger_kind,
    )

    assert motion_trigger_kind(ADAPTIVE_MOTION_TOPIC) is MotionTriggerKind.EMA_MOTION
    assert motion_trigger_kind(ADAPTIVE_VISUAL_BACKUP_TOPIC) is MotionTriggerKind.EMA_VISUAL_BACKUP
    assert motion_trigger_kind(ADAPTIVE_ACTIVE_FOLLOWUP_TOPIC) is MotionTriggerKind.EMA_ACTIVE_FOLLOWUP
    assert motion_trigger_kind("adaptive/future") is MotionTriggerKind.EMA_MOTION
    assert all(
        motion_trigger_kind(topic).is_ema
        for topic in (ADAPTIVE_MOTION_TOPIC, ADAPTIVE_VISUAL_BACKUP_TOPIC, ADAPTIVE_ACTIVE_FOLLOWUP_TOPIC)
    )
    assert motion_trigger_kind(MANUAL_TEST_TOPIC) is MotionTriggerKind.MANUAL
    assert motion_trigger_kind("Manual") is MotionTriggerKind.MANUAL
    assert is_manual_topic("manual") and not is_manual_topic("tns1:RuleEngine/CellMotionDetector/Motion")
    assert motion_trigger_kind(SPEECH_TOPIC) is MotionTriggerKind.SPEECH
    camera = motion_trigger_kind("tns1:RuleEngine/CellMotionDetector/Motion")
    assert camera is MotionTriggerKind.CAMERA and not camera.is_ema


def _onvif_evidence(topic: str, message: str = "", **options: object) -> dict:
    stage = OnvifEventEvidenceStage("onvif", MotionEvidenceRepository("gate"), **options)  # type: ignore[arg-type]
    context = MotionContext(
        camera_id="gate", captured_at=10.0, original_frame=None,
        configuration={"observation_kind": "motion_event", "event_topic": topic, "event_message": message},
        runtime=MotionRuntimeState("gate"),
    )
    return stage.process(context).source_evidence["onvif"]


@pytest.mark.parametrize(("topic", "message", "reason"), [
    ("RuleEngine/MyRuleDetector/PeopleDetect", '<tt:SimpleItem Name="State" Value="unknown"/>', "state_not_affirmative"),
    ("RuleEngine/MyRuleDetector/PeopleDetect", '<tt:SimpleItem Name="State" Value="false"/>', "state_not_affirmative"),
    ("RuleEngine/MyRuleDetector/PeopleDetect", "<tt:Message><broken", "unparsed_payload"),
    # The default configuration no longer matches taxonomy words as substrings.
    ("tns1:RuleEngine/CellMotionDetector/Motion", "{'Name': 'Rule', 'Value': 'person zone'}", "no_semantic_claim"),
])
def test_evidence_does_not_call_unconfirmed_notices_priority(topic: str, message: str, reason: str) -> None:
    evidence = _onvif_evidence(topic, message)
    assert evidence["priority"] is False
    assert evidence["priority_reason"] is None
    assert evidence["semantic_kind"] is None
    assert evidence["semantic_admission_reason"] == reason
    assert evidence["score"] == 0.55


def test_evidence_priority_reason_matches_the_decision_predicate() -> None:
    semantic = _onvif_evidence(
        "RuleEngine/MyRuleDetector/PeopleDetect", '<tt:SimpleItem Name="State" Value="true"/>'
    )
    assert (semantic["priority"], semantic["priority_reason"], semantic["semantic_kind"]) == (
        True, "semantic", "person"
    )
    assert _onvif_evidence("manual")["priority_reason"] == "manual"
    custom = _onvif_evidence("rule/Tripwire", priority_keywords=("tripwire",))
    assert (custom["priority"], custom["priority_reason"]) == (True, "keyword")
    # A configured keyword never overrides a cleared semantic topic.
    cleared = _onvif_evidence(
        "RuleEngine/PersonDetect", '<tt:SimpleItem Name="State" Value="false"/>',
        priority_keywords=("person",),
    )
    assert cleared["priority"] is False


def _tapo_notice(name: str, value: str, prefix: str = "tt") -> str:
    """A Tapo D260 RuleEngine notice, shaped as the camera sends it."""
    return (
        f'<{prefix}:Message PropertyOperation="Changed" UtcTime="2026-11-30T19:00:00Z">'
        f'<{prefix}:Source><{prefix}:SimpleItem Value="vsconf" Name="VideoSourceConfigurationToken"/>'
        f'<{prefix}:SimpleItem Value="VideoAnalyticsToken" Name="VideoAnalyticsConfigurationToken"/>'
        f'<{prefix}:SimpleItem Value="MyRule" Name="Rule"/></{prefix}:Source>'
        f'<{prefix}:Data><{prefix}:SimpleItem Value="{value}" Name="{name}"/></{prefix}:Data>'
        f'</{prefix}:Message>'
    )


def _tapo_listener() -> OnvifEventListener:
    return OnvifEventListener(
        CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid"),
        Mock(),
    )


@pytest.mark.parametrize("prefix", ["tt", "ns1"])
def test_tapo_people_cleared_is_an_end_not_a_person_start(prefix: str) -> None:
    from survng.app.camera_semantics import camera_notice_admission, reported_notice_state

    topic = "tns1:RuleEngine/PeopleDetector/People"
    listener = _tapo_listener()
    present = _tapo_notice("IsPeople", "true", prefix)
    gone = _tapo_notice("IsPeople", "false", prefix)

    assert listener._motion_event_state(topic, present) is True
    assert camera_notice_admission(topic, present, ["person"])["kind"] == "semantic"
    assert reported_notice_state(present) is True

    assert listener._motion_event_state(topic, gone) is False
    assert camera_semantic_reports(topic, gone, ["person"]) == []
    assert camera_notice_admission(topic, gone, ["person"]) == {
        "version": 1, "kind": "generic", "reason": "state_not_affirmative",
    }
    assert reported_notice_state(gone) is False


def test_tapo_people_cleared_zeep_repr_is_an_end() -> None:
    message = "{'Data': {'SimpleItem': [{'Name': 'IsPeople', 'Value': 'false'}]}}"
    assert _tapo_listener()._motion_event_state(
        "tns1:RuleEngine/PeopleDetector/People", message
    ) is False


@pytest.mark.parametrize("topic,field", [
    ("tns1:RuleEngine/TPSmartEventDetector/TPSmartEvent", "IsTPSmartEvent"),
    ("tns1:RuleEngine/IntrusionDetector/Intrusion", "IsIntrusion"),
    ("tns1:RuleEngine/LineCrossDetector/LineCross", "IsLineCross"),
    ("tns1:RuleEngine/TamperDetector/Tamper", "IsTamper"),
])
def test_tapo_unclassified_detectors_are_motion_of_unknown_class(topic: str, field: str) -> None:
    from survng.app.camera_semantics import camera_notice_admission

    listener = _tapo_listener()
    started = _tapo_notice(field, "true")
    cleared = _tapo_notice(field, "false")

    assert listener._motion_event_state(topic, started) is True
    assert listener._motion_event_state(topic, cleared) is False
    # No class is claimed: ordinary validation decides, never the fast path.
    assert semantic_motion_kind(topic) is None
    assert camera_semantic_reports(topic, started, ["person", "car"]) == []
    assert camera_notice_admission(topic, started, ["person"])["kind"] == "generic"
    assert not priority_motion_topic(topic)
    # Without an explicit state the notice is not a start.
    assert listener._motion_event_state(topic, "<tt:Message/>") is None


def test_unclassified_detector_match_is_exact() -> None:
    from survng.app.motion_topics import is_unclassified_detector_topic

    assert is_unclassified_detector_topic("tns1:RuleEngine/tns2:TamperDetector/Tamper")
    assert not is_unclassified_detector_topic("tns1:RuleEngine/TamperDetector/Other")
    assert _tapo_listener()._motion_event_state(
        "tns1:RuleEngine/VendorDetector/Tamper", _tapo_notice("IsTamper", "true")
    ) is None


def test_unclassified_detector_never_claims_a_payload_class() -> None:
    from survng.app.camera_semantics import camera_notice_admission

    topic = "tns1:RuleEngine/TPSmartEventDetector/TPSmartEvent"
    message = (
        '<tt:Data><tt:SimpleItem Name="IsTPSmartEvent" Value="true"/>'
        '<tt:SimpleItem Name="ObjectType" Value="Human"/></tt:Data>'
    )
    assert camera_semantic_reports(topic, message, ["person"]) == []
    assert camera_notice_admission(topic, message, ["person"])["kind"] == "generic"
    assert _tapo_listener()._motion_event_state(topic, message) is True


@pytest.mark.parametrize("rule", ["MotionZone", "IVS-1"])
def test_listener_field_detector_does_not_depend_on_rule_name(rule: str) -> None:
    topic = "tns1:RuleEngine/FieldDetector/ObjectsInside"
    message = (
        f'<tt:Message><tt:Source><tt:SimpleItem Name="Rule" Value="{rule}"/></tt:Source>'
        '<tt:Data><tt:SimpleItem Name="IsInside" Value="true"/></tt:Data>'
        '</tt:Message>'
    )
    listener = _tapo_listener()
    assert listener._motion_event_state(topic, message) is True
    assert listener._motion_event_state(topic, message.replace("true", "false")) is False
    assert listener._motion_event_state("RuleEngine/Other/ObjectsInside", message) is None
    assert not priority_motion_topic(topic, message)


@pytest.mark.parametrize("topic", [
    "tns1:RuleEngine/TPSmartEventDetector/TPSmartEvent",
    "tns1:RuleEngine/CellMotionDetector/TpSmartEvent",
])
@pytest.mark.parametrize("field,category", [
    ("IsVehicle", "vehicle"),
    ("IsPet", "animal"),
    ("IsPeople", "person"),
])
def test_tapo_smart_event_fields_name_a_class_as_provenance_only(
    topic: str, field: str, category: str
) -> None:
    from survng.app.camera_semantics import (
        DETECTOR_FIELD_BASIS,
        camera_notice_admission,
        reported_notice_category,
    )

    listener = _tapo_listener()
    started = _tapo_notice(field, "true")
    cleared = _tapo_notice(field, "false")

    assert listener._motion_event_state(topic, started) is True
    assert listener._motion_event_state(topic, cleared) is False
    reports = camera_semantic_reports(topic, started, ["person", "car", "dog"])
    assert [report["category"] for report in reports] == [category]
    assert reports[0]["basis"] == DETECTOR_FIELD_BASIS
    assert "reported_class" not in reports[0]
    assert camera_semantic_reports(topic, cleared, ["person"]) == []
    assert reported_notice_category(topic, cleared) == category
    # Unconfirmed on a real camera: ordinary validation, never the fast path.
    assert camera_notice_admission(topic, started, ["person", "car", "dog"])["kind"] == "generic"
    assert not priority_motion_topic(topic, started)


def test_tapo_affirmed_field_names_the_class_over_a_cleared_one() -> None:
    from survng.app.camera_semantics import reported_notice_category

    topic = "tns1:RuleEngine/TPSmartEventDetector/TPSmartEvent"
    message = (
        '<tt:Message UtcTime="2026-11-30T19:00:00Z"><tt:Data>'
        '<tt:SimpleItem Name="IsPeople" Value="false"/>'
        '<tt:SimpleItem Name="IsVehicle" Value="true"/>'
        '</tt:Data></tt:Message>'
    )
    assert reported_notice_category(topic, message) == "vehicle"
    assert [r["category"] for r in camera_semantic_reports(topic, message, ["car"])] == ["vehicle"]


@pytest.mark.parametrize("topic", [
    "tns1:RuleEngine/TPSmartEventDetector/TPSmartEvent",
    "tns1:RuleEngine/CellMotionDetector/TpSmartEvent",
])
@pytest.mark.parametrize("field", ["IsPackageDeliver", "IsPackagePickup"])
def test_tapo_package_fields_are_motion_of_unknown_class(topic: str, field: str) -> None:
    listener = _tapo_listener()

    assert listener._motion_event_state(topic, _tapo_notice(field, "true")) is True
    assert listener._motion_event_state(topic, _tapo_notice(field, "false")) is False
    assert camera_semantic_reports(topic, _tapo_notice(field, "true"), ["person"]) == []


def test_detector_fields_name_no_class_on_other_topics() -> None:
    # IsVehicle on a generic motion topic is a state, not a class claim.
    topic = "tns1:RuleEngine/CellMotionDetector/Motion"
    message = _tapo_notice("IsVehicle", "true")
    assert camera_semantic_reports(topic, message, ["car"]) == []
    assert _tapo_listener()._motion_event_state(topic, message) is True


@pytest.mark.parametrize("raw,normalized", [
    ("tns1:RuleEngine/TPSmartEventDetector/TPSmartEvent//.", "ruleengine/tpsmarteventdetector/tpsmartevent"),
    ("tns1:RuleEngine/PeopleDetector/People/.", "ruleengine/peopledetector/people"),
    ("tns1:RuleEngine/CellMotionDetector/Motion/", "ruleengine/cellmotiondetector/motion"),
])
def test_trailing_dot_segments_are_dropped(raw: str, normalized: str) -> None:
    assert normalize_motion_topic(raw) == normalized


def test_trailing_dot_topics_keep_their_meaning() -> None:
    from survng.app.motion_topics import is_unclassified_detector_topic

    assert semantic_motion_kind("tns1:RuleEngine/PeopleDetector/People/.") == "person"
    assert is_unclassified_detector_topic("tns1:RuleEngine/TPSmartEventDetector/TPSmartEvent//.")
