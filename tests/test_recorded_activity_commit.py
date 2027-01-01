"""A recorded observation teaches stationary context only after evidence acceptance."""
import json
import sqlite3
import time
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from survng.app.event_store.scene_acquisition import SceneCandidateLeaseLost
from survng.app.events import EventStore
from survng.app.evidence_work import EvidenceWorkPreempted, cancellable_evidence_work
from survng.app.motion_pipeline import MotionDecisionHandler
from survng.app.object_activity import ObjectActivityAttributor
from survng.app.scene_context_memory import InMemorySceneContextMemory
from tests import test_recorded_object_detection as recorded
from tests.test_object_activity import observation
from tests.test_scene_zone_admission import policy, zone


def _handler(store, epoch, *, partial=False, revoked=False, moving=False):
    attributor = ObjectActivityAttributor(
        "enforce", memory=store.scene_context_memory("gate"), camera_id="gate",
    )
    backend = recorded.RecordedBatchPolicyTest().backend(rows=[{
        "path": "main.mp4", "start_epoch": epoch if partial else epoch - 5, "end_epoch": epoch + 10,
    }])
    backend.activity_attributor = attributor
    backend.recorder.recording_clocks_current = Mock(return_value=not revoked)

    def infer(*args, source, **kwargs):
        dx = round((source[2] - 5) * 12) if moving else 0
        item = recorded.detected("delivery_cart", .9, (24 + dx, 24, 62 + dx, 80))
        item.update(
            detection_frame_width=100, detection_frame_height=100, confidence_threshold=.7,
            confidence_eligible=True, temporal_candidate_eligible=True,
            zone_eligible=True, zones=["Yard"], spatial_zones=["Yard"], spatial_zone_eligible=True,
        )
        return [item]

    backend._detect_objects.side_effect = infer
    return MotionDecisionHandler(
        camera_id="gate", events=store, detection_provider=backend.detect,
        snapshot_writer=lambda *_: "", object_serializer=json.dumps, activity_attributor=attributor,
        establishment_zone_policy=lambda: policy(zone("Yard", "incident", 0, 1), confidence_threshold=.7),
    )


def _verify(handler, epoch, **claim):
    return handler.refine(
        "scene/confirmation", "", datetime.fromtimestamp(epoch, timezone.utc),
        {"scene_confirmation": True, "trigger_source": "scene_confirmation",
         "early_scene_confirmation": True, **claim},
        existing_event_id=None,
    )


def _notice(handler, epoch, **options):
    return handler.refine(
        "Motion", "", datetime.fromtimestamp(epoch, timezone.utc),
        {"trigger_source": "camera", "features": {"motion_regions": [[.15, .18, .82, .82]]}, **options},
        existing_event_id=None,
    )


@pytest.mark.parametrize("moving", [True, False])
def test_event_retry_learns_only_the_evidence_that_won_admission(tmp_path, moving, monkeypatch):
    now = round(time.time()) - 10
    store = EventStore(tmp_path, zone_alert_rules=lambda _: {"Yard": True})
    with monkeypatch.context() as fault:
        fault.setattr(store, "apply_scene_context_changes", Mock(side_effect=sqlite3.OperationalError("disk I/O error")))
        with pytest.raises(sqlite3.OperationalError):
            _notice(_handler(store, now, moving=moving), now, detection_intent_id="retry")
    # The event survived the failed memory flush. A replay can see a
    # different result, including after the detector or recording changes.
    reopened = EventStore(tmp_path, zone_alert_rules=lambda _: {"Yard": True})
    for _ in range(2):
        result = _notice(_handler(reopened, now, moving=not moving), now, detection_intent_id="retry")
        assert result.event_id == 1
        assert bool(reopened.load_scene_departures("gate")) is moving
        assert bool(reopened.load_scene_context("gate")) is not moving
    with reopened._connect() as conn:
        assert conn.execute("select count(*) from events").fetchone()[0] == 1
        assert conn.execute("select count(*) from scene_zone_alerts where notifications_enabled=1").fetchone()[0] == 1


