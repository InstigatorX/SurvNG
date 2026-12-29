from __future__ import annotations

import hashlib
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from survng.app.motion_ingress import MotionEventClock, MotionEventIngressService
from survng.app.ema_v2 import EmaQualified, MotionEpisodeController
from survng.app.motion import MotionQualificationResult


def _service(
    *,
    accepting: bool = True,
    detection_enabled: bool = True,
    mode: str = "camera",
    labels: list[str] | None = None,
) -> tuple[MotionEventIngressService, Mock]:
    owned = Mock()
    owned.events.enqueue.return_value = True
    owned.events.episode_controller = MotionEpisodeController("gate")
    owned.events.episode_controller.start_generation(1)
    owned.state.accepting_events.return_value = accepting
    owned.state.detection_enabled.return_value = detection_enabled
    owned.state.begin_ingress.return_value = (
        1 if accepting and detection_enabled else None
    )
    owned.state.wait_ingress_idle.return_value = True
    owned.state.ingress_in_flight.return_value = 0
    owned.state.publish_event = owned.publish_event
    owned.state.set_last_motion_at = owned.set_last_motion_at
    owned.state.increment_stat = owned.increment_stat
    owned.qualification.settings.return_value = (mode, "balanced", 320)
    owned.qualification.observe_event = owned.observe_event
    service = MotionEventIngressService(
        camera_id="gate",
        events=owned.events,
        qualification=owned.qualification,
        state=owned.state,
        epoch_now=lambda: 1_700_000_000.0,
        model_labels=lambda: labels or [],
    )
    return service, owned


def test_camera_notice_is_normalized_observed_published_and_enqueued() -> None:
    service, owned = _service()
    local_time = datetime(
        2026,
        8,
        6,
        12,
        30,
        tzinfo=timezone(timedelta(hours=-4)),
    )

    service.handle("onvif/person", "person", local_time)

    camera_time = local_time.astimezone(timezone.utc)
    normalized = datetime.fromtimestamp(1_700_000_000.0, timezone.utc)
    owned.observe_event.assert_called_once_with(
        "onvif/person",
        "person",
        normalized,
        1_700_000_000.0,
    )
    payload = owned.publish_event.call_args.args[1]
    assert payload["camera_id"] == "gate"
    assert payload["timestamp"] == normalized.isoformat()
    assert payload["source"] == "onvif"
    assert payload["event_timing"]["camera_event_at"] == camera_time.isoformat()
    assert payload["event_timing"]["selection_reason"] == "clock_model_warming"
    trigger = owned.events.enqueue.call_args.args[0]
    assert trigger.topic == "onvif/person"
    assert trigger.event_at == normalized
    assert trigger.received_at == 1_700_000_000.0
    assert trigger.event_timing.camera_event_at == camera_time
    owned.state.end_ingress.assert_called_once_with(1)


def test_camera_semantics_are_attached_without_changing_admission() -> None:
    service, owned = _service(labels=["person", "car"])

    service.handle("RuleEngine/VehicleDetect", "")

    trigger = owned.events.enqueue.call_args.args[0]
    assert trigger.camera_semantics == {"reports": [{
        "topic": "RuleEngine/VehicleDetect",
        "category": "vehicle",
        "candidate_model_classes": ["car"],
    }]}
    assert owned.events.enqueue.call_count == 1


@pytest.mark.parametrize("turnover", ["inactive", "next", "generation"])
def test_fast_worker_can_finish_and_retire_before_camera_enqueue_returns(turnover) -> None:
    service, owned = _service()
    controller = owned.events.episode_controller

    def enqueue(trigger, **_kwargs):
        if owned.events.enqueue.call_count == 1:
            intent_id = trigger.detection_intent_id
            controller.mark_running(intent_id, occurred_monotonic=time.monotonic())
            controller.complete(intent_id, occurred_monotonic=time.monotonic())
            if turnover == "generation":
                controller.start_generation(2)
            else:
                service.handle("onvif/motion", "low", active=False)
                if turnover == "next":
                    service.handle("onvif/motion", "high")
        return True

    owned.events.enqueue.side_effect = enqueue
    service.handle("onvif/motion", "high")
    state = controller.snapshot()
    next_request = turnover == "next"
    assert owned.events.enqueue.call_count == 1 + next_request
    assert state["request_status"] == ("admitted" if next_request else None)
    assert state["decision_counts"]["request_admitted"] == 1 + next_request
    assert state["decision_counts"]["request_completed"] == 1
    if next_request:
        assert state["intent_id"] == owned.events.enqueue.call_args.args[0].detection_intent_id
    assert owned.state.end_ingress.call_count == owned.state.begin_ingress.call_count


