from __future__ import annotations

import json
import errno
import sqlite3
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
import pytest

from survng.app.events import EventStore
from survng.app.event_store.jobs import (
    DETECTION_COMPLETION_JOB_MAXIMUM_AGE_SECONDS,
    DETECTION_EVENT_JOB_MAXIMUM_AGE_SECONDS,
    DETECTION_JOB_MAXIMUM_AGE_SECONDS,
)
from tests.detection_job_store_fake import MemoryDetectionJobStore
from survng.app.motion_incidents import (
    REFINEMENT_EVENT_MAX_QUEUE_AGE_SECONDS,
    REFINEMENT_MAX_QUEUE_AGE_SECONDS,
    REFINEMENT_RECOVERY_POLL_SECONDS,
    MotionIncidentService,
    _RefinementJob,
)
from survng.app.motion_pipeline.decision_handler import MotionDecisionOutcome


def _service(
    outcome: MotionDecisionOutcome,
    *,
    tracking_enabled: bool = True,
    refinement_store: EventStore | MemoryDetectionJobStore | None = None,
) -> tuple[MotionIncidentService, Mock, Mock, Mock, Mock]:
    decision = Mock()
    decision.handle.return_value = outcome
    tracking = Mock()
    tracking.config.enabled = tracking_enabled
    tracking.config.tracks_label.side_effect = lambda label: label != "face"
    prewarm = Mock()
    image_reader = Mock()

    def has_trackable(objects: list[dict]) -> bool:
        return bool(
            tracking.config.enabled
            and any(
                item.get("label")
                and item.get("incident_eligible") is not False
                and tracking.config.tracks_label(item.get("label"))
                for item in objects
            )
        )

    def start_tracking(event_id, event_at, objects, initial_frame):
        trackable = [
            item
            for item in objects
            if (
                item.get("label")
                and item.get("incident_eligible") is not False
                and tracking.config.tracks_label(item.get("label"))
            )
        ]
        return tracking.start(event_id, event_at, trackable, initial_frame)

    service = MotionIncidentService(
        camera_id="gate",
        decision_processor=decision,
        tracking_enabled=lambda: bool(tracking.config.enabled),
        has_trackable_objects=has_trackable,
        start_tracking=start_tracking,
        prewarm_tracking=prewarm,
        image_reader=image_reader,
        refinement_store=refinement_store or MemoryDetectionJobStore(),
    )
    return service, decision, tracking, prewarm, image_reader


def test_scene_analysis_commit_signal_wakes_worker_and_respects_stop_fence() -> None:
    service, *_ = _service(MotionDecisionOutcome(
        event_id=None, snapshot_path="", object_detected=False,
    ))
    resumed = threading.Event()
    resume_calls = 0

    def resume() -> bool:
        nonlocal resume_calls
        resume_calls += 1
        if resume_calls >= 2:
            resumed.set()
        return False

    service.resume_scene_analysis = resume
    stop = threading.Event()
    service.start(stop)
    deadline = time.monotonic() + 1.0
    while resume_calls < 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert resume_calls == 1
    assert service.notify_scene_analysis_requested()
    assert resumed.wait(0.5)

    service.request_stop()
    assert not service.notify_scene_analysis_requested()
    stop.set()
    assert service.wait_stopped(1.0)


def test_recovery_wait_uses_actual_due_time_and_bounded_fallback() -> None:
    service, *_ = _service(MotionDecisionOutcome(
        event_id=None, snapshot_path="", object_detected=False,
    ))
    assert service._recovery_wait_seconds(None) == REFINEMENT_RECOVERY_POLL_SECONDS
    service.refinement_store.enqueue_detection_job(
        job_id="future", camera_id="gate", dedupe_key="future",
        payload={"topic": "motion", "event_at": datetime.now(timezone.utc).isoformat()},
        available_at=time.time() + 0.2,
    )
    wait = service._recovery_wait_seconds(None)
    assert 0.05 <= wait <= 0.2
    drain_wait = service._recovery_wait_seconds(time.monotonic() + 0.1)
    assert 0.05 <= drain_wait <= 0.1
    assert service._scene_recovery_delay_seconds(draining=False) == (
        REFINEMENT_RECOVERY_POLL_SECONDS
    )
    assert service._scene_recovery_delay_seconds(draining=True) == 1.0


def test_persisted_work_due_hint_includes_future_detection_job(tmp_path) -> None:
    store = EventStore(tmp_path)
    store.enqueue_detection_job(
        job_id="future", camera_id="gate", dedupe_key="future",
        payload={"topic": "motion", "event_at": datetime.now(timezone.utc).isoformat()},
        available_at=time.time() + 0.25,
    )
    delay = store.next_camera_work_delay_seconds("gate")
    assert delay is not None
    assert 0.05 <= delay <= 0.25
    assert store.next_camera_work_delay_seconds("missing") is None


def test_external_store_write_recovers_without_in_memory_signal(tmp_path) -> None:
    store = EventStore(tmp_path)
    external = EventStore(tmp_path)
    initial = MotionDecisionOutcome(
        event_id=None, snapshot_path="", object_detected=False,
        refinement_pending=True,
    )
    service, decision, *_ = _service(initial, refinement_store=store)
    completed = threading.Event()
    decision.refine.side_effect = lambda *_args, **_kwargs: (
        completed.set()
        or MotionDecisionOutcome(event_id=None, snapshot_path="", object_detected=False)
    )
    job = _RefinementJob(
        topic="motion",
        message="person",
        event_at=datetime.now(timezone.utc),
        qualification={"detection_intent_id": "external-write"},
        existing_event_id=None,
        require_eligible_object=False,
        require_motion_correlation=False,
        callback=None,
        completion_context=None,
        initial_outcome=initial,
    )
    stop = threading.Event()
    with patch(
        "survng.app.motion_incidents.REFINEMENT_RECOVERY_POLL_SECONDS",
        0.1,
    ):
        service.start(stop)
        time.sleep(0.15)
        assert external.enqueue_detection_job(
            job_id=job.job_id("gate"), camera_id="gate",
            dedupe_key=job.dedupe_key(), payload=job.payload(),
        ) == "queued"
        assert completed.wait(0.5)
        stop.set()
        service.request_stop()
        assert service.wait_stopped(1.0)


def test_future_scene_retry_wakes_once_when_claimable(tmp_path) -> None:
    store = EventStore(tmp_path)
    now = time.time()
    event = store.add_event(
        camera_id="gate", kind="motion",
        created_at=datetime.fromtimestamp(now, timezone.utc).isoformat(),
        objects_json="[]",
    )
    store.enqueue_scene_tracking(event["id"], now, now + 10)
    with store._connect() as conn:
        conn.execute(
            "update scene_analysis_jobs set retry_at=?",
            (time.time() + 0.2,),
        )

    service, *_ = _service(
        MotionDecisionOutcome(event_id=None, snapshot_path="", object_detected=False),
        refinement_store=store,
    )
    claimed = threading.Event()
    resume_calls = 0

    def resume() -> bool:
        nonlocal resume_calls
        resume_calls += 1
        job = store.claim_scene_tracking("gate", "test-worker")
        if job is not None:
            claimed.set()
        return job is not None

    service.resume_scene_analysis = resume
    stop = threading.Event()
    service.start(stop)
    assert claimed.wait(1.0)
    time.sleep(0.1)
    stop.set()
    service.request_stop()
    assert service.wait_stopped(1.0)
    assert resume_calls == 2


def test_scene_analysis_notification_is_atomic_with_stop_fence() -> None:
    service, *_ = _service(MotionDecisionOutcome(
        event_id=None, snapshot_path="", object_detected=False,
    ))
    service.resume_scene_analysis = lambda: False
    stop = threading.Event()
    service.start(stop)

    entered = threading.Event()
    release = threading.Event()

    class BlockingWake(threading.Event):
        def set(self) -> None:
            entered.set()
            assert release.wait(1.0)
            super().set()

    service._scene_analysis_wake = BlockingWake()
    notified = []
    notifier = threading.Thread(
        target=lambda: notified.append(service.notify_scene_analysis_requested())
    )
    notifier.start()
    assert entered.wait(1.0)

    stopper = threading.Thread(target=service.request_stop)
    stopper.start()
    stopper.join(0.05)
    assert stopper.is_alive()
    release.set()
    notifier.join(1.0)
    stopper.join(1.0)
    assert notified == [True]
    stop.set()
    assert service.wait_stopped(1.0)


def test_refinement_is_scheduled_for_predicted_evidence_readiness() -> None:
    outcome = MotionDecisionOutcome(
        event_id=None, snapshot_path="", object_detected=False, refinement_pending=True,
    )
    store = Mock()
    store.enqueue_detection_job.return_value = "queued"
    service, *_ = _service(outcome, refinement_store=store)
    ready = time.time() + 8.0
    service.evidence_ready_at = Mock(return_value=ready)
    event_at = datetime.now(timezone.utc)

    service.process("motion", "person", event_at, {"detection_intent_id": "ema:1"})

    service.evidence_ready_at.assert_called_once()
    kwargs = store.enqueue_detection_job.call_args.kwargs
    assert kwargs["available_at"] == ready
    assert kwargs["payload"]["evidence_ready_epoch"] == ready
    restored = _RefinementJob.from_payload(kwargs["payload"], None)
    assert restored.evidence_ready_epoch == ready
    assert restored.payload()["evidence_ready_epoch"] == ready


