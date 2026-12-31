from __future__ import annotations

from dataclasses import replace

import pytest

from survng.app.ema_v2 import (
    CameraNotice,
    EmaSignalAction,
    EmaSignalConditioner,
    EpisodeDecisionReason,
    MotionEpisodeController,
    EmaPolicy,
)
from survng.app.motion import MotionQualificationResult


def _policy(**changes: object) -> EmaPolicy:
    values = {
        "warmup_seconds": 1.0,
        "grace_seconds": 1.0,
        "minimum_score": 0.65,
        "score_margin": 0.1,
        "minimum_consecutive": 3,
        "cooldown_seconds": 15.0,
        "maximum_triggers_5m": 2,
        "sample_fps": 2.0,
        "background_fps": 2.0,
    }
    values.update(changes)
    return EmaPolicy(**values)


def _result(score: float, *, accepted: bool = True, reason: str = "credible_motion") -> MotionQualificationResult:
    return MotionQualificationResult(
        accepted=accepted,
        score=score,
        threshold=0.48,
        reason=reason,
        frame_count=3,
        features={},
        telemetry={},
    )


def _qualified(camera: str = "gate"):
    conditioner = EmaSignalConditioner(camera)
    policy = _policy(warmup_seconds=0.0)
    for at in (1.0, 1.5, 2.0):
        conditioner.evaluate(
            _result(0.0, accepted=False, reason="no_motion_blobs"),
            at,
            at + 1000.0,
            policy,
            detection_enabled=True,
        )
    decisions = [
        conditioner.evaluate(_result(0.8), at, at + 1000.0, policy, detection_enabled=True)
        for at in (10.0, 10.5, 11.0)
    ]
    assert decisions[-1].qualified is not None
    return decisions[-1].qualified


def _qualified_region(
    *,
    camera: str = "gate",
    track_id: int,
    region: tuple[float, float, float, float],
    started_at: float,
):
    result = _result(0.8)
    result = MotionQualificationResult(
        accepted=result.accepted,
        score=result.score,
        threshold=result.threshold,
        reason=result.reason,
        frame_count=result.frame_count,
        features={
            "motion_region_track_id": track_id,
            "motion_regions": [list(region)],
        },
        telemetry={},
    )
    conditioner = EmaSignalConditioner(camera)
    policy = _policy(warmup_seconds=0.0)
    for at in (1.0, 1.5, 2.0):
        conditioner.evaluate(
            _result(0.0, accepted=False, reason="no_motion_blobs"),
            at,
            at + 1000.0,
            policy,
            detection_enabled=True,
        )
    decisions = [
        conditioner.evaluate(result, at, at + 1000.0, policy, detection_enabled=True)
        for at in (started_at, started_at + 0.5, started_at + 1.0)
    ]
    assert decisions[-1].qualified is not None
    return decisions[-1].qualified


def test_busy_scene_readiness_is_not_coupled_to_rejected_motion() -> None:
    conditioner = EmaSignalConditioner("gate")
    policy = _policy()
    decisions = [
        conditioner.evaluate(_result(0.9), at, at, policy, detection_enabled=True)
        for at in (0.0, 0.5, 1.0)
    ]

    assert decisions[0].action is EmaSignalAction.LEARNING
    assert decisions[-1].scene_ready is True


def test_one_borderline_dropout_does_not_erase_persistent_motion() -> None:
    conditioner = EmaSignalConditioner("gate")
    # Isolate the strong path. Shorter settings can qualify the weak
    # sample before the fourth score arrives.
    policy = _policy(warmup_seconds=0.0, grace_seconds=1.5)
    for at in (1.0, 1.5, 2.0):
        conditioner.evaluate(
            _result(0.0, accepted=False, reason="no_motion_blobs"),
            at,
            at,
            policy,
            detection_enabled=True,
        )
    decisions = [
        conditioner.evaluate(_result(score), at, at, policy, detection_enabled=True)
        for at, score in ((10.0, 0.8), (10.5, 0.60), (11.0, 0.82), (11.5, 0.84))
    ]

    assert decisions[-1].action is EmaSignalAction.QUALIFIED
    assert decisions[-1].qualifying_samples == 3
    assert decisions[-1].window_samples == 4


def test_isolated_weak_pulses_do_not_add_up_to_persistent_motion() -> None:
    signal = EmaSignalConditioner("gate")
    policy = _policy(warmup_seconds=0, grace_seconds=5)
    for i in range(17):
        pulse = i in (6, 11, 16)
        result = _result(.54) if pulse else _result(0, accepted=False, reason="no_motion_blobs")
        assert signal.evaluate(result, i / 2, i / 2, policy, detection_enabled=True).qualified is None


def test_strong_ema_qualifies_without_waiting_for_camera_grace() -> None:
    conditioner = EmaSignalConditioner("gate")
    policy = _policy(warmup_seconds=0.0, grace_seconds=5.0)
    for at in (1.0, 1.5, 2.0):
        conditioner.evaluate(
            _result(0.0, accepted=False), at, at, policy, detection_enabled=True
        )

    decisions = [
        conditioner.evaluate(_result(0.8), at, at, policy, detection_enabled=True)
        for at in (10.0, 10.5, 11.0)
    ]

    assert [item.action for item in decisions] == [
        EmaSignalAction.ACCUMULATING,
        EmaSignalAction.ACCUMULATING,
        EmaSignalAction.QUALIFIED,
    ]
    assert decisions[-1].qualified is not None
    assert decisions[-1].qualified.candidate_started_at == 10.0


@pytest.mark.parametrize(("interval", "count", "fps"), [(0.5, 11, 5), (0.43, 13, 5), (13 / 30, 13, 2)])
def test_weaker_motion_retains_enough_samples_for_long_persistence(
    interval: float, count: int, fps: float,
) -> None:
    conditioner = EmaSignalConditioner("gate")
    policy = _policy(
        warmup_seconds=0.0,
        grace_seconds=5.0,
        minimum_consecutive=3,
        sample_fps=fps,
    )
    for at in (1.0, 1.5, 2.0):
        conditioner.evaluate(
            _result(0.0, accepted=False, reason="no_motion_blobs"),
            at,
            at,
            policy,
            detection_enabled=True,
        )

    decisions = [
        conditioner.evaluate(_result(0.55), at, at, policy, detection_enabled=True)
        for at in (10.0 + i * interval for i in range(count))
    ]

    assert all(item.qualified is None for item in decisions[:-1])
    assert decisions[-1].action is EmaSignalAction.QUALIFIED
    assert decisions[-1].qualifying_samples == count