def test_camera_enqueue_error_survives_generation_retirement() -> None:
    service, owned = _service()
    controller = owned.events.episode_controller

    def retire(*_args, **_kwargs):
        controller.start_generation(2)
        raise RuntimeError("queue unavailable")

    owned.events.enqueue.side_effect = retire
    with pytest.raises(RuntimeError, match="queue unavailable"):
        service.handle("onvif/motion", "high")
    owned.events.enqueue.assert_called_once()
    assert controller.snapshot()["request_status"] is None
    owned.state.end_ingress.assert_called_once_with(1)


def test_camera_enqueue_exception_aborts_episode_reservation() -> None:
    service, owned = _service()
    owned.events.enqueue.side_effect = RuntimeError("queue unavailable")

    with pytest.raises(RuntimeError, match="queue unavailable"):
        service.handle("onvif/motion", "motion")

    episode = owned.events.episode_controller.snapshot()
    assert episode["request_status"] == "aborted"
    assert episode["intent_id"] is None
    assert episode["decision_counts"]["request_aborted"] == 1
    owned.state.end_ingress.assert_called_once_with(1)


@pytest.mark.parametrize("followup", [False, True])
def test_camera_admission_failure_enqueues_merged_ema_fallback(followup) -> None:
    service, owned = _service(mode="camera_rescue")
    ema = EmaQualified(
        camera_id="gate",
        captured_at=1_700_000_000.0,
        observed_monotonic=time.monotonic() + 2.0,
        result=MotionQualificationResult(
            accepted=True,
            score=0.8,
            threshold=0.48,
            reason="credible_motion",
            frame_count=3,
            features={"motion_region_track_id": 7, "motion_regions": [[0.1, 0.1, 0.4, 0.4]]},
            telemetry={},
        ),
        required_score=0.65,
        qualifying_samples=3,
        window_samples=4,
        candidate_started_at=1_699_999_999.0,
        evidence_frame_at_epoch=1_699_999_999.875,
        evidence_frame_sequence=27,
        evidence_capture_generation=9,
    )
    if followup:
        # A failed EMA follow-up refunds its reservation. A fresh camera notice
        # can then reserve a replacement in that same, already-active episode.
        service.handle("onvif/motion", "first motion")
        controller = owned.events.episode_controller
        first = owned.events.enqueue.call_args.args[0]
        controller.complete(first.detection_intent_id, occurred_monotonic=time.monotonic())
        reserved = controller.observe_ema(ema, generation=1)
        assert reserved.reason.value == "followup_reserved"
        controller.acknowledge_admission(
            reserved.intent.intent_id, admitted=False, occurred_monotonic=time.monotonic(),
        )
        owned.events.enqueue.reset_mock()
    enqueue_calls = 0

    def enqueue(_trigger: object, **_kwargs: object) -> bool:
        nonlocal enqueue_calls
        enqueue_calls += 1
        if enqueue_calls == 1:
            merged = owned.events.episode_controller.observe_ema(
                ema, generation=1
            )
            assert merged.reason.value == "merged_with_request"
            return False
        return True

    owned.events.enqueue.side_effect = enqueue

    service.handle("onvif/motion", "motion")

    assert owned.events.enqueue.call_count == 2
    fallback = owned.events.enqueue.call_args.args[0]
    assert fallback.topic == "adaptive/visual_backup"
    primary = owned.events.enqueue.call_args_list[0].args[0]
    row = service.ingress_activity()["rows"][-1]
    assert row["outcome"] == "rejected"
    assert row["intent_tag"] == hashlib.sha256(primary.detection_intent_id.encode()).hexdigest()[:16]
    assert fallback.prequalified is not None
    assert fallback.prequalified.features["ema_v2"] is True
    assert fallback.evidence_frame_at_epoch == ema.evidence_frame_at_epoch
    assert fallback.evidence_frame_sequence == 27
    assert fallback.evidence_capture_generation == 9
    episode = owned.events.episode_controller.snapshot()
    assert episode["request_status"] == "admitted"
    assert episode["admitted_sources"] == (("camera", "ema") if followup else ("ema",))


