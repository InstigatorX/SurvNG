from __future__ import annotations

import json
import queue
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from survng.app.ema_v2 import CameraNotice
from survng.app.events import EventStore
from survng.app.motion import MotionQualificationResult
from survng.app.motion_decisions import MotionDecisionOrchestrator
from survng.app.motion_events import (
    MotionEventCoordinator,
    MotionTrigger,
    MotionTriggerBatch,
    RetryDisposition,
)


def _trigger(index: int = 1, *, topic: str = "manual/test") -> MotionTrigger:
    return MotionTrigger(
        topic=topic,
        message=str(index),
        event_at=datetime.now(timezone.utc),
        received_at=float(index),
    )


def test_durable_trigger_preserves_generation_qualified_evidence_token() -> None:
    trigger = MotionTrigger(
        topic="adaptive/motion",
        message="qualified EMA evidence",
        event_at=datetime.now(timezone.utc),
        received_at=100.25,
        lifecycle_generation=4,
        evidence_frame_at_epoch=100.125,
        evidence_frame_sequence=27,
        evidence_capture_generation=9,
    )

    recovered = MotionTrigger.from_durable_payload(
        trigger.durable_payload(),
        "motion-trigger:test",
    )

    assert recovered.evidence_frame_at_epoch == 100.125
    assert recovered.evidence_frame_sequence == 27
    assert recovered.evidence_capture_generation == 9
    assert recovered.lifecycle_generation == 4


def test_full_queue_evicts_oldest_trigger_and_reports_drop() -> None:
    coordinator = MotionEventCoordinator(queue_size=2, retry_limit=2)
    stats: list[str] = []
    assert coordinator.enqueue(_trigger(1), on_trigger=stats.append, on_drop=stats.append)
    assert coordinator.enqueue(_trigger(2), on_trigger=stats.append, on_drop=stats.append)
    assert coordinator.enqueue(_trigger(3), on_trigger=stats.append, on_drop=stats.append)

    assert coordinator.queue.get_nowait().message == "2"
    assert coordinator.queue.get_nowait().message == "3"
    assert stats == ["triggers", "triggers", "triggers", "dropped_triggers"]
    runtime = coordinator.runtime_status()
    assert runtime["enqueued"] == 3
    assert runtime["evicted"] == 1
    assert runtime["rejected"] == 0
    assert runtime["queue_high_water"] == 2


def test_full_queue_race_does_not_report_an_eviction_that_never_happened() -> None:
    coordinator = MotionEventCoordinator(queue_size=1, retry_limit=2)
    drops: list[str] = []
    coordinator.queue.put_nowait(_trigger(1))
    original_get = coordinator.queue.get_nowait

    def drained_before_eviction() -> MotionTrigger:
        original_get()
        raise queue.Empty

    coordinator.queue.get_nowait = Mock(side_effect=drained_before_eviction)

    assert coordinator.enqueue(_trigger(2), on_drop=drops.append)
    assert coordinator.queue.queue[0].received_at == 2.0
    assert drops == []


def test_successful_enqueue_records_minimum_sampled_high_water() -> None:
    coordinator = MotionEventCoordinator(queue_size=2, retry_limit=2)
    coordinator.queue.qsize = Mock(return_value=0)

    assert coordinator.enqueue(_trigger())

    assert coordinator.runtime_status()["queue_high_water"] == 1


def test_durable_trigger_overflow_survives_coordinator_restart() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        store = EventStore(Path(tmpdir))
        first = MotionEventCoordinator(
            queue_size=1,
            retry_limit=2,
            camera_id="gate",
            durable_store=store,
        )
        assert first.enqueue(_trigger(1), evict_oldest=False)
        assert first.enqueue(_trigger(2), evict_oldest=False)
        assert first.runtime_status()["durable_delivery"] == {"queued": 2}

        restored_store = EventStore(Path(tmpdir))
        restored = MotionEventCoordinator(
            queue_size=1,
            retry_limit=2,
            camera_id="gate",
            durable_store=restored_store,
        )
        recovered = restored.next_trigger(timeout=0.2)
        assert recovered is not None
        assert recovered.message == "1"
        restored.complete_deliveries(MotionTriggerBatch((recovered,)))
        second = restored.next_trigger(timeout=0.2)
        assert second is not None
        assert second.message == "2"


