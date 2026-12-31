from __future__ import annotations

import json
import threading
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from survng.app.motion import MotionQualificationResult
from survng.app.ema_v2 import CameraNotice
from survng.app.events import EventStore
from survng.app.motion_decisions import (
    COMPLETED_REFINEMENT_MEMORY,
    MotionDecisionOrchestrator,
    audit_features,
    is_confident_nuisance,
    is_borderline_candidate,
    priority_motion_topic,
    should_verify_suppression,
)
from survng.app.config import MotionQualificationConfig
from survng.app.motion_events import (
    MotionEventCoordinator,
    MotionTrigger,
    MotionTriggerBatch,
)


def test_motion_policy_helpers_are_deterministic_and_categorical() -> None:
    result = MotionQualificationResult(False, 0.47, 0.48, "low_score", 4, {})

    assert priority_motion_topic("manual")
    assert priority_motion_topic("rule/PersonDetected")
    assert not priority_motion_topic("onvif/motion")
    assert is_borderline_candidate(result, True, 0.03)
    assert not is_borderline_candidate(result, False, 0.03)
    assert should_verify_suppression("stable-decision", 0.5) == (
        should_verify_suppression("stable-decision", 0.5)
    )
    assert not should_verify_suppression("stable-decision", 0.0)
    assert should_verify_suppression("stable-decision", 1.0)


def test_confident_nuisance_requires_categorical_supporting_evidence() -> None:
    uncertain_stationary = MotionQualificationResult(
        False, 0.2, 0.5, "stationary_foreground", 3, {"motion_progress": 0.1}
    )
    learned_stationary = MotionQualificationResult(
        False,
        0.2,
        0.5,
        "stationary_region",
        3,
        {
            "stationary_region_count": 2,
            "motion_progress": 0.2,
            "robust_displacement": 0.01,
            "stationary_max_displacement_threshold": 0.03,
        },
    )
    illumination = MotionQualificationResult(
        False,
        0.1,
        0.5,
        "global_illumination_change",
        3,
        {"global_change": 0.7, "global_change_threshold": 0.55},
    )

    assert not is_confident_nuisance(uncertain_stationary)
    assert is_confident_nuisance(learned_stationary)
    assert is_confident_nuisance(illumination)


def test_audit_features_copies_inputs_and_attaches_pipeline_telemetry() -> None:
    result = MotionQualificationResult(
        False,
        0.2,
        0.5,
        "low_score",
        2,
        {"blob_count": 1},
        telemetry={"schema_version": 1},
    )

    features = audit_features(result)

    assert features == {
        "blob_count": 1,
        "pipeline_telemetry": {"schema_version": 1},
    }
    features["blob_count"] = 2
    assert result.features["blob_count"] == 1


def test_orchestrator_executes_an_off_mode_trigger_and_clears_active_batch() -> None:
    events = MotionEventCoordinator(queue_size=4, retry_limit=2, camera_id="gate")
    stop_event = threading.Event()
    process_incident = Mock()

    def process(*_args: object, **_kwargs: object) -> Mock:
        stop_event.set()
        return Mock(as_dict=Mock(return_value={
            "event_id": 42,
            "object_detected": True,
            "snapshot_path": "",
        }))

    process_incident.side_effect = process
    incidents = Mock()
    incidents.process = process_incident
    qualification = Mock()
    qualification.settings.return_value = ("camera_rescue", "balanced", 640)
    qualification.rescue_settings.return_value = (False, 0.0)
    qualification.suppression_verification_rate.return_value = 0.0
    state = Mock()
    orchestrator = MotionDecisionOrchestrator(
        camera_id="gate",
        events=events,
        audit_recorder=Mock(),
        config=MotionQualificationConfig(burst_quiet_seconds=0.1),
        qualification=qualification,
        incidents=incidents,
        media=Mock(),
        analysis=Mock(),
        state=state,
        model_labels=lambda: ["person", "car"],
    )
    now = datetime.now(timezone.utc)
    assert events.enqueue(
        MotionTrigger(
            topic="RuleEngine/VehicleDetect",
            message="",
            event_at=now,
            received_at=now.timestamp(),
        )
    )

    orchestrator.run_until_error(stop_event)

    process_incident.assert_called_once()
    durable_qualification = process_incident.call_args.args[3]
    assert durable_qualification["camera_semantics"]["reports"][0]["category"] == "vehicle"
    state.publish_event.assert_called_once()
    state.record_decision.assert_called_once()
    assert events.active_triggers is None


def test_camera_primary_batch_preserves_route_provenance_for_admission() -> None:
    events = MotionEventCoordinator(queue_size=4, retry_limit=2)
    qualification = Mock()
    qualification.settings.return_value = ("camera_rescue", "balanced", 640)
    qualification.rescue_settings.return_value = (False, 0.0)
    qualification.suppression_verification_rate.return_value = 0.0
    incidents = Mock()
    incidents.process.return_value.as_dict.return_value = {
        "event_id": None,
        "object_detected": False,
        "snapshot_path": "",
    }
    orchestrator = MotionDecisionOrchestrator(
        camera_id="gate",
        events=events,
        audit_recorder=Mock(),
        config=MotionQualificationConfig(burst_quiet_seconds=0.1),
        qualification=qualification,
        incidents=incidents,
        media=Mock(),
        analysis=Mock(),
        state=Mock(),
    )
    now = datetime.now(timezone.utc)
    route_id = "route:gate:back-left:58395"
    route = MotionTrigger(
        topic="adaptive/visual_backup",
        message="route watch",
        event_at=now,
        received_at=now.timestamp(),
        detection_intent_id=route_id,
        delivery_job_id=route_id,
        prequalified=MotionQualificationResult(
            True, 0.8, 0.5, "route_watch", 1,
            {"security_verification_reason": "route_watch", "route_detection_watch": {
                "origin_camera_id": "back-left", "origin_event_id": 58395,
            }},
        ),
    )
    primary = MotionTrigger(
        topic="rule/person",
        message="",
        event_at=now,
        received_at=now.timestamp(),
    )

    orchestrator._process_batch(MotionTriggerBatch((route, primary)), threading.Event())

    persisted_qualification = incidents.process.call_args.args[3]
    assert persisted_qualification["detection_intent_id"] == route_id
    assert persisted_qualification["features"]["route_detection_watch"] == {
        "origin_camera_id": "back-left", "origin_event_id": 58395,
    }
    assert persisted_qualification["features"]["security_verification_reason"] == "route_watch"
    assert persisted_qualification["route_trigger_at_epoch"] == now.timestamp()