def test_event_clock_separates_stable_offset_from_delivery_delay() -> None:
    clock = MotionEventClock()
    base = 1_800_000_000.0
    for index in range(4):
        camera_at = datetime.fromtimestamp(base + index, timezone.utc)
        clock.resolve(camera_at, base + index + 60.0)

    camera_at = datetime.fromtimestamp(base + 10.0, timezone.utc)
    timing = clock.resolve(camera_at, base + 73.0)

    assert timing.selection_reason == "camera_clock_corrected"
    assert timing.estimated_clock_offset_seconds == 60.0
    assert timing.estimated_delivery_delay_seconds == 3.0
    assert timing.sampling_at.timestamp() == base + 70.0


def test_event_clock_uses_plausible_synchronized_camera_time_during_warmup() -> None:
    clock = MotionEventClock()
    camera_at = datetime.fromtimestamp(1_800_000_000.0, timezone.utc)

    timing = clock.resolve(camera_at, 1_800_000_000.4)

    assert timing.selection_reason == "plausible_camera_time"
    assert timing.sampling_at == camera_at
    assert timing.estimated_delivery_delay_seconds == 0.4


def test_event_clock_never_samples_future_camera_time_during_warmup() -> None:
    clock = MotionEventClock()
    received = 1_800_000_000.0
    camera_at = datetime.fromtimestamp(received + 0.5, timezone.utc)

    timing = clock.resolve(camera_at, received)

    assert timing.selection_reason == "future_camera_time_clamped"
    assert timing.sampling_at.timestamp() == received


def test_event_clock_never_samples_future_time_after_warmup() -> None:
    clock = MotionEventClock()
    base = 1_800_000_000.0
    for index in range(4):
        camera_at = datetime.fromtimestamp(base + index, timezone.utc)
        clock.resolve(camera_at, base + index + 5.0)

    received = base + 10.0
    # The camera offset remains within the discontinuity tolerance, but its
    # newest delta is lower than the learned minimum-delivery baseline.
    camera_at = datetime.fromtimestamp(received - 4.0, timezone.utc)
    timing = clock.resolve(camera_at, received)

    assert timing.selection_reason == "camera_clock_corrected_clamped"
    assert timing.sampling_at.timestamp() == received
    assert timing.estimated_delivery_delay_seconds == 0.0


def test_adaptive_mode_retains_camera_evidence_without_queuing_detection() -> None:
    service, owned = _service(mode="adaptive")

    service.handle("onvif/motion", "motion")

    owned.observe_event.assert_called_once()
    owned.events.enqueue.assert_not_called()
    owned.publish_event.assert_not_called()


def test_manual_topic_matching_is_case_insensitive() -> None:
    service, owned = _service(mode="adaptive")

    service.handle("Manual/test", "operator trigger")

    owned.events.enqueue.assert_called_once()
    assert owned.publish_event.call_args.args[1]["source"] == "manual"


def test_disabled_or_stopped_ingress_has_no_side_effects() -> None:
    for accepting, detection_enabled in ((False, True), (True, False)):
        service, owned = _service(
            accepting=accepting,
            detection_enabled=detection_enabled,
        )

        service.handle("onvif/motion", "motion")

        owned.observe_event.assert_not_called()
        owned.events.enqueue.assert_not_called()
        owned.set_last_motion_at.assert_not_called()
        owned.state.end_ingress.assert_not_called()