def test_route_trigger_replay_with_capture_drift_is_idempotent() -> None:
    """Repeated route replays must not raise or create a second durable job."""
    with tempfile.TemporaryDirectory() as tmpdir:
        store = EventStore(Path(tmpdir))
        coordinator = MotionEventCoordinator(
            queue_size=4,
            retry_limit=2,
            camera_id="gate",
            durable_store=store,
        )
        route_id = "route:gate:lower-garage:53952"
        first = MotionTrigger(
            topic="adaptive/visual_backup",
            message="route watch replay",
            event_at=datetime(2026, 8, 22, 18, 10, 1, tzinfo=timezone.utc),
            received_at=100.0,
            episode_id=route_id,
            detection_intent_id=route_id,
            lifecycle_generation=4,
        )
        replay = MotionTrigger(
            topic="adaptive/visual_backup",
            message="route watch replay",
            event_at=datetime(2026, 8, 22, 18, 10, 7, tzinfo=timezone.utc),
            received_at=106.0,
            episode_id=route_id,
            detection_intent_id=route_id,
            lifecycle_generation=5,
        )
        assert coordinator.enqueue(first, evict_oldest=False)
        # Same route identity with drifted capture/lifecycle metadata.
        assert coordinator.enqueue(replay, evict_oldest=False)
        assert store.motion_trigger_status("gate") == {"queued": 1}
        with pytest.raises(RuntimeError, match="different occurrence"):
            store.enqueue_motion_trigger(
                job_id=route_id,
                camera_id="porch",
                payload=first.durable_payload(),
            )


def test_duplicate_durable_trigger_does_not_queue_a_second_wake() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        store = EventStore(Path(tmpdir))
        coordinator = MotionEventCoordinator(
            queue_size=4,
            retry_limit=2,
            camera_id="gate",
            durable_store=store,
        )
        route_id = "route:gate:back-left:58395"
        first = MotionTrigger(
            topic="adaptive/visual_backup",
            message="route watch",
            event_at=datetime(2026, 8, 28, 13, 26, 50, tzinfo=timezone.utc),
            received_at=100.0,
            detection_intent_id=route_id,
        )
        replay = MotionTrigger(
            topic="adaptive/visual_backup",
            message="route watch",
            event_at=datetime(2026, 8, 28, 13, 27, 4, tzinfo=timezone.utc),
            received_at=114.0,
            detection_intent_id=route_id,
        )

        assert coordinator.enqueue(first, evict_oldest=False)
        assert coordinator.enqueue(replay, evict_oldest=False)
        assert coordinator.queue.qsize() == 1
        recovered = coordinator.next_trigger(timeout=0.1)
        assert recovered is not None
        assert recovered.delivery_job_id == first.delivery_job_id
        assert recovered.event_at == first.event_at
        with pytest.raises(queue.Empty):
            coordinator.next_trigger(timeout=0.02)