def test_retained_episode_camera_notice_supplies_semantic_provenance() -> None:
    events = MotionEventCoordinator(queue_size=4, retry_limit=2, camera_id="gate")
    now = datetime.now(timezone.utc)
    reserved = events.episode_controller.observe_camera(
        CameraNotice(
            "gate", now.timestamp(), 100.0, "RuleEngine/VehicleDetect", ""
        ),
        generation=0,
    )
    assert reserved.intent is not None
    events.episode_controller.acknowledge_admission(
        reserved.intent.intent_id, admitted=True, occurred_monotonic=100.1
    )
    trigger = MotionTrigger(
        topic="adaptive/visual_backup",
        message="ema",
        event_at=now,
        received_at=now.timestamp(),
        detection_intent_id=reserved.intent.intent_id,
    )
    qualification = Mock()
    qualification.settings.return_value = ("off", "balanced", 320)
    qualification.rescue_settings.return_value = (False, 0.0)
    qualification.suppression_verification_rate.return_value = 0.0
    incidents = Mock()
    incidents.process.return_value = Mock(as_dict=Mock(return_value={
        "event_id": 9, "object_detected": False, "snapshot_path": "",
    }))
    orchestrator = MotionDecisionOrchestrator(
        camera_id="gate", events=events, audit_recorder=Mock(),
        config=MotionQualificationConfig(burst_quiet_seconds=0.1),
        qualification=qualification, incidents=incidents, media=Mock(),
        analysis=Mock(), state=Mock(), model_labels=lambda: ["car", "truck"],
    )

    orchestrator._process_batch(MotionTriggerBatch((trigger,)), threading.Event())

    reports = incidents.process.call_args.args[3]["camera_semantics"]["reports"]
    assert reports[0]["candidate_model_classes"] == ["car", "truck"]


def test_stopping_batch_skips_qualification_and_releases_adaptive_state() -> None:
    events = MotionEventCoordinator(queue_size=4, retry_limit=2)
    stop_event = threading.Event()
    stop_event.set()
    adaptive = MotionTrigger(
        topic="adaptive/motion",
        message="motion",
        event_at=datetime.now(timezone.utc),
        received_at=100.0,
    )
    batch = MotionTriggerBatch((adaptive,))
    events.set_active(batch)
    qualification = Mock()
    qualification.settings.return_value = ("camera", "default", 640)
    qualification.rescue_settings.return_value = (False, 0.0)
    qualification.suppression_verification_rate.return_value = 0.0
    state = Mock()
    orchestrator = MotionDecisionOrchestrator(
        camera_id="gate",
        events=events,
        audit_recorder=Mock(),
        config=MotionQualificationConfig(burst_quiet_seconds=0.1),
        qualification=qualification,
        incidents=Mock(),
        media=Mock(),
        analysis=Mock(),
        state=state,
    )

    orchestrator._process_batch(batch, stop_event)

    qualification.qualify_burst.assert_not_called()
    assert events.active_triggers is None


def test_uncertain_camera_rejection_receives_bounded_object_verification() -> None:
    events = MotionEventCoordinator(queue_size=4, retry_limit=2)
    now = datetime.now(timezone.utc)
    trigger = MotionTrigger(
        topic="onvif/motion",
        message="motion",
        event_at=now,
        received_at=now.timestamp(),
        decision_id="camera-uncertain",
    )
    result = MotionQualificationResult(
        False,
        0.18,
        0.48,
        "low_persistence",
        2,
        {"persistence_seconds": 0.3},
    )
    qualification = Mock()
    qualification.settings.return_value = ("camera", "balanced", 640)
    qualification.rescue_settings.return_value = (False, 0.0)
    qualification.suppression_verification_rate.return_value = 0.0
    qualification.qualify_burst.return_value = (result, {})
    incidents = Mock()
    incidents.process.return_value = Mock(as_dict=Mock(return_value={
        "event_id": None,
        "object_detected": False,
        "snapshot_path": "",
        "rejection_reason": "no_eligible_object",
    }))
    state = Mock()
    orchestrator = MotionDecisionOrchestrator(
        camera_id="gate",
        events=events,
        audit_recorder=Mock(),
        config=MotionQualificationConfig(burst_quiet_seconds=0.1),
        qualification=qualification,
        incidents=incidents,
        media=Mock(),
        analysis=Mock(),
        state=state,
    )

    orchestrator._process_batch(MotionTriggerBatch((trigger,)), threading.Event())

    assert incidents.process.call_count == 1
    process_kwargs = incidents.process.call_args.kwargs
    assert process_kwargs["require_eligible_object"] is True
    assert process_kwargs["require_motion_correlation"] is False
    published = state.publish_event.call_args.args[1]
    assert published["camera_uncertainty_verification"] is True
    assert published["confident_nuisance"] is False
    state.increment_stat.assert_any_call("camera_uncertainty_checks", 1)


CELL_MOTION_TOPIC = "tns1:RuleEngine/tns2:CellMotionDetector/Motion"
ACTIVE = '<tt:SimpleItem Name="State" Value="true"/>'
INACTIVE = '<tt:SimpleItem Name="State" Value="false"/>'
CELL_MOTION_ACTIVE = '<tt:SimpleItem Name="IsMotion" Value="true"/>'


def _rescue_orchestrator(
    events: MotionEventCoordinator,
    *,
    qualify: MotionQualificationResult | None = None,
    labels: list[str] | None = None,
) -> tuple[MotionDecisionOrchestrator, Mock, Mock, Mock]:
    qualification = Mock()
    qualification.settings.return_value = ("camera_rescue", "balanced", 640)
    qualification.rescue_settings.return_value = (False, 0.0)
    qualification.suppression_verification_rate.return_value = 0.0
    qualification.with_pipeline_telemetry.side_effect = lambda result: result
    qualification.qualify_burst.return_value = (
        qualify or MotionQualificationResult(True, 0.7, 0.5, "accepted", 3, {}),
        {},
    )
    incidents = Mock()
    incidents.process.return_value = Mock(as_dict=Mock(return_value={
        "event_id": 42,
        "object_detected": True,
        "snapshot_path": "",
    }))
    state = Mock()
    orchestrator = MotionDecisionOrchestrator(
        camera_id="gate",
        events=events,
        audit_recorder=Mock(),
        config=MotionQualificationConfig(burst_quiet_seconds=0.5),
        qualification=qualification,
        incidents=incidents,
        media=Mock(),
        analysis=Mock(),
        state=state,
        model_labels=lambda: labels or ["person", "car", "truck", "dog", "cat"],
    )
    return orchestrator, qualification, incidents, state


def _run_one(topic: str, message: str, **kwargs: object) -> tuple[Mock, Mock, Mock]:
    now = datetime.now(timezone.utc)
    orchestrator, qualification, incidents, state = _rescue_orchestrator(
        MotionEventCoordinator(queue_size=4, retry_limit=2), **kwargs  # type: ignore[arg-type]
    )
    orchestrator._process_batch(MotionTriggerBatch((MotionTrigger(
        topic=topic,
        message=message,
        event_at=now,
        received_at=now.timestamp(),
    ),)), threading.Event())
    return qualification, incidents, state