def test_known_nuisance_cannot_accumulate() -> None:
    conditioner = EmaSignalConditioner("gate")
    policy = _policy(warmup_seconds=0.0)
    decisions = [
        conditioner.evaluate(
            _result(0.95, reason="stationary_foreground"),
            at,
            at,
            policy,
            detection_enabled=True,
        )
        for at in (1.0, 1.5, 2.0, 2.5)
    ]

    assert all(item.action is not EmaSignalAction.QUALIFIED for item in decisions)


def test_raw_camera_notice_does_not_hide_ema_after_enqueue_failure() -> None:
    controller = MotionEpisodeController("gate")
    controller.start_generation(4)
    camera = controller.observe_camera(
        CameraNotice("gate", 10.0, 1010.0, "RuleEngine/CellMotionDetector/Motion"),
        generation=4,
    )
    assert camera.reason is EpisodeDecisionReason.REQUEST_RESERVED
    assert camera.intent is not None
    controller.acknowledge_admission(
        camera.intent.intent_id,
        admitted=False,
        occurred_monotonic=1010.01,
    )

    ema = controller.observe_ema(_qualified("gate"), generation=4)

    assert ema.reason is EpisodeDecisionReason.REQUEST_RESERVED
    assert ema.intent is not None
    assert set(ema.intent.sources) == {"ema"}
    snapshot = controller.snapshot()
    assert set(snapshot["sources"]) == {"camera", "ema"}
    assert snapshot["admitted_sources"] == ()


def test_camera_and_ema_merge_only_after_request_is_admitted() -> None:
    controller = MotionEpisodeController("gate")
    controller.start_generation(8)
    ema = controller.observe_ema(_qualified("gate"), generation=8)
    assert ema.intent is not None
    controller.acknowledge_admission(
        ema.intent.intent_id,
        admitted=True,
        occurred_monotonic=1011.1,
    )

    camera = controller.observe_camera(
        CameraNotice("gate", 11.2, 1011.2, "motion"),
        generation=8,
    )

    assert camera.reason is EpisodeDecisionReason.MERGED_WITH_REQUEST
    assert camera.intent is not None
    assert set(camera.intent.sources) == {"camera", "ema"}
    assert controller.intent(ema.intent.intent_id) == camera.intent


def test_late_admission_acknowledgement_cannot_revive_completed_request() -> None:
    controller = MotionEpisodeController("gate", incarnation_id="race")
    first = controller.observe_camera(
        CameraNotice("gate", 10.0, 1010.0, "motion"), generation=0
    )
    assert first.intent is not None
    controller.mark_running(first.intent.intent_id, occurred_monotonic=1010.1)
    controller.complete(first.intent.intent_id, occurred_monotonic=1010.2)

    controller.acknowledge_admission(
        first.intent.intent_id, admitted=True, occurred_monotonic=1010.3
    )
    controller.acknowledge_admission(
        first.intent.intent_id, admitted=True, occurred_monotonic=1010.4
    )

    snapshot = controller.snapshot()
    assert snapshot["request_status"] == "completed"
    assert snapshot["decision_counts"]["request_admitted"] == 1
    later = controller.observe_camera(
        CameraNotice("gate", 50.0, 1050.0, "motion"), generation=0
    )
    assert later.reason is EpisodeDecisionReason.REQUEST_RESERVED
    assert later.intent is not None
    assert later.intent.intent_id != first.intent.intent_id


def test_camera_first_merge_remembers_ema_track_for_followup_deduplication() -> None:
    controller = MotionEpisodeController(
        "gate", minimum_followup_interval_seconds=0.0
    )
    camera = controller.observe_camera(
        CameraNotice("gate", 10.0, 1010.0, "motion"), generation=0
    )
    assert camera.intent is not None
    controller.acknowledge_admission(
        camera.intent.intent_id, admitted=True, occurred_monotonic=1010.1
    )
    merged_ema = _qualified_region(
        track_id=7,
        region=(0.1, 0.1, 0.3, 0.4),
        started_at=10.0,
    )

    merged = controller.observe_ema(merged_ema, generation=0)
    controller.link_incident(41)
    controller.complete(camera.intent.intent_id, occurred_monotonic=1011.2)
    duplicate = controller.observe_ema(
        replace(
            merged_ema,
            captured_at=14.0,
            observed_monotonic=1014.0,
        ),
        generation=0,
    )

    assert merged.reason is EpisodeDecisionReason.MERGED_WITH_REQUEST
    assert duplicate.reason is EpisodeDecisionReason.FOLLOWUP_DUPLICATE


def test_failed_reserved_source_hands_retained_evidence_to_other_source() -> None:
    controller = MotionEpisodeController("gate", incarnation_id="handoff")
    camera = controller.observe_camera(
        CameraNotice("gate", 10.0, 1010.0, "motion"), generation=0
    )
    assert camera.intent is not None
    merged = controller.observe_ema(_qualified("gate"), generation=0)
    assert merged.reason is EpisodeDecisionReason.MERGED_WITH_REQUEST

    fallback = controller.acknowledge_admission(
        camera.intent.intent_id, admitted=False, occurred_monotonic=1011.1
    )

    assert fallback.reason is EpisodeDecisionReason.REQUEST_RESERVED
    assert fallback.intent is not None
    assert fallback.intent.primary_source.value == "ema"
    assert fallback.intent.intent_id != camera.intent.intent_id
    assert controller.snapshot()["request_status"] == "reserved"
    assert [item.reason for item in controller.transitions()][-2:] == [
        EpisodeDecisionReason.REQUEST_ABORTED,
        EpisodeDecisionReason.REQUEST_RESERVED,
    ]

    for admitted in (True, False):
        settled = controller.acknowledge_admission(
            camera.intent.intent_id,
            admitted=admitted,
            occurred_monotonic=1011.15,
        )
        assert settled.reason is EpisodeDecisionReason.REQUEST_ABORTED
        assert controller.snapshot()["request_status"] == "reserved"
        assert controller.snapshot()["intent_id"] == fallback.intent.intent_id

    terminal = controller.acknowledge_admission(
        fallback.intent.intent_id, admitted=False, occurred_monotonic=1011.2
    )
    assert terminal.reason is EpisodeDecisionReason.REQUEST_ABORTED
    assert controller.snapshot()["request_status"] == "aborted"
    assert controller.snapshot()["intent_id"] is None
    with pytest.raises(ValueError, match="unknown or stale"):
        controller.acknowledge_admission(
            "gate:unknown",
            admitted=True,
            occurred_monotonic=1011.3,
        )


