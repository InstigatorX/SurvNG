"""Worker priority and disable semantics with the durable detection and evidence queues."""
import queue
import time
from datetime import UTC, datetime

import pytest

from survng.app.events import EventStore
from survng.app.evidence_work import check_evidence_cancellation
from survng.app.motion_incidents import _RefinementJob
from survng.app.scene_verification import next_verification_at
from tests.test_event_evidence import add as provisional_event
from tests.test_motion_incidents import _service
from tests.test_scene_establishment import acquire, confirmation_result, processor


@pytest.mark.parametrize("decode_seconds", [4., 8., 18.])
def test_final_verification_reserves_time_for_a_full_read(decode_seconds):
    retry = next_verification_at(1000.)
    assert retry == 1015.
    deadline = retry + decode_seconds + 2
    assert next_verification_at(1000., deadline=deadline, decode_seconds=decode_seconds) is None
    assert next_verification_at(1000., deadline=deadline + .01, decode_seconds=decode_seconds) == retry


@pytest.mark.parametrize("delay", [0, 23])
def test_early_verification_only_yields_to_ready_work(tmp_path, monkeypatch, delay):
    now = 1000.0
    monkeypatch.setattr(time, "time", lambda: now)
    store = EventStore(tmp_path)
    service, decision = _service(acquire(store, tmp_path), refinement_store=store)
    service.scene_evidence_ready = lambda *_: True
    recorded = processor(store, confirmation_result(), tmp_path)

    def refine(*args, **kwargs):
        check_evidence_cancellation()
        job = _RefinementJob(
            "motion", "", datetime.fromtimestamp(now, UTC), {}, None, True, True, None, None,
            evidence_ready_epoch=now + delay,
        )
        service._queue_refinement(job)
        check_evidence_cancellation()
        return recorded.refine(*args, **kwargs)

    decision.refine.side_effect = refine
    now = 1007.0
    assert service._run_scene_candidate()
    with store._connect() as conn:
        row = conn.execute("select state,reason,available_at_epoch from scene_candidate_jobs").fetchone()
    if delay:
        assert row["state"] == "complete"
        assert len(store.list_scene_incidents()) == 1
        assert store.next_camera_work_delay_seconds("gate") == delay
    else:
        assert tuple(row) == ("pending", "verification_preempted", 1015)
        assert not store.list_scene_incidents()
    now += delay
    assert store.has_due_detection_job("gate")


def test_lost_confirmation_lease_stops_work_at_next_checkpoint(tmp_path, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr(time, "monotonic", lambda: now)
    store = EventStore(tmp_path)
    service, decision = _service(acquire(store, tmp_path), refinement_store=store)
    continued = []

    def stalled(*args, **kwargs):
        nonlocal now
        now += 61
        assert store.claim_scene_candidate("gate", lease_owner="replacement")
        check_evidence_cancellation()
        continued.append(True)

    decision.refine.side_effect = stalled
    now += 15
    assert service._run_scene_candidate()
    assert not continued
    with store._connect() as conn:
        row = conn.execute("select state,lease_owner from scene_candidate_jobs").fetchone()
    assert tuple(row) == ("running", "replacement")


def test_drain_waits_for_future_confirmation_without_an_ordinary_job(tmp_path, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(time, "time", lambda: now)
    store = EventStore(tmp_path)
    service, _ = _service(acquire(store, tmp_path), refinement_store=store)
    service.decision_processor = processor(store, confirmation_result(), tmp_path)

    def advance(*, timeout):
        nonlocal now
        now += timeout
        raise queue.Empty

    monkeypatch.setattr(service._refinement_queue, "get", advance)
    assert service.start_drain(now, seconds=30)
    try:
        service._refinement_thread.join(3)
        assert not service.running()
        with store._connect() as conn:
            assert tuple(conn.execute("select state,attempts from scene_candidate_jobs").fetchone()) == ("complete", 1)
        assert len(store.list_scene_incidents()) == 1
    finally:
        service.stop_drain(1)


def test_drain_deadline_settles_pending_evidence_and_preserves_leases(tmp_path, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(time, "time", lambda: now)
    store = EventStore(tmp_path)
    service, _ = _service(acquire(store, tmp_path), refinement_store=store)
    event = provisional_event(store)
    now += 16
    leased = store.claim_scene_candidate("gate", lease_owner="another-worker")
    cover = store.claim_cover_requirement("gate", lease_owner="another-worker")
    assert leased and cover
    store.acquire_scene_sample(
        camera_id="gate", sample_id="separate", captured_epoch=now - 60,
        source="live_discovery", status="complete", observations=[],
    )
    pending = store.enqueue_scene_candidate(
        "gate", seed_sample_id="separate", start_epoch=now - 70, end_epoch=now - 55,
        deadline_epoch=now + 300, available_at_epoch=now + 70,
    )
    other = provisional_event(store)
    assert service.start_drain(now, seconds=0)
    service._refinement_thread.join(3)
    assert not service.running()
    reopened = EventStore(tmp_path)
    with reopened._connect() as conn:
        state = conn.execute("select state,reason,decision_id from scene_candidate_jobs where id=?",
                             (pending["id"],)).fetchone()
        assert tuple(state[:2]) == ("incomplete", "camera_disabled")
        assert reopened.scene_activity_decision(state["decision_id"])["verdict"] == "incomplete"
        assert conn.execute("select lease_owner from scene_candidate_jobs where id=?",
                            (leased["id"],)).fetchone()[0] == "another-worker"
    assert reopened.cover_requirement(event["id"])["lease_owner"] == "another-worker"
    assert reopened.cover_requirement(other["id"])["state"] == "exhausted"
    assert any(row["event_id"] == other["id"] and row["kind"] == "cover_requirement_updated"
               for row in reopened.pending_evidence_updates())