@pytest.mark.parametrize(("topic", "message", "category", "compatible"), [
    ("tns1:RuleEngine/MyRuleDetector/PeopleDetect", ACTIVE, "person", ["person"]),
    ("tns1:RuleEngine/MyRuleDetector/VehicleDetect", ACTIVE, "vehicle", ["car", "truck"]),
    ("tns1:RuleEngine/MyRuleDetector/DogCatDetect", ACTIVE, "animal", ["dog", "cat"]),
    ("RuleEngine/MyRuleDetector/Alarm", "{'Name': 'ObjectType', 'Value': 'car'}", "vehicle", ["car", "truck"]),
])
def test_camera_rescue_semantic_notice_bypasses_ema_qualification(
    topic: str, message: str, category: str, compatible: list[str],
) -> None:
    qualification, incidents, state = _run_one(topic, message)

    qualification.qualify_burst.assert_not_called()
    published = state.publish_event.call_args.args[1]
    assert published["reason"] == "camera_primary_fast_path"
    assert published["effective_accepted"] is True
    # The fast path still runs SurvNG's object check, with the persisted policy.
    persisted = incidents.process.call_args.args[3]
    assert persisted["camera_notice_admission"] == {
        "version": 1,
        "trigger_class": "semantic_camera",
        "categories": [category],
        "compatible_labels": compatible,
    }


@pytest.mark.parametrize(("topic", "message"), [
    (CELL_MOTION_TOPIC, CELL_MOTION_ACTIVE),
    ("onvif/motion", "motion"),
    ("tns1:VideoSource/MotionAlarm", ACTIVE),
    # A camera-local track under a rule named Person still needs normal validation.
    ("tns1:RuleEngine/FieldDetector/ObjectsInside",
     '<Message><Source><SimpleItem Name="Rule" Value="Person"/></Source>'
     '<Key><SimpleItem Name="ObjectId" Value="67"/></Key>'
     '<Data><SimpleItem Name="IsInside" Value="true"/></Data></Message>'),
    # Cleared, ambiguous, malformed and unknown vendor payloads.
    ("tns1:RuleEngine/MyRuleDetector/PeopleDetect", INACTIVE),
    ("tns1:RuleEngine/MyRuleDetector/PeopleDetect", '<tt:SimpleItem Name="State" Value="unknown"/>'),
    ("tns1:RuleEngine/MyRuleDetector/PeopleDetect", "<tt:Message><broken"),
    ("Vendor/Analytics/PersonCount", ACTIVE),
])
def test_camera_rescue_generic_or_unconfirmed_notice_is_qualified_normally(
    topic: str, message: str,
) -> None:
    qualification, incidents, state = _run_one(topic, message)

    qualification.qualify_burst.assert_called_once()
    published = state.publish_event.call_args.args[1]
    assert published["reason"] != "camera_primary_fast_path"
    assert published["reason"] == "accepted"
    persisted = incidents.process.call_args.args[3]
    assert persisted["camera_notice_admission"] == {
        "version": 1,
        "trigger_class": "generic_camera",
        "motion_validated": True,
    }


def test_camera_rescue_generic_notice_rejected_by_ema_needs_an_eligible_object() -> None:
    rejected = MotionQualificationResult(False, 0.1, 0.5, "low_score", 2, {})
    _qualification, incidents, state = _run_one(
        CELL_MOTION_TOPIC, CELL_MOTION_ACTIVE, qualify=rejected
    )

    published = state.publish_event.call_args.args[1]
    assert published["reason"] == "low_score"
    assert incidents.process.call_args.kwargs["require_eligible_object"] is True
    assert incidents.process.call_args.args[3]["camera_notice_admission"]["motion_validated"] is False


@pytest.mark.parametrize(("topic", "trigger_class"), [
    ("manual", "manual"),
    ("survng/speech", "speech"),
])
def test_camera_rescue_manual_and_speech_keep_the_primary_fast_path(
    topic: str, trigger_class: str,
) -> None:
    qualification, incidents, state = _run_one(topic, "")

    qualification.qualify_burst.assert_not_called()
    assert state.publish_event.call_args.args[1]["reason"] == "camera_primary_fast_path"
    assert incidents.process.call_args.args[3]["camera_notice_admission"]["trigger_class"] == trigger_class


def _first_quiet_seconds(topic: str, message: str) -> float:
    events = MotionEventCoordinator(queue_size=4, retry_limit=2)
    now = datetime.now(timezone.utc)
    assert events.enqueue(MotionTrigger(
        topic=topic,
        message=message,
        event_at=now,
        received_at=now.timestamp(),
    ))
    original_coalesce = events.coalesce
    events.coalesce = Mock(side_effect=original_coalesce)
    orchestrator, _qualification, _incidents, _state = _rescue_orchestrator(events)
    stop = threading.Event()
    events.coalesce.side_effect = lambda *args, **kwargs: (
        stop.set() or None
    )

    orchestrator.run_until_error(stop)

    return events.coalesce.call_args.kwargs["quiet_seconds"]


def test_camera_rescue_semantic_notice_skips_burst_coalescing_delay() -> None:
    assert _first_quiet_seconds("RuleEngine/PersonDetect", ACTIVE) == 0.0
    assert _first_quiet_seconds("manual", "") == 0.0


@pytest.mark.parametrize(("topic", "message"), [
    (CELL_MOTION_TOPIC, CELL_MOTION_ACTIVE),
    ("onvif/motion", "motion"),
    ("RuleEngine/PersonDetect", INACTIVE),
    ("adaptive/motion", "ema"),
])
def test_both_peers_start_without_a_burst_delay_except_unmanaged_visual_batch(
    topic: str, message: str,
) -> None:
    assert _first_quiet_seconds(topic, message) == (0.5 if topic == "adaptive/motion" else 0.0)


def test_claimed_trigger_is_released_when_shutdown_arrives_after_claim() -> None:
    stop = threading.Event()
    now = datetime.now(timezone.utc)
    trigger = MotionTrigger(
        topic="adaptive/visual_backup",
        message="motion",
        event_at=now,
        received_at=now.timestamp(),
        delivery_job_id="claimed-1",
    )
    events = Mock()

    def claim(*_args: object, **_kwargs: object) -> MotionTrigger:
        stop.set()
        return trigger

    events.next_trigger.side_effect = claim
    events.episode_controller = Mock()
    orchestrator = MotionDecisionOrchestrator(
        camera_id="gate",
        events=events,
        audit_recorder=Mock(),
        config=MotionQualificationConfig(),
        qualification=Mock(),
        incidents=Mock(),
        media=Mock(),
        analysis=Mock(),
        state=Mock(),
    )

    orchestrator.run_until_error(stop)

    events.release_deliveries.assert_called_once()
    released = events.release_deliveries.call_args.args[0]
    assert released.triggers == (trigger,)


def test_shutdown_after_durable_claim_returns_row_to_queued_state() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        stop = threading.Event()
        store = EventStore(Path(tmpdir))
        events = MotionEventCoordinator(
            queue_size=4,
            retry_limit=2,
            camera_id="gate",
            durable_store=store,
        )
        now = datetime.now(timezone.utc)
        assert events.enqueue(MotionTrigger(
            topic="adaptive/visual_backup",
            message="motion",
            event_at=now,
            received_at=now.timestamp(),
            detection_intent_id="durable-claim-1",
        ))
        original_claim = store.claim_motion_trigger

        def claim(*args: object, **kwargs: object) -> dict | None:
            claimed = original_claim(*args, **kwargs)
            stop.set()
            return claimed

        store.claim_motion_trigger = claim  # type: ignore[method-assign]
        qualification = Mock()
        orchestrator = MotionDecisionOrchestrator(
            camera_id="gate",
            events=events,
            audit_recorder=Mock(),
            config=MotionQualificationConfig(),
            qualification=qualification,
            incidents=Mock(),
            media=Mock(),
            analysis=Mock(),
            state=Mock(),
        )

        orchestrator.run_until_error(stop)

        assert store.motion_trigger_status("gate") == {"queued": 1}