def test_route_security_verification_is_not_dropped_by_cooldown_or_rate_limit() -> None:
    controller = MotionEpisodeController(
        "gate",
        episode_gap_seconds=5.0,
        cooldown_seconds=60.0,
        maximum_ema_requests_5m=1,
    )
    controller.start_generation(1)
    first = controller.observe_ema(_qualified("gate"), generation=1)
    assert first.intent is not None
    controller.acknowledge_admission(
        first.intent.intent_id,
        admitted=True,
        occurred_monotonic=1011.1,
    )
    controller.complete(first.intent.intent_id, occurred_monotonic=1011.2)
    verified = _qualified("gate")
    verified = replace(
        verified,
        captured_at=20.0,
        observed_monotonic=1020.0,
        result=MotionQualificationResult(
            accepted=True,
            score=0.55,
            threshold=0.48,
            reason="credible_motion",
            frame_count=3,
            features={
                "security_verification": True,
                "security_verification_bypass_limits": True,
            },
            telemetry={},
        ),
    )

    second = controller.observe_ema(verified, generation=1)

    assert second.reason is EpisodeDecisionReason.REQUEST_RESERVED
    assert second.intent is not None
    assert second.intent.intent_id != first.intent.intent_id


def test_persistent_security_verification_still_obeys_configured_budget() -> None:
    controller = MotionEpisodeController(
        "gate",
        episode_gap_seconds=5.0,
        cooldown_seconds=60.0,
        maximum_ema_requests_5m=1,
    )
    controller.start_generation(1)
    first = controller.observe_ema(_qualified("gate"), generation=1)
    assert first.intent is not None
    controller.acknowledge_admission(
        first.intent.intent_id,
        admitted=True,
        occurred_monotonic=1011.1,
    )
    controller.complete(first.intent.intent_id, occurred_monotonic=1011.2)
    verified = _qualified("gate")
    verified = replace(
        verified,
        captured_at=20.0,
        observed_monotonic=1020.0,
        result=replace(
            verified.result,
            features={"security_verification": True},
        ),
    )

    second = controller.observe_ema(verified, generation=1)

    assert second.reason is EpisodeDecisionReason.COOLDOWN_ACTIVE
    assert second.intent is None


def test_in_flight_intent_cannot_be_orphaned_by_episode_rollover() -> None:
    controller = MotionEpisodeController("gate", episode_gap_seconds=30.0)
    controller.start_generation(8)
    first = controller.observe_ema(_qualified("gate"), generation=8)
    assert first.intent is not None
    controller.acknowledge_admission(
        first.intent.intent_id, admitted=True, occurred_monotonic=1011.1
    )
    controller.mark_running(first.intent.intent_id, occurred_monotonic=1011.2)

    later = controller.observe_camera(
        CameraNotice("gate", 60.0, 1060.0, "motion"), generation=8
    )

    assert later.reason is EpisodeDecisionReason.FOLLOWUP_RESERVED
    assert later.intent is not None
    assert later.intent.intent_id != first.intent.intent_id
    assert controller.intent(first.intent.intent_id) == first.intent
    controller.complete(first.intent.intent_id, occurred_monotonic=1061.0)


def test_stale_generation_cannot_reserve_work() -> None:
    controller = MotionEpisodeController("gate")
    controller.start_generation(2)

    decision = controller.observe_ema(_qualified("gate"), generation=1)

    assert decision.reason is EpisodeDecisionReason.STALE_GENERATION
    assert decision.intent is None


def test_cooldown_starts_only_after_completed_detection() -> None:
    controller = MotionEpisodeController("gate", cooldown_seconds=10.0)
    controller.start_generation(1)
    first = controller.observe_ema(_qualified("gate"), generation=1)
    assert first.intent is not None
    controller.acknowledge_admission(
        first.intent.intent_id,
        admitted=True,
        occurred_monotonic=1011.1,
    )
    controller.complete(first.intent.intent_id, occurred_monotonic=1012.0)

    during = controller.observe_camera(
        CameraNotice("gate", 13.0, 1013.0, "motion"),
        generation=1,
    )

    # Camera-only notices after completion reserve follow-up work so a second
    # intrusion is not swallowed while EMA is quiet.
    assert during.reason is EpisodeDecisionReason.FOLLOWUP_RESERVED
    assert during.intent is not None
    assert during.intent.intent_id != first.intent.intent_id


def test_completed_camera_request_cannot_cool_down_fresh_ema() -> None:
    controller = MotionEpisodeController(
        "gate", episode_gap_seconds=0.5, cooldown_seconds=10.0
    )
    controller.start_generation(1)
    first = controller.observe_camera(
        CameraNotice("gate", 10.0, 1010.0, "motion"), generation=1
    )
    assert first.intent is not None
    controller.acknowledge_admission(
        first.intent.intent_id, admitted=True, occurred_monotonic=1010.1
    )
    controller.complete(first.intent.intent_id, occurred_monotonic=1010.2)

    ema = controller.observe_ema(
        replace(_qualified("gate"), observed_monotonic=1011.0), generation=1
    )
    camera = controller.observe_camera(
        CameraNotice("gate", 11.1, 1011.1, "motion"), generation=1
    )

    assert ema.reason is EpisodeDecisionReason.REQUEST_RESERVED
    assert camera.reason is EpisodeDecisionReason.MERGED_WITH_REQUEST


def test_episode_transitions_explain_every_request_boundary() -> None:
    controller = MotionEpisodeController("gate")
    controller.start_generation(3)
    decision = controller.observe_ema(_qualified("gate"), generation=3)
    assert decision.intent is not None
    controller.acknowledge_admission(
        decision.intent.intent_id,
        admitted=True,
        occurred_monotonic=1011.1,
    )
    controller.mark_running(decision.intent.intent_id, occurred_monotonic=1011.2)
    controller.complete(decision.intent.intent_id, occurred_monotonic=1012.0)

    assert [item.reason for item in controller.transitions()] == [
        EpisodeDecisionReason.REQUEST_RESERVED,
        EpisodeDecisionReason.REQUEST_ADMITTED,
        EpisodeDecisionReason.REQUEST_RUNNING,
        EpisodeDecisionReason.REQUEST_COMPLETED,
    ]
    assert controller.snapshot()["decision_counts"] == {
        reason.value: (1 if reason in {
            EpisodeDecisionReason.REQUEST_RESERVED,
            EpisodeDecisionReason.REQUEST_ADMITTED,
            EpisodeDecisionReason.REQUEST_RUNNING,
            EpisodeDecisionReason.REQUEST_COMPLETED,
        } else 0)
        for reason in EpisodeDecisionReason
    }