def test_route_receipt_recovers_movement_at_the_original_time(tmp_path, monkeypatch):
    now = round(time.time()) - 10
    store = EventStore(tmp_path)
    for epoch in (now - 660, now - 350):
        _verify(_handler(store, epoch), epoch)
    watch = {"origin_camera_id": "source", "origin_event_id": 101}
    options = {
        "features": {"route_detection_watch": watch, "motion_regions": [[.15, .18, .82, .82]]},
        "detection_intent_id": "route:gate:source:101", "route_occurrence_id": "occ-a",
    }
    with monkeypatch.context() as fault:
        fault.setattr(store, "apply_scene_context_changes", Mock(side_effect=sqlite3.OperationalError("disk I/O error")))
        with pytest.raises(sqlite3.OperationalError):
            _notice(_handler(store, now - 120, moving=True), now - 120, **options)
    reopened = EventStore(tmp_path)
    replay = _handler(reopened, now)
    replay.detection_provider = Mock(side_effect=AssertionError("unexpected inference"))
    assert _notice(replay, now, **options).event_id == 1
    assert set(reopened.load_scene_departures("gate").values()) == {now - 120}
    later = _notice(_handler(reopened, now), now)
    assert later.detected_objects[0]["alert_eligible"] is True


@pytest.mark.parametrize("failure", ["partial", "revoked"])
def test_rejected_early_looks_cannot_suppress_a_later_valid_alert(tmp_path, failure):
    store = EventStore(tmp_path)
    now = round(time.time()) - 10
    for epoch in (now - 630, now - 315):
        outcome = _verify(_handler(store, epoch, **{failure: True}), epoch)
        assert outcome.event_id is None and outcome.retry_recording
    reopened = EventStore(tmp_path, zone_alert_rules=lambda _: {"Yard": True})
    outcome = _notice(_handler(reopened, now), now)
    assert outcome.detected_objects[0]["alert_eligible"] is True
    with reopened._connect() as db:
        assert db.execute("select count(*) from scene_zone_alerts where notifications_enabled=1").fetchone()[0] == 1
    assert len(reopened.load_scene_context("gate")[0]["sightings"]) == 1


def test_accepted_quiet_looks_still_teach_once_per_event(tmp_path):
    store = EventStore(tmp_path)
    now = round(time.time()) - 10
    for epoch in (now - 630, now - 630, now - 315):
        outcome = _verify(_handler(store, epoch), epoch)
        assert outcome.scene_activity_decision_id is not None
    reopened = EventStore(tmp_path)
    assert len(reopened.load_scene_context("gate")[0]["sightings"]) == 2
    outcome = _notice(_handler(reopened, now), now)
    assert outcome.detected_objects[0]["activity_role"] == "scene_context"
    assert outcome.detected_objects[0]["alert_eligible"] is False


def test_preemption_after_sampling_cannot_teach_context(tmp_path):
    store = EventStore(tmp_path)
    epoch = round(time.time()) - 10
    handler = _handler(store, epoch)
    detect = handler.detection_provider
    cancelled = False

    def preempt(*args):
        nonlocal cancelled
        result = detect(*args)
        cancelled = True
        return result

    handler.detection_provider = preempt
    with pytest.raises(EvidenceWorkPreempted), cancellable_evidence_work(lambda: cancelled):
        _verify(handler, epoch)
    assert store.load_scene_context("gate") == []
    assert store.scene_context_memory("gate").count() == 0


def test_expired_candidate_cannot_teach_even_when_there_is_no_incident(tmp_path):
    store = EventStore(tmp_path)
    epoch = round(time.time()) - 10
    store.acquire_scene_sample(
        camera_id="gate", sample_id="seed", captured_epoch=epoch, source="live_discovery",
        status="complete", observations=[],
    )
    store.enqueue_scene_candidate(
        "gate", seed_sample_id="seed", start_epoch=epoch - 1, end_epoch=epoch + 1, deadline_epoch=epoch + 300,
    )
    job = store.claim_scene_candidate("gate", lease_owner="first")
    with store._connect() as db:
        db.execute("update scene_candidate_jobs set lease_expires_at_epoch=0")
    assert store.claim_scene_candidate("gate", lease_owner="next") is not None
    with pytest.raises(SceneCandidateLeaseLost):
        _verify(
            _handler(store, epoch), epoch, scene_candidate_id=job["id"],
            scene_candidate_lease_owner="first", scene_candidate_lease_token=job["lease_token"],
        )
    assert store.load_scene_context("gate") == []