def test_admitted_callback_is_counted_until_qualification_returns() -> None:
    service, owned = _service()
    entered = threading.Event()
    release = threading.Event()

    def observe(*_args: object) -> None:
        entered.set()
        assert release.wait(1.0)

    owned.qualification.observe_event.side_effect = observe
    thread = threading.Thread(
        target=service.handle,
        args=("onvif/motion", "motion"),
    )
    thread.start()
    assert entered.wait(1.0)
    owned.state.end_ingress.assert_not_called()

    release.set()
    thread.join(1.0)
    assert not thread.is_alive()
    owned.state.end_ingress.assert_called_once_with(1)


def test_failed_qualification_always_releases_ingress_admission() -> None:
    service, owned = _service()
    owned.qualification.observe_event.side_effect = RuntimeError("failed")

    with pytest.raises(RuntimeError, match="failed"):
        service.handle("onvif/motion", "motion")

    owned.state.end_ingress.assert_called_once_with(1)
    row = service.ingress_activity()["rows"][0]
    assert row["outcome"] == "failed" and row["intent_tag"] is None


def test_enqueue_reports_trigger_and_drop_stats_through_injected_counter() -> None:
    service, owned = _service()
    owned.events.enqueue.side_effect = lambda _trigger, **kwargs: (
        kwargs["on_trigger"]("triggers"),
        kwargs["on_drop"]("dropped_triggers"),
        False,
    )[-1]
    trigger = {
        "topic": "manual/test",
        "message": "test",
        "event_at": datetime.now(timezone.utc),
        "received_at": 1.0,
    }

    assert service.enqueue(trigger, evict_oldest=False) is False

    assert owned.increment_stat.call_args_list[0].args == ("triggers", 1)
    assert owned.increment_stat.call_args_list[1].args == ("dropped_triggers", 1)
    assert owned.events.enqueue.call_args.kwargs["evict_oldest"] is False


def test_buffered_motion_uses_original_receipt_without_a_camera_timestamp() -> None:
    service, owned = _service()
    received = 1_699_999_955.25
    original = datetime.fromtimestamp(received, timezone.utc)

    service.handle("onvif/person", "person", received_epoch=received)

    owned.set_last_motion_at.assert_called_once_with(original.isoformat())
    owned.observe_event.assert_called_once_with("onvif/person", "person", original, received)
    trigger = owned.events.enqueue.call_args.args[0]
    assert trigger.received_at == received
    assert trigger.event_at == trigger.event_timing.received_at == original
    assert trigger.event_timing.camera_event_at is None
    assert trigger.event_timing.selection_reason == "camera_time_missing"


def test_buffered_doorbell_preserves_receipt_spacing_and_limits() -> None:
    service, owned = _service()

    def press(age: float) -> bool:
        return service.handle_doorbell(
            None, source_topic="onvif/press", received_epoch=1_700_000_000.0 - age,
            cooldown_seconds=30, max_per_5m=2,
        )

    assert press(100)
    assert not press(90)
    assert press(60)
    assert not press(15)
    assert [call.args[0].event_at.timestamp() for call in owned.events.enqueue.call_args_list] == [
        1_699_999_900.0, 1_699_999_940.0,
    ]
    owned.increment_stat.assert_any_call("doorbell_cooldown_dropped", 1)
    owned.increment_stat.assert_any_call("doorbell_rate_limited", 1)


@pytest.mark.parametrize("cooldown,limit,reason", [
    (30, 5, "doorbell_cooldown_dropped"),
    (0, 1, "doorbell_rate_limited"),
    (600, 5, "doorbell_cooldown_dropped"),
])
def test_push_handoff_preserves_accepted_press_budget_through_rollback(cooldown, limit, reason):
    old, _ = _service()
    new, replacement = _service()
    recovered, rollback = _service()
    now = 1_700_000_000.0

    def press(ingress, age):
        return ingress.handle_doorbell(
            None, source_topic="onvif/press", received_epoch=now - age,
            cooldown_seconds=cooldown, max_per_5m=limit,
        )

    assert press(old, 1000)
    new.restore_push_history(old.push_history())
    assert not press(new, 650 if cooldown > 300 else 990)
    replacement.increment_stat.assert_any_call(reason, 1)
    assert press(new, 350)
    recovered.restore_push_history(new.push_history())
    assert not press(recovered, 340)
    rollback.increment_stat.assert_any_call(reason, 1)
    assert press(recovered, 0) is (cooldown <= 300)