def test_controller_replacement_namespaces_same_generation_and_sequence() -> None:
    first_controller = MotionEpisodeController("gate", incarnation_id="runtime-a")
    replacement = MotionEpisodeController("gate", incarnation_id="runtime-b")
    first_controller.start_generation(1)
    replacement.start_generation(1)

    first = first_controller.observe_ema(_qualified("gate"), generation=1)
    second = replacement.observe_ema(_qualified("gate"), generation=1)

    assert first.intent is not None
    assert second.intent is not None
    assert first.intent.episode_id == "gate:iruntime-a:g1:e1"
    assert second.intent.episode_id == "gate:iruntime-b:g1:e1"
    assert first.intent.intent_id != second.intent.intent_id
    assert first_controller.snapshot()["incarnation_id"] == "runtime-a"
    assert replacement.snapshot()["incarnation_id"] == "runtime-b"


def test_controller_incarnation_is_unique_by_default() -> None:
    first = MotionEpisodeController("gate")
    replacement = MotionEpisodeController("gate")

    assert first.incarnation_id != replacement.incarnation_id


def test_terminal_detector_failure_is_distinct_from_policy_abort() -> None:
    controller = MotionEpisodeController("gate")
    decision = controller.observe_ema(_qualified("gate"), generation=0)
    assert decision.intent is not None
    controller.acknowledge_admission(
        decision.intent.intent_id, admitted=True, occurred_monotonic=1011.1
    )
    controller.mark_running(decision.intent.intent_id, occurred_monotonic=1011.2)

    failed = controller.fail(
        decision.intent.intent_id, occurred_monotonic=1012.0
    )

    assert failed.reason is EpisodeDecisionReason.DETECTOR_FAILED
    snapshot = controller.snapshot()
    assert snapshot["request_status"] == "failed"
    assert snapshot["decision_counts"]["detector_failed"] == 1


def test_request_status_transitions_reject_illegal_predecessors() -> None:
    controller = MotionEpisodeController("gate")
    decision = controller.observe_ema(_qualified("gate"), generation=0)
    assert decision.intent is not None
    intent_id = decision.intent.intent_id
    controller.acknowledge_admission(
        intent_id, admitted=True, occurred_monotonic=1011.1
    )
    controller.mark_running(intent_id, occurred_monotonic=1011.2)
    controller.complete(intent_id, occurred_monotonic=1012.0)

    # Idempotent terminal completion remains allowed.
    again = controller.complete(intent_id, occurred_monotonic=1012.5)
    assert again.reason is EpisodeDecisionReason.REQUEST_COMPLETED
    assert controller.snapshot()["request_status"] == "completed"

    with pytest.raises(ValueError, match="invalid detection request transition"):
        controller.mark_running(intent_id, occurred_monotonic=1013.0)
    with pytest.raises(ValueError, match="invalid detection request transition"):
        controller.fail(intent_id, occurred_monotonic=1013.1)
    assert controller.snapshot()["request_status"] == "completed"


def test_distinct_later_track_reserves_bounded_followup_in_same_episode() -> None:
    controller = MotionEpisodeController("gate", minimum_followup_interval_seconds=1.0)
    controller.start_generation(1)
    first = controller.observe_ema(
        _qualified_region(track_id=1, region=(0.05, 0.1, 0.2, 0.4), started_at=10.0),
        generation=1,
    )
    assert first.intent is not None
    controller.acknowledge_admission(
        first.intent.intent_id, admitted=True, occurred_monotonic=1011.1
    )
    controller.complete(first.intent.intent_id, occurred_monotonic=1012.0)

    followup = controller.observe_ema(
        _qualified_region(track_id=2, region=(0.70, 0.1, 0.9, 0.5), started_at=14.0),
        generation=1,
    )

    assert followup.reason is EpisodeDecisionReason.FOLLOWUP_RESERVED
    assert followup.intent is not None
    assert followup.intent.episode_id == first.intent.episode_id
    assert followup.intent.intent_id.endswith(":request:2")


def test_aborted_followup_refunds_followup_budget() -> None:
    controller = MotionEpisodeController(
        "gate", maximum_followups=1, minimum_followup_interval_seconds=0.0
    )
    controller.start_generation(1)
    first = controller.observe_ema(
        _qualified_region(track_id=1, region=(0.05, 0.1, 0.2, 0.4), started_at=10.0),
        generation=1,
    )
    assert first.intent is not None
    controller.acknowledge_admission(
        first.intent.intent_id, admitted=True, occurred_monotonic=1011.1
    )
    controller.complete(first.intent.intent_id, occurred_monotonic=1012.0)
    rejected = controller.observe_ema(
        _qualified_region(track_id=2, region=(0.70, 0.1, 0.9, 0.5), started_at=14.0),
        generation=1,
    )
    assert rejected.intent is not None
    controller.acknowledge_admission(
        rejected.intent.intent_id, admitted=False, occurred_monotonic=1015.1
    )

    retry = controller.observe_ema(
        _qualified_region(track_id=2, region=(0.70, 0.1, 0.9, 0.5), started_at=16.0),
        generation=1,
    )

    assert retry.reason is EpisodeDecisionReason.FOLLOWUP_RESERVED
    assert retry.intent is not None
    assert controller.snapshot()["followup_count"] == 1


def test_configured_five_minute_limit_applies_only_to_ema_admissions() -> None:
    controller = MotionEpisodeController(
        "gate", episode_gap_seconds=5.0, maximum_ema_requests_5m=2
    )
    controller.start_generation(1)
    qualified = _qualified("gate")
    for index, observed in enumerate((1011.0, 1051.0), start=1):
        decision = controller.observe_ema(
            replace(
                qualified,
                captured_at=observed - 1000.0,
                observed_monotonic=observed,
            ),
            generation=1,
        )
        assert decision.intent is not None
        controller.acknowledge_admission(
            decision.intent.intent_id,
            admitted=True,
            occurred_monotonic=observed + 0.1,
        )
        controller.complete(
            decision.intent.intent_id, occurred_monotonic=observed + 0.2
        )

    limited = controller.observe_ema(
        replace(qualified, captured_at=91.0, observed_monotonic=1091.0),
        generation=1,
    )
    camera = controller.observe_camera(
        CameraNotice("gate", 92.0, 1092.0, "motion"), generation=1
    )

    assert limited.reason is EpisodeDecisionReason.EMA_RATE_LIMITED
    assert camera.reason is EpisodeDecisionReason.REQUEST_RESERVED
    assert camera.intent is not None
    assert camera.intent.primary_source.value == "camera"