def test_durable_delivery_uses_one_persisted_retry_budget() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        store = EventStore(Path(tmpdir))
        events = MotionEventCoordinator(
            queue_size=4,
            retry_limit=2,
            camera_id="gate",
            durable_store=store,
        )
        reserved = events.episode_controller.observe_camera(
            CameraNotice("gate", 100.0, 100.0, "RuleEngine/PersonDetect"),
            generation=0,
        )
        assert reserved.intent is not None
        events.episode_controller.acknowledge_admission(
            reserved.intent.intent_id,
            admitted=True,
            occurred_monotonic=100.1,
        )
        now = datetime.now(timezone.utc)
        assert events.enqueue(MotionTrigger(
            topic="RuleEngine/PersonDetect",
            message="",
            event_at=now,
            received_at=now.timestamp(),
            detection_intent_id=reserved.intent.intent_id,
        ))
        original_fail = store.fail_motion_trigger

        def fail_and_make_due(*args: object, **kwargs: object) -> bool:
            retrying = original_fail(*args, **kwargs)
            if retrying:
                with store._connect_jobs() as connection:
                    connection.execute(
                        "update motion_trigger_jobs set available_at = 0 where id = ?",
                        (args[0],),
                    )
            return retrying

        store.fail_motion_trigger = fail_and_make_due  # type: ignore[method-assign]
        qualification = Mock()
        qualification.settings.return_value = ("camera_rescue", "balanced", 640)
        qualification.rescue_settings.return_value = (False, 0.0)
        qualification.suppression_verification_rate.return_value = 0.0
        incidents = Mock()
        incidents.process.side_effect = RuntimeError("detector unavailable")
        state = Mock()
        orchestrator = MotionDecisionOrchestrator(
            camera_id="gate",
            events=events,
            audit_recorder=Mock(),
            config=MotionQualificationConfig(burst_quiet_seconds=0.1),
            qualification=qualification,
            incidents=incidents,
            media=Mock(),
            analysis=Mock(),
            state=state,
        )
        stop = threading.Event()
        thread = threading.Thread(target=orchestrator.run, args=(stop,))
        thread.start()
        waiter = threading.Event()
        for _ in range(100):
            if store.motion_trigger_status("gate") == {"failed": 1}:
                break
            waiter.wait(0.01)
        stop.set()
        events.signal_stop()
        thread.join(1.0)

        assert not thread.is_alive()
        assert incidents.process.call_count == 3
        assert events.retry_queue_depth() == 0
        assert events.episode_snapshot()["request_status"] == "failed"
        assert store.motion_trigger_status("gate") == {"failed": 1}
        retry_stats = [
            call.args for call in state.increment_stat.call_args_list
            if call.args and call.args[0] in {"event_retries", "event_retry_drops"}
        ]
        assert retry_stats == [
            ("event_retries", 1),
            ("event_retries", 1),
            ("event_retry_drops", 1),
        ]


def test_learned_camera_nuisance_remains_suppressed_without_forced_check() -> None:
    events = MotionEventCoordinator(queue_size=4, retry_limit=2)
    now = datetime.now(timezone.utc)
    result = MotionQualificationResult(
        False,
        0.2,
        0.48,
        "stationary_region",
        4,
        {
            "stationary_region_count": 1,
            "motion_progress": 0.2,
            "robust_displacement": 0.01,
            "stationary_max_displacement_threshold": 0.03,
        },
    )
    qualification = Mock()
    qualification.settings.return_value = ("camera", "balanced", 640)
    qualification.rescue_settings.return_value = (False, 0.0)
    qualification.suppression_verification_rate.return_value = 0.0
    qualification.qualify_burst.return_value = (result, {})
    incidents = Mock()
    state = Mock()
    orchestrator = MotionDecisionOrchestrator(
        camera_id="gate",
        events=events,
        audit_recorder=Mock(),
        config=MotionQualificationConfig(burst_quiet_seconds=0.1),
        qualification=qualification,
        incidents=incidents,
        media=Mock(),
        analysis=Mock(),
        state=state,
    )
    trigger = MotionTrigger(
        topic="onvif/motion",
        message="motion",
        event_at=now,
        received_at=now.timestamp(),
        decision_id="camera-nuisance",
    )

    orchestrator._process_batch(MotionTriggerBatch((trigger,)), threading.Event())

    incidents.process.assert_not_called()
    published = state.publish_event.call_args.args[1]
    assert published["camera_uncertainty_verification"] is False
    assert published["confident_nuisance"] is True


def _region_rejection(score: float) -> MotionQualificationResult:
    """A learned stationary-region rejection with all its categorical evidence."""
    return MotionQualificationResult(
        False,
        score,
        0.48,
        "stationary_region",
        4,
        {
            "stationary_region_count": 1,
            "motion_progress": 0.2,
            "robust_displacement": 0.01,
            "stationary_max_displacement_threshold": 0.03,
        },
    )


@pytest.mark.parametrize("score", [0.48, 0.51, 0.71])
def test_a_region_rejection_scoring_at_the_threshold_is_not_a_confident_nuisance(score) -> None:
    # The region alone vetoed motion the scorer would otherwise accept.
    assert not is_confident_nuisance(_region_rejection(score))
    assert is_confident_nuisance(_region_rejection(0.47))


def _camera_batch_orchestrator(result, *, decision_id, rate=0.0, mode="camera"):
    events = MotionEventCoordinator(queue_size=4, retry_limit=2)
    now = datetime.now(timezone.utc)
    qualification = Mock()
    qualification.settings.return_value = (mode, "balanced", 640)
    qualification.rescue_settings.return_value = (True, 0.03)
    qualification.suppression_verification_rate.return_value = rate
    qualification.qualify_burst.return_value = (result, {})
    qualification.with_pipeline_telemetry.return_value = result
    incidents = Mock()
    incidents.process.return_value = Mock(as_dict=Mock(return_value={
        "event_id": None,
        "object_detected": False,
        "snapshot_path": "",
        "rejection_reason": "no_eligible_object",
    }))
    state = Mock()
    orchestrator = MotionDecisionOrchestrator(
        camera_id="gate",
        events=events,
        audit_recorder=Mock(),
        config=MotionQualificationConfig(burst_quiet_seconds=0.1),
        qualification=qualification,
        incidents=incidents,
        media=Mock(),
        analysis=Mock(),
        state=state,
    )
    trigger = MotionTrigger(
        topic="onvif/motion",
        message="motion",
        event_at=now,
        received_at=now.timestamp(),
        decision_id=decision_id,
    )
    return orchestrator, trigger, incidents, state


