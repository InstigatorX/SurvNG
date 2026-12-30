from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from unittest.mock import Mock

import numpy as np
import pytest

from survng.app.events import EventStore
from survng.app.motion_incidents import MotionIncidentService
from survng.app.motion_pipeline.decision_handler import MotionDecisionHandler
from survng.app.motion_pipeline.object_detection import RecordedDetectionResult


def make_pipeline(tmp_path, *, objects=None):
    store = EventStore(tmp_path)
    event = store.add_event(
        camera_id="gate", kind="motion", snapshot_path="live.webp",
        created_at=datetime.fromtimestamp(1000, timezone.utc).isoformat(),
        objects_json=json.dumps([{
            "label": "person", "confidence": .8, "incident_eligible": True,
            "provisional_detection": True, "frame_source": "live_fast_path",
            "frame_captured_at_epoch": 1000., "detection_frame_width": 640,
            "detection_frame_height": 360,
            "box": {"x1": 100, "y1": 100, "x2": 140, "y2": 200},
        }, {"status": "face_evidence_pending"}]),
    )
    provider = Mock(return_value=RecordedDetectionResult(
        frame=np.zeros((1080, 1920, 3), dtype=np.uint8),
        objects=objects if objects is not None else [{
            "label": "person", "confidence": .9, "temporal_consensus": True,
            "box": {"x1": 300, "y1": 300, "x2": 500, "y2": 800},
        }], recording_path="main.mp4", frame_source="recorded_main",
        frame_captured_at_epoch=1002., frame_timestamp_exact=True, timings_ms={},
    ))
    publish = Mock()
    handler = MotionDecisionHandler(
        camera_id="gate", events=store, detection_provider=provider,
        snapshot_writer=lambda *_: "main.webp", object_serializer=json.dumps,
        refinement_cover_promoter=store.promote_refinement_cover, event_callback=publish,
    )
    service = MotionIncidentService(
        camera_id="gate", decision_processor=handler, refinement_store=store,
    )
    return store, event, service, provider, publish


def due(store):
    with store._connect() as conn:
        conn.execute("update event_cover_requirements set available_at_epoch=0")


def test_cover_recovery_survives_restart_without_security_job(tmp_path):
    store, event, service, provider, publish = make_pipeline(tmp_path)
    service.refinement_store = EventStore(tmp_path)
    due(store)
    assert service._run_cover_requirement()
    assert store.cover_requirement(event["id"])["state"] == "satisfied"
    updated = store.get(event["id"])
    assert updated["snapshot_path"] == "main.webp"
    assert updated["evidence_revision"] == 2
    assert len(store.recent()) == 1
    assert all(call.args[0] != "object" for call in publish.call_args_list)
    assert provider.call_args.args[1]["evidence_sampling"]["minimum_last_offset_seconds"] == 4
    assert store.evidence_attempts(event["id"])


def test_cover_recovery_exhausts_with_reason_and_preserves_original(tmp_path):
    store, event, service, provider, publish = make_pipeline(tmp_path, objects=[])
    for _ in range(3):
        due(store)
        assert service._run_cover_requirement()
    requirement = store.cover_requirement(event["id"])
    assert requirement["state"] == "exhausted"
    assert requirement["reason"]
    assert requirement["attempts"] == 3
    assert store.get(event["id"])["snapshot_path"] == "live.webp"
    assert not service._run_cover_requirement()
    assert len(store.evidence_attempts(event["id"])) == 3


def test_delayed_refinement_cannot_overwrite_concurrent_cover(tmp_path):
    from survng.app.event_store.store import EventSnapshotChangedError
    store, event, service, provider, publish = make_pipeline(tmp_path)
    original_result = provider.return_value

    def race(*args):
        # The concurrent cover shows a detection; a frame showing none would not replace the picture.
        store.refine_event_evidence(event["id"], snapshot_path="newer.webp", recording_path="main.mp4",
                                    objects_json='[{"label":"person","confidence":0.9,'
                                                 '"box":{"x1":10,"y1":10,"x2":40,"y2":80}}]')
        return original_result

    provider.side_effect = race
    with pytest.raises(EventSnapshotChangedError):
        service.decision_processor.refine(
            "motion", "", datetime.fromtimestamp(1000, timezone.utc), {},
            existing_event_id=event["id"], require_motion_correlation=False,
        )
    assert store.get(event["id"])["snapshot_path"] == "newer.webp"
    publish.assert_not_called()


def test_duplicate_cover_refresh_does_not_publish_another_notification():
    from survng.app.incident_lifecycle import IncidentLifecycle
    from tests.test_incident_lifecycle import Scenes, scene
    published = Mock()
    store = Scenes(scene())
    lifecycle = IncidentLifecycle(store, published)
    lifecycle.start()
    try:
        lifecycle.track_incident({"id": 80913}, "Gate", allow_new=False)
        lifecycle.track_incident({"id": 80913}, "Gate", allow_new=False)
        assert published.call_count == 1
        updated = scene(2)
        store.pending.append(dict(incident_id="scene-1", revision=2, payload=updated))
        lifecycle.track_incident({"id": 80913}, "Gate", allow_new=False)
        lifecycle.run_once()
        assert published.call_count == 2
    finally:
        lifecycle.close()


