"""Confidence counts, missing frames and scheduling for recorded confirmations."""
from collections import Counter
from copy import deepcopy

import pytest

from survng.app.events import EventStore
from survng.app.motion_pipeline.decision_handler import MotionDecisionOutcome
from survng.app.motion_pipeline.scene_evidence import scene_batches
from tests import test_recorded_object_detection as recorded
from tests.test_motion_incidents import _service
from tests.test_recorded_object_detection import detected
from tests.test_scene_establishment import acquire


@pytest.mark.parametrize("shift", [3, 4, 10])
@pytest.mark.parametrize("unrelated", [False, True])
def test_overlapping_subjects_keep_independent_confirmation_counts(shift, unrelated):
    # The smaller subject is weak where it overlaps a larger one, then
    # moves away. Its own strong sighting cannot complete the larger track.
    label = "delivery_cart"
    backend = recorded.RecordedBatchPolicyTest().backend(stages=[[0, .5, 1]])
    backend.detector.config.event_class_confirmation_frames = {label: 3}
    large = detected(label, .85, (20, 20, 80, 80))
    small = detected(label, .4, (20, 20, 50, 80))
    small.update(confidence_eligible=False, incident_eligible=False, temporal_candidate_eligible=True,
                 confidence_threshold=.7, temporal_candidate_threshold=.25)
    moved = detected(label, .85, (20 - shift, 20, 50 - shift, 80))
    frames = [[large], [large, small], [moved]]
    if unrelated:
        frames[0].append(detected("crate", .8, (2, 2, 12, 12)))

    def infer(*args, source, **kwargs):
        return deepcopy(frames[round((source[2] - 5) * 2)])

    backend._detect_objects.side_effect = infer
    result = backend.detect(recorded.RecordedBatchPolicyTest.event)
    counts = Counter(obj["scene_track_key"] for obj in scene_batches(result.objects)
                     if obj["label"] == label and obj["incident_eligible"])
    assert sorted(counts.values()) == [1, 2]
    assert not any(obj["incident_eligible"] for obj in result.objects if obj.get("label") == label)


def test_missing_slots_keep_their_own_reason_during_inference_failure():
    event = recorded.RecordedBatchPolicyTest.event
    epoch = event.timestamp()
    backend = recorded.RecordedBatchPolicyTest().backend(
        rows=[{"path": "part.mp4", "start_epoch": epoch, "end_epoch": epoch + 10}])

    def infer(*args, source, **kwargs):
        return [{"status": "detector_unavailable"}] if source[2] == 0 else []

    backend._detect_objects.side_effect = infer
    result = backend.detect(event, {"scene_confirmation": True})
    assert result.sampling_failure == "inference_error"
    samples = next(o["samples"] for o in result.objects if o.get("status") == "scene_observations")
    failures = {s["captured_epoch"] - epoch: s["metadata"] for s in samples if s["status"] == "failed"}
    assert {t: m["reason"] for t, m in failures.items()} == {
        -1: "recorded_frame_unavailable", -.5: "recorded_frame_unavailable", 0: "inference_error",
    }
    assert all(m["sampling_failure"] == "inference_error" for m in failures.values())


def test_gap_retry_preserves_planned_time_after_processing_delay(tmp_path, monkeypatch):
    now = 1000.
    monkeypatch.setattr("time.time", lambda: now)
    store = EventStore(tmp_path)
    service, decision = _service(acquire(store, tmp_path), refinement_store=store)
    now += 15
    job = store.claim_scene_candidate("gate", lease_owner="first")
    assert store.defer_scene_candidate(job["id"], lease_owner="first", lease_token=job["lease_token"],
                                       reason="recording_coverage_gap", retry_delay_seconds=0)
    due = now + 15

    def refine(*args, **kwargs):
        nonlocal now
        now += 4
        return MotionDecisionOutcome(None, "", None, refinement_resume_at=due)

    decision.refine.side_effect = refine
    assert service._run_scene_candidate()
    with store._connect() as conn:
        assert conn.execute("select available_at_epoch from scene_candidate_jobs").fetchone()[0] == due