def test_push_handoff_preserves_camera_clock_and_rejects_discontinuity():
    old, _ = _service()
    new, _ = _service()
    base = 1_700_000_000.0
    for i in range(3):
        old.event_clock.resolve(datetime.fromtimestamp(base + i, timezone.utc), base + i + 120)
    history = old.push_history()
    new.restore_push_history(history)
    camera_time = datetime.fromtimestamp(base + 5, timezone.utc)
    timing = new.event_clock.resolve(camera_time, base + 126.5)
    assert timing.selection_reason == "camera_clock_corrected"
    assert timing.sampling_at.timestamp() == base + 125
    assert timing.estimated_delivery_delay_seconds == 1.5
    assert new.event_clock.resolve(camera_time, base + 500).selection_reason == "camera_clock_discontinuity"
    assert old.push_history() == history


def test_push_history_is_not_applied_to_another_camera_and_can_be_reset():
    old, _ = _service()
    other, _ = _service()
    other.camera_id = "front"
    old.event_clock.resolve(datetime.now(timezone.utc), 1_700_000_000.0)
    assert old.handle_doorbell(None, source_topic="onvif/press")
    history = old.push_history()
    with pytest.raises(ValueError):
        other.restore_push_history(history)
    assert other.timing_status()["samples"] == 0
    assert other.handle_doorbell(None, source_topic="onvif/press")
    old.reset_push_history()
    assert old.timing_status()["samples"] == 0
    assert old.handle_doorbell(None, source_topic="onvif/press")


@pytest.mark.parametrize("overlap", [False, True])
@pytest.mark.parametrize("raises", [False, True])
def test_failed_doorbell_enqueue_refunds_only_its_own_press_before_handoff(overlap, raises):
    old, owned = _service()
    new, replacement = _service()
    limit = 2 if overlap else 1

    def press(ingress, tick):
        return ingress.handle_doorbell(
            None, source_topic="onvif/press", received_epoch=1_700_000_000 + tick,
            received_monotonic=tick, cooldown_seconds=0 if overlap else 30, max_per_5m=limit,
        )

    def enqueue(_trigger, **_kwargs):
        if owned.events.enqueue.call_count == 1:
            if overlap:
                assert press(old, 101)
            if raises:
                raise RuntimeError("queue unavailable")
            return False
        return True

    owned.events.enqueue.side_effect = enqueue
    if raises:
        with pytest.raises(RuntimeError, match="queue unavailable"):
            press(old, 100)
    else:
        assert not press(old, 100)
    assert owned.state.end_ingress.call_count == owned.state.begin_ingress.call_count
    history = old.push_history()
    assert history.accepted_presses == ((101,) if overlap else ())
    new.restore_push_history(history)
    assert press(new, 102)
    assert not press(new, 103)
    assert replacement.events.enqueue.call_count == 1
    replacement.increment_stat.assert_any_call(
        "doorbell_rate_limited" if overlap else "doorbell_cooldown_dropped", 1,
    )


def test_push_doorbell_budget_uses_monotonic_receipt_even_if_server_time_steps():
    old, _ = _service()
    new, _ = _service()
    assert old.handle_doorbell(None, source_topic="press", received_epoch=1000, received_monotonic=100)
    new.restore_push_history(old.push_history())
    new.epoch_now = lambda: 1102
    assert new.handle_doorbell(None, source_topic="press", received_epoch=1040, received_monotonic=140)
    assert not new.handle_doorbell(None, source_topic="press", received_epoch=1103, received_monotonic=143)