def test_process_prewarms_and_seeds_tracking_from_persisted_snapshot() -> None:
    seed = np.ones((90, 160, 3), dtype=np.uint8)
    outcome = MotionDecisionOutcome(
        event_id=42,
        snapshot_path="snapshot.webp",
        object_detected=True,
        detected_objects=({"label": "person", "incident_eligible": True},),
    )
    service, decision, tracking, prewarm, image_reader = _service(outcome)
    image_reader.return_value = seed
    event_at = datetime.now(timezone.utc)

    result = service.process("motion", "person", event_at, {"accepted": True})

    assert result is outcome
    prewarm.assert_called_once_with()
    image_reader.assert_called_once_with("snapshot.webp")
    assert tracking.start.call_args.args[:3] == (
        42,
        event_at,
        [{"label": "person", "incident_eligible": True}],
    )
    assert tracking.start.call_args.args[3] is seed
    decision.handle.assert_called_once()


def test_provisional_object_defers_tracking_until_refinement_completes() -> None:
    initial = MotionDecisionOutcome(
        event_id=42,
        snapshot_path="initial.webp",
        object_detected=True,
        detected_objects=({"label": "person", "incident_eligible": True},),
        refinement_pending=True,
    )
    refined = MotionDecisionOutcome(
        event_id=42,
        snapshot_path="refined.webp",
        object_detected=True,
        detected_objects=({"label": "person", "incident_eligible": True},),
    )
    service, decision, tracking, _prewarm, image_reader = _service(initial)
    image_reader.return_value = np.ones((20, 20, 3), dtype=np.uint8)
    entered = threading.Event()
    release = threading.Event()

    def refine(*_args, **_kwargs):
        entered.set()
        assert release.wait(1.0)
        return refined

    decision.refine.side_effect = refine
    tracking.start.return_value = True
    stop = threading.Event()
    service.start(stop)
    event_at = datetime.now(timezone.utc)

    service.process("motion", "person", event_at, {})
    assert entered.wait(1.0)
    tracking.start.assert_not_called()

    release.set()
    for _ in range(100):
        if service.status()["refinements_completed"]:
            break
        threading.Event().wait(0.01)
    tracking.start.assert_called_once()
    assert tracking.start.call_args.args[:3] == (
        42,
        event_at,
        [{"label": "person", "incident_eligible": True}],
    )
    stop.set()
    service.request_stop()
    assert service.wait_stopped(1.0)


def test_initial_detection_completes_before_tracking_prewarm() -> None:
    outcome = MotionDecisionOutcome(
        event_id=42,
        snapshot_path="",
        object_detected=False,
        refinement_pending=True,
    )
    service, decision, _tracking, prewarm, _image_reader = _service(outcome)
    order: list[str] = []
    decision.handle.side_effect = lambda *_args, **_kwargs: (
        order.append("detect") or outcome
    )
    prewarm.side_effect = lambda: order.append("prewarm")

    service.process("motion", "none", datetime.now(timezone.utc), {})

    assert order[:2] == ["detect", "prewarm"]


def test_process_does_not_track_rejected_or_objectless_outcome() -> None:
    outcome = MotionDecisionOutcome(
        event_id=None,
        snapshot_path="snapshot.webp",
        object_detected=False,
    )
    service, _decision, tracking, prewarm, image_reader = _service(outcome)

    service.process("motion", "none", datetime.now(timezone.utc), {})

    prewarm.assert_called_once_with()
    image_reader.assert_not_called()
    tracking.start.assert_not_called()


def test_disabled_tracking_avoids_prewarm_and_snapshot_read() -> None:
    outcome = MotionDecisionOutcome(
        event_id=42,
        snapshot_path="snapshot.webp",
        object_detected=True,
        detected_objects=({"label": "car"},),
    )
    service, _decision, tracking, prewarm, image_reader = _service(
        outcome,
        tracking_enabled=False,
    )

    service.process("motion", "car", datetime.now(timezone.utc), {})

    prewarm.assert_not_called()
    image_reader.assert_not_called()
    tracking.start.assert_not_called()
    assert service.status()["handoff_failures"] == 0


def test_intentionally_untracked_objects_do_not_report_handoff_failure() -> None:
    outcome = MotionDecisionOutcome(
        event_id=42,
        snapshot_path="snapshot.webp",
        object_detected=True,
        detected_objects=({"label": "face", "incident_eligible": True},),
    )
    service, _decision, tracking, prewarm, image_reader = _service(outcome)

    service.process("motion", "face", datetime.now(timezone.utc), {})

    prewarm.assert_called_once_with()
    image_reader.assert_not_called()
    tracking.start.assert_not_called()
    assert service.status()["handoff_failures"] == 0


def test_tracking_failure_after_persistence_does_not_escape_or_replay() -> None:
    outcome = MotionDecisionOutcome(
        event_id=42,
        snapshot_path="snapshot.webp",
        object_detected=True,
        detected_objects=({"label": "person"},),
    )
    service, decision, tracking, _prewarm, _image_reader = _service(outcome)
    tracking.start.side_effect = RuntimeError("capacity transition failed")

    result = service.process("motion", "person", datetime.now(timezone.utc), {})

    assert result is outcome
    decision.handle.assert_called_once()
    status = service.status()
    assert status["handoff_failures"] == 1
    assert status["last_handoff_failure"]["event_id"] == 42
    assert status["last_handoff_failure"]["error_type"] == "RuntimeError"
    assert status["last_handoff_failure"]["error"] == "capacity transition failed"


def test_process_resolves_current_tracking_session_for_hot_reload() -> None:
    outcome = MotionDecisionOutcome(
        event_id=42,
        snapshot_path="",
        object_detected=True,
        detected_objects=({"label": "person"},),
    )
    decision = Mock()
    decision.handle.return_value = outcome
    first = Mock()
    first.config.enabled = False
    second = Mock()
    second.config.enabled = True
    second.config.tracks_label.return_value = True
    second.start.return_value = True
    current = [first]

    def has_trackable(objects: list[dict]) -> bool:
        tracking = current[0]
        return bool(
            tracking.config.enabled
            and any(tracking.config.tracks_label(item.get("label")) for item in objects)
        )

    def start_tracking(event_id, event_at, objects, initial_frame):
        tracking = current[0]
        trackable = [
            item
            for item in objects
            if tracking.config.tracks_label(item.get("label"))
        ]
        return tracking.start(event_id, event_at, trackable, initial_frame)

    service = MotionIncidentService(
        camera_id="gate",
        decision_processor=decision,
        tracking_enabled=lambda: bool(current[0].config.enabled),
        has_trackable_objects=has_trackable,
        start_tracking=start_tracking,
        prewarm_tracking=Mock(),
        image_reader=Mock(),
        refinement_store=MemoryDetectionJobStore(),
    )

    current[0] = second
    service.process("motion", "person", datetime.now(timezone.utc), {})

    first.start.assert_not_called()
    second.start.assert_called_once()


def test_enabled_tracking_decline_is_visible_in_telemetry() -> None:
    outcome = MotionDecisionOutcome(
        event_id=42,
        snapshot_path="",
        object_detected=True,
        detected_objects=({"label": "person"},),
    )
    service, _decision, tracking, _prewarm, _image_reader = _service(outcome)
    tracking.start.return_value = False

    service.process("motion", "person", datetime.now(timezone.utc), {})

    failure = service.status()["last_handoff_failure"]
    assert failure["error_type"] == "TrackingDeclined"
    assert failure["event_id"] == 42


def test_handoff_failure_telemetry_redacts_stream_credentials() -> None:
    outcome = MotionDecisionOutcome(
        event_id=42,
        snapshot_path="",
        object_detected=True,
        detected_objects=({"label": "person"},),
    )
    service, _decision, tracking, _prewarm, _image_reader = _service(outcome)
    tracking.start.side_effect = RuntimeError(
        "failed rtsp://camera-admin:secret@example.invalid/live"
    )

    service.process("motion", "person", datetime.now(timezone.utc), {})

    failure = service.status()["last_handoff_failure"]
    assert "secret" not in failure["error"]
    assert "camera-admin:***@" in failure["error"]


def test_post_persistence_tracking_configuration_failure_cannot_replay_incident() -> None:
    outcome = MotionDecisionOutcome(
        event_id=42,
        snapshot_path="",
        object_detected=True,
        detected_objects=({"label": "person"},),
    )
    service, decision, tracking, _prewarm, _image_reader = _service(outcome)
    tracking.config.tracks_label.side_effect = RuntimeError("invalid tracking labels")

    result = service.process("motion", "person", datetime.now(timezone.utc), {})

    assert result is outcome
    decision.handle.assert_called_once()
    tracking.start.assert_not_called()
    failure = service.status()["last_handoff_failure"]
    assert failure["event_id"] == 42
    assert failure["error_type"] == "RuntimeError"


def test_prewarm_failure_does_not_prevent_detection_or_persistence() -> None:
    outcome = MotionDecisionOutcome(
        event_id=42,
        snapshot_path="",
        object_detected=False,
    )
    service, decision, _tracking, prewarm, _image_reader = _service(outcome)
    prewarm.side_effect = RuntimeError("main capture unavailable")

    result = service.process("motion", "person", datetime.now(timezone.utc), {})

    assert result is outcome
    decision.handle.assert_called_once()
    status = service.status()
    assert status["prewarm_failures"] == 1
    assert status["last_prewarm_failure"]["error_type"] == "RuntimeError"
    assert status["handoff_failures"] == 0