@pytest.mark.parametrize("score", [0.48, 0.51, 0.71])
def test_a_region_rejection_scoring_at_the_threshold_is_verified_by_the_detector(score) -> None:
    orchestrator, trigger, incidents, state = _camera_batch_orchestrator(
        _region_rejection(score), decision_id="camera-region-above",
    )

    orchestrator._process_batch(MotionTriggerBatch((trigger,)), threading.Event())

    # Verified exactly like a stationary_foreground rejection.
    assert incidents.process.call_count == 1
    assert incidents.process.call_args.kwargs["require_eligible_object"] is True
    published = state.publish_event.call_args.args[1]
    assert published["confident_nuisance"] is False
    assert published["borderline_candidate"] is False
    assert published["suppression_verification_candidate"] is True
    assert published["camera_uncertainty_verification"] is True
    state.increment_stat.assert_any_call("camera_uncertainty_checks", 1)


def test_a_region_rejection_below_the_threshold_still_skips_the_detector() -> None:
    orchestrator, trigger, incidents, state = _camera_batch_orchestrator(
        _region_rejection(0.47), decision_id="camera-region-below",
    )

    orchestrator._process_batch(MotionTriggerBatch((trigger,)), threading.Event())

    incidents.process.assert_not_called()
    published = state.publish_event.call_args.args[1]
    assert published["confident_nuisance"] is True
    assert published["suppression_verification_candidate"] is False


@pytest.mark.parametrize(("topic", "reason", "verify"), [
    ("onvif/motion", "persistent_scene_motion", True),
    ("onvif/motion", "stationary_region", False),
    ("adaptive/motion", "persistent_scene_motion", False),
])
def test_pending_verification_on_retry_is_specific_to_generic_persistent_motion(
    topic, reason, verify,
) -> None:
    result = _region_rejection(0.2) if reason == "stationary_region" else MotionQualificationResult(
        False, 0.5, 0.48, reason, 4,
        {"motion_progress": 0.2, "direction_consistency": 0.3, "containment_radius": 0.02},
    )
    orchestrator, trigger, incidents, _ = _camera_batch_orchestrator(
        result, decision_id="retry", mode="adaptive", rate=0.0,
    )
    trigger.topic = topic
    trigger.retry_count = 1
    trigger.retry_qualification_result = result
    trigger.retry_diagnostics = {"continuous_initially_pending": True}

    orchestrator._process_batch(MotionTriggerBatch((trigger,)), threading.Event())

    assert incidents.process.called is verify


def test_an_adaptive_only_region_rejection_keeps_the_sampled_check() -> None:
    result = _region_rejection(0.71)
    orchestrator, _trigger, incidents, state = _camera_batch_orchestrator(
        result, decision_id="adaptive-region-above", mode="adaptive",
    )
    now = datetime.now(timezone.utc)
    trigger = MotionTrigger(
        topic="adaptive/motion",
        message="adaptive motion",
        event_at=now,
        received_at=now.timestamp(),
        decision_id="adaptive-region-above",
        prequalified=result,
    )

    orchestrator._process_batch(MotionTriggerBatch((trigger,)), threading.Event())

    # Adaptive-only batches are verified only by the sampled rate, as before.
    incidents.process.assert_not_called()
    published = state.publish_event.call_args.args[1]
    assert published["suppression_verification_candidate"] is False
    assert published["camera_uncertainty_verification"] is False


@pytest.mark.parametrize("live_probe", [False, True])
def test_active_followup_requires_correlated_object_and_records_audit(
    live_probe: bool,
) -> None:
    events = MotionEventCoordinator(queue_size=4, retry_limit=2)
    now = datetime.now(timezone.utc)
    result = MotionQualificationResult(
        True,
        0.82,
        0.48,
        "active_event_new_motion",
        3,
        {
            "active_event_followup": True,
            "active_event_followup_anchor": 1,
            "motion_regions": [[0.55, 0.55, 0.85, 0.9]],
            **({"live_probe": True} if live_probe else {}),
        },
    )
    trigger = MotionTrigger(
        topic="adaptive/active_followup",
        message="new credible motion during active EMA event",
        event_at=now,
        received_at=now.timestamp(),
        prequalified=result,
    )
    batch = MotionTriggerBatch((trigger,))
    qualification = Mock()
    qualification.settings.return_value = ("adaptive", "balanced", 320)
    qualification.rescue_settings.return_value = (False, 0.0)
    qualification.suppression_verification_rate.return_value = 0.0
    qualification.with_pipeline_telemetry.return_value = result
    incidents = Mock()
    incidents.process.return_value = Mock(as_dict=Mock(return_value={
        "event_id": None,
        "object_detected": False,
        "snapshot_path": "followup.webp",
        "rejection_reason": "no_object_detected",
        "motion_correlation": {"required": True},
    }))
    audit = Mock()
    state = Mock()
    events.episode_controller.observe_camera(
        CameraNotice("camera", now.timestamp(), 100.0, "onvif/motion"),
        generation=0,
    )
    events.link_incident(42)
    orchestrator = MotionDecisionOrchestrator(
        camera_id="gate",
        events=events,
        audit_recorder=audit,
        config=MotionQualificationConfig(burst_quiet_seconds=0.1),
        qualification=qualification,
        incidents=incidents,
        media=Mock(),
        analysis=Mock(),
        state=state,
    )

    orchestrator._process_batch(batch, threading.Event())

    process_kwargs = incidents.process.call_args.kwargs
    assert process_kwargs["require_eligible_object"] is True
    assert process_kwargs["require_motion_correlation"] is True
    assert incidents.process.call_args.args[3]["live_probe"] is live_probe
    audit_kwargs = audit.record_audit.call_args.kwargs
    assert audit_kwargs["category"] == "active_followup"
    assert audit_kwargs["related_event_id"] == 42
    assert audit_kwargs["object_detected"] is False
    state.increment_stat.assert_any_call("active_followup_no_object", 1)


def test_refined_active_followup_updates_completed_outcome_telemetry() -> None:
    events = MotionEventCoordinator(queue_size=4, retry_limit=2)
    state = Mock()
    audit = Mock()
    orchestrator = MotionDecisionOrchestrator(
        camera_id="gate",
        events=events,
        audit_recorder=audit,
        config=MotionQualificationConfig(),
        qualification=Mock(),
        incidents=Mock(),
        media=Mock(),
        analysis=Mock(),
        state=state,
    )
    refined = Mock()
    refined.as_dict.return_value = {
        "event_id": 55,
        "object_detected": True,
        "snapshot_path": "followup.webp",
        "rejection_reason": "",
        "motion_correlation": {"required": True},
        "depth_attribution": {"evaluated_count": 1, "would_admit_count": 1},
    }
    result = MotionQualificationResult(
        True,
        0.82,
        0.48,
        "active_event_new_motion",
        3,
        {},
    )

    orchestrator._record_refined_outcome(
        refined,
        decision_id="followup-refined",
        event_at=datetime.now(timezone.utc),
        mode="adaptive",
        sensitivity="balanced",
        result=result,
        trigger_count=1,
        visual_backup=False,
        active_followup=True,
        borderline_candidate=False,
        suppression_verification_candidate=False,
        episode_sequence=events.current_episode_sequence(),
        episode_managed=True,
    )

    state.increment_stat.assert_any_call("active_followup_objects", 1)
    audit_kwargs = audit.record_audit.call_args.kwargs
    assert audit_kwargs["category"] == "active_followup"
    assert audit_kwargs["event_id"] == 55
    assert audit_kwargs["features"]["depth_attribution"]["would_admit_count"] == 1