def test_gate_repeated_high_after_low_uses_current_receipt_across_handoff():
    old, _ = _service()
    high = datetime.fromisoformat("2026-12-28T00:29:30+00:00")
    low = high + timedelta(seconds=5)
    motion = ("tns1:RuleEngine/CellMotionDetector/Motion", "tns1:VideoSource/MotionAlarm")

    def deliver(service, stamp, at, *, active):
        received = datetime.fromisoformat("2026-12-29T" + at + "+00:00")
        for topic in motion:
            service.handle(topic, event_at=stamp, active=active, received_epoch=received.timestamp())
        return received

    # Inspector 1173-1178. Each pair belongs to one callback.
    deliver(old, high, "21:31:27.857696", active=True)
    deliver(old, low, "21:31:32.885377", active=False)
    new, owned = _service()
    new.restore_push_history(old.push_history())
    received = deliver(new, high, "21:31:45.081172", active=True)
    trigger = owned.events.enqueue.call_args.args[0]
    assert trigger.event_at == received == trigger.event_timing.received_at
    assert trigger.event_timing.camera_event_at == high
    assert trigger.event_timing.selection_reason == "camera_time_reversed"
    assert trigger.event_timing.estimated_delivery_delay_seconds is None
    assert old.timing_status()["samples"] == 2
    reversal = new.ingress_activity()["rows"][0]
    assert reversal["clock_samples"] == 0
    assert reversal["clock_vote"] is reversal["sibling_reused"] is False
    assert reversal["selection_reason"] == "camera_time_reversed"
    assert owned.publish_event.call_args.args[1]["timestamp"] == received.isoformat()

    # 1181 and 1186 use another clock, followed by 1187-1188 and 1270-1273.
    people = datetime.fromisoformat("2026-12-28T20:46:43+00:00")
    conflict = new.event_clock.resolve(people, received.timestamp())
    assert conflict.sampling_at == received
    assert conflict.selection_reason == "camera_time_conflict"
    new.event_clock.resolve(people + timedelta(seconds=10),
                            datetime.fromisoformat("2026-12-29T21:31:53.136549+00:00").timestamp())
    deliver(new, low, "21:31:55.174091", active=False)
    later = deliver(new, high, "21:33:35.312847", active=True)
    assert owned.publish_event.call_args.args[1]["timestamp"] == later.isoformat()
    deliver(new, low, "21:33:38.670501", active=False)
    assert new.timing_status()["samples"] <= 2


def test_clock_requires_independent_advances_and_recovers_after_reversal():
    clock = MotionEventClock()
    base = 1_800_000_000.0

    def resolve(tick, arrival):
        return clock.resolve(datetime.fromtimestamp(base + tick, timezone.utc), base + arrival)

    for _ in range(5):
        resolve(0, 60)
    assert clock.status()["samples"] == 1
    resolve(1, 60)
    resolve(2, 60)
    assert clock.status()["samples"] <= 1
    for tick in range(3, 7):
        resolve(tick, tick + 60)
    repeated = resolve(6, 75)
    assert repeated.sampling_at == repeated.received_at
    assert repeated.selection_reason == "camera_time_repeated"
    reversed_time = resolve(4, 76)
    assert reversed_time.sampling_at == reversed_time.received_at
    assert reversed_time.selection_reason == "camera_time_reversed"
    for tick in (5, 6, 7):
        resolve(tick, tick + 72)
    delayed = resolve(8, 83)
    assert delayed.estimated_delivery_delay_seconds == 3.0
    assert delayed.sampling_at.timestamp() == base + 80
    assert resolve(8, 83) == delayed
    conflict = resolve(82, 83)
    assert conflict.sampling_at == conflict.received_at
    assert conflict.selection_reason == "camera_clock_discontinuity"


@pytest.mark.parametrize("handoff", [False, True])
def test_interleaved_siblings_share_the_original_decision(handoff: bool) -> None:
    service, _ = _service()
    base = datetime(2026, 12, 29, tzinfo=timezone.utc)
    for tick in range(3):
        service.event_clock.resolve(base + timedelta(seconds=tick), base.timestamp() + 60 + tick)
    receipt = base.timestamp() + 66
    motion = base + timedelta(seconds=3)
    first = service.event_clock.resolve(motion, receipt)
    assert first.estimated_delivery_delay_seconds == 3
    conflict = service.event_clock.resolve(base + timedelta(seconds=4), receipt)
    assert conflict.sampling_at == conflict.received_at
    if handoff:
        replacement, _ = _service()
        replacement.restore_push_history(service.push_history())
        service = replacement
    assert service.event_clock.resolve(motion, receipt) == first
    assert service.timing_status()["samples"] == 0
    later = service.event_clock.resolve(motion, receipt + 1)
    assert later.sampling_at == later.received_at