def test_same_track_cannot_create_followup_request() -> None:
    controller = MotionEpisodeController("gate", minimum_followup_interval_seconds=0.0)
    controller.start_generation(1)
    first = controller.observe_ema(
        _qualified_region(track_id=1, region=(0.05, 0.1, 0.2, 0.4), started_at=10.0),
        generation=1,
    )
    assert first.intent is not None
    controller.acknowledge_admission(
        first.intent.intent_id, admitted=True, occurred_monotonic=1011.1
    )
    controller.link_incident(41)
    controller.complete(first.intent.intent_id, occurred_monotonic=1012.0)

    duplicate = controller.observe_ema(
        _qualified_region(track_id=1, region=(0.08, 0.1, 0.23, 0.4), started_at=14.0),
        generation=1,
    )

    assert duplicate.reason is EpisodeDecisionReason.FOLLOWUP_DUPLICATE


def _admit_and_complete(controller, decision, at: float) -> None:
    assert decision.intent is not None
    controller.acknowledge_admission(
        decision.intent.intent_id, admitted=True, occurred_monotonic=at
    )
    controller.complete(decision.intent.intent_id, occurred_monotonic=at + 0.1)


def test_unresolved_episode_live_probes_same_track_through_cooldown() -> None:
    # One continuous motion track (a person walking through a dark room) must
    # keep being rechecked while no incident exists, even inside cooldown.
    controller = MotionEpisodeController(
        "foyer",
        cooldown_seconds=20.0,
        maximum_ema_requests_5m=2,
        maximum_live_probes=2,
        live_probe_interval_seconds=3.0,
    )
    controller.start_generation(1)

    def observe(started_at: float):
        return controller.observe_ema(
            _qualified_region(
                camera="foyer",
                track_id=1,
                region=(0.16, 0.48, 0.20, 0.65),
                started_at=started_at,
            ),
            generation=1,
        )

    first = observe(10.0)
    assert first.reason is EpisodeDecisionReason.REQUEST_RESERVED
    _admit_and_complete(controller, first, 1011.1)

    probe = observe(14.0)
    assert probe.reason is EpisodeDecisionReason.FOLLOWUP_RESERVED
    assert probe.intent is not None
    assert probe.intent.live_probe is True
    assert probe.intent.followup is True
    assert probe.intent.episode_id == first.intent.episode_id
    _admit_and_complete(controller, probe, 1015.1)

    too_soon = observe(15.0)
    assert too_soon.reason is EpisodeDecisionReason.FOLLOWUP_RATE_LIMITED

    second_probe = observe(18.0)
    assert second_probe.intent is not None
    assert second_probe.intent.live_probe is True
    _admit_and_complete(controller, second_probe, 1019.1)

    exhausted = observe(22.0)
    assert exhausted.reason is EpisodeDecisionReason.FOLLOWUP_DUPLICATE
    snapshot = controller.snapshot()
    assert snapshot["live_probe_count"] == 2
    assert snapshot["followup_count"] == 0

    # Probes do not consume the camera's five-minute EMA trigger budget.
    later = controller.observe_ema(
        _qualified_region(
            camera="foyer",
            track_id=9,
            region=(0.6, 0.5, 0.8, 0.9),
            started_at=70.0,
        ),
        generation=1,
    )
    assert later.reason is EpisodeDecisionReason.REQUEST_RESERVED
    assert later.intent is not None
    assert later.intent.live_probe is False


def test_linked_incident_stops_live_probes() -> None:
    controller = MotionEpisodeController(
        "foyer", cooldown_seconds=20.0, live_probe_interval_seconds=3.0
    )
    controller.start_generation(1)
    first = controller.observe_ema(
        _qualified_region(
            camera="foyer", track_id=1, region=(0.1, 0.4, 0.2, 0.7), started_at=10.0
        ),
        generation=1,
    )
    assert first.intent is not None
    controller.acknowledge_admission(
        first.intent.intent_id, admitted=True, occurred_monotonic=1011.1
    )
    controller.link_incident(83443)
    controller.complete(first.intent.intent_id, occurred_monotonic=1011.2)

    same_track = controller.observe_ema(
        _qualified_region(
            camera="foyer", track_id=1, region=(0.12, 0.4, 0.22, 0.7), started_at=14.0
        ),
        generation=1,
    )

    assert same_track.reason is EpisodeDecisionReason.FOLLOWUP_DUPLICATE
    assert controller.snapshot()["live_probe_count"] == 0


def test_aborted_live_probe_refunds_probe_budget() -> None:
    controller = MotionEpisodeController(
        "foyer", maximum_live_probes=1, live_probe_interval_seconds=3.0
    )
    controller.start_generation(1)

    def observe(started_at: float):
        return controller.observe_ema(
            _qualified_region(
                camera="foyer", track_id=1, region=(0.1, 0.4, 0.2, 0.7),
                started_at=started_at,
            ),
            generation=1,
        )

    _admit_and_complete(controller, observe(10.0), 1011.1)
    rejected = observe(14.0)
    assert rejected.intent is not None and rejected.intent.live_probe
    assert controller.snapshot()["live_probe_count"] == 1
    controller.acknowledge_admission(
        rejected.intent.intent_id, admitted=False, occurred_monotonic=1015.1
    )

    assert controller.snapshot()["live_probe_count"] == 0


def test_camera_only_notice_after_completion_reserves_followup() -> None:
    controller = MotionEpisodeController("gate", episode_gap_seconds=30.0)
    controller.start_generation(1)
    first = controller.observe_camera(
        CameraNotice("gate", 10.0, 1010.0, "motion"), generation=1
    )
    assert first.intent is not None
    controller.acknowledge_admission(
        first.intent.intent_id, admitted=True, occurred_monotonic=1010.1
    )
    controller.complete(first.intent.intent_id, occurred_monotonic=1010.2)

    second = controller.observe_camera(
        CameraNotice("gate", 11.0, 1011.0, "motion"), generation=1
    )
    third = controller.observe_camera(
        CameraNotice("gate", 11.5, 1011.5, "motion"), generation=1
    )

    assert second.reason is EpisodeDecisionReason.FOLLOWUP_RESERVED
    assert second.intent is not None
    assert second.intent.intent_id != first.intent.intent_id
    assert third.reason is EpisodeDecisionReason.MERGED_WITH_REQUEST
    assert third.intent is not None
    assert third.intent.intent_id == second.intent.intent_id