def test_mandatory_refinement_is_admitted_before_optional_prewarm() -> None:
    initial = MotionDecisionOutcome(
        event_id=42,
        snapshot_path="initial.webp",
        object_detected=False,
        refinement_pending=True,
    )
    service, _decision, _tracking, prewarm, _image_reader = _service(initial)
    stop = threading.Event()
    service.start(stop)

    prewarm.side_effect = lambda: (
        service.status()["refinements_queued"] == 1
        or (_ for _ in ()).throw(AssertionError("prewarm ran before refinement admission"))
    )
    service.process("motion", "person", datetime.now(timezone.utc), {})

    prewarm.assert_called_once()
    stop.set()
    service.request_stop()
    assert service.wait_stopped(1.0)


def test_paused_refinement_resumes_later_without_spending_an_attempt() -> None:
    initial = MotionDecisionOutcome(
        event_id=None, snapshot_path="", object_detected=False, refinement_pending=True,
    )
    service, decision, _tracking, _prewarm, _image_reader = _service(initial)
    calls: list[dict] = []
    finished = threading.Event()

    def refine(_topic, _message, _event_at, qualification, **_kwargs):
        calls.append(dict(qualification))
        if len(calls) == 1:
            return MotionDecisionOutcome(
                event_id=None, snapshot_path="", object_detected=None,
                rejection_reason="refinement_resume_scheduled",
                refinement_resume_stage=1, refinement_resume_at=time.time() + 0.3,
            )
        finished.set()
        return MotionDecisionOutcome(event_id=None, snapshot_path="", object_detected=False)

    decision.refine.side_effect = refine
    stop = threading.Event()
    service.start(stop)
    started = time.monotonic()
    service.process("motion", "person", datetime.now(timezone.utc), {"detection_intent_id": "ema:7"})
    assert finished.wait(3.0)
    deadline = time.monotonic() + 2.0
    while service.status()["refinements_completed"] < 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    stop.set()
    service.request_stop()
    assert service.wait_stopped(1.0)

    assert time.monotonic() - started >= 0.25
    assert calls[0]["refinement_split_allowed"] is True
    assert "refinement_resume_stage" not in calls[0]
    assert calls[1]["refinement_resume_stage"] == 1
    status = service.status()
    assert status["refinements_resumed"] == 1
    assert status["refinements_completed"] == 1
    assert status["refinement_failures"] == 0
    stages = status["worker_stage_ms"]
    assert stages["claim"]["samples"] == 2
    assert stages["refine"]["samples"] == 2
    assert stages["reschedule"]["samples"] == 1
    assert stages["complete"]["samples"] == 1
    assert stages["discovery"]["samples"] == 0


def test_discarding_queued_work_drops_unstarted_refinement_and_discovery() -> None:
    initial = MotionDecisionOutcome(
        event_id=None, snapshot_path="", object_detected=False, refinement_pending=True,
    )
    service, _decision, _tracking, _prewarm, _image_reader = _service(initial)
    service.process("motion", "person", datetime.now(timezone.utc), {"detection_intent_id": "ema:9"})
    service.offer_scene_discovery(datetime.now(timezone.utc))
    assert service.status()["refinement_queue_depth"] == 1

    assert service.discard_queued_work() == 1
    status = service.status()
    assert status["refinement_queue_depth"] == 0
    assert status["scene_discovery"]["pending"] is False


def _queued_service() -> tuple[MotionIncidentService, Mock]:
    initial = MotionDecisionOutcome(
        event_id=None, snapshot_path="", object_detected=False, refinement_pending=True,
    )
    service, decision, _tracking, _prewarm, _image_reader = _service(initial)
    decision.refine.return_value = MotionDecisionOutcome(
        event_id=None, snapshot_path="", object_detected=False,
    )
    service.process("motion", "person", datetime.now(timezone.utc), {"detection_intent_id": "ema:11"})
    return service, decision


def test_drain_finishes_recorded_work_without_new_discovery_and_then_stops() -> None:
    service, decision = _queued_service()
    service.offer_scene_discovery(datetime.now(timezone.utc))
    scenes_pending = [True, False]

    def scene_analysis_pending() -> bool:
        if len(scenes_pending) == 2:
            service.offer_scene_discovery(datetime.now(timezone.utc))
        return scenes_pending.pop(0) if scenes_pending else False

    service.scene_analysis_pending = scene_analysis_pending

    assert service.start_drain(time.time())
    service._refinement_thread.join(3.0)

    assert not service.running()
    assert decision.refine.call_count == 1
    assert decision.refine.call_args.args[0] == "motion"
    status = service.status()
    assert status["refinement_queue_depth"] == 0
    assert status["refinements_completed"] == 1
    assert status["scene_discovery"]["completed"] == 0
    assert not scenes_pending
    assert service.drain_cutoff() is None


def test_drain_limit_closes_out_unfinished_work() -> None:
    service, decision = _queued_service()
    closed: list[str] = []
    service.close_out_scene_analysis = lambda reason: closed.append(reason) or 2

    assert service.start_drain(time.time(), seconds=0)
    service._refinement_thread.join(3.0)

    assert not service.running()
    decision.refine.assert_not_called()
    assert service.status()["refinement_queue_depth"] == 0
    assert closed == ["camera_disabled"]


def test_turning_detection_back_on_preempts_a_drain_and_keeps_its_work() -> None:
    service, decision = _queued_service()
    with service.refinement_store._lock:
        for job in service.refinement_store._jobs.values():
            job["available_at"] = time.monotonic() + 30.0

    cutoff = time.time()
    assert service.start_drain(cutoff)
    original_deadline = service._drain_deadline
    deadline = time.monotonic() + 1.0
    while service.drain_cutoff() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert service.drain_cutoff() is not None

    assert service.stop_drain(2.0)
    assert not service.running()
    stop = threading.Event()
    service.start(stop)
    try:
        assert service._refinement_worker_accepting()
        assert service.drain_cutoff() is None
    finally:
        stop.set()
        service.request_stop()
        assert service.wait_stopped(1.0)
    decision.refine.assert_not_called()
    assert service.status()["refinement_queue_depth"] == 1

    # A failed enable hands the same work back with only its unused time.
    assert service.start_drain(cutoff)
    try:
        assert original_deadline is not None
        assert service._drain_deadline == original_deadline
        assert not service._refinement_worker_accepting()
    finally:
        assert service.stop_drain(2.0)


def test_live_probe_miss_does_not_queue_recorded_refinement() -> None:
    initial = MotionDecisionOutcome(
        event_id=None,
        snapshot_path="",
        object_detected=False,
        refinement_pending=True,
    )
    service, _decision, _tracking, _prewarm, _image_reader = _service(initial)
    stop = threading.Event()
    service.start(stop)

    outcome = service.process(
        "adaptive/active_followup",
        "motion",
        datetime.now(timezone.utc),
        {"live_probe": True},
        require_eligible_object=True,
    )

    assert outcome.refinement_pending is False
    assert outcome.object_detected is False
    assert service.status()["refinements_queued"] == 0
    stop.set()
    service.request_stop()
    assert service.wait_stopped(1.0)


def test_live_probe_that_creates_incident_still_queues_refinement() -> None:
    initial = MotionDecisionOutcome(
        event_id=77,
        snapshot_path="probe.webp",
        object_detected=True,
        detected_objects=({"label": "person", "incident_eligible": True},),
        refinement_pending=True,
    )
    service, _decision, _tracking, _prewarm, _image_reader = _service(initial)
    stop = threading.Event()
    service.start(stop)

    outcome = service.process(
        "adaptive/active_followup",
        "motion",
        datetime.now(timezone.utc),
        {"live_probe": True},
        require_eligible_object=True,
    )

    assert outcome is initial
    assert service.status()["refinements_queued"] == 1
    stop.set()
    service.request_stop()
    assert service.wait_stopped(1.0)


def test_late_refinement_runs_off_decision_path_and_completes_before_shutdown() -> None:
    initial = MotionDecisionOutcome(
        event_id=None,
        snapshot_path="initial.webp",
        object_detected=False,
        refinement_pending=True,
    )
    refined = MotionDecisionOutcome(
        event_id=84,
        snapshot_path="refined.webp",
        object_detected=True,
        detected_objects=({"label": "person", "incident_eligible": True},),
    )
    service, decision, tracking, _prewarm, image_reader = _service(initial)
    decision.refine.return_value = refined
    tracking.start.return_value = True
    image_reader.return_value = np.ones((20, 20, 3), dtype=np.uint8)
    completed = threading.Event()
    stop = threading.Event()
    service.start(stop)

    outcome = service.process(
        "adaptive/visual_backup",
        "motion",
        datetime.now(timezone.utc),
        {
            "accepted": True,
            "telemetry": {
                "schema_version": 1,
                "origins": {"qualification": "global"},
                "graphs": {"qualification": {"configuration": ["large"]}},
            },
        },
        require_eligible_object=True,
        refinement_callback=lambda value: completed.set() if value is refined else None,
    )

    assert outcome is initial
    assert completed.wait(1.0)
    decision.refine.assert_called_once()
    refinement_qualification = decision.refine.call_args.args[3]
    assert refinement_qualification["refinement_payload_compacted"] is True
    assert "graphs" not in refinement_qualification["telemetry"]
    assert refinement_qualification["telemetry"]["origins"] == {
        "qualification": "global"
    }
    assert decision.refine.call_args.kwargs["existing_event_id"] is None
    tracking.start.assert_called_once()
    assert service.status()["refinements_completed"] == 1
    stop.set()
    service.request_stop()
    assert service.wait_stopped(1.0)
    assert not service.running()