def test_ingress_activity_correlates_siblings_and_intent_at_resolution() -> None:
    service, owned = _service()
    topic = "ns:Motion//."
    receipt = 1_700_000_000.0
    camera = datetime.fromtimestamp(receipt - 0.5, timezone.utc)
    service.handle(topic, "private message", camera)
    intent = owned.events.enqueue.call_args.args[0].detection_intent_id
    # The model can advance again during qualification, before we return.
    owned.observe_event.side_effect = lambda *_: service.event_clock.resolve(
        camera + timedelta(seconds=1), receipt + 1,
    )
    service.handle("ns:Other", "private message", camera)
    assert service.timing_status()["samples"] == 2
    queued, merged = service.ingress_activity()["rows"]
    assert (queued["outcome"], merged["outcome"]) == ("queued", "merged")
    assert (queued["episode_reason"], merged["episode_reason"]) == (
        "request_reserved", "merged_with_request",
    )
    assert queued["intent_tag"] == merged["intent_tag"] == hashlib.sha256(intent.encode()).hexdigest()[:16]
    assert queued["topic_tag"] == hashlib.sha256(topic.encode()).hexdigest()[:16]
    assert queued["topic_tag"] != merged["topic_tag"]
    assert queued["generation"] == merged["generation"] == 1
    assert queued["kind"] == "camera" and queued["active"] is True
    assert (queued["clock_samples"], merged["clock_samples"]) == (1, 1)
    assert (queued["sibling_reused"], merged["sibling_reused"]) == (False, True)
    assert (queued["clock_vote"], merged["clock_vote"]) == (True, False)
    assert queued["sampling_at"] == merged["camera_event_at"] == camera.isoformat()
    assert queued["received_at"] == datetime.fromtimestamp(receipt, timezone.utc).isoformat()
    assert queued["estimated_clock_offset_seconds"] == 0
    assert queued["estimated_delivery_delay_seconds"] == 0.5
    assert queued["selection_reason"] == merged["selection_reason"] == "plausible_camera_time"
    assert "clock_samples" not in owned.publish_event.call_args.args[1]["event_timing"]
    assert "rows" not in service.timing_status()
    for private in (topic, "private message", intent):
        assert private not in json.dumps(service.ingress_activity())


def test_ingress_activity_distinguishes_non_admission_and_failures() -> None:
    service, owned = _service(mode="adaptive")
    service.handle("camera")
    service.handle("camera", active=False)
    owned.events.enqueue.return_value = False
    service.handle("manual")
    owned.events.enqueue.side_effect = RuntimeError("secret")
    with pytest.raises(RuntimeError, match="secret"):
        service.handle_speech(datetime.now(timezone.utc))
    owned.state.begin_ingress.return_value = 2
    service.handle("manual")
    owned.state.begin_ingress.return_value = None
    service.handle("camera")
    rows = service.ingress_activity()["rows"]
    assert [row["outcome"] for row in rows] == [
        "policy_only", "inactive", "rejected", "failed", "stale_generation", "not_accepting",
    ]
    assert rows[0]["selection_reason"] == "camera_time_missing"
    assert rows[0]["clock_samples"] == 0 and rows[0]["clock_vote"] is False
    assert rows[1]["active"] is False and rows[1]["intent_tag"] is None
    assert rows[2]["kind"] == "manual" and rows[2]["clock_samples"] is None
    assert rows[3]["kind"] == "speech" and rows[3]["intent_tag"]
    assert rows[4]["generation"] == 2 and rows[4]["intent_tag"] is None
    assert rows[5]["selection_reason"] is rows[5]["generation"] is None
    assert "secret" not in json.dumps(rows)