def test_motion_inactive_clears_terminal_episode() -> None:
    controller = MotionEpisodeController("gate", episode_gap_seconds=30.0)
    controller.start_generation(1)
    first = controller.observe_camera(
        CameraNotice("gate", 10.0, 1010.0, "motion"), generation=1
    )
    assert first.intent is not None
    controller.acknowledge_admission(
        first.intent.intent_id, admitted=True, occurred_monotonic=1010.1
    )
    controller.complete(first.intent.intent_id, occurred_monotonic=1010.2)
    controller.note_motion_inactive(observed_monotonic=1010.3, generation=1)

    with controller._lock:
        assert controller._episode is None

    second = controller.observe_camera(
        CameraNotice("gate", 10.4, 1010.4, "motion"), generation=1
    )
    assert second.reason is EpisodeDecisionReason.REQUEST_RESERVED
    assert second.intent is not None
    assert second.intent.followup is False


def test_qualified_motion_after_camera_clears_gets_a_fresh_check() -> None:
    controller = MotionEpisodeController("gate", cooldown_seconds=20)
    first = controller.observe_camera(CameraNotice("gate", 3, 1003, "motion"), generation=0)
    controller.acknowledge_admission(first.intent.intent_id, admitted=True, occurred_monotonic=1003.1)
    controller.complete(first.intent.intent_id, occurred_monotonic=1003.2)
    controller.note_motion_inactive(observed_monotonic=1004, generation=0)
    second = controller.observe_ema(_qualified(), generation=0)
    assert second.reason == EpisodeDecisionReason.REQUEST_RESERVED
    assert second.intent.sources == ("ema",)


def test_claim_during_inference_queues_one_new_check_without_mutating_running_work() -> None:
    controller = MotionEpisodeController("gate")
    first = controller.observe_ema(_qualified(), generation=0).intent
    controller.acknowledge_admission(first.intent_id, admitted=True, occurred_monotonic=1011.1)
    controller.mark_running(first.intent_id, occurred_monotonic=1011.2)
    notice = CameraNotice("gate", 11.3, 1011.3, "RuleEngine/VehicleDetect")
    late = controller.observe_camera(notice, generation=0)
    assert late.reason == EpisodeDecisionReason.FOLLOWUP_RESERVED
    assert late.intent.intent_id != first.intent_id
    assert controller.intent(first.intent_id) == first
    controller.acknowledge_admission(late.intent.intent_id, admitted=True, occurred_monotonic=1011.4)
    controller.complete(first.intent_id, occurred_monotonic=1011.5)
    assert controller.snapshot()["request_status"] == "admitted"
    controller.mark_running(late.intent.intent_id, occurred_monotonic=1011.6)
    assert controller.observe_camera(notice, generation=0).reason == EpisodeDecisionReason.MERGED_WITH_REQUEST
    controller.complete(late.intent.intent_id, occurred_monotonic=1011.8)
    later = controller.observe_camera(CameraNotice("gate", 19, 1019, "motion"), generation=0)
    assert later.intent.camera_notice.topic == "motion"
    assert later.intent.sources == ("camera",)
    assert later.intent.ema is None


def test_onvif_clear_does_not_reset_visual_track_coverage() -> None:
    controller = MotionEpisodeController("gate")
    ema = _qualified_region(track_id=8, region=(.1, .1, .4, .4), started_at=10)
    first = controller.observe_ema(ema, generation=0).intent
    controller.acknowledge_admission(first.intent_id, admitted=True, occurred_monotonic=1011.1)
    controller.observe_camera(CameraNotice("gate", 11.2, 1011.2, "motion"), generation=0)
    controller.complete(first.intent_id, occurred_monotonic=1011.5)
    controller.link_incident(42)
    controller.note_motion_inactive(observed_monotonic=1012, generation=0)
    same = controller.observe_ema(replace(ema, captured_at=14, observed_monotonic=1014), generation=0)
    assert same.reason == EpisodeDecisionReason.FOLLOWUP_DUPLICATE
    assert controller.active_incident_event_id() == 42


def test_a_weak_pass_still_qualifies_in_the_default_window() -> None:
    policy = _policy(warmup_seconds=0, grace_seconds=1.5)
    signal = EmaSignalConditioner("gate")
    for at in (1, 1.5, 2):
        signal.evaluate(_result(0, accepted=False), at, at, policy, detection_enabled=True)
    decisions = [
        signal.evaluate(_result(.61), at, at, policy, detection_enabled=True)
        for at in (10, 10.5, 11, 11.5)
    ]
    assert all(item.qualified is None for item in decisions[:-1])
    assert decisions[-1].qualified is not None
    assert decisions[-1].result.features["security_verification_reason"] == "persistent_ema"


def test_queued_visitor_does_not_borrow_next_visitors_notice_or_link() -> None:
    controller = MotionEpisodeController("gate")
    first = controller.observe_ema(_qualified(), generation=0).intent
    controller.acknowledge_admission(first.intent_id, admitted=True, occurred_monotonic=1011.1)
    second = controller.observe_camera(
        CameraNotice("gate", 17, 1017, "RuleEngine/PeopleDetect"), generation=0
    ).intent
    assert first.episode_id != second.episode_id
    assert controller.intent(first.intent_id).camera_notice is None
    controller.acknowledge_admission(second.intent_id, admitted=True, occurred_monotonic=1017.1)
    controller.mark_running(first.intent_id, occurred_monotonic=1018)
    assert not controller.link_incident(12, expected_sequence=controller.current_sequence(first.intent_id))
    controller.complete(first.intent_id, occurred_monotonic=1018.2)
    assert controller.intent(second.intent_id).camera_notice.categories == ("person",)
    assert controller.active_incident_event_id() is None


def test_distinct_later_visitor_in_same_doorway_bypasses_repeat_cooldown() -> None:
    controller = MotionEpisodeController("gate", cooldown_seconds=20)
    def arrive(track, time):
        return controller.observe_ema(
            _qualified_region(track_id=track, region=(.1, .1, .4, .4), started_at=time),
            generation=0,
        )
    _admit_and_complete(controller, arrive(1, 10), 1011.1)
    controller.link_incident(16)
    assert arrive(1, 14).reason is EpisodeDecisionReason.FOLLOWUP_DUPLICATE
    second = arrive(2, 18)
    assert second.reason is EpisodeDecisionReason.FOLLOWUP_RESERVED
    assert not second.intent.live_probe