def test_full_durable_wake_queue_preserves_fifo_delivery() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        store = EventStore(Path(tmpdir))
        coordinator = MotionEventCoordinator(
            queue_size=1,
            retry_limit=2,
            camera_id="gate",
            durable_store=store,
        )
        drops: list[str] = []
        assert coordinator.enqueue(_trigger(1), on_drop=drops.append)
        assert coordinator.enqueue(_trigger(2), on_drop=drops.append)

        status = coordinator.runtime_status()
        assert drops == []
        assert status["evicted"] == 0
        assert status["durable_wake_evictions"] == 0
        assert status["durable_deferred"] == 1
        assert status["durable_delivery"] == {"queued": 2}
        first = coordinator.next_trigger(timeout=0.1)
        assert first is not None
        assert first.message == "1"
        assert coordinator.enqueue(_trigger(3), on_drop=drops.append)
        coordinator.complete_deliveries(MotionTriggerBatch((first,)))
        second = coordinator.next_trigger(timeout=0.1)
        assert second is not None
        assert second.message == "2"
        coordinator.complete_deliveries(MotionTriggerBatch((second,)))
        third = coordinator.next_trigger(timeout=0.1)
        assert third is not None
        assert third.message == "3"


def test_durable_retry_budget_is_persisted_and_terminal_status_is_truthful() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        store = EventStore(Path(tmpdir))
        coordinator = MotionEventCoordinator(
            queue_size=1,
            retry_limit=2,
            camera_id="gate",
            durable_store=store,
        )
        reserved = coordinator.episode_controller.observe_camera(
            CameraNotice("gate", 100.0, 100.0, "onvif/motion"),
            generation=0,
        )
        assert reserved.intent is not None
        intent_id = reserved.intent.intent_id
        coordinator.episode_controller.acknowledge_admission(
            intent_id,
            admitted=True,
            occurred_monotonic=100.1,
        )
        coordinator.episode_controller.mark_running(
            intent_id,
            occurred_monotonic=100.2,
        )
        trigger = _trigger(1)
        trigger.detection_intent_id = intent_id
        assert coordinator.enqueue(trigger)
        terminal: list[MotionTriggerBatch] = []

        def fail_terminal(batch: MotionTriggerBatch) -> None:
            terminal.append(batch)
            coordinator.episode_controller.fail(
                batch[0].detection_intent_id,
                occurred_monotonic=101.0,
            )

        for attempt in range(1, 4):
            claimed = coordinator.next_trigger(timeout=0.1)
            assert claimed is not None
            batch = MotionTriggerBatch((claimed,))
            disposition = coordinator.schedule_retry(
                batch,
                stop_event=threading.Event(),
                on_terminal=fail_terminal,
                error="detector unavailable",
            )
            if attempt < 3:
                assert disposition is RetryDisposition.SCHEDULED
                assert coordinator.episode_snapshot()["request_status"] == "running"
                assert store.motion_trigger_status("gate") == {"queued": 1}
                with store._connect_jobs() as connection:
                    connection.execute(
                        "update motion_trigger_jobs set available_at = 0 where id = ?",
                        (trigger.delivery_job_id,),
                    )
            else:
                assert disposition is RetryDisposition.DROPPED

        assert len(terminal) == 1
        assert coordinator.retry_queue_depth() == 0
        assert coordinator.episode_snapshot()["request_status"] == "failed"
        assert store.motion_trigger_status("gate") == {"failed": 1}


def test_stale_durable_failure_does_not_mark_another_owners_job_terminal() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        store = EventStore(Path(tmpdir))
        first = MotionEventCoordinator(
            queue_size=1,
            retry_limit=2,
            camera_id="gate",
            durable_store=store,
        )
        second = MotionEventCoordinator(
            queue_size=1,
            retry_limit=2,
            camera_id="gate",
            durable_store=store,
        )
        assert first.enqueue(_trigger(1))
        stale_claim = first.next_trigger(timeout=0.1)
        assert stale_claim is not None
        with store._connect_jobs() as connection:
            connection.execute(
                "update motion_trigger_jobs set lease_expires_at = 0 where id = ?",
                (stale_claim.delivery_job_id,),
            )
        current_claim = second.next_trigger(timeout=0.1)
        assert current_claim is not None
        terminal: list[MotionTriggerBatch] = []

        disposition = first.schedule_retry(
            MotionTriggerBatch((stale_claim,)),
            stop_event=threading.Event(),
            on_terminal=terminal.append,
            error="stale worker failed",
        )

        assert disposition is RetryDisposition.SCHEDULED
        assert terminal == []
        assert first.runtime_status()["retries_dropped"] == 0
        assert store.motion_trigger_status("gate") == {"running": 1}