def test_ingress_activity_doorbell_suppression_precedes_clock() -> None:
    service, owned = _service()
    start = 1_700_000_000
    for delay in (0, 1, 40, 310):
        owned.events.enqueue.return_value = delay != 310
        service.handle_doorbell(
            datetime.fromtimestamp(start + delay, timezone.utc), source_topic="ns:Press",
            received_epoch=start + delay, received_monotonic=delay, max_per_5m=1,
        )
    rows = service.ingress_activity()["rows"]
    assert [row["outcome"] for row in rows] == ["queued", "cooldown", "rate_limited", "rejected"]
    assert rows[0]["topic_tag"] == hashlib.sha256(b"ns:Press").hexdigest()[:16]
    assert all(row["kind"] == "doorbell" and row["intent_tag"] is None for row in rows)
    for row in rows[1:3]:
        assert row["camera_event_at"] == row["received_at"]
        assert row["sampling_at"] is row["selection_reason"] is row["clock_samples"] is None
        assert row["sibling_reused"] is row["clock_vote"] is None
    assert rows[3]["clock_samples"] == 2


def test_ingress_activity_is_bounded_detached_and_not_handed_off() -> None:
    service, _ = _service()
    for i in range(40):
        service.handle("motion", active=False, received_epoch=1000 + i)
    activity = service.ingress_activity()
    assert activity["sequence"] == 40 and activity["evicted"] == 8
    assert [row["sequence"] for row in activity["rows"]] == list(range(9, 41))
    activity["rows"][-1]["outcome"] = "changed"
    limited = service.ingress_activity(1)
    assert limited["truncated"] and limited["rows"][0]["outcome"] == "inactive"
    assert service.ingress_activity(0)["rows"] == []
    other, _ = _service()
    other.restore_push_history(service.push_history())
    assert other.ingress_activity()["instance"] != activity["instance"]
    assert other.ingress_activity()["rows"] == []


def test_intent_tag_failure_preserves_dispatch_and_settles_reservation(monkeypatch) -> None:
    from survng.app import motion_ingress

    service, owned = _service()
    tag = motion_ingress._tag

    def failed_intent_tag(value):
        if value == motion_ingress.SPEECH_TOPIC:
            return tag(value)
        raise RuntimeError("private failure")

    def admit(_trigger, **kwargs):
        kwargs["on_trigger"]("triggers")
        return True

    owned.events.enqueue.side_effect = admit
    monkeypatch.setattr(motion_ingress, "_tag", failed_intent_tag)
    assert service.handle_speech(datetime.now(timezone.utc), message="private message")
    owned.events.enqueue.assert_called_once()
    owned.increment_stat.assert_called_once_with("triggers", 1)
    owned.state.end_ingress.assert_called_once_with(1)
    episode = owned.events.episode_controller.snapshot()
    assert episode["request_status"] == "admitted"
    assert episode["intent_id"] == owned.events.enqueue.call_args.args[0].detection_intent_id
    activity = service.ingress_activity()
    assert activity["projection_failures"] == 1
    assert activity["rows"] == [] and activity["sequence"] == activity["evicted"] == 0
    assert episode["intent_id"] not in json.dumps(activity)
    assert "private" not in json.dumps(activity)


def test_record_failure_preserves_enqueue_error_and_releases_reservation(monkeypatch) -> None:
    service, owned = _service()
    original = RuntimeError("queue unavailable")
    owned.events.enqueue.side_effect = original
    monkeypatch.setattr(service, "_record", Mock(side_effect=ValueError("private error")))

    with pytest.raises(RuntimeError) as result:
        service.handle("private topic", "private message")
    assert result.value is original
    owned.state.end_ingress.assert_called_once_with(1)
    episode = owned.events.episode_controller.snapshot()
    assert episode["request_status"] == "aborted" and episode["intent_id"] is None
    assert episode["decision_counts"]["request_aborted"] == 1
    activity = service.ingress_activity()
    assert activity["projection_failures"] == 1 and activity["rows"] == []
    assert "private" not in json.dumps(activity)
    assert "queue unavailable" not in json.dumps(activity)