@pytest.mark.parametrize("running", [False, True])
def test_clear_while_busy_separates_the_next_visual_arrival(running) -> None:
    controller = MotionEpisodeController("gate")
    first = controller.observe_camera(
        CameraNotice("gate", 11, 1011, "RuleEngine/PeopleDetect"), generation=0,
    ).intent
    controller.acknowledge_admission(first.intent_id, admitted=True, occurred_monotonic=1011.1)
    if running:
        controller.mark_running(first.intent_id, occurred_monotonic=1011.2)
    controller.note_motion_inactive(observed_monotonic=1011.5, generation=0)
    arrival = controller.observe_ema(
        _qualified_region(track_id=8, region=(.1, .1, .4, .4), started_at=12), generation=0,
    )
    assert arrival.intent.intent_id != first.intent_id
    assert arrival.intent.sources == ("ema",)
    assert controller.intent(first.intent_id).camera_notice.categories == ("person",)
    assert not controller.link_incident(99, expected_sequence=controller.current_sequence(first.intent_id))
    controller.complete(first.intent_id, occurred_monotonic=1013.2)
    assert controller.active_incident_event_id() is None


@pytest.mark.parametrize(("capture", "arrival", "joined"), [(13.3, 1010.3, False), (10.3, 1013, True)])
def test_queued_camera_joins_by_normalized_evidence_time(capture, arrival, joined) -> None:
    controller = MotionEpisodeController("gate")
    notice = CameraNotice("gate", 10, 1010, "RuleEngine/PeopleDetect")
    first = controller.observe_camera(notice, generation=0).intent
    controller.acknowledge_admission(first.intent_id, admitted=True, occurred_monotonic=1010.1)
    ema = _qualified_region(track_id=4, region=(.1, .1, .4, .4), started_at=capture - 1)
    decision = controller.observe_ema(replace(ema, observed_monotonic=arrival), generation=0)
    assert (decision.intent.intent_id == first.intent_id) is joined
    assert (decision.intent.camera_notice == notice) is joined
    assert (controller.intent(first.intent_id).ema is not None) is joined


@pytest.mark.parametrize("budget", ["episode", "camera"])
def test_first_visual_region_after_camera_check_respects_work_limits(budget) -> None:
    controller = MotionEpisodeController(
        "gate", maximum_ema_requests_5m=1 if budget == "camera" else 3,
        maximum_followups=1 if budget == "episode" else 2,
    )
    for track, at in enumerate((10, 15), 1):
        first = controller.observe_camera(CameraNotice("gate", at, 1000 + at, "motion"), generation=0)
        _admit_and_complete(controller, first, 1000.1 + at)
        ema = _qualified_region(track_id=track, region=(.1 * track, .2, .2 * track, .4), started_at=at)
        later = controller.observe_ema(ema, generation=0)
        if track == 1:
            assert later.reason == EpisodeDecisionReason.FOLLOWUP_RESERVED
            _admit_and_complete(controller, later, 1001.1 + at)
    assert later.reason == (
        EpisodeDecisionReason.EMA_RATE_LIMITED if budget == "camera"
        else EpisodeDecisionReason.FOLLOWUP_LIMIT_REACHED
    )
    assert controller.snapshot()["followup_count"] == 1


def test_intervening_camera_notice_cannot_hide_a_return_to_the_same_door() -> None:
    controller = MotionEpisodeController("gate")
    region = (.1, .2, .4, .6)
    first = controller.observe_ema(_qualified_region(track_id=1, region=region, started_at=10), generation=0)
    _admit_and_complete(controller, first, 1011.1)
    notice = controller.observe_camera(CameraNotice("gate", 15, 1015, "motion"), generation=0)
    _admit_and_complete(controller, notice, 1015.1)
    later = controller.observe_ema(_qualified_region(track_id=2, region=region, started_at=15), generation=0)
    assert later.reason == EpisodeDecisionReason.FOLLOWUP_RESERVED
    assert later.intent.sources == ("camera", "ema")


@pytest.mark.parametrize("queued", [True, False])
def test_clear_separates_old_evidence_but_allows_new_visual_notice_pair(queued) -> None:
    controller = MotionEpisodeController("gate")
    first = controller.observe_ema(
        _qualified_region(track_id=1, region=(.1, .1, .5, .5), started_at=10), generation=0,
    )
    _admit_and_complete(controller, first, 1011.1)
    controller.note_motion_inactive(observed_monotonic=1012, generation=0)
    second = controller.observe_ema(
        _qualified_region(track_id=2, region=(.1, .1, .5, .5), started_at=15), generation=0,
    ).intent
    controller.acknowledge_admission(second.intent_id, admitted=True, occurred_monotonic=1016.1)
    if not queued:
        controller.complete(second.intent_id, occurred_monotonic=1016.2)
    joined = controller.observe_camera(CameraNotice("gate", 16.3, 1016.3, "motion"), generation=0)
    assert joined.intent.ema == second.ema
    assert joined.intent.sources == ("camera", "ema")


@pytest.mark.parametrize("clear", [False, True])
@pytest.mark.parametrize("queued", [False, True])
def test_late_generic_uses_last_qualified_position_and_respects_clears(clear, queued) -> None:
    controller = MotionEpisodeController("gate")
    matches = []
    controller.on_agreement = lambda _, at, matched: matches.append(matched)
    old = _qualified_region(track_id=1, region=(.1, .1, .5, .3), started_at=9)
    new = _qualified_region(track_id=1, region=(.1, .6, .5, .9), started_at=11)
    first = controller.observe_ema(old, generation=0)
    if queued:
        controller.acknowledge_admission(first.intent.intent_id, admitted=True, occurred_monotonic=1010.1)
    else:
        _admit_and_complete(controller, first, 1010.1)
    update = controller.observe_ema(new, generation=0)
    assert update.reason == (
        EpisodeDecisionReason.MERGED_WITH_REQUEST if queued else EpisodeDecisionReason.FOLLOWUP_DUPLICATE
    )
    assert first.intent.ema == old
    if clear:
        controller.note_motion_inactive(observed_monotonic=1012.1, generation=0)
    later = controller.observe_camera(CameraNotice("gate", 12.3, 1012.3, "motion"), generation=0)
    assert later.intent.ema == (None if clear else new)
    if queued:
        assert controller.intent(first.intent.intent_id).ema == old
    _admit_and_complete(controller, later, 1012.4)
    assert matches == ([False] if clear else [False, True])


def test_distinct_queued_visual_tracks_keep_their_own_qualified_frames() -> None:
    controller = MotionEpisodeController("gate")
    camera = controller.observe_camera(CameraNotice("gate", 10.3, 1010.3, "motion"), generation=0)
    controller.acknowledge_admission(camera.intent.intent_id, admitted=True, occurred_monotonic=1010.4)
    first = _qualified_region(track_id=1, region=(.1, .1, .5, .3), started_at=10)
    second = _qualified_region(track_id=2, region=(.6, .6, .9, .9), started_at=11.6)
    assert controller.observe_ema(first, generation=0).reason == EpisodeDecisionReason.MERGED_WITH_REQUEST
    later = controller.observe_ema(second, generation=0)
    assert later.reason == EpisodeDecisionReason.FOLLOWUP_RESERVED
    assert later.intent.ema == second
    assert later.intent.sources == ("ema",)
    assert controller.intent(camera.intent.intent_id).ema == first