def test_durable_wake_claims_oldest_instead_of_its_exact_job_id() -> None:
    store = Mock()
    recovered = _trigger(9999).durable_payload()

    def claim(_camera_id, job_id=None, **_kwargs):
        if job_id is not None:
            return None
        return {"id": "recovered", "payload": recovered}

    store.claim_motion_trigger.side_effect = claim
    store.motion_trigger_status.return_value = {}
    coordinator = MotionEventCoordinator(
        queue_size=1,
        retry_limit=1,
        camera_id="gate",
        durable_store=store,
    )
    trigger = _trigger(1)
    trigger.delivery_job_id = "newer-wake"
    coordinator.queue.put_nowait(trigger)

    result = coordinator.next_trigger(timeout=1.0)

    assert result is not None
    assert result.delivery_job_id == "recovered"
    assert coordinator.queue.empty()
    assert store.claim_motion_trigger.call_args.args == ("gate",)


def test_coalesce_preserves_batch_order_and_stop_sentinel() -> None:
    coordinator = MotionEventCoordinator(queue_size=4, retry_limit=2)
    coordinator.queue.put_nowait(_trigger(2))
    coordinator.queue.put_nowait(None)

    assert coordinator.coalesce(
        _trigger(1),
        quiet_seconds=0.1,
        stop_event=threading.Event(),
    ) is None


@pytest.mark.parametrize("count", [1, 3])
def test_stop_during_coalescing_returns_every_claim_to_the_next_worker(
    tmp_path: Path, count: int,
) -> None:
    store = EventStore(tmp_path)
    events = MotionEventCoordinator(
        queue_size=4, retry_limit=2, camera_id="gate", durable_store=store,
    )
    for index in range(count):
        assert events.enqueue(_trigger(index, topic="Motion"))
    first = events.next_trigger(timeout=0.2)
    assert first is not None
    # Deliver the sentinel after all the queued wakes. This exercises the
    # shutdown path where get() was already waiting when stop was requested.
    events.signal_stop()
    assert events.coalesce(first, quiet_seconds=0.5, stop_event=threading.Event()) is None
    events.reset()
    assert store.motion_trigger_status("gate") == {"queued": count}

    replacement = MotionEventCoordinator(
        queue_size=4, retry_limit=2, camera_id="gate", durable_store=store,
    )
    for index in range(count):
        reclaimed = replacement.next_trigger(timeout=0.3)
        assert reclaimed is not None and reclaimed.message == str(index)
        replacement.complete_deliveries(MotionTriggerBatch((reclaimed,)))
    assert store.motion_trigger_status("gate") == {}


@pytest.mark.parametrize("durable", [False, True])
@pytest.mark.parametrize("route_first", [False, True])
def test_coalesce_closes_at_first_route_and_preserves_remaining_fifo(
    tmp_path: Path, durable: bool, route_first: bool,
) -> None:
    store = EventStore(tmp_path) if durable else None
    events = MotionEventCoordinator(
        queue_size=8, retry_limit=2, camera_id="gate", durable_store=store,
        recorded_window=lambda at, _: (at.timestamp() - 1.0, at.timestamp() + 5.0),
    )
    route_a, route_b = _trigger(2), _trigger(4)
    for trigger in (route_a, route_b):
        trigger.detection_intent_id = f"route:gate:source:{trigger.message}"
        trigger.prequalified = MotionQualificationResult(
            True, 0.9, 0.5, "route_watch", 1,
            {"route_detection_watch": {"source_event_id": int(trigger.message)}},
        )
    # Ordinary camera and EMA notices still share a burst, but a route closes it.
    ordinary = [_trigger(1), _trigger(3, topic="adaptive/motion")]
    submitted = (
        [route_a, *ordinary, route_b] if route_first else [*ordinary, route_a, route_b]
    )
    for trigger in submitted:
        assert events.enqueue(trigger)
    events.signal_stop()

    batches = []
    for _ in range(2):
        first = events.next_trigger(0.1)
        assert first is not None
        batch = events.coalesce(first, quiet_seconds=0.1, stop_event=threading.Event())
        assert batch is not None
        batches.append([trigger.message for trigger in batch])
        if store is not None:
            assert store.motion_trigger_status("gate")["running"] == len(batch)
            assert all(trigger.retry_count == 0 for trigger in batch)
        events.complete_deliveries(batch)
    assert batches == (
        [["2"], ["1", "3", "4"]] if route_first else [["1", "3", "2"], ["4"]]
    )
    assert events.next_trigger(0.1) is None
    if store is not None:
        assert store.motion_trigger_status("gate") == {}