def test_projection_shutdown_failure_keeps_shared_dependencies_alive():
    from tests.test_manager_lifecycle import manager_with_mocks
    from survng.app.manager import ManagerShutdownIncompleteError
    manager = manager_with_mocks()
    manager.evidence_projection.stop.side_effect = RuntimeError("worker still active")
    with pytest.raises(ManagerShutdownIncompleteError):
        manager.stop_all()
    assert not manager._closed
    manager.inference.close.assert_not_called()
    manager.state_events.close.assert_not_called()


def test_security_admission_preempts_recovery_without_spending_attempt(tmp_path):
    import threading
    from survng.app.evidence_work import check_evidence_cancellation
    from survng.app.motion_incidents import _RefinementJob

    store, event, service, provider, publish = make_pipeline(tmp_path)
    due(store)
    deadline = store.cover_requirement(event['id'])['deadline_epoch']
    entered = threading.Event()
    errors = []

    def waiting_for_media(*args):
        entered.set()
        for _ in range(200):
            check_evidence_cancellation()
            threading.Event().wait(.01)
        pytest.fail('cover work did not yield to security admission')

    provider.side_effect = waiting_for_media
    def recover():
        try:
            service._run_cover_requirement()
        except BaseException as error:
            errors.append(error)
    worker = threading.Thread(target=recover)
    worker.start()
    assert entered.wait(2)
    probe = _RefinementJob('motion', '', datetime.now(timezone.utc), {}, None,
                           True, True, None, None)
    service._queue_refinement(probe)
    worker.join(2)
    assert not worker.is_alive() and not errors
    requirement = store.cover_requirement(event['id'])
    assert requirement['state'] == 'pending'
    assert requirement['attempts'] == 0 and requirement['lease_owner'] == ''
    assert requirement['deadline_epoch'] == deadline
    assert store.get(event['id'])['snapshot_path'] == 'live.webp'
    publish.assert_not_called()
    claimed = store.claim_detection_job('gate', lease_owner='security')
    assert claimed['id'] == probe.job_id('gate')
    # A later retry is a new cancellation scope and can still complete.
    service._security_work_pending.clear()
    provider.side_effect = None
    due(store)
    assert service._run_cover_requirement()
    assert store.cover_requirement(event['id'])['state'] == 'satisfied'


def test_due_durable_security_work_preempts_without_an_in_memory_wakeup(tmp_path):
    import time
    from survng.app.evidence_work import check_evidence_cancellation
    store, event, service, provider, *_ = make_pipeline(tmp_path)
    due(store)
    def media_wait(*args):
        store.enqueue_detection_job(job_id='retry', camera_id='gate', dedupe_key='retry',
                                    payload={'existing_event_id': None})
        end = time.monotonic() + 2
        while time.monotonic() < end:
            check_evidence_cancellation()
            time.sleep(.01)
        pytest.fail('durable security work was not noticed')
    provider.side_effect = media_wait
    assert service._run_cover_requirement()
    assert store.cover_requirement(event['id'])['attempts'] == 0
    assert store.claim_detection_job('gate', lease_owner='security')['id'] == 'retry'


def test_completed_job_duplicate_does_not_preempt_cover_recovery(tmp_path):
    from survng.app.motion_incidents import _RefinementJob
    store, event, service, provider, *_ = make_pipeline(tmp_path)
    job = _RefinementJob('motion', '', datetime.now(timezone.utc), {}, event['id'],
                         True, True, None, None)
    assert service._queue_refinement(job) == 'queued'
    claimed = store.claim_detection_job('gate', lease_owner='security')
    assert store.complete_detection_job(claimed['id'], event['id'], lease_owner='security')
    service._security_work_pending.clear()
    result = provider.return_value
    def duplicate(*args):
        assert service._queue_refinement(job) == 'coalesced'
        assert not store.has_due_detection_job('gate')
        return result
    provider.side_effect = duplicate
    due(store)
    assert service._run_cover_requirement()
    assert store.cover_requirement(event['id'])['state'] == 'satisfied'
    assert not service._security_work_pending.is_set()


