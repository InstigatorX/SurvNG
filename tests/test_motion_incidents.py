from __future__ import annotations

import json
import errno
import sqlite3
import tempfile
import threading
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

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
    refinement_store: EventStore | MemoryDetectionJobStore | None = None,
) -> tuple[MotionIncidentService, Mock]:
    decision = Mock()
    decision.handle.return_value = outcome
    service = MotionIncidentService(
        camera_id="gate",
        decision_processor=decision,
        refinement_store=refinement_store or MemoryDetectionJobStore(),
    )
    return service, decision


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
    service, decision = _service(initial, refinement_store=store)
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


def test_paused_refinement_resumes_later_without_spending_an_attempt() -> None:
    initial = MotionDecisionOutcome(
        event_id=None, snapshot_path="", object_detected=False, refinement_pending=True,
    )
    service, decision = _service(initial)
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
    service, _decision = _service(initial)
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
    service, decision = _service(initial)
    decision.refine.return_value = MotionDecisionOutcome(
        event_id=None, snapshot_path="", object_detected=False,
    )
    service.process("motion", "person", datetime.now(timezone.utc), {"detection_intent_id": "ema:11"})
    return service, decision


def test_drain_finishes_recorded_work_without_new_discovery_and_then_stops() -> None:
    service, decision = _queued_service()
    service.offer_scene_discovery(datetime.now(timezone.utc))
    refined = decision.refine.return_value

    def refine(*_args, **_kwargs):
        service.offer_scene_discovery(datetime.now(timezone.utc))
        return refined

    decision.refine.side_effect = refine

    assert service.start_drain(time.time())
    service._refinement_thread.join(3.0)

    assert not service.running()
    assert decision.refine.call_count == 1
    assert decision.refine.call_args.args[0] == "motion"
    status = service.status()
    assert status["refinement_queue_depth"] == 0
    assert status["refinements_completed"] == 1
    assert status["scene_discovery"]["completed"] == 0


def test_drain_limit_closes_out_unfinished_work() -> None:
    service, decision = _queued_service()

    assert service.start_drain(time.time(), seconds=0)
    service._refinement_thread.join(3.0)

    assert not service.running()
    decision.refine.assert_not_called()
    assert service.status()["refinement_queue_depth"] == 0


def test_turning_detection_back_on_preempts_a_drain_and_keeps_its_work() -> None:
    service, decision = _queued_service()
    with service.refinement_store._lock:
        for job in service.refinement_store._jobs.values():
            job["available_at"] = time.monotonic() + 30.0

    cutoff = time.time()
    assert service.start_drain(cutoff)
    original_deadline = service._drain_deadline

    assert service.stop_drain(2.0)
    assert not service.running()
    stop = threading.Event()
    service.start(stop)
    try:
        assert service._refinement_accepting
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
        assert not service._refinement_accepting
    finally:
        assert service.stop_drain(2.0)