@pytest.mark.parametrize("failure", ["revoked", "event"])
def test_a_rejected_move_cannot_erase_an_accepted_subject(tmp_path, failure, monkeypatch):
    store = EventStore(tmp_path)
    now = round(time.time()) - 10
    _verify(_handler(store, now - 60), now - 60)
    before = store.load_scene_context("gate")
    assert len(before) == 1
    if failure == "revoked":
        _verify(_handler(store, now, revoked=True, moving=True), now)
    else:
        monkeypatch.setattr(store, "add_event", Mock(side_effect=RuntimeError("rejected")))
        with pytest.raises(RuntimeError, match="rejected"):
            _notice(_handler(store, now, moving=True), now)
    assert store.load_scene_context("gate") == before
    assert store.scene_context_memory("gate").count() == 1


def test_late_accepted_move_cannot_erase_a_subject_first_seen_later(tmp_path):
    store = EventStore(tmp_path)
    now = round(time.time()) - 10
    _verify(_handler(store, now), now)
    later = store.load_scene_context("gate")
    assert len(later) == 1
    moved = _notice(_handler(store, now - 60, moving=True), now - 60)
    assert moved.detected_objects[0]["activity_role"] == "active"
    assert store.load_scene_context("gate") == later


def test_reading_a_rejected_future_clock_cannot_prune_the_working_set(tmp_path):
    store = EventStore(tmp_path)
    now = round(time.time()) - 10
    _verify(_handler(store, now - 3 * 3600), now - 3 * 3600)
    before = store.load_scene_context("gate")
    assert len(before) == 1
    _verify(_handler(store, now, revoked=True), now)
    assert store.load_scene_context("gate") == before
    assert store.scene_context_memory("gate").count() == 1


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize(("order", "prior_sightings", "alert"), [
    (("moved", "old", "before"), 0, True),
    (("old", "later", "moved"), 1, True),
    (("old", "after", "later", "moved"), 2, False),
    (("old", "moved", "after", "later"), 2, False),
    (("moved", "later", "after"), 2, False),
])
def test_a_departure_separates_earlier_and_later_sightings(tmp_path, restart, order, prior_sightings, alert):
    now = round(time.time()) - 10
    offsets = {"old": -960, "before": -630, "moved": -340, "after": -325, "later": -150}
    store = EventStore(tmp_path)
    for action in order:
        at = now + offsets[action]
        moving = action == "moved"
        handler = _handler(store, at, moving=moving)
        (_notice if moving else _verify)(handler, at)
        if restart:
            store = EventStore(tmp_path)
    assert sum(len(row["sightings"]) for row in store.load_scene_context("gate")) == prior_sightings
    outcome = _notice(_handler(store, now), now)
    assert outcome.detected_objects[0]["alert_eligible"] is alert