def test_durable_refinement_completion_is_retry_safe_and_idempotent() -> None:
    events = MotionEventCoordinator(queue_size=4, retry_limit=2)
    state = Mock()
    audit = Mock()
    audit.record_audit.side_effect = [RuntimeError("audit unavailable"), None]
    orchestrator = MotionDecisionOrchestrator(
        camera_id="gate",
        events=events,
        audit_recorder=audit,
        config=MotionQualificationConfig(),
        qualification=Mock(),
        incidents=Mock(),
        media=Mock(),
        analysis=Mock(),
        state=state,
    )
    refined = Mock()
    refined.as_dict.return_value = {
        "event_id": 55,
        "object_detected": True,
        "snapshot_path": "followup.webp",
        "rejection_reason": "",
        "motion_correlation": {"required": True},
    }
    event_at = datetime.now(timezone.utc)
    context = {
        "completion_id": "followup-refined:refinement",
        "decision_id": "followup-refined",
        "event_at": event_at.isoformat(),
        "mode": "adaptive",
        "sensitivity": "balanced",
        "result": MotionQualificationResult(
            True,
            0.82,
            0.48,
            "active_event_new_motion",
            3,
            {},
        ).as_dict(),
        "trigger_count": 1,
        "active_followup": True,
        "episode_sequence": events.current_episode_sequence(),
        "episode_managed": False,
    }

    with pytest.raises(RuntimeError, match="audit unavailable"):
        orchestrator._record_refined_outcome_from_context(refined, context)
    state.increment_stat.assert_not_called()

    orchestrator._record_refined_outcome_from_context(refined, context)
    orchestrator._record_refined_outcome_from_context(refined, context)

    assert audit.record_audit.call_count == 2
    assert state.increment_stat.call_count == 2
    state.increment_stat.assert_any_call("late_object_rescues", 1)
    state.increment_stat.assert_any_call("active_followup_objects", 1)


def test_durable_refinement_dedupe_memory_stays_bounded() -> None:
    events = MotionEventCoordinator(queue_size=4, retry_limit=2)
    orchestrator = MotionDecisionOrchestrator(
        camera_id="gate",
        events=events,
        audit_recorder=Mock(),
        config=MotionQualificationConfig(),
        qualification=Mock(),
        incidents=Mock(),
        media=Mock(),
        analysis=Mock(),
        state=Mock(),
    )
    refined = Mock()
    refined.as_dict.return_value = {
        "event_id": 55,
        "object_detected": True,
        "snapshot_path": "followup.webp",
        "rejection_reason": "",
        "motion_correlation": {"required": True},
    }
    event_at = datetime.now(timezone.utc).isoformat()

    def context_for(index: int) -> dict:
        return {
            "completion_id": f"decision-{index}:refinement",
            "decision_id": f"decision-{index}",
            "event_at": event_at,
            "mode": "adaptive",
            "sensitivity": "balanced",
            "result": MotionQualificationResult(
                True,
                0.82,
                0.48,
                "active_event_new_motion",
                3,
                {},
            ).as_dict(),
            "trigger_count": 1,
            "active_followup": True,
            "episode_sequence": events.current_episode_sequence(),
            "episode_managed": False,
        }

    overflow = COMPLETED_REFINEMENT_MEMORY + 25
    for index in range(overflow):
        orchestrator._record_refined_outcome_from_context(refined, context_for(index))

    assert len(orchestrator._completed_refinement_contexts) == COMPLETED_REFINEMENT_MEMORY
    assert len(orchestrator._completed_refinement_order) == COMPLETED_REFINEMENT_MEMORY
    # Recent completions stay deduplicated so durable replays remain idempotent.
    assert "decision-0:refinement" not in orchestrator._completed_refinement_contexts
    assert f"decision-{overflow - 1}:refinement" in orchestrator._completed_refinement_contexts


DOORBELL_SOURCE = "tns1:RuleEngine/MyRuleDetector/Visitor"


@pytest.mark.parametrize("mode", ["camera", "camera_rescue", "adaptive"])
@pytest.mark.parametrize("companion", [
    None,
    (CELL_MOTION_TOPIC, CELL_MOTION_ACTIVE),
    ("RuleEngine/MyRuleDetector/PeopleDetect", ACTIVE),
    ("survng/speech", ""),
])
def test_doorbell_press_decides_as_a_doorbell_in_every_mode(mode, companion) -> None:
    from survng.app.motion_topics import DOORBELL_TOPIC

    now = datetime.now(timezone.utc)
    orchestrator, qualification, incidents, state = _rescue_orchestrator(
        MotionEventCoordinator(queue_size=4, retry_limit=2)
    )
    qualification.settings.return_value = (mode, "balanced", 640)
    press = MotionTrigger(
        topic=DOORBELL_TOPIC, message="<press/>", event_at=now,
        received_at=now.timestamp(), source_topic=DOORBELL_SOURCE,
    )
    batch = [press]
    if companion is not None:
        # Earlier than the press: the press still represents the batch.
        batch.insert(0, MotionTrigger(
            topic=companion[0], message=companion[1],
            event_at=now - timedelta(seconds=1), received_at=now.timestamp(),
        ))

    orchestrator._process_batch(MotionTriggerBatch(tuple(batch)), threading.Event())

    qualification.qualify_burst.assert_not_called()
    topic, message, event_at, persisted = incidents.process.call_args.args[:4]
    assert topic == DOORBELL_TOPIC
    assert persisted["reason"] == "doorbell_trigger"
    assert persisted["trigger_source"] == "doorbell"
    assert persisted["camera_notice_admission"]["trigger_class"] == "doorbell"
    assert persisted["camera_notice_admission"]["source_topics"] == [DOORBELL_SOURCE]
    assert incidents.process.call_args.kwargs["require_eligible_object"] is False


def test_doorbell_trigger_survives_durable_round_trip() -> None:
    from survng.app.motion_topics import DOORBELL_TOPIC

    now = datetime.now(timezone.utc)
    trigger = MotionTrigger(
        topic=DOORBELL_TOPIC, message="<press/>", event_at=now,
        received_at=now.timestamp(), source_topic=DOORBELL_SOURCE,
    )

    restored = MotionTrigger.from_durable_payload(trigger.durable_payload(), "job-1")

    assert restored.topic == DOORBELL_TOPIC
    assert restored.source_topic == DOORBELL_SOURCE


def test_doorbell_takes_the_fast_path_without_burst_delay() -> None:
    assert _first_quiet_seconds("survng/doorbell", "") == 0.0