def test_transient_cover_write_failure_retries_without_readmitting_incident(tmp_path):
    store, event, service, provider, publish = make_pipeline(tmp_path)
    promoter = service.decision_processor.refinement_cover_promoter
    service.decision_processor.refinement_cover_promoter = Mock(side_effect=OSError("storage busy"))
    due(store)
    assert service._run_cover_requirement()
    requirement = store.cover_requirement(event["id"])
    assert requirement["state"] == "pending" and requirement["attempts"] == 1
    assert requirement["reason"] == "refinement_cover_promotion_failed"
    assert store.get(event["id"])["snapshot_path"] == "live.webp"
    service.decision_processor.refinement_cover_promoter = promoter
    due(store)
    assert service._run_cover_requirement()
    assert store.cover_requirement(event["id"])["state"] == "satisfied"
    assert len(store.recent()) == 1
    assert all(call.args[0] == "incident_update" for call in publish.call_args_list)


def test_cover_recovery_does_not_extend_security_inference_freshness(tmp_path):
    from survng.app.event_store.jobs import DETECTION_EVENT_JOB_MAXIMUM_AGE_SECONDS
    assert DETECTION_EVENT_JOB_MAXIMUM_AGE_SECONDS == 60.0
    store, event, *_ = make_pipeline(tmp_path)
    requirement = store.cover_requirement(event["id"])
    assert requirement["deadline_epoch"] - requirement["created_at"] == 300.0


def outlasting(store, monkeypatch, *, table, checks):
    """A provider whose work crosses its claim, with ``checks`` cancellation checks on the way."""
    from survng.app.evidence_work import check_evidence_cancellation

    monkeypatch.setattr("survng.app.motion_incidents.LEASE_RENEWAL_SECONDS", 0.0)

    def work(result):
        with store._connect() as conn:
            conn.execute(f"update {table} set lease_expires_at_epoch=1")
        for _ in range(checks):
            check_evidence_cancellation()
        return result

    return work


def test_cover_work_longer_than_its_claim_is_kept(tmp_path, monkeypatch):
    store, event, service, provider, _ = make_pipeline(tmp_path)
    work, found = outlasting(store, monkeypatch, table="event_cover_requirements", checks=1), provider.return_value
    provider.side_effect = lambda *_: work(found)
    due(store)
    assert service._run_cover_requirement()
    assert store.cover_requirement(event["id"])["state"] == "satisfied"
    assert store.get(event["id"])["snapshot_path"] == "main.webp"


def test_superseded_cover_is_reported_without_an_error(tmp_path, caplog):
    store, event, service, provider, _ = make_pipeline(tmp_path)
    found = provider.return_value

    def settled_meanwhile(*_):
        store.settle_cover_requirement(event["id"], state="exhausted", reason="deadline_expired")
        return found

    provider.side_effect = settled_meanwhile
    due(store)
    with caplog.at_level("INFO"):
        assert service._run_cover_requirement()
    assert store.get(event["id"])["snapshot_path"] == "live.webp"
    assert "refinement cover for gate event" in caplog.text
    assert not [record for record in caplog.records if record.levelname == "ERROR"]


@pytest.mark.parametrize("renew", [False, True])
def test_stopped_cover_worker_does_not_delay_expiration_past_deadline(tmp_path, monkeypatch, renew):
    store, event, *_ = make_pipeline(tmp_path)
    due(store)
    deadline = store.cover_requirement(event["id"])["deadline_epoch"]
    now = deadline - (61 if renew else 46)
    monkeypatch.setattr(time, "time", lambda: now)
    assert store.claim_cover_requirement("gate", lease_owner="worker")
    if renew:
        now += 15
        assert store.renew_cover_requirement(event["id"], lease_owner="worker")
    now = deadline
    assert store.expire_cover_requirements() == 1
    assert store.cover_requirement(event["id"])["reason"] == "deadline_expired"


def test_renewal_never_takes_back_a_claim_or_passes_the_deadline(tmp_path):
    store, event, _, _, _ = make_pipeline(tmp_path)
    due(store)
    assert store.claim_cover_requirement("gate", lease_owner="new")
    assert not store.renew_cover_requirement(event["id"], lease_owner="old")
    assert store.renew_cover_requirement(event["id"], lease_owner="new")

    store.acquire_scene_sample(sample_id="seed", camera_id="gate", captured_epoch=1000, source="live_discovery",
                               status="complete", observations=[])
    now = time.time()
    store.enqueue_scene_candidate("gate", seed_sample_id="seed", start_epoch=990, end_epoch=1005,
                                  deadline_epoch=now + 30)
    first = store.claim_scene_candidate("gate", lease_owner="worker", lease_seconds=1)
    claim = {"lease_owner": "worker", "lease_token": first["lease_token"]}
    assert store.renew_scene_candidate(first["id"], **claim)
    with store._connect() as conn:
        assert conn.execute("select lease_expires_at_epoch from scene_candidate_jobs").fetchone()[0] == now + 30
        conn.execute("update scene_candidate_jobs set lease_expires_at_epoch=1")
    assert store.claim_scene_candidate("gate", lease_owner="worker")["lease_token"] > first["lease_token"]
    assert not store.renew_scene_candidate(first["id"], **claim)