@pytest.mark.parametrize("state", ["queued", "running", "completed"])
def test_disjoint_followup_during_cooldown_is_independent_of_worker_speed(state) -> None:
    controller = MotionEpisodeController("drive", cooldown_seconds=20)

    def observe(track, at, region):
        return controller.observe_ema(
            _qualified_region(camera="drive", track_id=track, region=region, started_at=at - 1),
            generation=0,
        )

    _admit_and_complete(controller, observe(1, 6, (.7, .1, .9, .3)), 1006.1)
    second = observe(2, 11, (.1, .1, .4, .3))
    key = second.intent.intent_id
    controller.acknowledge_admission(key, admitted=True, occurred_monotonic=1011.1)
    if state == "running":
        controller.mark_running(key, occurred_monotonic=1011.2)
    elif state == "completed":
        controller.complete(key, occurred_monotonic=1011.2)
    third = observe(3, 12.6, (.1, .6, .4, .9))
    assert third.reason is EpisodeDecisionReason.FOLLOWUP_RESERVED
    assert third.intent.ema.captured_at == 12.6
    assert controller.snapshot()["followup_count"] == 2


@pytest.mark.parametrize("camera_first, joined", [(True, False), (True, True), (False, True), (False, False)])
def test_generic_notice_follows_one_track_into_an_unchecked_area(camera_first, joined) -> None:
    controller = MotionEpisodeController("drive")
    upper = (.1, .1, .4, .3)

    def arrive(camera, at):
        if camera:
            return controller.observe_camera(CameraNotice("drive", at, 1000 + at, "motion"), generation=0)
        inside = _qualified_region(camera="drive", track_id=1, region=upper, started_at=at - 1)
        return controller.observe_ema(inside, generation=0)

    first = arrive(camera_first, 10)
    key = first.intent.intent_id
    controller.acknowledge_admission(key, admitted=True, occurred_monotonic=1010.1)
    if joined:
        assert arrive(not camera_first, 10.8).reason is EpisodeDecisionReason.MERGED_WITH_REQUEST
    if joined or camera_first:
        controller.mark_camera_covered(key, [upper], 1)
    controller.complete(key, occurred_monotonic=1010.9 if joined else 1010.2)
    if not joined:
        second = arrive(not camera_first, 10.8)
        if camera_first:
            assert second.reason is EpisodeDecisionReason.FOLLOWUP_DUPLICATE
        else:
            controller.mark_camera_covered(second.intent.intent_id, [upper], 1)
            _admit_and_complete(controller, second, 1010.9)
    moved = _qualified_region(camera="drive", track_id=1, region=(.1, .6, .4, .9), started_at=11.4)
    later = controller.observe_ema(moved, generation=0)
    assert later.reason is EpisodeDecisionReason.FOLLOWUP_RESERVED
    assert later.intent.ema == moved
    assert later.intent.sources == ("camera", "ema")


@pytest.mark.parametrize("queued", [True, False])
def test_pass_through_the_edge_of_a_checked_region_does_not_extend_its_coverage(queued) -> None:
    controller = MotionEpisodeController("drive")
    key = controller.observe_camera(CameraNotice("drive", 10, 1010, "motion"), generation=0).intent.intent_id
    controller.acknowledge_admission(key, admitted=True, occurred_monotonic=1010.1)

    def position(at, y):
        frame = _qualified_region(camera="drive", track_id=1, region=(.1, y, .4, y + .2), started_at=at - 1)
        return controller.observe_ema(frame, generation=0)

    original = position(10.8, .1).intent
    if not queued:
        controller.mark_camera_covered(key, [(.1, .1, .4, .3)], 1)
        controller.complete(key, occurred_monotonic=1010.9)
    assert position(11.3, .21).reason is EpisodeDecisionReason.FOLLOWUP_DUPLICATE
    entered = position(11.8, .32)
    assert entered.reason is EpisodeDecisionReason.FOLLOWUP_RESERVED
    assert entered.intent.sources == ("camera", "ema")
    if queued:
        assert controller.intent(key) == original


def test_rate_limited_track_cannot_replace_the_queued_frame_during_camera_merge() -> None:
    controller = MotionEpisodeController("drive", maximum_ema_requests_5m=1)
    first = _qualified_region(camera="drive", track_id=1, region=(.1, .1, .4, .3), started_at=10)
    queued = controller.observe_ema(first, generation=0)
    controller.acknowledge_admission(queued.intent.intent_id, admitted=True, occurred_monotonic=1011.1)
    second = _qualified_region(camera="drive", track_id=2, region=(.6, .6, .9, .9), started_at=11.6)
    assert controller.observe_ema(second, generation=0).reason is EpisodeDecisionReason.EMA_RATE_LIMITED
    notice = controller.observe_camera(CameraNotice("drive", 12.7, 1012.7, "motion"), generation=0)
    assert notice.intent.intent_id == queued.intent.intent_id
    assert notice.intent.ema == first


@pytest.mark.parametrize("separate", [True, False])
def test_a_measured_camera_region_only_covers_its_own_activity(separate) -> None:
    controller = MotionEpisodeController("gate")
    first = controller.observe_camera(CameraNotice("gate", 10, 1010, "motion"), generation=0)
    upper = (.1, .1, .4, .3)
    controller.mark_camera_covered(first.intent.intent_id, [upper], 1)
    _admit_and_complete(controller, first, 1010.1)
    controller.link_incident(42)
    lower = (.1, .6, .5, .9)
    seen = _qualified_region(track_id=2 if separate else 1, region=lower if separate else upper, started_at=10.9)
    decision = controller.observe_ema(seen, generation=0)
    if separate:
        assert decision.reason == EpisodeDecisionReason.FOLLOWUP_RESERVED
        assert decision.intent.sources == ("camera", "ema")
    else:
        assert decision.reason == EpisodeDecisionReason.FOLLOWUP_DUPLICATE
        controller.note_motion_inactive(observed_monotonic=1012, generation=0)
        same = replace(seen, captured_at=13.5, observed_monotonic=1013.5)
        assert controller.observe_ema(same, generation=0).reason == EpisodeDecisionReason.FOLLOWUP_DUPLICATE