def test_duplicate_refinement_for_same_episode_is_coalesced() -> None:
    initial = MotionDecisionOutcome(
        event_id=None,
        snapshot_path="",
        object_detected=False,
        refinement_pending=True,
    )
    refined = MotionDecisionOutcome(
        event_id=None,
        snapshot_path="",
        object_detected=False,
    )
    service, decision, _tracking, _prewarm, _image_reader = _service(initial)
    entered = threading.Event()
    release = threading.Event()

    def refine(*_args, **_kwargs):
        entered.set()
        assert release.wait(1.0)
        return refined

    decision.refine.side_effect = refine
    stop = threading.Event()
    service.start(stop)
    event_at = datetime.now(timezone.utc)
    qualification = {
        "motion_episode_sequence": 7,
        "detection_intent_id": "gate:iruntime-a:g1:e7:request:1",
    }
    service.process("motion", "first", event_at, qualification)
    assert entered.wait(1.0)
    service.process("motion", "first", event_at, qualification)

    status = service.status()
    assert status["refinements_coalesced"] == 1
    assert status["refinement_pending_episodes"] == 1
    release.set()
    for _ in range(100):
        if service.status()["refinements_completed"]:
            break
        threading.Event().wait(0.01)
    assert decision.refine.call_count == 1
    stop.set()
    service.request_stop()
    assert service.wait_stopped(1.0)