def test_failed_save_reloads_the_last_committed_state_and_retries(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    now = round(time.time()) - 10
    memory = store.scene_context_memory("gate")
    with monkeypatch.context() as patch:
        patch.setattr(store, "save_scene_context", Mock(side_effect=sqlite3.OperationalError("disk I/O error")))
        with pytest.raises(sqlite3.OperationalError):
            _verify(_handler(store, now), now)
    assert memory.count() == 0
    assert store.load_scene_context("gate") == []
    _verify(_handler(store, now), now)
    assert memory.count() == 1
    assert len(store.load_scene_context("gate")) == 1


def _activity(memory):
    return ObjectActivityAttributor("enforce", memory=memory, camera_id="gate")


def test_admission_recovery_replays_a_committed_departure_without_another_detection(tmp_path, monkeypatch):
    from tests.test_motion_incidents import _service
    from tests.test_scene_establishment import acquire, confirmation_result, processor

    now = 1000.
    monkeypatch.setattr(time, "time", lambda: now)
    store = EventStore(tmp_path)
    seed = acquire(store, tmp_path)
    still = observation(label="delivery_cart", detection_frame_width=160, detection_frame_height=100,
                        box={"x1": 20, "y1": 20, "x2": 40, "y2": 70})
    activity = _activity(store.scene_context_memory("gate"))
    for epoch in (400, 640):
        activity.admit([still], {}, event_key=str(epoch), observed_at_epoch=epoch)
    result = confirmation_result("delivery_cart")
    for item in result.objects[-1]["observations"]:
        item.update(temporal_consensus=True, temporal_track_observations=3,
                    temporal_pretrigger_observations=1, temporal_posttrigger_observations=2,
                    temporal_center_displacement_ratio=.25, temporal_center_path_ratio=.25)
    now += 16
    service, _ = _service(seed, refinement_store=store)
    service.decision_processor = processor(store, result, tmp_path)
    service.decision_processor.activity_attributor = activity
    with monkeypatch.context() as fault:
        fault.setattr(store, "apply_scene_context_changes", Mock(side_effect=sqlite3.OperationalError("disk I/O error")))
        assert service._run_scene_candidate()
    assert store.load_scene_context("gate")
    assert not store.load_scene_departures("gate")

    now += 20
    reopened = EventStore(tmp_path)
    service, _ = _service(seed, refinement_store=reopened)
    service.decision_processor = processor(reopened, result, tmp_path)
    service.decision_processor.detection_provider = Mock(side_effect=AssertionError("unexpected inference"))
    activity = _activity(reopened.scene_context_memory("gate"))
    service.decision_processor.activity_attributor = activity
    assert service._run_scene_candidate()
    service.decision_processor.detection_provider.assert_not_called()
    with reopened._connect() as conn:
        assert conn.execute("select count(*) from scene_candidate_admissions").fetchone()[0] == 1
        assert conn.execute("select state from scene_candidate_jobs").fetchone()[0] == "complete"
    assert reopened.load_scene_departures("gate")
    assert activity.admit([still], {}, event_key="later", observed_at_epoch=1050)[0].admitted


def _move(attributor):
    attributor.admit(
        [observation(label="cart", temporal_center_displacement_ratio=.05, temporal_center_path_ratio=.08)],
        {}, event_key="moved", observed_at_epoch=2000,
    )


def test_upgrade_preserves_existing_subjects_and_departures_survive_a_restart(tmp_path):
    original = EventStore(tmp_path)
    _activity(original.scene_context_memory("gate")).admit(
        [observation(label="cart")], {}, event_key="parked", observed_at_epoch=1000,
    )
    with original._connect() as db:
        db.execute("drop table scene_context_departures")
    upgraded = EventStore(tmp_path)
    assert upgraded.load_scene_context("gate")[0]["sightings"] == ["parked"]
    _move(_activity(upgraded.scene_context_memory("gate")))
    restarted = EventStore(tmp_path)
    memory = restarted.scene_context_memory("gate")
    _activity(memory).admit([observation(label="cart")], {}, event_key="delayed", observed_at_epoch=1500)
    assert memory.count() == 0
    assert restarted.scene_context_status() == {}
    assert restarted.load_scene_departures("gate")
    memory.clear("gate")
    assert restarted.load_scene_departures("gate") == {}


def test_failed_departure_rolls_back_the_subject_deletion_and_retries(tmp_path):
    store = EventStore(tmp_path)
    memory = store.scene_context_memory("gate")
    activity = _activity(memory)
    activity.admit([observation(label="cart")], {}, event_key="parked", observed_at_epoch=1000)
    with store._connect() as db:
        db.execute("""create trigger refuse_departure before insert on scene_context_departures
                      begin select raise(abort, 'forced departure failure'); end""")
    with pytest.raises(sqlite3.IntegrityError, match="forced departure failure"):
        _move(activity)
    assert memory.count() == 1
    assert store.load_scene_context("gate")[0]["sightings"] == ["parked"]
    assert store.load_scene_departures("gate") == {}
    with store._connect() as db:
        db.execute("drop trigger refuse_departure")
    _move(activity)
    assert memory.count() == 0
    assert store.load_scene_context("gate") == []
    assert store.load_scene_departures("gate")


@pytest.mark.parametrize("durable", [False, True])
def test_departures_apply_only_to_the_same_label_and_location(tmp_path, durable):
    memory = EventStore(tmp_path).scene_context_memory("gate") if durable else InMemorySceneContextMemory()
    activity = _activity(memory)
    _move(activity)
    writes = memory.writes
    _move(activity)
    activity.admit(
        [observation(label="cart", box={"x1": 107, "y1": 100, "x2": 307, "y2": 300})],
        {}, event_key="delayed", observed_at_epoch=1900,
    )
    assert memory.writes == writes
    assert memory.count() == 0
    activity.admit(
        [observation(label="cart", box={"x1": 700, "y1": 100, "x2": 900, "y2": 300}),
         observation(label="other")],
        {}, event_key="elsewhere", observed_at_epoch=1900,
    )
    assert memory.count() == 2
    activity.admit([observation(label="cart")], {}, event_key="returned", observed_at_epoch=2001)
    assert memory.count() == 3


def test_departure_history_is_bounded_batched_and_expires(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    activity = _activity(store.scene_context_memory("gate"))
    _move(activity)
    batch = Mock(wraps=store.apply_scene_context_changes)
    monkeypatch.setattr(store, "apply_scene_context_changes", batch)
    capacity = activity.CONTEXT_MEMORY_MAX_ENTRIES
    movements = [
        observation(label=f"model_class_{i}", temporal_center_displacement_ratio=.05, temporal_center_path_ratio=.08)
        for i in range(capacity + 1)
    ]
    activity.learn_recorded(movements, event_key="burst", observed_at_epoch=2010)
    assert batch.call_count == 1
    assert len(store.load_scene_departures("gate")) == capacity
    activity.learn_recorded(reversed(movements), event_key="burst", observed_at_epoch=2010)
    assert batch.call_count == 1
    # The burst evicted the cart's departure. The remaining history
    # cannot establish that an earlier sighting is still valid.
    store = EventStore(tmp_path)
    activity = _activity(store.scene_context_memory("gate"))
    activity.admit([observation(label="cart")], {}, event_key="delayed", observed_at_epoch=1900)
    assert store.scene_context_status() == {}
    activity.admit([observation(label="cart")], {}, event_key="returned", observed_at_epoch=2011)
    assert store.scene_context_status() == {"gate": 1}
    when = 2011 + activity.stationary_policy.scene_memory_ttl_seconds
    activity.admit([observation(label="other")], {}, event_key="later", observed_at_epoch=when)
    assert store.load_scene_departures("gate") == {}


def test_a_live_look_commits_all_subjects_or_none(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    memory = store.scene_context_memory("gate")
    activity = _activity(memory)
    save = store.save_scene_context
    items = [observation(label="first"), observation(label="second")]

    def fail_second(camera_id, row, **kwargs):
        if row["label"] == "second":
            raise sqlite3.OperationalError("second subject failed")
        return save(camera_id, row, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(store, "save_scene_context", fail_second)
        with pytest.raises(sqlite3.OperationalError, match="second subject failed"):
            activity.admit(items, {}, event_key="together", observed_at_epoch=2000)
    assert memory.count() == 0
    assert store.load_scene_context("gate") == []
    activity.admit(items, {}, event_key="together", observed_at_epoch=2000)
    assert memory.count() == 2
    assert len(store.load_scene_context("gate")) == 2


@pytest.mark.parametrize("durable", [False, True])
def test_late_stills_cannot_bridge_a_gap_longer_than_the_context_ttl(tmp_path, durable):
    memory = EventStore(tmp_path).scene_context_memory("gate") if durable else InMemorySceneContextMemory()
    activity = _activity(memory)
    at = 1001 + activity.stationary_policy.scene_memory_ttl_seconds
    items = [observation(label="cart")]
    activity.admit(items, {}, event_key="new", observed_at_epoch=at)
    activity.admit(items, {}, event_key="old", observed_at_epoch=1000)
    result = activity.admit(items, {}, event_key="now", observed_at_epoch=at + 1)[0]
    assert result.attribution.evidence.scene_context_memory_sightings == 1
    assert result.admitted