def _garage_orchestrator(process):
    events = MotionEventCoordinator(queue_size=4, retry_limit=2, camera_id="garage")
    qualification = Mock()
    qualification.settings.return_value = ("adaptive", "balanced", 320)
    qualification.rescue_settings.return_value = (False, 0.0)
    qualification.suppression_verification_rate.return_value = 0.0
    incidents = Mock()
    incidents.process.side_effect = process
    audit = Mock()
    state = Mock()
    orchestrator = MotionDecisionOrchestrator(
        camera_id="garage",
        events=events,
        audit_recorder=audit,
        config=MotionQualificationConfig(burst_quiet_seconds=0.1),
        qualification=qualification,
        incidents=incidents,
        media=Mock(),
        analysis=Mock(),
        state=state,
        model_labels=lambda: ["person", "car"],
    )
    return orchestrator, qualification, incidents, audit, state


def _garage_handler(store):
    import json

    import numpy as np

    from survng.app.config import CameraConfig, DetectionZone
    from survng.app.motion_pipeline import MotionDecisionHandler
    from survng.app.zones import apply_detection_zones

    camera = CameraConfig(
        id="garage", name="Garage", stream_url="rtsp://example.invalid/main",
        zones=[DetectionZone(
            name="Parked car", behavior="ignore", object_classes=["car"],
            points=[{"x": 0.0, "y": 0.5}, {"x": 1.0, "y": 0.5},
                    {"x": 1.0, "y": 1.0}, {"x": 0.0, "y": 1.0}],
        )],
    )

    def provider(_event_at, _qualification=None):
        car = {"label": "car", "confidence": 0.9,
               "box": {"x1": 20, "y1": 60, "x2": 80, "y2": 95}}
        apply_detection_zones(camera, [car], 100, 100, 0.35)
        return np.zeros((100, 100, 3), dtype=np.uint8), [car], "recording.mp4"

    return MotionDecisionHandler(
        camera_id="garage", events=store, detection_provider=provider,
        snapshot_writer=lambda _frame, _at: "garage.webp",
        object_serializer=json.dumps,
    )


def test_backup_visual_check_on_ignored_parked_car_creates_no_incident() -> None:
    store = Mock()
    store.add_event.return_value = {"id": 42, "created": True}
    handler = _garage_handler(store)

    def process(topic, message, event_at, qualification, **kwargs):
        return handler.handle(
            topic, message, event_at, qualification,
            require_eligible_object=kwargs["require_eligible_object"],
            require_motion_correlation=kwargs["require_motion_correlation"],
        )

    orchestrator, qualification, incidents, audit, state = _garage_orchestrator(process)
    now = datetime.now(timezone.utc)
    result = MotionQualificationResult(
        True, 0.8, 0.5, "visual_backup", 1,
        {"motion_regions": [[0.1, 0.1, 0.3, 0.3]]},
    )
    qualification.with_pipeline_telemetry.return_value = result
    trigger = MotionTrigger(
        topic="adaptive/visual_backup", message="backup visual check",
        event_at=now, received_at=now.timestamp(), prequalified=result,
    )

    orchestrator._process_batch(MotionTriggerBatch((trigger,)), threading.Event())

    process_kwargs = incidents.process.call_args.kwargs
    assert process_kwargs["require_eligible_object"] is True
    assert process_kwargs["require_motion_correlation"] is True
    store.add_event.assert_not_called()
    assert audit.record_audit.call_args.kwargs["object_detected"] is False


def test_camera_alarm_on_ignored_parked_car_does_not_require_an_object() -> None:
    store = Mock()
    store.add_event.return_value = {"id": 42, "created": True}
    handler = _garage_handler(store)

    def process(topic, message, event_at, qualification, **kwargs):
        return handler.handle(
            topic, message, event_at, qualification,
            require_eligible_object=kwargs["require_eligible_object"],
            require_motion_correlation=kwargs["require_motion_correlation"],
        )

    orchestrator, qualification, incidents, _audit, _state = _garage_orchestrator(process)
    qualification.settings.return_value = ("camera_rescue", "balanced", 640)
    now = datetime.now(timezone.utc)
    trigger = MotionTrigger(
        topic="RuleEngine/VehicleDetect", message="",
        event_at=now, received_at=now.timestamp(),
    )

    orchestrator._process_batch(MotionTriggerBatch((trigger,)), threading.Event())

    assert incidents.process.call_args.kwargs["require_eligible_object"] is False
    store.add_event.assert_called_once()


@pytest.mark.parametrize("mode", ["camera", "camera_rescue", "adaptive"])
def test_expired_accepted_refinement_preserves_live_detection(tmp_path: Path, mode: str) -> None:
    store = EventStore(tmp_path)
    event = store.add_event("gate", "motion", objects_json='[{"label":"person"}]')
    original = store.get(event["id"])
    store.enqueue_detection_job(
        camera_id="gate", job_id="job", dedupe_key="job",
        payload={
            "existing_event_id": event["id"],
            "completion_context": {
                "decision_id": "live",
                "event_at": event["created_at"],
                "mode": mode,
                "result": {"accepted": True},
                "live_object_detected": True,
                "live_event_id": event["id"],
            },
        },
    )

    assert store.expire_stale_detection_jobs("gate", maximum_age_seconds=0) == 1
    assert store.reconcile_motion_audits() == 0
    assert store.get(event["id"]) == original
    audits, count = store.motion_audits(camera_id="gate")
    assert count == 1
    audit = audits[0]
    assert audit["event_id"] == event["id"]
    assert audit["reason"] == "stale_refinement"
    assert audit["object_detected"] == 1
    features = json.loads(audit["features_json"])
    assert features["live_object_detected"] is True
    assert features["recorded_object_detected"] is None
    assert features["refinement_pending"] is False
    assert features["refinement_attempt"] == 0


def test_accepted_refinement_audit_exception_requires_expired_event() -> None:
    from survng.app.motion_audits import refinement_audit

    context = {"mode": "camera", "result": {"accepted": True}}
    assert refinement_audit(context, {"event_id": 1, "object_detected": True}) is None
    assert refinement_audit(context, {"event_id": 1, "rejection_reason": "camera_disabled"}) is None
    assert refinement_audit(context, {"rejection_reason": "stale_refinement"}) is None


def test_generic_notice_cannot_replace_a_vehicle_claim_merged_into_queued_ema() -> None:
    from survng.app.ema_v2 import EmaQualified
    events = MotionEventCoordinator(queue_size=4, retry_limit=2, camera_id="gate")
    worker, _, incidents, _ = _rescue_orchestrator(events)
    controller = events.episode_controller
    result = MotionQualificationResult(True, .8, .5, "qualified", 3, {})
    ema = EmaQualified("gate", 10, 100, result, .7, 3, 3, 9)
    intent = controller.observe_ema(ema, generation=0).intent
    controller.acknowledge_admission(intent.intent_id, admitted=True, occurred_monotonic=100.1)
    for at, topic in ((10.2, "RuleEngine/VehicleDetect"), (10.3, "onvif/motion")):
        controller.observe_camera(CameraNotice("gate", at, at + 90, topic, ACTIVE), generation=0)
    trigger = MotionTrigger(
        topic="adaptive/visual_backup", message="motion", prequalified=result,
        event_at=datetime.fromtimestamp(10, timezone.utc), received_at=10,
        detection_intent_id=intent.intent_id,
    )
    worker._process_batch(MotionTriggerBatch((trigger,)), threading.Event())
    record = incidents.process.call_args.args[3]
    assert record["camera_notice_admission"]["categories"] == ["vehicle"]
    assert record["motion_evidence"]["ema"]["captured_at"] == 10
    assert record["motion_evidence"]["camera"][0]["event_at"] == 10.2