def test_admitted_route_event_owns_distinct_refinement_after_no_object_probe() -> None:
    """An earlier route probe must not consume the admitted event's cover job."""
    probe = MotionDecisionOutcome(
        event_id=None,
        snapshot_path="",
        object_detected=False,
        refinement_pending=True,
    )
    admitted = MotionDecisionOutcome(
        event_id=42,
        snapshot_path="live.webp",
        object_detected=True,
        detected_objects=({"label": "car", "incident_eligible": True},),
        refinement_pending=True,
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        store = EventStore(Path(tmpdir))
        service, decision, tracking, _prewarm, image_reader = _service(
            probe,
            refinement_store=store,
        )
        decision.handle.side_effect = [probe, admitted]
        image_reader.return_value = np.ones((10, 10, 3), dtype=np.uint8)
        tracking.start.return_value = True
        route_intent = "route:lower-garage:upper-garage:62306"
        event_at = datetime.now(timezone.utc)

        service.process(
            "adaptive/visual_backup",
            "probe",
            event_at,
            {"detection_intent_id": route_intent},
        )
        service.process(
            "adaptive/visual_backup",
            "admitted",
            event_at,
            {"detection_intent_id": route_intent},
        )

        with store._connect_jobs() as connection:
            jobs = connection.execute(
                "select dedupe_key, payload_json from detection_jobs order by created_at"
            ).fetchall()
        assert [row["dedupe_key"] for row in jobs] == [
            f"intent:{route_intent}",
            "event:42",
        ]
        assert json.loads(jobs[1]["payload_json"])["existing_event_id"] == 42


def test_coalesced_refinement_does_not_duplicate_initial_tracking_handoff() -> None:
    initial = MotionDecisionOutcome(
        event_id=42,
        snapshot_path="initial.webp",
        object_detected=True,
        detected_objects=({"label": "person", "incident_eligible": True},),
        refinement_pending=True,
    )
    refined = MotionDecisionOutcome(
        event_id=42,
        snapshot_path="refined.webp",
        object_detected=True,
        detected_objects=({"label": "person", "incident_eligible": True},),
    )
    service, decision, tracking, _prewarm, image_reader = _service(initial)
    image_reader.return_value = np.ones((10, 10, 3), dtype=np.uint8)
    entered = threading.Event()
    release = threading.Event()

    def refine(*_args, **_kwargs):
        entered.set()
        assert release.wait(1.0)
        return refined

    decision.refine.side_effect = refine
    tracking.start.return_value = True
    stop = threading.Event()
    service.start(stop)
    event_at = datetime.now(timezone.utc)
    qualification = {
        "motion_episode_sequence": 9,
        "detection_intent_id": "gate:iruntime-a:g1:e9:request:1",
    }
    service.process("motion", "first", event_at, qualification)
    assert entered.wait(1.0)
    service.process("motion", "first", event_at, qualification)
    # Recorded confirmation still owns tracking. A duplicate live notice must
    # not start a session while refinement is in flight.
    tracking.start.assert_not_called()

    release.set()
    for _ in range(100):
        if service.status()["refinements_completed"]:
            break
        threading.Event().wait(0.01)
    tracking.start.assert_called_once()
    stop.set()
    service.request_stop()
    assert service.wait_stopped(1.0)


def test_refinement_burst_is_durable_and_does_not_supersede_episodes() -> None:
    initial = MotionDecisionOutcome(
        event_id=None,
        snapshot_path="",
        object_detected=False,
        refinement_pending=True,
    )
    refined = MotionDecisionOutcome(
        event_id=None,
        snapshot_path="",
        object_detected=False,
    )
    service, decision, _tracking, _prewarm, _image_reader = _service(initial)
    entered = threading.Event()
    release = threading.Event()
    refined_sequences: list[int] = []

    def refine(_topic, _message, _event_at, qualification, **_kwargs):
        sequence = qualification["motion_episode_sequence"]
        refined_sequences.append(sequence)
        if sequence == 1:
            entered.set()
            assert release.wait(1.0)
        return refined

    decision.refine.side_effect = refine
    stop = threading.Event()
    service.start(stop)
    event_at = datetime.now(timezone.utc)
    service.process(
        "motion",
        "1",
        event_at,
        {
            "motion_episode_sequence": 1,
            "detection_intent_id": "gate:iruntime-a:g1:e1:request:1",
        },
    )
    assert entered.wait(1.0)
    for sequence in (2, 3, 4, 5):
        service.process(
            "motion",
            str(sequence),
            event_at,
            {
                "motion_episode_sequence": sequence,
                "detection_intent_id": (
                    f"gate:iruntime-a:g1:e{sequence}:request:1"
                ),
            },
        )

    assert service.status()["refinement_pending_episodes"] == 5
    release.set()
    for _ in range(100):
        if service.status()["refinements_completed"] == 5:
            break
        threading.Event().wait(0.01)
    assert refined_sequences == [1, 2, 3, 4, 5]
    stop.set()
    service.request_stop()
    assert service.wait_stopped(1.0)


def test_unavailable_refinement_worker_preserves_initial_tracking_handoff() -> None:
    initial = MotionDecisionOutcome(
        event_id=42,
        snapshot_path="initial.webp",
        object_detected=True,
        detected_objects=({"label": "person", "incident_eligible": True},),
        refinement_pending=True,
    )
    service, decision, tracking, _prewarm, image_reader = _service(initial)
    image_reader.return_value = np.ones((20, 20, 3), dtype=np.uint8)

    outcome = service.process(
        "motion",
        "person",
        datetime.now(timezone.utc),
        {},
    )

    assert outcome is initial
    decision.refine.assert_not_called()
    tracking.start.assert_called_once()


def test_refinement_admission_closes_before_shutdown_sentinel() -> None:
    initial = MotionDecisionOutcome(
        event_id=42,
        snapshot_path="initial.webp",
        object_detected=True,
        detected_objects=({"label": "person", "incident_eligible": True},),
        refinement_pending=True,
    )
    service, decision, tracking, _prewarm, image_reader = _service(initial)
    decision.refine.return_value = initial
    image_reader.return_value = np.ones((10, 10, 3), dtype=np.uint8)
    tracking.start.return_value = True
    stop = threading.Event()
    service.start(stop)

    service.request_stop()
    service.process(
        "motion",
        "person",
        datetime.now(timezone.utc),
        {"motion_episode_sequence": 12},
    )

    tracking.start.assert_called_once()
    assert service.status()["refinement_pending_episodes"] == 1
    stop.set()
    assert service.wait_stopped(1.0)


def test_refinement_thread_start_failure_restores_stopped_state() -> None:
    initial = MotionDecisionOutcome(
        event_id=None,
        snapshot_path="",
        object_detected=False,
    )
    service, _decision, _tracking, _prewarm, _image_reader = _service(initial)

    with patch("survng.app.motion_incidents.threading.Thread.start", side_effect=RuntimeError("no thread")):
        with pytest.raises(RuntimeError, match="no thread"):
            service.start(threading.Event())

    assert not service.running()
    assert service.wait_stopped(0.01)


def test_memory_refinement_store_coalesces_route_capture_time_drift() -> None:
    store = MemoryDetectionJobStore()
    route_id = "route:back-right:back-middle:57993"
    payload = {
        "topic": "adaptive/visual_backup",
        "event_at": "2026-08-27T23:41:16.884471+00:00",
        "qualification": {"detection_intent_id": route_id},
        "existing_event_id": None,
        "require_eligible_object": True,
        "require_motion_correlation": True,
    }

    assert store.enqueue_detection_job(
        job_id="job-1",
        camera_id="back-right",
        dedupe_key=f"intent:{route_id}",
        payload=payload,
    ) == "queued"
    assert store.enqueue_detection_job(
        job_id="job-1",
        camera_id="back-right",
        dedupe_key=f"intent:{route_id}",
        payload={
            **payload,
            "event_at": "2026-08-27T23:41:20.321719+00:00",
        },
    ) == "coalesced"


def test_replacement_runtime_same_episode_sequence_queues_distinct_refinement() -> None:
    initial = MotionDecisionOutcome(
        event_id=None,
        snapshot_path="",
        object_detected=False,
        refinement_pending=True,
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        store = EventStore(Path(tmpdir))
        first, *_ = _service(initial, refinement_store=store)
        replacement, *_ = _service(initial, refinement_store=store)
        event_at = datetime(2026, 8, 16, 14, 44, 17, tzinfo=timezone.utc)

        first.process(
            "adaptive/visual_backup",
            "credible motion",
            event_at,
            {
                "motion_episode_sequence": 3,
                "detection_intent_id": "gate:iruntime-a:g1:e3:request:1",
            },
        )
        replacement.process(
            "adaptive/visual_backup",
            "credible motion",
            event_at,
            {
                "motion_episode_sequence": 3,
                "detection_intent_id": "gate:iruntime-b:g1:e3:request:1",
            },
        )

        job_status = store.detection_job_status("gate")
        assert job_status["queued"] == 2
        assert job_status["oldest_age_ms"] >= 0.0
        with store._connect_jobs() as connection:
            dedupe_keys = {
                str(row[0])
                for row in connection.execute(
                    "select dedupe_key from detection_jobs where camera_id = 'gate'"
                )
            }
        assert dedupe_keys == {
            "intent:gate:iruntime-a:g1:e3:request:1",
            "intent:gate:iruntime-b:g1:e3:request:1",
        }


def test_failed_refinement_preserves_initial_handoff_and_reports_cause() -> None:
    initial = MotionDecisionOutcome(
        event_id=42,
        snapshot_path="initial.webp",
        object_detected=True,
        detected_objects=({"label": "person", "incident_eligible": True},),
        refinement_pending=True,
    )
    service, decision, tracking, _prewarm, image_reader = _service(initial)
    decision.refine.side_effect = RuntimeError("recorded frame unavailable")
    image_reader.return_value = np.ones((20, 20, 3), dtype=np.uint8)
    stop = threading.Event()
    service.start(stop)

    service.process("motion", "person", datetime.now(timezone.utc), {})

    deadline = threading.Event()
    for _ in range(100):
        if service.status()["refinement_failures"]:
            break
        deadline.wait(0.01)
    status = service.status()
    assert status["refinement_failures"] == 1
    assert status["last_refinement_failure"]["error_type"] == "RuntimeError"
    assert status["last_refinement_failure"]["error"] == "recorded frame unavailable"
    tracking.start.assert_called_once()
    stop.set()
    service.request_stop()
    assert service.wait_stopped(1.0)


def test_live_refine_timing_and_oldest_refinement_age_are_reported() -> None:
    initial = MotionDecisionOutcome(
        event_id=None,
        snapshot_path="",
        object_detected=False,
        refinement_pending=True,
        processing_timing={"workflow_ms": 12.5, "phases_ms": {}},
    )
    refined = MotionDecisionOutcome(
        event_id=None,
        snapshot_path="",
        object_detected=False,
        processing_timing={"workflow_ms": 48.0, "phases_ms": {"frame_decode_ms": 8.0}},
    )
    service, *_ = _service(initial)

    service.process("motion", "none", datetime.now(timezone.utc), {})
    service._record_timing(refined, kind="refine")
    timing = service.status()["object_detection_timing"]

    assert timing["live_workflow_ms_p95"] == 12.5
    assert timing["refine_workflow_ms_p95"] == 48.0
    assert timing["oldest_refinement_age_ms"] >= 0.0


def test_refinement_callback_failure_does_not_reclassify_completed_refinement() -> None:
    initial = MotionDecisionOutcome(
        event_id=None,
        snapshot_path="initial.webp",
        object_detected=False,
        refinement_pending=True,
    )
    refined = MotionDecisionOutcome(
        event_id=84,
        snapshot_path="refined.webp",
        object_detected=True,
        detected_objects=({"label": "person", "incident_eligible": True},),
    )
    service, decision, _tracking, _prewarm, _image_reader = _service(initial)
    decision.refine.return_value = refined
    stop = threading.Event()
    service.start(stop)

    service.process(
        "motion",
        "person",
        datetime.now(timezone.utc),
        {},
        refinement_callback=lambda _value: (_ for _ in ()).throw(
            RuntimeError("audit callback failed")
        ),
    )

    waiter = threading.Event()
    for _ in range(100):
        if service.status()["refinements_completed"]:
            break
        waiter.wait(0.01)
    status = service.status()
    assert status["refinements_completed"] == 1
    assert status["refinement_failures"] == 0
    assert status["refinement_callback_failures"] == 1
    assert status["last_refinement_callback_failure"]["error_type"] == "RuntimeError"
    stop.set()
    service.request_stop()
    assert service.wait_stopped(1.0)


def test_recovered_refinement_runs_persisted_completion_context() -> None:
    initial = MotionDecisionOutcome(
        event_id=None,
        snapshot_path="",
        object_detected=False,
        refinement_pending=True,
    )
    refined = MotionDecisionOutcome(
        event_id=84,
        snapshot_path="refined.webp",
        object_detected=True,
        detected_objects=({"label": "person", "incident_eligible": True},),
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        store = EventStore(Path(tmpdir))
        first, *_ = _service(initial, refinement_store=store)
        event_at = datetime.now(timezone.utc)
        first.process(
            "motion",
            "person",
            event_at,
            {"detection_intent_id": "gate:restart-safe-refinement"},
            refinement_completion_context={
                "decision_id": "decision-7",
                "event_at": event_at.isoformat(),
            },
        )

        replacement, decision, *_ = _service(initial, refinement_store=store)
        decision.refine.return_value = refined
        completion = Mock()
        replacement.set_refinement_completion_handler(completion)
        stop = threading.Event()
        replacement.start(stop)

        waiter = threading.Event()
        for _ in range(100):
            if replacement.status()["refinements_completed"]:
                break
            waiter.wait(0.01)

        completion.assert_called_once_with(
            refined,
            {
                "decision_id": "decision-7",
                "event_at": event_at.isoformat(),
            },
        )
        stop.set()
        replacement.request_stop()
        assert replacement.wait_stopped(1.0)


def test_durable_completion_failure_retries_until_handler_succeeds() -> None:
    initial = MotionDecisionOutcome(
        event_id=None,
        snapshot_path="",
        object_detected=False,
        refinement_pending=True,
    )
    refined = MotionDecisionOutcome(
        event_id=84,
        snapshot_path="refined.webp",
        object_detected=True,
        detected_objects=({"label": "person", "incident_eligible": True},),
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        store = EventStore(Path(tmpdir))
        first, decision, tracking, *_ = _service(
            initial,
            refinement_store=store,
        )
        decision.refine.return_value = refined
        tracking.start.return_value = True
        first_stop = threading.Event()

        def fail_completion(*_args: object) -> None:
            first_stop.set()
            raise RuntimeError("audit unavailable")

        failed_completion = Mock(side_effect=fail_completion)
        first.set_refinement_completion_handler(failed_completion)

        with patch(
            "survng.app.motion_incidents.REFINEMENT_COMPLETION_RETRY_SECONDS",
            0.0,
        ):
            first.start(first_stop)
            first.process(
                "motion",
                "person",
                datetime.now(timezone.utc),
                {"detection_intent_id": "gate:retry-completion"},
                refinement_completion_context={"completion_id": "decision-8:refinement"},
            )
            assert first_stop.wait(1.0)
            assert first.wait_stopped(1.0)

        replacement, replay_decision, replay_tracking, *_ = _service(
            initial,
            refinement_store=store,
        )
        replay_decision.refine.side_effect = AssertionError(
            "checkpointed inference must not run again"
        )
        replay_completion = Mock()
        replacement.set_refinement_completion_handler(replay_completion)
        replacement_stop = threading.Event()
        replacement.start(replacement_stop)
        waiter = threading.Event()
        for _ in range(100):
            if replacement.status()["refinements_completed"]:
                break
            waiter.wait(0.01)

        failed_completion.assert_called_once_with(
            refined,
            {"completion_id": "decision-8:refinement"},
        )
        replay_completion.assert_called_once_with(
            refined,
            {"completion_id": "decision-8:refinement"},
        )
        assert decision.refine.call_count == 1
        assert tracking.start.call_count == 1
        replay_decision.refine.assert_not_called()
        replay_tracking.start.assert_not_called()
        assert first.status()["refinement_callback_failures"] == 1
        assert replacement.status()["refinements_completed"] == 1
        refinement_jobs = replacement.status()["refinement_jobs"]
        assert refinement_jobs["completed"] == 1
        assert refinement_jobs["oldest_age_ms"] == 0.0
        with store._connect_jobs() as connection:
            payload = json.loads(connection.execute(
                "select payload_json from detection_jobs"
            ).fetchone()["payload_json"])
        assert payload["refined_outcome"]["snapshot_path"] == "refined.webp"
        replacement_stop.set()
        replacement.request_stop()
        assert replacement.wait_stopped(1.0)


def test_transient_checkpoint_failure_reuses_inference_before_handoff() -> None:
    initial = MotionDecisionOutcome(
        event_id=None,
        snapshot_path="",
        object_detected=False,
        refinement_pending=True,
    )
    refined = MotionDecisionOutcome(
        event_id=84,
        snapshot_path="refined.webp",
        object_detected=True,
        detected_objects=({"label": "person", "incident_eligible": True},),
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        store = EventStore(Path(tmpdir))
        service, decision, tracking, *_ = _service(
            initial,
            refinement_store=store,
        )
        decision.refine.return_value = refined
        tracking.start.return_value = True
        completion = Mock()
        service.set_refinement_completion_handler(completion)
        original_checkpoint = store.checkpoint_detection_job
        original_retry = store.retry_detection_job
        checkpoint_calls = 0
        retry_calls = 0

        def flaky_checkpoint(*args: object, **kwargs: object) -> bool:
            nonlocal checkpoint_calls
            checkpoint_calls += 1
            if checkpoint_calls == 1:
                raise RuntimeError("checkpoint database unavailable")
            return original_checkpoint(*args, **kwargs)

        def flaky_retry(*args: object, **kwargs: object) -> bool:
            nonlocal retry_calls
            retry_calls += 1
            if retry_calls == 1:
                raise sqlite3.OperationalError("database is locked")
            return original_retry(*args, **kwargs)

        store.checkpoint_detection_job = flaky_checkpoint  # type: ignore[method-assign]
        store.retry_detection_job = flaky_retry  # type: ignore[method-assign]
        stop = threading.Event()
        with patch(
            "survng.app.motion_incidents.REFINEMENT_COMPLETION_RETRY_SECONDS",
            0.0,
        ):
            service.start(stop)
            service.process(
                "motion",
                "person",
                datetime.now(timezone.utc),
                {"detection_intent_id": "gate:retry-checkpoint"},
                refinement_completion_context={"completion_id": "decision-9:refinement"},
            )
            waiter = threading.Event()
            for _ in range(100):
                if service.status()["refinements_completed"]:
                    break
                waiter.wait(0.01)

        assert decision.refine.call_count == 1
        assert tracking.start.call_count == 1
        completion.assert_called_once_with(
            refined,
            {"completion_id": "decision-9:refinement"},
        )
        assert checkpoint_calls == 3
        assert retry_calls == 1
        assert service.status()["refinement_callback_failures"] == 1
        assert store.detection_job_status("gate")["completed"] == 1
        stop.set()
        service.request_stop()
        assert service.wait_stopped(1.0)


def test_reclaimed_job_prefers_newer_durable_refinement_progress() -> None:
    event_at = datetime.now(timezone.utc)
    initial = MotionDecisionOutcome(
        event_id=84,
        snapshot_path="initial.webp",
        object_detected=True,
        refinement_pending=True,
    )
    durable_outcome = MotionDecisionOutcome(
        event_id=84,
        snapshot_path="tracking-enriched.webp",
        object_detected=True,
        detected_objects=({"label": "person", "track_id": 7},),
    )
    stale_outcome = MotionDecisionOutcome(
        event_id=84,
        snapshot_path="stale-refinement.webp",
        object_detected=True,
        detected_objects=({"label": "person"},),
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        store = EventStore(Path(tmpdir))
        service, decision, tracking, *_ = _service(
            initial,
            refinement_store=store,
        )
        durable_job = _RefinementJob(
            topic="motion",
            message="person",
            event_at=event_at,
            qualification={"detection_intent_id": "gate:cross-owner"},
            existing_event_id=84,
            require_eligible_object=False,
            require_motion_correlation=False,
            callback=None,
            completion_context={"completion_id": "decision-10:refinement"},
            initial_outcome=initial,
            refined_outcome=durable_outcome,
            handoff_completed=True,
        )
        job_id = durable_job.job_id("gate")
        assert store.enqueue_detection_job(
            job_id=job_id,
            camera_id="gate",
            dedupe_key=durable_job.dedupe_key(),
            payload=durable_job.payload(),
        ) == "queued"
        service._refinement_progress[job_id] = _RefinementJob(
            topic=durable_job.topic,
            message=durable_job.message,
            event_at=durable_job.event_at,
            qualification=durable_job.qualification,
            existing_event_id=durable_job.existing_event_id,
            require_eligible_object=False,
            require_motion_correlation=False,
            callback=None,
            completion_context=durable_job.completion_context,
            initial_outcome=initial,
            refined_outcome=stale_outcome,
            handoff_completed=False,
        )
        completion = Mock()
        service.set_refinement_completion_handler(completion)
        stop = threading.Event()
        service.start(stop)
        waiter = threading.Event()
        for _ in range(100):
            if service.status()["refinements_completed"]:
                break
            waiter.wait(0.01)

        completion.assert_called_once_with(
            durable_outcome,
            {"completion_id": "decision-10:refinement"},
        )
        decision.refine.assert_not_called()
        tracking.start.assert_not_called()
        stop.set()
        service.request_stop()
        assert service.wait_stopped(1.0)


def test_refinement_age_constant_matches_detection_job_store() -> None:
    assert REFINEMENT_MAX_QUEUE_AGE_SECONDS == DETECTION_JOB_MAXIMUM_AGE_SECONDS
    assert (
        REFINEMENT_EVENT_MAX_QUEUE_AGE_SECONDS
        == DETECTION_EVENT_JOB_MAXIMUM_AGE_SECONDS
    )


def test_memory_claim_expires_stale_expired_lease_before_fresh_job() -> None:
    store = MemoryDetectionJobStore()
    store.enqueue_detection_job(
        job_id="zombie",
        camera_id="gate",
        dedupe_key="episode:zombie",
        payload={"event_at": "2026-08-22T19:00:00+00:00"},
    )
    store.enqueue_detection_job(
        job_id="fresh",
        camera_id="gate",
        dedupe_key="episode:fresh",
        payload={"event_at": "2026-08-22T20:00:00+00:00"},
    )
    with store._lock:
        zombie = store._jobs["zombie"]
        zombie["state"] = "running"
        zombie["lease_owner"] = "dead-worker"
        zombie["lease_expires_at"] = 0.0
        zombie["created_at_monotonic"] = zombie["created_at_monotonic"] - 30.0

    claimed = store.claim_detection_job(
        "gate",
        lease_owner="refiner-a",
        maximum_age_seconds=1.0,
    )

    assert claimed is not None
    assert claimed["id"] == "fresh"
    assert store._jobs["zombie"]["state"] == "failed"
    assert store._jobs["zombie"]["last_error"] == "stale_refinement"


def test_running_multicamera_burst_survives_queued_age_expiry_while_lease_is_valid() -> None:
    """Decode contention must not stale jobs that have already been claimed.

    Each camera owns one durable refiner.  If a shared decode/inference budget
    is full, those refiners may be running while waiting for capacity.  The
    queued-age sweep may discard an old unclaimed episode, but it must retain
    these lease-protected multi-camera jobs.
    """
    store = MemoryDetectionJobStore()
    for camera_id in ("back-left", "back-middle", "back-right"):
        job_id = f"{camera_id}-running"
        store.enqueue_detection_job(
            job_id=job_id,
            camera_id=camera_id,
            dedupe_key=f"episode:{job_id}",
            payload={"event_at": "2026-08-30T16:30:00+00:00"},
        )
        claimed = store.claim_detection_job(
            camera_id,
            lease_owner=f"{camera_id}-worker",
            maximum_age_seconds=REFINEMENT_MAX_QUEUE_AGE_SECONDS,
        )
        assert claimed is not None
        with store._lock:
            job = store._jobs[job_id]
            job["created_at_monotonic"] = (
                time.monotonic() - REFINEMENT_MAX_QUEUE_AGE_SECONDS - 1.0
            )
            job["lease_expires_at"] = time.monotonic() + 60.0

    store.enqueue_detection_job(
        job_id="same-camera-queued",
        camera_id="back-left",
        dedupe_key="episode:same-camera-queued",
        payload={"event_at": "2026-08-30T16:30:01+00:00"},
    )
    with store._lock:
        store._jobs["same-camera-queued"]["created_at_monotonic"] = (
            time.monotonic() - REFINEMENT_MAX_QUEUE_AGE_SECONDS - 1.0
        )

    assert store.expire_stale_detection_jobs(
        "back-middle", maximum_age_seconds=REFINEMENT_MAX_QUEUE_AGE_SECONDS
    ) == 0
    assert store.expire_stale_detection_jobs(
        "back-right", maximum_age_seconds=REFINEMENT_MAX_QUEUE_AGE_SECONDS
    ) == 0
    assert store.expire_stale_detection_jobs(
        "back-left", maximum_age_seconds=REFINEMENT_MAX_QUEUE_AGE_SECONDS
    ) == 1
    with store._lock:
        assert store._jobs["back-left-running"]["state"] == "running"
        assert store._jobs["back-middle-running"]["state"] == "running"
        assert store._jobs["back-right-running"]["state"] == "running"
        assert store._jobs["same-camera-queued"]["state"] == "failed"
        assert store._jobs["same-camera-queued"]["last_error"] == "stale_refinement"


@pytest.fixture(params=["sqlite", "memory"])
def recovery_store(request, tmp_path):
    return EventStore(tmp_path) if request.param == "sqlite" else MemoryDetectionJobStore()


def _recovery_job(intent="recovery", *, existing_event_id=None, checkpointed=False):
    return _RefinementJob(
        topic="motion", message="person", event_at=datetime.now(timezone.utc),
        qualification={"detection_intent_id": intent}, existing_event_id=existing_event_id,
        require_eligible_object=True, require_motion_correlation=True, callback=None,
        completion_context={"completion_id": f"{intent}:completion"},
        initial_outcome=MotionDecisionOutcome(existing_event_id, "", None, refinement_pending=True),
        refined_outcome=(MotionDecisionOutcome(42, "confirmed.webp", True,
            detected_objects=({"label": "person", "incident_eligible": True},)) if checkpointed else None),
    )


def _enqueue_recovery(store, job):
    job_id = job.job_id("gate")
    store.enqueue_detection_job(job_id=job_id, camera_id="gate", dedupe_key=job.dedupe_key(), payload=job.payload())
    return job_id


def _recovery_row(store, job_id):
    if isinstance(store, MemoryDetectionJobStore):
        return dict(store._jobs[job_id])
    with store._connect_jobs() as conn:
        return dict(conn.execute("select * from detection_jobs where id = ?", (job_id,)).fetchone())


def _age_recovery_job(store, job_id, age, *, expired_lease=False):
    if isinstance(store, MemoryDetectionJobStore):
        store._jobs[job_id]["created_at_monotonic"] = time.monotonic() - age
        if expired_lease:
            store._jobs[job_id]["lease_expires_at"] = 0
    else:
        with store._connect_jobs() as conn:
            conn.execute("update detection_jobs set created_at = ? where id = ?", (
                datetime.fromtimestamp(time.time() - age, timezone.utc).isoformat(), job_id,
            ))
            if expired_lease:
                conn.execute("update detection_jobs set lease_expires_at = 0 where id = ?", (job_id,))


def _run_recovery_to_completion(store, *, before_start=None):
    service, decision, tracking, *_ = _service(
        MotionDecisionOutcome(None, "", None), refinement_store=store,
    )
    decision.refine.return_value = MotionDecisionOutcome(42, "confirmed.webp", True,
        detected_objects=({"label": "person", "incident_eligible": True},))
    tracking.start.return_value = True
    completed = threading.Event()
    completion = Mock(side_effect=lambda *_: completed.set())
    service.set_refinement_completion_handler(completion)
    if before_start is not None:
        before_start(service, decision)
    stop = threading.Event()
    try:
        with patch("survng.app.motion_incidents.REFINEMENT_STORE_RETRY_SECONDS", 0.01):
            service.start(stop)
            assert completed.wait(2.0), service.status()
    finally:
        stop.set()
        service.request_stop()
        assert service.wait_stopped(1.0)
    return service, decision, tracking, completion


@pytest.mark.parametrize("error", [
    sqlite3.OperationalError("database is locked"), OSError(errno.EIO, "I/O error"),
])
def test_refinement_claim_error_recovers_and_completes_handoff(recovery_store, monkeypatch, error):
    job = _recovery_job()
    job_id = _enqueue_recovery(recovery_store, job)
    original = recovery_store.claim_detection_job
    claim = Mock(side_effect=[error])

    def flaky_claim(*args, **kwargs):
        if claim.call_count == 0:
            return claim(*args, **kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(recovery_store, "claim_detection_job", flaky_claim)
    service, decision, tracking, completion = _run_recovery_to_completion(recovery_store)
    decision.refine.assert_called_once()
    tracking.start.assert_called_once()
    completion.assert_called_once_with(decision.refine.return_value, job.completion_context)
    assert _recovery_row(recovery_store, job_id)["state"] == "completed"
    assert service.status()["refinement_failures"] == 1


@pytest.mark.parametrize("indeterminate", [False, True])
def test_inference_failure_retry_write_error_recovers(recovery_store, monkeypatch, indeterminate):
    job_id = _enqueue_recovery(recovery_store, _recovery_job())
    original = recovery_store.retry_detection_job
    retry_calls = 0

    def retry(*args, **kwargs):
        nonlocal retry_calls
        retry_calls += 1
        if retry_calls == 1:
            raise sqlite3.OperationalError("database is locked")
        return original(*args, **kwargs)

    monkeypatch.setattr(recovery_store, "retry_detection_job", retry)

    def prepare(_service, decision):
        decision.refine.side_effect = [
            MotionDecisionOutcome(None, "", None) if indeterminate else RuntimeError("decode failed"),
            decision.refine.return_value,
        ]

    _service_result, decision, tracking, completion = _run_recovery_to_completion(
        recovery_store, before_start=prepare,
    )
    assert decision.refine.call_count == 2
    tracking.start.assert_called_once()
    completion.assert_called_once()
    assert _recovery_row(recovery_store, job_id)["state"] == "completed"


def test_bad_refinement_payload_is_terminal_and_next_job_completes(recovery_store):
    bad = _recovery_job("bad")
    payload = bad.payload()
    payload["event_at"] = "invalid-date"
    bad_id = bad.job_id("gate")
    recovery_store.enqueue_detection_job(job_id=bad_id, camera_id="gate", dedupe_key=bad.dedupe_key(), payload=payload)
    good_id = _enqueue_recovery(recovery_store, _recovery_job("good"))

    def prepare(service, _decision):
        # Make the poison row the next claim under both SQLite's freshness
        # ordering and the compatibility memory store's queue ordering.
        if isinstance(recovery_store, MemoryDetectionJobStore):
            row = recovery_store._jobs[bad_id]
            row.update(state="running", lease_owner=service._lease_owner, lease_expires_at=time.monotonic() + 60)
        else:
            with recovery_store._connect_jobs() as conn:
                conn.execute("update detection_jobs set state='running', lease_owner=?, lease_expires_at=? where id=?", (service._lease_owner, time.time() + 60, bad_id))
        service._refinement_callbacks[bad_id] = Mock()

    service, decision, tracking, completion = _run_recovery_to_completion(recovery_store, before_start=prepare)
    bad_row = _recovery_row(recovery_store, bad_id)
    assert bad_row["state"] == "failed"
    assert bad_row["attempts"] == 1
    assert bad_row["last_error"].startswith("invalid_refinement_payload")
    assert _recovery_row(recovery_store, good_id)["state"] == "completed"
    decision.refine.assert_called_once()
    tracking.start.assert_called_once()
    completion.assert_called_once()
    assert service.status()["refinement_failures"] == 1


def test_refinement_store_backoff_stops_promptly(recovery_store, monkeypatch):
    entered = threading.Event()

    def unavailable(*_args, **_kwargs):
        entered.set()
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(recovery_store, "claim_detection_job", unavailable)
    service, *_ = _service(MotionDecisionOutcome(None, "", None), refinement_store=recovery_store)
    stop = threading.Event()
    with patch("survng.app.motion_incidents.REFINEMENT_STORE_RETRY_SECONDS", 30.0):
        service.start(stop)
        assert entered.wait(1.0)
        stop.set()
        service.request_stop()
        assert service.wait_stopped(1.0)
    assert not service.running()


@pytest.mark.parametrize("error", [
    sqlite3.OperationalError("no such table: detection_jobs"), PermissionError(errno.EACCES, "permission denied"),
])
def test_permanent_claim_error_is_visible_and_does_not_loop(recovery_store, monkeypatch, error):
    claim = Mock(side_effect=error)
    monkeypatch.setattr(recovery_store, "claim_detection_job", claim)
    service, *_ = _service(MotionDecisionOutcome(None, "", None), refinement_store=recovery_store)
    service.start(threading.Event())
    assert service.wait_stopped(1.0)
    claim.assert_called_once()
    assert not service._refinement_accepting
    failure = service.status()["last_refinement_failure"]
    assert failure["error_type"] == type(error).__name__
    assert failure["error"] == str(error)


@pytest.mark.parametrize("existing_event_id", [None, 42])
def test_checkpoint_replays_completion_after_inference_freshness(recovery_store, existing_event_id):
    job = _recovery_job(existing_event_id=existing_event_id, checkpointed=True)
    job_id = _enqueue_recovery(recovery_store, job)
    _age_recovery_job(recovery_store, job_id, 120)
    _svc, decision, tracking, completion = _run_recovery_to_completion(recovery_store)
    decision.refine.assert_not_called()
    tracking.start.assert_called_once()
    completion.assert_called_once_with(job.refined_outcome, job.completion_context)
    assert _recovery_row(recovery_store, job_id)["state"] == "completed"


def test_checkpoint_retention_is_finite_and_preserves_live_lease(recovery_store):
    job_id = _enqueue_recovery(recovery_store, _recovery_job(checkpointed=True))
    recovery_store.claim_detection_job("gate", lease_owner="live-owner")
    _age_recovery_job(recovery_store, job_id, DETECTION_COMPLETION_JOB_MAXIMUM_AGE_SECONDS + 1)
    assert recovery_store.expire_stale_detection_jobs("gate", maximum_age_seconds=20, event_maximum_age_seconds=60) == 0
    _age_recovery_job(recovery_store, job_id, DETECTION_COMPLETION_JOB_MAXIMUM_AGE_SECONDS + 1, expired_lease=True)
    assert recovery_store.expire_stale_detection_jobs("gate", maximum_age_seconds=20, event_maximum_age_seconds=60) == 1
    row = _recovery_row(recovery_store, job_id)
    assert row["state"] == "failed"
    assert row["last_error"] == "expired_refinement_completion"
    assert row["lease_owner"] == ""


@pytest.mark.parametrize("existing_event_id", [None, 42])
def test_unrefined_jobs_still_expire_at_original_deadline(recovery_store, existing_event_id):
    job_id = _enqueue_recovery(recovery_store, _recovery_job(existing_event_id=existing_event_id))
    _age_recovery_job(recovery_store, job_id, 25)
    assert recovery_store.expire_stale_detection_jobs("gate", maximum_age_seconds=20, event_maximum_age_seconds=60) == int(existing_event_id is None)
    _age_recovery_job(recovery_store, job_id, 61)
    recovery_store.expire_stale_detection_jobs("gate", maximum_age_seconds=20, event_maximum_age_seconds=60)
    assert _recovery_row(recovery_store, job_id)["last_error"] == "stale_refinement"


def test_discovery_survives_a_normal_refinement_ahead_in_the_queue(recovery_store):
    job = _recovery_job(existing_event_id=None)
    job.qualification['scene_discovery'] = True
    job_id = _enqueue_recovery(recovery_store, job)
    _age_recovery_job(recovery_store, job_id, 30)
    assert recovery_store.expire_stale_detection_jobs(
        'gate', maximum_age_seconds=20, event_maximum_age_seconds=60,
    ) == 0
    claimed = recovery_store.claim_detection_job(
        'gate', lease_owner='discovery', maximum_age_seconds=20, event_maximum_age_seconds=60,
    )
    assert claimed['id'] == job_id
    assert claimed['attempts'] == 1
    _age_recovery_job(recovery_store, job_id, 61, expired_lease=True)
    assert recovery_store.expire_stale_detection_jobs(
        'gate', maximum_age_seconds=20, event_maximum_age_seconds=60,
    ) == 1
    assert _recovery_row(recovery_store, job_id)['last_error'] == 'stale_refinement'


def test_terminal_cleanup_keeps_pending_local_progress(recovery_store):
    expired = _recovery_job("expired", checkpointed=True)
    pending = _recovery_job("pending", checkpointed=True)
    expired_id = _enqueue_recovery(recovery_store, expired)
    pending_id = _enqueue_recovery(recovery_store, pending)
    service, *_ = _service(MotionDecisionOutcome(None, "", None), refinement_store=recovery_store)
    for job_id, job in ((expired_id, expired), (pending_id, pending)):
        service._refinement_callbacks[job_id] = Mock()
        service._refinement_progress[job_id] = job
    _age_recovery_job(recovery_store, expired_id, DETECTION_COMPLETION_JOB_MAXIMUM_AGE_SECONDS + 1)
    recovery_store.expire_stale_detection_jobs("gate", maximum_age_seconds=20, event_maximum_age_seconds=60)
    service._forget_terminal_refinements()
    assert set(service._refinement_callbacks) == {pending_id}
    assert service._refinement_progress == {pending_id: pending}


@pytest.mark.parametrize("durable", [False, True])
def test_stop_cancels_decode_capacity_wait_without_publication_or_lost_job(tmp_path, durable):
    from survng.app.evidence_work import evidence_cancelled, optional_evidence_work_active
    from survng.app.motion_pipeline.recorded_decode_budget import RecordedDecodeBudget

    store = EventStore(tmp_path) if durable else MemoryDetectionJobStore()
    initial = MotionDecisionOutcome(
        event_id=None, snapshot_path="", object_detected=False,
        detected_objects=(), refinement_pending=True,
    )
    service, decision, tracking, _prewarm, _reader = _service(initial, refinement_store=store)
    budget = RecordedDecodeBudget(max_processes=1, memory_budget_bytes=1024, estimated_frame_bytes=1024)
    occupied = budget.reserve_workflow(maximum_frames=1, incident_epoch=1)
    assert occupied is not None
    entered = threading.Event()
    callback = Mock()
    stop = threading.Event()

    def refine(*args, **kwargs):
        assert not optional_evidence_work_active()  # Retain security priority.
        entered.set()
        lease = budget.reserve_workflow(
            maximum_frames=1, incident_epoch=2, deadline=time.monotonic() + 10,
            cancelled=evidence_cancelled,
        )
        if lease is not None:
            lease.release()
        assert lease is None
        return MotionDecisionOutcome(event_id=None, snapshot_path="", object_detected=None)

    decision.refine.side_effect = refine
    service.start(stop)
    try:
        service.process("motion", "person", datetime.now(timezone.utc), {}, refinement_callback=callback)
        assert entered.wait(2)
        stop.set()
        service.request_stop()
        assert service.wait_stopped(2)
        callback.assert_not_called()
        tracking.start.assert_not_called()
        assert service.status()["refinement_failures"] == 0
        claimed = store.claim_detection_job("gate", lease_owner="new-runtime")
        assert claimed is not None
        assert claimed["attempts"] == 1  # Cancellation did not consume a retry.
        assert not store.defer_detection_job(claimed["id"], lease_owner="stale-owner")
        assert store.complete_detection_job(claimed["id"], None, lease_owner="new-runtime")
    finally:
        stop.set()
        service.request_stop()
        occupied.release()
        assert service.wait_stopped(2)


def test_refinement_timeout_identifies_job_and_stage(caplog):
    from survng.app.evidence_work import report_evidence_stage
    initial = MotionDecisionOutcome(
        event_id=None, snapshot_path="", object_detected=False, refinement_pending=True,
    )
    service, decision, _tracking, _prewarm, _reader = _service(initial)
    entered, release, stop = threading.Event(), threading.Event(), threading.Event()

    def refine(*args, **kwargs):
        report_evidence_stage("inference")
        entered.set()
        assert release.wait(2)
        return initial

    decision.refine.side_effect = refine
    service.start(stop)
    try:
        service.process("motion", "person", datetime.now(timezone.utc), {})
        assert entered.wait(1)
        stop.set()
        service.request_stop()
        assert not service.wait_stopped(0)
        assert "refinement shutdown timeout camera=gate job=" in caplog.text
        assert "stage=inference elapsed_seconds=" in caplog.text
        assert "job=unknown" not in caplog.text
    finally:
        stop.set()
        release.set()
        service.request_stop()
        assert service.wait_stopped(2)


@pytest.mark.parametrize("retry_off", [True, False])
def test_late_refinement_exit_drains_once_at_original_off_cutoff(
    recovery_store, retry_off, tmp_path, monkeypatch,
):
    from survng.app.camera_lifecycle import DetectionShutdownIncomplete
    from survng.app.config import CameraConfig
    from survng.app.evidence_work import report_evidence_stage
    from tests.test_camera_worker import make_worker

    camera = CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main")
    worker = make_worker(camera, tmp_path)
    service = worker.motion_incidents
    service.refinement_store = recovery_store
    completion = Mock()
    service.set_refinement_completion_handler(completion)
    job_id = _enqueue_recovery(recovery_store, _recovery_job(existing_event_id=42))
    entered, release = threading.Event(), threading.Event()

    def refine(*args, **kwargs):
        assert kwargs["existing_event_id"] == 42
        if not entered.is_set():
            report_evidence_stage("inference")
            entered.set()
            assert release.wait(3)
        return MotionDecisionOutcome(42, "", False)

    service.decision_processor.refine = Mock(side_effect=refine)
    service.start_drain = Mock(wraps=service.start_drain)
    monkeypatch.setattr(worker.capture, "start", lambda: True)
    monkeypatch.setattr(worker.onvif, "start", lambda: None)
    worker.lifecycle.start()
    try:
        assert entered.wait(2)
        owner = service._refinement_thread
        before_off = time.time()
        with monkeypatch.context() as joining:
            joining.setattr("survng.app.camera_lifecycle.MOTION_THREAD_STOP_TIMEOUT_SECONDS", 0.05)
            with pytest.raises(DetectionShutdownIncomplete):
                worker.set_detection_enabled(False)
        after_off = time.time()
        assert worker.lifecycle.runtime_status()["detection_cleanup_required"]
        assert not worker.runtime_state.detection_enabled
        assert not worker._stop.is_set()
        assert owner.is_alive()
        assert _recovery_row(recovery_store, job_id)["state"] == "running"
        if not retry_off:
            worker.lifecycle.reap_detection_stop()
        service.start_drain.assert_not_called()
        release.set()
        owner.join(2)
        assert not owner.is_alive()
        row = _recovery_row(recovery_store, job_id)
        assert row["state"] == "queued" and row["last_error"] == "detection_stopped"
        assert row["attempts"] == 0 and row["lease_owner"] == "" and row["lease_expires_at"] is None
        completion.assert_not_called()

        if retry_off:
            worker.set_detection_enabled(False)
        else:
            worker.lifecycle.reap_detection_stop()
        service.start_drain.assert_called_once()
        assert before_off <= service.start_drain.call_args.args[0] <= after_off
        assert not worker.lifecycle.runtime_status()["detection_cleanup_required"]
        assert not worker.runtime_state.detection_enabled
        worker.set_detection_enabled(False)
        worker.lifecycle.reap_detection_stop()
        service.start_drain.assert_called_once()
        deadline = time.monotonic() + 2
        while recovery_store.pending_detection_job_ids("gate") and time.monotonic() < deadline:
            time.sleep(0.01)
        row = _recovery_row(recovery_store, job_id)
        assert row["state"] == "completed" and row["event_id"] == 42
        assert row["attempts"] == 1 and row["lease_owner"] == ""
        assert service.decision_processor.refine.call_count == 2
        completion.assert_called_once()
    finally:
        release.set()
        worker.stop()
        assert not worker.motion_runtime.active_workers()


@pytest.mark.parametrize("drain_seconds", [0, 30])
def test_detection_off_worker_survives_drain_for_explicit_recorded_review(drain_seconds):
    service, decision = _queued_service()
    service.recorded_analysis_available = lambda: True
    service.close_out_scene_analysis = lambda reason: 0
    service.scene_analysis_pending = lambda: False
    resumed = threading.Event()
    service.resume_scene_analysis = lambda: resumed.set()
    try:
        assert service.start_drain(time.time(), seconds=drain_seconds)
        deadline = time.monotonic() + 3
        while not service._recorded_review and time.monotonic() < deadline:
            time.sleep(.01)
        assert service.running()
        assert service._recorded_review
        assert not service._refinement_worker_accepting()
        service._run_scene_discovery = Mock()
        service._run_scene_candidate = Mock()
        resumed.clear()
        assert service.notify_scene_analysis_requested()
        assert resumed.wait(2)
        service._run_scene_discovery.assert_not_called()
        service._run_scene_candidate.assert_not_called()
        assert service.stop_drain(2)
        # The same owner can subsequently start a live generation.
        stop = threading.Event()
        service.start(stop)
        assert service._refinement_worker_accepting()
        assert not service._recorded_review
        stop.set()
    finally:
        service.request_stop()
        assert service.wait_stopped(2)