@pytest.mark.parametrize("durable", [False, True])
@pytest.mark.parametrize("seconds, expected", [
    (-1, [["old", "route"], ["next"]]),
    (5, [["old", "route"], ["next"]]),
    (6, [["old"], ["route"], ["next"]]),
    # A watch that opened late asks about motion from before the burst.
    (-12, [["old"], ["route"], ["next"]]),
])
def test_a_route_trigger_only_shares_a_decision_with_recent_triggers(
    tmp_path: Path, durable: bool, seconds: int, expected: list[list[str]],
) -> None:
    store = EventStore(tmp_path) if durable else None
    events = MotionEventCoordinator(
        queue_size=8, retry_limit=2, camera_id="gate", durable_store=store,
        recorded_window=lambda at, _: (at.timestamp() - 1.0, at.timestamp() + 5.0),
    )
    old, route, following = _trigger(1), _trigger(2), _trigger(3)
    old.message, route.message, following.message = "old", "route", "next"
    route.event_at = old.event_at + timedelta(seconds=seconds)
    following.event_at = route.event_at + timedelta(seconds=1)
    route.prequalified = MotionQualificationResult(
        True, 0.9, 0.5, "route_watch", 1, {"route_detection_watch": {"source_event_id": 2}},
    )
    for trigger in (old, route, following):
        assert events.enqueue(trigger)

    batches = []
    for _ in expected:
        first = events.next_trigger(1.0)
        assert first is not None
        batch = events.coalesce(first, quiet_seconds=0.1, stop_event=threading.Event())
        assert batch is not None
        batches.append([trigger.message for trigger in batch])
        assert all(trigger.retry_count == 0 for trigger in batch)
        events.complete_deliveries(batch)
    assert batches == expected
    if store is not None:
        assert store.motion_trigger_status("gate") == {}