def test_camera_first_preserves_qualified_frame_and_uses_one_visual_result() -> None:
    from survng.app.ema_v2 import EmaQualified
    events = MotionEventCoordinator(queue_size=4, retry_limit=2, camera_id="gate")
    worker, qualification, incidents, _ = _rescue_orchestrator(events)
    controller = events.episode_controller
    controller.start_generation(1)
    intent = controller.observe_camera(CameraNotice("gate", 10, 100, "onvif/motion"), generation=1).intent
    controller.acknowledge_admission(intent.intent_id, admitted=True, occurred_monotonic=100.1)
    result = MotionQualificationResult(True, .8, .5, "qualified", 3, {})
    ema = EmaQualified("gate", 10.7, 100.7, result, .7, 3, 3, 9.7, 10.6, 17, 2)
    controller.observe_ema(ema, generation=1)
    trigger = MotionTrigger(
        topic="onvif/motion", message="", lifecycle_generation=1,
        event_at=datetime.fromtimestamp(10, timezone.utc), received_at=10,
        detection_intent_id=intent.intent_id,
    )
    worker._process_batch(MotionTriggerBatch((trigger,)), threading.Event())
    qualification.qualify_burst.assert_not_called()
    record = incidents.process.call_args.args[3]
    assert record["camera_notice_admission"]["motion_validated"]
    assert record["evidence_frame_sequence"] == 17
    assert record["evidence_frame_at_epoch"] == 10.6
    assert record["evidence_capture_generation"] == 2
    assert record["evidence_lifecycle_generation"] == 1


@pytest.mark.parametrize("camera_first", [True, False])
@pytest.mark.parametrize("running", [True, False])
def test_first_zone_evidence_survives_peer_arrival_after_claim(tmp_path, camera_first, running):
    from survng.app.ema_v2 import EmaQualified
    from survng.app.motion_pipeline.decision_handler import MotionDecisionHandler
    from survng.app.motion_pipeline.object_detection import RecordedDetectionResult
    from tests.test_scene_establishment import picture
    from tests.test_scene_zone_admission import policy, zone

    store = EventStore(tmp_path)
    events = MotionEventCoordinator(queue_size=4, retry_limit=2, camera_id="gate")
    worker, _, incidents, _ = _rescue_orchestrator(
        events, qualify=MotionQualificationResult(True, 1, 0, "insufficient_frames", 1, {}),
    )
    controller = events.episode_controller
    handler = MotionDecisionHandler(
        camera_id="gate", events=store, snapshot_writer=lambda *_: "", object_serializer=json.dumps,
        establishment_zone_policy=lambda: policy(zone("Drive", "incident", .5, 1)),
        detection_provider=lambda at, *_: RecordedDetectionResult(
            picture(), [], "", {}, frame_captured_at_epoch=at.timestamp(),
            frame_source="live_fast_path", refinement_pending=True,
        ),
    )
    result = MotionQualificationResult(True, .8, .5, "qualified", 3, {
        "motion_region_track_id": 4, "motion_regions": [[.1, .6, .5, .9]],
    })

    def arrive(camera, at):
        if camera:
            notice = CameraNotice("gate", at, at + 90, "onvif/motion", ACTIVE)
            intent = controller.observe_camera(notice, generation=0).intent
            topic = notice.topic
        else:
            ema = EmaQualified("gate", at, at + 90, result, .7, 3, 3, at - 1)
            intent = controller.observe_ema(ema, generation=0).intent
            topic = "adaptive/active_followup" if camera_first else "adaptive/visual_backup"
        controller.acknowledge_admission(intent.intent_id, admitted=True, occurred_monotonic=at + 90)
        return MotionTrigger(
            topic=topic, message=ACTIVE if camera else "qualified visual motion",
            event_at=datetime.fromtimestamp(at, timezone.utc), received_at=at,
            prequalified=None if camera else result, detection_intent_id=intent.intent_id,
        )

    first = arrive(camera_first, 10)
    later = []

    def process(*args, **kwargs):
        if running and not later:
            later.append(arrive(not camera_first, 11))
        return handler.handle(*args, **{k: v for k, v in kwargs.items() if k.startswith("require_")})

    incidents.process.side_effect = process
    worker._process_batch(MotionTriggerBatch((first,)), threading.Event())
    assert not store.list_scene_incidents()
    if not running:
        later.append(arrive(not camera_first, 11))
    assert later[0].detection_intent_id != first.detection_intent_id
    worker._process_batch(MotionTriggerBatch(tuple(later)), threading.Event())
    incident, = store.list_scene_incidents()
    assert incident["establishment"]["reason"] == "eligible_zone_motion"
    assert incident["labels"] == []


@pytest.mark.parametrize(("label", "eligible", "x", "recheck"), [
    ("", False, 20, True), ("car", True, 20, True), ("person", False, 20, True),
    ("person", True, 20, False), ("person", True, 104, True),
])
def test_only_a_confirmed_camera_class_covers_the_next_visual_check(label, eligible, x, recheck):
    from survng.app.ema_v2 import EmaQualified, EpisodeDecisionReason
    from survng.app.motion_pipeline.decision_handler import MotionDecisionOutcome
    from tests.test_scene_establishment import detection
    events = MotionEventCoordinator(queue_size=4, retry_limit=2, camera_id="gate")
    worker, _, incidents, _ = _rescue_orchestrator(events)
    controller = events.episode_controller
    notice = CameraNotice("gate", 10, 100, "RuleEngine/PeopleDetect", ACTIVE)
    first = controller.observe_camera(notice, generation=0).intent
    controller.acknowledge_admission(first.intent_id, admitted=True, occurred_monotonic=100)
    trigger = MotionTrigger(
        topic=notice.topic, message=notice.message, event_at=datetime.fromtimestamp(10, timezone.utc),
        received_at=10, detection_intent_id=first.intent_id,
    )

    def detect(_topic, _message, _at, qualification, **_):
        qualification["alert_eligible"] = eligible
        objects = (detection(x, label=label, alert_eligible=eligible, frame_source="live_fast_path",
                             frame_geometry_trusted=True),) if label else ()
        return MotionDecisionOutcome(42, "", bool(objects), detected_objects=objects)

    incidents.process.side_effect = detect
    worker._process_batch(MotionTriggerBatch((trigger,)), threading.Event())
    result = MotionQualificationResult(True, .8, .5, "qualified", 3, {
        "motion_region_track_id": 4, "motion_regions": [[.1, .2, .3, .7]],
    })
    followup = controller.observe_ema(EmaQualified("gate", 11, 101, result, .7, 3, 3, 10), generation=0)
    if recheck:
        assert followup.reason == EpisodeDecisionReason.FOLLOWUP_RESERVED
        assert followup.intent.sources == ("ema",)
        assert followup.intent.camera_notice is None
    else:
        assert followup.reason == EpisodeDecisionReason.FOLLOWUP_DUPLICATE