def test_live_probe_miss_does_not_queue_recorded_refinement() -> None:
    initial = MotionDecisionOutcome(
        event_id=None,
        snapshot_path="",
        object_detected=False,
        refinement_pending=True,
    )
    service, _decision = _service(initial)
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
    service, _decision = _service(initial)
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
    service, decision = _service(initial)
    decision.refine.return_value = refined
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
    service, decision = _service(initial)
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
        service, decision = _service(
            probe,
            refinement_store=store,
        )
        decision.handle.side_effect = [probe, admitted]
        route_intent = "route:lower-garage:upper-garage:62306"
        event_at = datetime.now(timezone.utc)

        service.process(
            "adaptive/visual_backup",
            "probe",
            event_at,
            {"detection_intent_id": route_intent},
            require_eligible_object=True,
            require_motion_correlation=True,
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
    service, decision = _service(initial)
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


def test_refinement_admission_closes_before_shutdown_sentinel() -> None:
    initial = MotionDecisionOutcome(
        event_id=42,
        snapshot_path="initial.webp",
        object_detected=True,
        detected_objects=({"label": "person", "incident_eligible": True},),
        refinement_pending=True,
    )
    service, decision = _service(initial)
    decision.refine.return_value = initial
    stop = threading.Event()
    service.start(stop)

    service.request_stop()
    service.process(
        "motion",
        "person",
        datetime.now(timezone.utc),
        {"motion_episode_sequence": 12},
    )

    assert service.status()["refinement_pending_episodes"] == 1
    stop.set()
    assert service.wait_stopped(1.0)


def test_refinement_thread_start_failure_restores_stopped_state() -> None:
    initial = MotionDecisionOutcome(
        event_id=None,
        snapshot_path="",
        object_detected=False,
    )
    service, _decision = _service(initial)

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
    service, decision = _service(initial)
    decision.refine.side_effect = RuntimeError("recorded frame unavailable")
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
    service, decision = _service(initial)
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

        replacement, decision = _service(initial, refinement_store=store)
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
        first, decision = _service(
            initial,
            refinement_store=store,
        )
        decision.refine.return_value = refined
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

        replacement, replay_decision = _service(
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
        replay_decision.refine.assert_not_called()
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


@pytest.mark.parametrize("audited", [False, True])
def test_transient_checkpoint_failure_reuses_inference(audited) -> None:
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
        service, decision = _service(
            initial,
            refinement_store=store,
        )
        decision.refine.return_value = refined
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
            context = {"completion_id": "decision-9:refinement", **({"result": {}} if audited else {})}
            service.process(
                "motion",
                "person",
                datetime.now(timezone.utc),
                {"detection_intent_id": "gate:retry-checkpoint"},
                refinement_completion_context=context,
            )
            waiter = threading.Event()
            for _ in range(100):
                if service.status()["refinements_completed"]:
                    break
                waiter.wait(0.01)

        stop.set()
        service.request_stop()
        assert service.wait_stopped(1.0)
        assert decision.refine.call_count == 1
        if audited:
            context.update(live_object_detected=False, live_event_id=None, live_snapshot_path="", refinement_attempt=1)
        completion.assert_called_once_with(refined, context)
        assert checkpoint_calls == 2
        assert retry_calls == 1
        assert service.status()["refinement_callback_failures"] == 1
        assert store.detection_job_status("gate")["completed"] == 1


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
        snapshot_path="durable-refinement.webp",
        object_detected=True,
        detected_objects=({"label": "person", "confidence": 0.9},),
    )
    stale_outcome = MotionDecisionOutcome(
        event_id=84,
        snapshot_path="stale-refinement.webp",
        object_detected=True,
        detected_objects=({"label": "person"},),
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        store = EventStore(Path(tmpdir))
        service, decision = _service(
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
            refined_outcome=durable_outcome,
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
            refined_outcome=stale_outcome,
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


def test_checks_of_one_route_watch_are_claimed_in_the_order_asked(recovery_store) -> None:
    def enqueue(source_event_id, occurrence):
        job = _recovery_job(f"route:gate:garage:{source_event_id}")
        job.qualification["route_occurrence_id"] = occurrence
        return _enqueue_recovery(recovery_store, job)

    first = enqueue(1, "first")
    other = enqueue(12, "other")
    later = enqueue(1, "later")
    notice = enqueue(1, "notice")
    for position, job_id in enumerate((first, other, later, notice)):
        _age_recovery_job(recovery_store, job_id, 10 - position)

    claimed = []
    while (job := recovery_store.claim_detection_job("gate", lease_owner="worker")) is not None:
        claimed.append(job["id"])
        recovery_store.complete_detection_job(job["id"], None, lease_owner="worker")

    order = {name: claimed.index(job_id) for name, job_id in (
        ("first", first), ("later", later), ("notice", notice), ("other", other),
    )}
    assert len(claimed) == 4
    assert order["first"] < order["later"] < order["notice"]


@pytest.mark.parametrize("retry_delay", [0.0, 5.0])
def test_a_check_that_only_has_to_store_its_result_holds_nothing_back(recovery_store, retry_delay) -> None:
    job = _recovery_job("route:gate:garage:1")
    first = _enqueue_recovery(recovery_store, job)
    later = _enqueue_recovery(recovery_store, replace(job, qualification={**job.qualification, "route_occurrence_id": "later"}))
    claimed = recovery_store.claim_detection_job("gate", lease_owner="worker")
    assert claimed["id"] == first
    decided = replace(job, refined_outcome=MotionDecisionOutcome(None, "", False))
    assert recovery_store.checkpoint_detection_job(first, decided.payload(), lease_owner="worker")
    _age_recovery_job(recovery_store, first, 10)

    # Storing it fails every 2 s, for as long as the database is locked.
    assert recovery_store.retry_detection_job(
        first, "locked", retry_delay_seconds=retry_delay, lease_owner="worker",
    )
    assert recovery_store.claim_detection_job("gate", lease_owner="worker")["id"] == later


def test_a_check_that_retries_survives_a_long_later_one(recovery_store) -> None:
    job = _recovery_job("route:gate:garage:1")
    first = _enqueue_recovery(recovery_store, job)
    later = _enqueue_recovery(recovery_store, replace(job, qualification={**job.qualification, "route_occurrence_id": "later"}))

    def claimed():
        found = recovery_store.claim_detection_job("gate", lease_owner="worker")
        return found["id"] if found is not None else None

    assert claimed() == first
    assert recovery_store.retry_detection_job(first, "no frame", retry_delay_seconds=0.2, lease_owner="worker")
    # The worker does not wait for the retry. The later one then runs for long.
    assert claimed() == later
    _age_recovery_job(recovery_store, first, 40)
    time.sleep(0.3)
    assert recovery_store.complete_detection_job(later, None, lease_owner="worker")
    assert claimed() == first


@pytest.mark.parametrize("ends", ["completed", "failed", "paused", "not stored"])
def test_a_check_that_waited_for_a_long_one_is_still_fresh(recovery_store, ends) -> None:
    job = _recovery_job("route:gate:garage:1")
    first = _enqueue_recovery(recovery_store, job)

    def claimed():
        found = recovery_store.claim_detection_job("gate", lease_owner="worker")
        return found["id"] if found is not None else None

    assert claimed() == first
    later = _enqueue_recovery(recovery_store, replace(job, qualification={**job.qualification, "route_occurrence_id": "later"}))
    other_watch = _enqueue_recovery(recovery_store, _recovery_job("route:gate:garage:2"))
    # The first one sampled its whole plan on a busy system.
    for waiting in (later, other_watch):
        _age_recovery_job(recovery_store, waiting, 40)
    if ends == "completed":
        assert recovery_store.complete_detection_job(first, None, lease_owner="worker")
    elif ends == "paused":
        assert recovery_store.reschedule_detection_job(
            first, job.payload(), available_at=time.time() + 5.0, lease_owner="worker",
        )
    elif ends == "not stored":
        decided = replace(job, refined_outcome=MotionDecisionOutcome(None, "", False))
        assert recovery_store.checkpoint_detection_job(first, decided.payload(), lease_owner="worker")
        assert recovery_store.retry_detection_job(first, "locked", lease_owner="worker")
    else:
        assert recovery_store.retry_detection_job(
            first, "no frame", maximum_attempts=1, lease_owner="worker",
        ) is False

    assert claimed() == later
    assert _recovery_row(recovery_store, other_watch)["last_error"] == "stale_refinement"


@pytest.fixture
def route_clock(monkeypatch):
    clock = Mock()
    monkeypatch.setattr("survng.app.event_store.jobs.time", clock)
    monkeypatch.setattr("tests.detection_job_store_fake.time", clock)

    def at(seconds):
        clock.time.return_value = clock.monotonic.return_value = 1_800_000_000 + seconds
        return clock.time.return_value

    return at


@pytest.mark.parametrize(("delay", "notice_at", "notice_turn"), [(0, 80, 8), (1.5, 69, 7)])
def test_successive_route_checks_leave_a_turn_for_an_independent_notice(
    recovery_store, route_clock, delay, notice_at, notice_turn,
) -> None:
    checks = [f"r{i:02}" for i in range(19)]
    for index, name in enumerate(checks):
        ready = route_clock(index * 9.8 / 18) + delay
        recovery_store.enqueue_detection_job(
            job_id=name, camera_id="gate", dedupe_key=name, available_at=ready,
            payload={"evidence_ready_epoch": ready, "qualification": {
                "detection_intent_id": "route:gate:garage:1", "route_occurrence_id": name,
            }},
        )

    def claim():
        return recovery_store.claim_detection_job("gate", lease_owner="worker", event_maximum_age_seconds=60)

    # Each check takes 9s. When the notice arrives at 69s, giving the
    # extended burst both remaining turns would lose it at 92.5s.
    order = []
    for index in range(9):
        start = 10 + delay + index * 9
        route_clock(start)
        job = claim()
        order.append(job["id"])
        if start <= notice_at < start + 9:
            route_clock(notice_at)
            recovery_store.enqueue_detection_job(job_id="notice", camera_id="gate", dedupe_key="notice", payload={})
        route_clock(start + 9)
        assert recovery_store.complete_detection_job(job["id"], None, lease_owner="worker")

    # All remaining checks are now over 80s past their own readiness.
    assert claim() is None
    notice = _recovery_row(recovery_store, "notice")
    assert (notice["state"], notice["attempts"]) == ("completed", 1)
    expected = checks[:8]
    expected.insert(notice_turn, "notice")
    assert order == expected
    for job_id in checks[8:]:
        row = _recovery_row(recovery_store, job_id)
        assert (row["state"], row["last_error"], row["attempts"]) == ("failed", "stale_refinement", 0)


def test_route_lease_grace_counts_from_new_evidence_but_not_retry_delay(recovery_store, route_clock) -> None:
    start = route_clock(0)

    def claim(occurrence):
        job = _recovery_job("route:gate:garage:1")
        job.qualification["route_occurrence_id"] = occurrence
        job_id = _enqueue_recovery(recovery_store, job)
        found = recovery_store.claim_detection_job("gate", lease_owner="worker", lease_seconds=120)
        assert found["id"] == job_id
        return job_id, job

    retry, _ = claim("retry")
    assert recovery_store.retry_detection_job(retry, "locked", retry_delay_seconds=70, lease_owner="worker")
    later, job = claim("later_frames")
    resumed = replace(job, evidence_ready_epoch=start + 40)
    assert recovery_store.reschedule_detection_job(
        later, resumed.payload(), available_at=start + 40, lease_owner="worker",
    )
    running, _ = claim("long_lease")

    route_clock(80)
    assert recovery_store.expire_stale_detection_jobs("gate", maximum_age_seconds=20) == 1
    assert _recovery_row(recovery_store, retry)["last_error"] == "stale_refinement"
    assert recovery_store.complete_detection_job(running, None, lease_owner="worker")
    assert recovery_store.claim_detection_job("gate", lease_owner="worker")["id"] == later


@pytest.mark.parametrize("second_look", [True, False])
def test_a_second_look_that_failed_slowly_is_retried_before_it_expires(recovery_store, second_look) -> None:
    job = _recovery_job("route:gate:garage:1")
    if second_look:
        job = replace(job, qualification={**job.qualification, "evidence_sampling": {"second_look": True}})
    job_id = _enqueue_recovery(recovery_store, job)

    def claimed():
        found = recovery_store.claim_detection_job("gate", lease_owner="worker")
        return found["id"] if found is not None else None

    assert claimed() == job_id
    # It waited its whole 24 s for a free decoder.
    _age_recovery_job(recovery_store, job_id, 40)
    assert recovery_store.retry_detection_job(
        job_id, "decode_budget_timeout", retry_delay_seconds=0.0, lease_owner="worker",
    )

    assert claimed() == job_id


def _run_recovery_to_completion(store, *, before_start=None):
    service, decision = _service(
        MotionDecisionOutcome(None, "", None), refinement_store=store,
    )
    decision.refine.return_value = MotionDecisionOutcome(42, "confirmed.webp", True,
        detected_objects=({"label": "person", "incident_eligible": True},))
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
    return service, decision, completion


@pytest.mark.parametrize("error", [
    sqlite3.OperationalError("database is locked"), OSError(errno.EIO, "I/O error"),
])
def test_refinement_claim_error_recovers_and_completes(recovery_store, monkeypatch, error):
    job = _recovery_job()
    job_id = _enqueue_recovery(recovery_store, job)
    original = recovery_store.claim_detection_job
    claim = Mock(side_effect=[error])

    def flaky_claim(*args, **kwargs):
        if claim.call_count == 0:
            return claim(*args, **kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(recovery_store, "claim_detection_job", flaky_claim)
    service, decision, completion = _run_recovery_to_completion(recovery_store)
    decision.refine.assert_called_once()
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

    _service_result, decision, completion = _run_recovery_to_completion(
        recovery_store, before_start=prepare,
    )
    assert decision.refine.call_count == 2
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

    service, decision, completion = _run_recovery_to_completion(recovery_store, before_start=prepare)
    bad_row = _recovery_row(recovery_store, bad_id)
    assert bad_row["state"] == "failed"
    assert bad_row["attempts"] == 1
    assert bad_row["last_error"].startswith("invalid_refinement_payload")
    assert _recovery_row(recovery_store, good_id)["state"] == "completed"
    decision.refine.assert_called_once()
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
    _svc, decision, completion = _run_recovery_to_completion(recovery_store)
    decision.refine.assert_not_called()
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
    service, decision = _service(initial, refinement_store=store)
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
    service, decision = _service(initial)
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


def _linked_check(event_id):
    return {
        "existing_event_id": event_id,
        "completion_context": {"live_event_id": event_id},
        "qualification": {
            "alert_eligible": False,
            "object_requirement_evidence_present": True,
        },
    }


@pytest.fixture
def busy_watch(recovery_store, route_clock):
    def enqueue(name, second, payload=None, *, watch="west", available=None):
        ready = route_clock(second)
        if payload is None:
            payload = {"qualification": {"detection_intent_id": f"route:drive:{watch}"}}
        recovery_store.enqueue_detection_job(
            job_id=name, camera_id="drive", dedupe_key=name,
            payload={**payload, "evidence_ready_epoch": ready},
            available_at=ready if available is None else ready + (available - second),
        )

    def claim(second):
        route_clock(second)
        return recovery_store.claim_detection_job("drive", lease_owner="worker", event_maximum_age_seconds=60)["id"]

    def complete(name, second):
        route_clock(second)
        assert recovery_store.complete_detection_job(name, None, lease_owner="worker")

    enqueue("running", 0)
    assert claim(0) == "running"
    enqueue("older", 0.5)
    enqueue("younger", 1)
    return enqueue, claim, complete


def test_waiting_live_evidence_gets_one_turn_between_repeated_route_checks(busy_watch):
    enqueue, claim, complete = busy_watch
    enqueue("waiting", 2, _linked_check(11))
    enqueue("another", 3, _linked_check(12))
    complete("running", 9)
    assert claim(9.1) == "waiting"
    complete("waiting", 12)
    # The watch gets its next turn before a second linked event.
    assert claim(12.1) == "older"
    complete("older", 15)
    assert claim(15.1) == "another"
    complete("another", 18)
    assert claim(18.1) == "younger"


@pytest.mark.parametrize("flags", [
    {"alert_eligible": True},
    {"object_requirement_evidence_present": False},
    {"alert_eligible": None},
    {"cover_only": True},
    {"scene_discovery": True},
])
def test_first_turn_requires_live_evidence_still_awaiting_validation(busy_watch, flags):
    enqueue, claim, complete = busy_watch
    payload = _linked_check(11)
    payload["qualification"].update(flags)
    enqueue("waiting", 2, payload)
    complete("running", 9)
    assert claim(9.1) == "older"


@pytest.mark.parametrize("exception", [
    "borrowed_event", "not_ready", "fresh_probe", "other_watch", "new_sibling",
    "late_probe", "paused_watch", "stale_link",
])
def test_watch_cannot_yield_an_unserved_or_unsafe_turn(
    busy_watch, recovery_store, route_clock, exception,
):
    enqueue, claim, complete = busy_watch
    payload = _linked_check(11)
    if exception == "borrowed_event":
        payload["completion_context"]["live_event_id"] = None
    enqueue("waiting", 2, payload, available=12 if exception == "not_ready" else None)
    if exception == "fresh_probe":
        enqueue("fresh", 6, {})
    elif exception == "other_watch":
        enqueue("fresh", 6, watch="east")
    elif exception == "new_sibling":
        enqueue("delayed", 6, available=9.05)
    if exception == "paused_watch":
        route_clock(9)
        assert recovery_store.defer_detection_job("running", lease_owner="worker")
    else:
        complete("running", 23 if exception == "stale_link" else 9)
    if exception in ("fresh_probe", "other_watch"):
        assert claim(9.1) == "fresh"
    elif exception == "paused_watch":
        assert claim(9.1) == "running"
    else:
        at = {"late_probe": 14, "stale_link": 23.1}.get(exception, 9.1)
        assert claim(at) == "older"


@pytest.mark.parametrize(("age", "hit_ready", "expected"), [(6, 3, "sibling"), (48, 34, "existing"), (50, 36, "existing")])
def test_live_hit_cannot_jump_a_linked_check_with_an_earlier_deadline(
    recovery_store, route_clock, age, hit_ready, expected,
):
    def add(name, at, payload):
        ready = route_clock(at)
        recovery_store.enqueue_detection_job(
            job_id=name, camera_id="drive", dedupe_key=name,
            payload={**payload, "evidence_ready_epoch": ready},
        )

    def claim(at):
        route_clock(at)
        return recovery_store.claim_detection_job("drive", lease_owner="worker", event_maximum_age_seconds=60)["id"]

    add("existing", 0, {"existing_event_id": 10})
    watch = {"qualification": {"detection_intent_id": "route:drive:north"}}
    add("running", 1, watch)
    assert claim(1) == "running"
    add("sibling", hit_ready - 1, watch)
    add("hit", hit_ready, _linked_check(11))
    route_clock(age - 1)
    assert recovery_store.complete_detection_job("running", None, lease_owner="worker")
    assert claim(age) == expected


def test_released_linked_check_cannot_repeatedly_borrow_a_turn(busy_watch, recovery_store, route_clock):
    enqueue, claim, complete = busy_watch
    enqueue("waiting", 2, _linked_check(11))
    complete("running", 9)
    assert claim(9.1) == "waiting"
    route_clock(10)
    assert recovery_store.defer_detection_job("waiting", lease_owner="worker")
    assert claim(10.1) == "older"
    complete("older", 12)
    assert claim(12.1) == "younger"


@pytest.mark.parametrize("end", [33, 61])
def test_slow_live_check_only_protects_the_waiting_route_until_its_cap(
    busy_watch, recovery_store, route_clock, tmp_path, end,
):
    enqueue, claim, complete = busy_watch
    enqueue("waiting", 2, _linked_check(11))
    complete("running", 9)
    assert claim(9.1) == "waiting"
    enqueue("new", 10, watch="east")
    row = _recovery_row(recovery_store, "waiting")
    payload = row["payload"] if "payload" in row else json.loads(row["payload_json"])
    payload["refined_outcome"] = {"event_id": 11}
    assert recovery_store.checkpoint_detection_job("waiting", payload, lease_owner="worker")
    complete("waiting", end)
    if isinstance(recovery_store, EventStore):
        recovery_store = EventStore(tmp_path)
    # The worker was occupied longer than a probe window. Only the two
    # earlier checks gave up a turn, and neither may live past its cap.
    route_clock(end + .1)
    expired = recovery_store.expire_stale_detection_jobs(
        "drive", maximum_age_seconds=20, event_maximum_age_seconds=60,
    )
    assert expired == (1 if end == 33 else 3)
    assert _recovery_row(recovery_store, "new")["last_error"] == "stale_refinement"
    if end == 33:
        result = recovery_store.claim_detection_job("drive", lease_owner="worker", event_maximum_age_seconds=60)
        assert result["id"] == "older"


def test_busy_camera_gives_waiting_watches_one_bounded_first_turn(recovery_store, route_clock):
    def enqueue(name, second, watch=None):
        ready = route_clock(second)
        recovery_store.enqueue_detection_job(
            job_id=name, camera_id="drive", dedupe_key=name, available_at=ready,
            payload={"evidence_ready_epoch": ready, "qualification": {
                "detection_intent_id": f"route:drive:{watch or name}", "route_occurrence_id": name,
                "route_requested_window": [ready, ready],
            }},
        )

    def claim(second):
        route_clock(second)
        return recovery_store.claim_detection_job("drive", lease_owner="worker", event_maximum_age_seconds=60)

    # One earlier check from the waiting watch had already finished.
    enqueue("earlier", 20, watch="waiting")
    assert claim(20)["id"] == "earlier"
    enqueue("active", 33.657)
    enqueue("waiting", 34.292)
    enqueue("third", 35.092)
    enqueue("last", 38.177)
    route_clock(40)
    assert recovery_store.complete_detection_job("earlier", None, lease_owner="worker")
    assert claim(49.926)["id"] == "active"
    route_clock(56.411)
    assert recovery_store.complete_detection_job("active", None, lease_owner="worker")
    # The still-fresh check goes first, then the oldest waiting watch.
    fresh = claim(56.424)
    assert fresh and fresh["id"] == "last"
    assert fresh["route_siblings_pending"]
    route_clock(63.266)
    assert recovery_store.complete_detection_job("last", None, lease_owner="worker")
    assert claim(63.271)["id"] == "waiting"
    route_clock(95.2)
    assert recovery_store.complete_detection_job("waiting", None, lease_owner="worker")
    assert claim(95.3) is None
    assert _recovery_row(recovery_store, "third")["last_error"] == "stale_refinement"


def test_waiting_route_does_not_displace_an_earlier_event_deadline(recovery_store, route_clock):
    def add(name, second, payload):
        ready = route_clock(second)
        recovery_store.enqueue_detection_job(
            job_id=name, camera_id="drive", dedupe_key=name, payload={**payload, "evidence_ready_epoch": ready},
        )

    def claim(second):
        route_clock(second)
        return recovery_store.claim_detection_job("drive", lease_owner="worker", event_maximum_age_seconds=60)

    add("first", 0, {"qualification": {"detection_intent_id": "route:drive:first"}})
    assert claim(0)["id"] == "first"
    add("linked", 1, {"existing_event_id": 1})
    add("waiting", 19, {"qualification": {"detection_intent_id": "route:drive:waiting"}})
    route_clock(40)
    assert recovery_store.complete_detection_job("first", None, lease_owner="worker")
    assert claim(40)["id"] == "linked"
    route_clock(42)
    assert recovery_store.complete_detection_job("linked", 1, lease_owner="worker")
    assert claim(42)["id"] == "waiting"


def test_parallel_confirmation_is_bounded_and_joined_on_worker_exit(monkeypatch):
    first, _ = _service(MotionDecisionOutcome(None, "", False))
    other, _ = _service(MotionDecisionOutcome(None, "", False))
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def verify(job, *, priority_only):
        started.set()
        if priority_only and release.wait(3):
            finished.set()

    waiting = threading.Event()
    claim_other = Mock(return_value=None)

    def claim_first(*, priority_only, before_claim, **kwargs):
        assert priority_only and before_claim()
        return {"id": "one"}

    def wait_to_claim(*, priority_only, before_claim, **kwargs):
        waiting.set()
        if before_claim():
            return claim_other(priority_only=priority_only)

    monkeypatch.setattr(first, "_claim_scene_candidate", claim_first)
    monkeypatch.setattr(first, "_verify_scene_candidate", verify)
    monkeypatch.setattr(other, "_claim_scene_candidate", wait_to_claim)

    def loop():
        first._start_confirmation()
        try:
            assert started.wait(3)
            other._start_confirmation()
            assert waiting.wait(3)
            claim_other.assert_not_called()
        finally:
            release.set()
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(first, "_refinement_loop", loop)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        first._run_refinements_until_error()
    assert finished.is_set() and first._confirmation is None
    other._confirmation.join(3)
    assert not other._confirmation.is_alive()
    claim_other.assert_called_once_with(priority_only=True)


def _queue_candidate(store, camera, *, early=False, suffix=""):
    now = time.time()
    seed = f"seed-{camera}{suffix}"
    store.acquire_scene_sample(
        camera_id=camera, sample_id=seed, captured_epoch=now - 7,
        source="live_discovery", status="complete", observations=[],
    )
    return store.enqueue_scene_candidate(
        camera, seed_sample_id=seed, start_epoch=now - 12, end_epoch=now - 2,
        available_at_epoch=now + 15 if early else now - 1, deadline_epoch=now + 60,
    )


def _ordinary_work(store, camera):
    now = datetime.now(timezone.utc)
    store.enqueue_detection_job(
        job_id=camera, camera_id=camera, dedupe_key=camera,
        payload={"topic": "motion", "event_at": now.isoformat()},
    )


def test_slow_recording_probe_neither_leases_a_candidate_nor_blocks_busy_cameras(tmp_path):
    store = EventStore(tmp_path)
    probing, release = threading.Event(), threading.Event()
    completed = {cam: threading.Event() for cam in ("fast", "slow")}
    confirmed = threading.Event()

    def probe(*args):
        probing.set()
        assert release.wait(10)
        return False

    def service(camera):
        _queue_candidate(store, camera, early=camera == "slow")
        _ordinary_work(store, camera)
        decision = Mock()
        instance = MotionIncidentService(
            camera_id=camera, decision_processor=decision, refinement_store=store,
            scene_evidence_ready=probe if camera == "slow" else None,
        )

        def refine(topic, message, event_at, qualification, **kwargs):
            if topic == "motion":
                if camera == "fast":
                    assert confirmed.wait(10)
                return MotionDecisionOutcome(None, "", False)
            store.record_scene_activity_decision(
                decision_id=camera, sample_ids=qualification["scene_seed_sample_ids"],
                verdict="unsupported", activity_epoch=None, reason="clear", policy_version=1,
            )
            return MotionDecisionOutcome(None, "", False, scene_activity_decision_id=camera)

        def observe(stage, started):
            if stage == "verification" and camera == "fast":
                confirmed.set()
            if stage == "complete":
                completed[camera].set()

        decision.refine.side_effect = refine
        instance._record_worker_stage = observe
        return instance

    slow, fast = service("slow"), service("fast")
    stop = threading.Event()
    try:
        slow.start(stop)
        assert probing.wait(3)
        fast.start(stop)
        assert completed["slow"].wait(3)
        assert confirmed.wait(3)
        assert completed["fast"].wait(3)
        with store._connect() as conn:
            assert list(map(tuple, conn.execute(
                "select camera_id,state,attempts,lease_owner from scene_candidate_jobs order by camera_id"
            ))) == [("fast", "complete", 1, ""), ("slow", "pending", 0, "")]
    finally:
        stop.set()
        release.set()
        slow.request_stop()
        fast.request_stop()
        assert slow.wait_stopped(3) and fast.wait_stopped(3)
    assert not store.pending_detection_job_ids("slow")
    assert not store.pending_detection_job_ids("fast")


def test_parallel_confirmation_serves_ready_cameras_fifo_and_cancels_waiters():
    from concurrent.futures import ThreadPoolExecutor
    from survng.app.motion_incidents import _confirmation_turn

    served = []
    stop = threading.Event()

    def wait_for_turn(camera, queued):
        def cancelled():
            queued.set()
            return camera == "stopping" and stop.is_set()

        with _confirmation_turn(cancelled) as reserve:
            if reserve():
                served.append(camera)
                return True
            return False

    with ThreadPoolExecutor(max_workers=3) as workers:
        with _confirmation_turn(lambda: False) as first:
            assert first()
            tasks = {}
            for camera in ("waiting", "stopping", "returning"):
                queued = threading.Event()
                tasks[camera] = workers.submit(wait_for_turn, camera, queued)
                assert queued.wait(3)
            stop.set()
            assert tasks["stopping"].result(timeout=3) is False
            assert not served
        assert tasks["waiting"].result(timeout=3)
        assert tasks["returning"].result(timeout=3)
    assert served == ["waiting", "returning"]


def test_parallel_turn_wait_holds_no_scene_lease_and_rechecks_merged_evidence(tmp_path):
    store = EventStore(tmp_path)
    initial = _queue_candidate(store, "gate", early=True)
    merged = []

    def reserve():
        row = _queue_candidate(store, "gate", early=True, suffix="-new")
        assert row["id"] == initial["id"]
        merged.append((row["generation"], row["state"], row["attempts"]))
        return True

    assert store.claim_scene_candidate(
        "gate", lease_owner="worker", priority_only=True, early_ready=lambda *_: True,
        before_claim=reserve,
    ) is None
    assert merged == [(2, "pending", 0)]


@pytest.mark.parametrize("stopping", [False, True])
def test_camera_retires_queued_parallel_turn_when_ordinary_work_ends(tmp_path, monkeypatch, stopping):
    from survng.app.motion_incidents import _confirmation_turn

    store = EventStore(tmp_path)
    _queue_candidate(store, "gate")
    _ordinary_work(store, "gate")
    waiting, stop = threading.Event(), threading.Event()
    service, decision = _service(MotionDecisionOutcome(None, "", False), refinement_store=store)
    claim = store.claim_scene_candidate

    def observe_claim(*args, before_claim=None, **kwargs):
        def enter_queue():
            waiting.set()
            return before_claim()

        return claim(*args, before_claim=enter_queue if before_claim else None, **kwargs)

    def refine(topic, message, event_at, qualification, **kwargs):
        if topic == "motion":
            assert waiting.wait(3)
            return MotionDecisionOutcome(None, "", False)
        store.record_scene_activity_decision(
            decision_id="idle", sample_ids=qualification["scene_seed_sample_ids"],
            verdict="unsupported", activity_epoch=None, reason="clear", policy_version=1,
        )
        return MotionDecisionOutcome(None, "", False, scene_activity_decision_id="idle")

    def record(stage, started):
        if stage == ("complete" if stopping else "verification"):
            stop.set()

    monkeypatch.setattr(store, "claim_scene_candidate", observe_claim)
    decision.refine.side_effect = refine
    service._record_worker_stage = record
    try:
        with _confirmation_turn(lambda: False) as busy_camera:
            assert busy_camera()
            service.start(stop)
            assert waiting.wait(3) and stop.wait(3)
            # Even with the extra slot occupied elsewhere, the worker can
            # either stop cleanly or verify on its newly idle ordinary turn.
            assert service.wait_stopped(3)
    finally:
        stop.set()
        service.request_stop()
        assert service.wait_stopped(3)
    with store._connect() as conn:
        row = conn.execute("select state,attempts,lease_owner from scene_candidate_jobs").fetchone()
        assert tuple(row) == (("pending", 0, "") if stopping else ("complete", 1, ""))
    assert not store.pending_detection_job_ids("gate")


def test_blocked_idle_probe_releases_worker_for_ordinary_work_and_scheduled_verification(tmp_path, monkeypatch):
    now = time.time()
    monkeypatch.setattr("time.time", lambda: now)
    store = EventStore(tmp_path)
    _queue_candidate(store, "gate", early=True)
    service, decision = _service(MotionDecisionOutcome(None, "", False), refinement_store=store)
    probing, release, verified = (threading.Event() for _ in range(3))
    order = []

    def probe(*window):
        probing.set()
        assert release.wait(10)
        return True

    def refine(topic, message, event_at, qualification, **kwargs):
        order.append(topic)
        if topic == "motion":
            return MotionDecisionOutcome(None, "", False)
        assert not qualification.get("early_scene_confirmation")
        store.record_scene_activity_decision(
            decision_id="fallback", sample_ids=qualification["scene_seed_sample_ids"],
            verdict="unsupported", activity_epoch=None, reason="clear", policy_version=1,
        )
        return MotionDecisionOutcome(None, "", False, scene_activity_decision_id="fallback")

    def observe(stage, started):
        if stage == "verification":
            verified.set()

    service.scene_evidence_ready = probe
    service._record_worker_stage = observe
    decision.refine.side_effect = refine
    stop = threading.Event()
    try:
        service.start(stop)
        assert probing.wait(3)
        now += 16
        service._queue_refinement(_RefinementJob(
            "motion", "", datetime.fromtimestamp(now, timezone.utc), {}, None, True, True, None, None,
        ))
        assert verified.wait(3)
    finally:
        stop.set()
        service.request_stop()
        release.set()
        assert service.wait_stopped(3)
    assert order == ["motion", "scene/confirmation"]
    with store._connect() as conn:
        assert tuple(conn.execute(
            "select state, attempts, lease_owner from scene_candidate_jobs"
        ).fetchone()) == ("complete", 1, "")


def test_idle_readiness_wakes_owner_and_reuses_a_single_helper(tmp_path, monkeypatch):
    from survng.app.motion_incidents import _confirmation_turn

    monkeypatch.setattr("survng.app.motion_incidents.SCENE_PROBE_INTERVAL_SECONDS", 0.1)
    store = EventStore(tmp_path)
    _queue_candidate(store, "gate", early=True)
    service, decision = _service(MotionDecisionOutcome(None, "", False), refinement_store=store)
    probes, owners = [], []

    def probe(*window):
        probes.append(threading.current_thread())
        return len(probes) == 2

    def refine(topic, message, event_at, qualification, **kwargs):
        assert qualification["early_scene_confirmation"]
        owners.append(threading.current_thread())
        store.record_scene_activity_decision(
            decision_id="early", sample_ids=qualification["scene_seed_sample_ids"],
            verdict="unsupported", activity_epoch=None, reason="clear", policy_version=1,
        )
        return MotionDecisionOutcome(None, "", False, scene_activity_decision_id="early")

    stop = threading.Event()
    service.scene_evidence_ready = probe
    decision.refine.side_effect = refine
    service._record_worker_stage = lambda stage, _: stop.set() if stage == "verification" else None
    try:
        with _confirmation_turn(lambda: False) as busy_camera:
            assert busy_camera()
            service.start(stop)
            worker = service._refinement_thread
            assert stop.wait(3)
    finally:
        stop.set()
        service.request_stop()
        assert service.wait_stopped(3)
    assert owners == [worker]
    assert len(probes) == 2 and probes[0] is probes[1] and probes[0] is not worker
    assert not probes[0].is_alive()


def test_ready_window_cannot_be_borrowed_by_a_different_candidate(tmp_path, monkeypatch):
    monkeypatch.setattr("survng.app.motion_incidents.SCENE_PROBE_INTERVAL_SECONDS", 0.2)
    store = EventStore(tmp_path)
    seed = _queue_candidate(store, "gate", early=True)
    service, decision = _service(MotionDecisionOutcome(None, "", False), refinement_store=store)
    checking, release, rechecked, stop = (threading.Event() for _ in range(4))

    def probe(captured, start, end):
        if start == seed["start_epoch"]:
            checking.set()
            return release.wait(5)
        rechecked.set()
        return False

    service.scene_evidence_ready = probe
    try:
        service.start(stop)
        assert checking.wait(3)
        # A different recording window moves to the head while the original
        # one is being probed. Only the original window has been observed.
        now = time.time()
        store.acquire_scene_sample(
            camera_id="gate", sample_id="earlier", captured_epoch=now - 50,
            source="live_discovery", status="complete", observations=[],
        )
        store.enqueue_scene_candidate(
            "gate", seed_sample_id="earlier", start_epoch=now - 55, end_epoch=now - 45,
            available_at_epoch=now + 7, deadline_epoch=now + 60,
        )
        release.set()
        assert rechecked.wait(3)
    finally:
        stop.set()
        service.request_stop()
        release.set()
        assert service.wait_stopped(3)
    decision.refine.assert_not_called()
    with store._connect() as conn:
        assert tuple(conn.execute("select count(*),sum(attempts) from scene_candidate_jobs").fetchone()) == (2, 0)


@pytest.mark.parametrize("transition", ["before_claim", "during_claim", "after_empty_claim", "during_retirement"])
@pytest.mark.parametrize("scheduled", [False, True], ids=["recording_ready", "scheduled_check"])
def test_ready_idle_probe_follows_worker_into_a_long_ordinary_job(tmp_path, monkeypatch, transition, scheduled):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr("survng.app.motion_incidents.SCENE_PROBE_INTERVAL_SECONDS", 0.1)
    store = EventStore(tmp_path)
    _queue_candidate(store, "gate", early=True)
    service, decision = _service(MotionDecisionOutcome(None, "", False), refinement_store=store)
    probing, ready, sleeping, resume = (threading.Event() for _ in range(4))
    retiring, ordinary, finish, verified, stop = (threading.Event() for _ in range(5))
    probed = []
    next_delay, claim, candidate = (
        service._recovery_wait_seconds, store.claim_detection_job, store.claim_scene_candidate,
    )

    def probe(*window):
        nonlocal now
        probed.append(window)
        probing.set()
        assert ready.wait(10)
        if scheduled:
            # The recording was unavailable. The next poll finds the
            # scheduled check due without any early readiness result.
            now += 16
            return False
        return True

    def idle(deadline):
        if not sleeping.is_set():
            sleeping.set()
            assert resume.wait(10)
        return next_delay(deadline)

    def queue_ordinary():
        service._queue_refinement(_RefinementJob(
            "motion", "", datetime.now(timezone.utc), {}, None, True, True, None, None,
        ))

    def take_job(*args, **kwargs):
        if transition == "during_claim" and sleeping.is_set() and not ready.is_set():
            ready.set()
            assert service._confirmation_exit.wait(3)
        job = claim(*args, **kwargs)
        if transition == "after_empty_claim" and ready.is_set() and job is None:
            # Admission can interrupt the idle claim before its hint is used.
            queue_ordinary()
        return job

    def check_candidate(*args, **kwargs):
        before = kwargs.get("before_claim")

        def decline():
            # A reservation was declined while idle. The worker gets busy
            # before the helper can hand back its ready window.
            assert not before()
            retiring.set()
            assert ordinary.wait(3)
            return False

        if transition == "during_retirement" and before and not retiring.is_set():
            kwargs["before_claim"] = decline
        return candidate(*args, **kwargs)

    def refine(topic, message, event_at, qualification, **kwargs):
        if topic == "motion":
            ordinary.set()
            assert finish.wait(10)
            return MotionDecisionOutcome(None, "", False)
        assert bool(qualification.get("early_scene_confirmation")) is not scheduled
        store.record_scene_activity_decision(
            decision_id="validated", sample_ids=qualification["scene_seed_sample_ids"],
            verdict="unsupported", activity_epoch=None, reason="clear", policy_version=1,
        )
        return MotionDecisionOutcome(None, "", False, scene_activity_decision_id="validated")

    def observe(stage, started):
        if stage == "verification":
            verified.set()
        if stage == "complete":
            stop.set()

    monkeypatch.setattr(store, "claim_detection_job", take_job)
    monkeypatch.setattr(store, "claim_scene_candidate", check_candidate)
    service._recovery_wait_seconds = idle
    service._record_worker_stage = observe
    service.scene_evidence_ready = probe
    decision.refine.side_effect = refine
    try:
        service.start(stop)
        assert probing.wait(3) and sleeping.wait(3)
        if transition != "after_empty_claim":
            queue_ordinary()
        if transition != "during_claim":
            ready.set()
            assert (retiring if transition == "during_retirement" else service._confirmation_exit).wait(3)
        resume.set()
        assert ordinary.wait(3) and verified.wait(3)
        finish.set()
        assert stop.wait(3)
    finally:
        ready.set()
        resume.set()
        finish.set()
        stop.set()
        service.request_stop()
        assert service.wait_stopped(3)
    assert len(probed) == 1
    with store._connect() as conn:
        assert tuple(conn.execute(
            "select state, attempts, lease_owner from scene_candidate_jobs"
        ).fetchone()) == ("complete", 1, "")