def test_a_postponed_route_trigger_goes_back_to_the_store_on_stop(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    events = MotionEventCoordinator(
        queue_size=8, retry_limit=2, camera_id="gate", durable_store=store,
        recorded_window=lambda at, _: (at.timestamp() - 1.0, at.timestamp() + 5.0),
    )
    old, route = _trigger(1), _trigger(2)
    route.event_at = old.event_at + timedelta(seconds=30)
    route.prequalified = MotionQualificationResult(
        True, 0.9, 0.5, "route_watch", 1, {"route_detection_watch": {"source_event_id": 2}},
    )
    for trigger in (old, route):
        assert events.enqueue(trigger)
    stop = threading.Event()
    batch = events.coalesce(events.next_trigger(1.0), quiet_seconds=0.1, stop_event=stop)
    assert [trigger.message for trigger in batch] == ["1"]
    events.complete_deliveries(batch)
    assert store.motion_trigger_status("gate")["running"] == 1

    stop.set()
    decisions = object.__new__(MotionDecisionOrchestrator)
    decisions._events = events
    decisions.run(stop)
    assert store.motion_trigger_status("gate")["queued"] == 1
    assert store.claim_motion_trigger("gate", lease_owner="after-restart") is not None


def test_retry_batch_is_prioritized_and_bounded() -> None:
    coordinator = MotionEventCoordinator(queue_size=2, retry_limit=1)
    retries: list[str] = []
    drops: list[str] = []
    stop = threading.Event()
    assert coordinator.schedule_retry(
        [_trigger()],
        stop_event=stop,
        on_retry=retries.append,
        on_drop=drops.append,
    ) == RetryDisposition.SCHEDULED
    wrapper = coordinator.next_trigger(timeout=0.01)
    assert wrapper is not None
    retry_batch = wrapper.retry_batch
    assert retry_batch[0].retry_count == 1
    assert coordinator.schedule_retry(
        retry_batch,
        stop_event=stop,
        on_retry=retries.append,
        on_drop=drops.append,
    ) == RetryDisposition.DROPPED
    assert retries == ["event_retries"]
    assert drops == ["event_retry_drops"]
    runtime = coordinator.runtime_status()
    assert runtime["retries_scheduled"] == 1
    assert runtime["retries_dropped"] == 1
    assert runtime["retry_high_water"] == 1


def test_clear_removes_primary_and_retry_queues() -> None:
    coordinator = MotionEventCoordinator(queue_size=2, retry_limit=1)
    coordinator.queue.put_nowait(_trigger())
    retry = _trigger(2)
    coordinator.retry_batches.append(MotionTrigger(
        topic="internal/retry_batch",
        message="retry",
        event_at=retry.event_at,
        received_at=retry.received_at,
        retry_batch=(retry,),
    ))
    coordinator.clear()
    assert coordinator.queue.empty()
    with pytest.raises(queue.Empty):
        coordinator.next_trigger(timeout=0.001)


def test_timebase_reset_preserves_queued_work_and_active_reservation() -> None:
    coordinator = MotionEventCoordinator(queue_size=2, retry_limit=1)
    trigger = _trigger()
    coordinator.enqueue(trigger)
    coordinator.episode_controller.observe_camera(
        CameraNotice("camera", 102.0, 102.0, "onvif/motion"), generation=0
    )
    sequence = coordinator.current_episode_sequence()
    coordinator.link_incident(42)

    coordinator.reset_timebase()

    assert coordinator.next_trigger(timeout=0.001) is trigger
    assert coordinator.current_episode_sequence() == sequence + 1
    assert coordinator.active_incident_event_id() is None
    assert not coordinator.link_incident(84, expected_sequence=sequence)


def test_episode_controller_owns_incident_linkage() -> None:
    coordinator = MotionEventCoordinator(queue_size=2, retry_limit=1)
    coordinator.episode_controller.observe_camera(
        CameraNotice("camera", 100.0, 100.0, "onvif/motion"), generation=0
    )
    assert coordinator.link_incident(42)

    snapshot = coordinator.episode_snapshot()

    assert snapshot["sequence"] == 1
    assert coordinator.active_incident_event_id() == 42


def test_stale_refinement_cannot_link_into_a_new_episode() -> None:
    coordinator = MotionEventCoordinator(queue_size=2, retry_limit=1)
    first = coordinator.episode_controller.observe_camera(
        CameraNotice("camera", 100.0, 100.0, "onvif/motion"), generation=0
    )
    assert first.intent is not None
    coordinator.episode_controller.acknowledge_admission(
        first.intent.intent_id,
        admitted=True,
        occurred_monotonic=100.1,
    )
    coordinator.episode_controller.complete(
        first.intent.intent_id,
        occurred_monotonic=100.2,
    )
    sequence = coordinator.current_episode_sequence()
    coordinator.episode_controller.observe_camera(
        CameraNotice("camera", 140.0, 140.0, "onvif/motion"), generation=0
    )

    assert not coordinator.link_incident(42, expected_sequence=sequence)
    assert coordinator.active_incident_event_id() is None


def test_retry_queue_depth_reports_coordinator_owned_state() -> None:
    coordinator = MotionEventCoordinator(queue_size=2, retry_limit=1)
    retry = _trigger(2)
    coordinator.retry_batches.append(retry)

    assert coordinator.retry_queue_depth() == 1

    assert coordinator.next_trigger(timeout=0.001) is retry
    assert coordinator.retry_queue_depth() == 0


def test_coordinator_rejects_untyped_payloads() -> None:
    coordinator = MotionEventCoordinator(queue_size=2, retry_limit=1)
    trigger = {
        "topic": "onvif/motion",
        "message": "motion",
        "event_at": datetime.now(timezone.utc),
        "received_at": 1.0,
        "typo_decison_id": "silently-lost-before",
    }

    with pytest.raises(TypeError, match="MotionTrigger"):
        coordinator.enqueue(trigger)


def test_typed_batch_assignments_do_not_change_trigger_order() -> None:
    coordinator = MotionEventCoordinator(queue_size=4, retry_limit=1)
    first = _trigger(1)
    second = _trigger(2)
    coordinator.queue.put_nowait(second)

    batch = coordinator.coalesce(
        first,
        quiet_seconds=0.001,
        stop_event=threading.Event(),
    )

    assert batch is not None
    assert tuple(item.message for item in batch) == ("1", "2")
    assert batch.triggers == (first, second)


def test_failed_batch_is_coordinator_owned_until_retry_finishes() -> None:
    coordinator = MotionEventCoordinator(queue_size=2, retry_limit=1)
    batch = MotionTriggerBatch((_trigger(topic="adaptive/visual_backup"),))
    coordinator.set_active(batch)
    assert coordinator.take_failed_active() is batch


def test_recorded_route_yields_after_one_claim_and_keeps_its_place(tmp_path: Path) -> None:
    store = EventStore(tmp_path)

    def handoff(job: str, watch: str = "") -> None:
        payload = {"qualification": {"detection_intent_id": watch}}
        store.enqueue_detection_job(job_id=job, camera_id="gate", dedupe_key=job, payload=payload)

    def review(expected: str) -> None:
        row = store.claim_detection_job("gate", lease_owner="worker")
        assert row is not None and row["id"] == expected
        assert store.complete_detection_job(row["id"], None, lease_owner="worker")

    # Live delivery gave the unrelated miss a turn after the first route
    # trigger. The recorded worker has been busy throughout that burst.
    handoff("a1", "route:a")
    handoff("unrelated")
    handoff("a2", "route:a")
    handoff("a3", "route:a")
    review("a1")
    review("unrelated")
    # A continuing stream of new misses must give the watch a turn too.
    handoff("fresh")
    review("a2")
    handoff("b1", "route:b")
    handoff("a4", "route:a")
    review("fresh")
    review("b1")
    review("a3")
    review("a4")


@pytest.mark.parametrize("after_route", ["", "route:a"])
@pytest.mark.parametrize("broken", ["{", "[]"])
def test_malformed_trigger_does_not_block_valid_claims(
    tmp_path: Path, after_route: str, broken: str,
) -> None:
    store = EventStore(tmp_path)
    # A broken second row affects backlog lookahead. A broken third row
    # is only seen by the search for other notices after a route turn.
    jobs = ("a1", "a2", "broken", "notice") if after_route else ("a1", "broken", "a2", "notice")
    for job in jobs:
        store.enqueue_motion_trigger(
            job_id=job, camera_id="gate",
            payload={"detection_intent_id": "route:a" if job.startswith("a") else ""},
        )
    with store._connect_jobs() as conn:
        conn.execute("update motion_trigger_jobs set payload_json=? where id='broken'", (broken,))
    expected = ["notice", "a1", "a2"] if after_route else ["a1", "a2", "notice"]
    for i, job in enumerate(expected):
        claim = store.claim_motion_trigger("gate", after_route=after_route if not i else "")
        assert claim is not None and claim["id"] == job
        store.complete_motion_trigger(job)
    assert store.motion_trigger_status("gate") == {"failed": 1}


@pytest.mark.parametrize("bad_position", [0, 1])
@pytest.mark.parametrize("field", ["event_at", "prequalified", "retry_qualification_result"])
def test_invalid_trigger_does_not_strand_a_coalesced_batch(tmp_path: Path, bad_position: int, field: str) -> None:
    store = EventStore(tmp_path)
    events = MotionEventCoordinator(queue_size=4, retry_limit=2, camera_id="gate", durable_store=store)
    for i in range(3):
        assert events.enqueue(_trigger(i, topic="Motion"))
    broken = _trigger(bad_position, topic="Motion").durable_payload()
    broken[field] = "invalid" if field == "event_at" else {
        "accepted": True, "score": 1, "threshold": .5, "reason": "motion", "frame_count": 1, "features": None,
    }
    with store._connect_jobs() as conn:
        conn.execute(
            "update motion_trigger_jobs set payload_json=? where json_extract(payload_json, '$.message')=?",
            (json.dumps(broken), str(bad_position)),
        )
    first = events.next_trigger(timeout=0.5)
    assert first is not None
    batch = events.coalesce(first, quiet_seconds=0.1, stop_event=threading.Event())
    assert [t.message for t in batch] == [str(i) for i in range(3) if i != bad_position]
    events.complete_deliveries(batch)
    assert store.motion_trigger_status("gate") == {"failed": 1}


@pytest.mark.parametrize("camera_first", [True, False])
def test_queued_peer_observations_survive_restart_in_either_order(tmp_path, camera_first):
    from survng.app.ema_v2 import EmaQualified
    store = EventStore(tmp_path)
    events = MotionEventCoordinator(queue_size=2, retry_limit=2, camera_id="gate", durable_store=store)
    controller = events.episode_controller
    result = MotionQualificationResult(True, .8, .5, "qualified", 3, {"motion_region_track_id": 7})
    ema = EmaQualified("gate", 10, 100, result, .7, 3, 3, 9, 10, 12, 3)
    camera = CameraNotice("gate", 10.1, 100.1, "RuleEngine/VehicleDetect")
    first = (controller.observe_camera(camera, generation=0) if camera_first
             else controller.observe_ema(ema, generation=0))
    trigger = MotionTrigger(
        topic=camera.topic if camera_first else "adaptive/visual_backup",
        message="", prequalified=None if camera_first else result,
        event_at=datetime.fromtimestamp(first.intent.event_at, timezone.utc),
        received_at=10.1, detection_intent_id=first.intent.intent_id,
    )
    assert events.enqueue(trigger)
    controller.acknowledge_admission(first.intent.intent_id, admitted=True, occurred_monotonic=100.2)
    second = (controller.observe_ema(ema, generation=0) if camera_first
              else controller.observe_camera(camera, generation=0))
    third = controller.observe_camera(CameraNotice("gate", 10.2, 100.2, "motion"), generation=0)
    events.retain_peer_evidence(third.intent)
    events.retain_peer_evidence(second.intent)  # an earlier writer finishes last
    restored = MotionEventCoordinator(queue_size=2, retry_limit=2, camera_id="gate", durable_store=EventStore(tmp_path))
    recovered = restored.next_trigger(.2)
    assert recovered.delivery_job_id == first.intent.intent_id
    assert [n.topic for n in recovered.peer_notices] == [camera.topic, "motion"]
    assert recovered.peer_ema.evidence_frame_sequence == 12
    assert recovered.peer_ema.result.features["motion_region_track_id"] == 7
    assert restored.runtime_status()["durable_delivery"] == {"running": 1}
    restored.complete_deliveries(MotionTriggerBatch((recovered,)))
