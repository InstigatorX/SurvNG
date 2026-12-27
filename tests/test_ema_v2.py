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
    policy = _policy(warmup_seconds=0.0)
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


def test_long_grace_period_retains_enough_samples_to_qualify() -> None:
    conditioner = EmaSignalConditioner("gate")
    policy = _policy(
        warmup_seconds=0.0,
        grace_seconds=5.0,
        minimum_consecutive=3,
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
        conditioner.evaluate(_result(0.8), at, at, policy, detection_enabled=True)
        for at in (10.0, 10.5, 11.0, 11.5, 12.0, 12.5, 13.0, 13.5, 14.0, 14.5, 15.0)
    ]

    assert decisions[-1].action is EmaSignalAction.QUALIFIED
    assert decisions[-1].qualifying_samples == 11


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

    assert later.reason is EpisodeDecisionReason.MERGED_WITH_REQUEST
    assert later.intent is not None
    assert later.intent.intent_id == first.intent.intent_id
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


def test_completed_camera_request_cools_down_only_ema_rescue() -> None:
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

    assert ema.reason is EpisodeDecisionReason.COOLDOWN_ACTIVE
    assert camera.reason is EpisodeDecisionReason.REQUEST_RESERVED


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


_TAPO_TOPIC = "tns1:RuleEngine/CellMotionDetector/Motion"


def _tapo_motion(second: int, rule: str = "MyMotionDetectorRule") -> str:
    return (
        f'<tt:Message UtcTime="2026-12-01T16:43:{second:02d}Z" PropertyOperation="Changed">'
        f'<tt:Source><tt:SimpleItem Name="Rule" Value="{rule}"/></tt:Source>'
        '<tt:Data><tt:SimpleItem Name="IsMotion" Value="true"/></tt:Data></tt:Message>'
    )


class _InstantChecks:
    """A controller whose checks finish 0.2 s after they start."""

    def __init__(self, *, incident: bool = False) -> None:
        self.controller = MotionEpisodeController("gate")
        self.controller.start_generation(1)
        self.incident = incident

    def notice(self, at: float, message: str, *, topic: str = _TAPO_TOPIC, fail: bool = False, manual: bool = False) -> bool:
        decision = self.controller.observe_camera(
            CameraNotice("gate", at, 1000.0 + at, topic, message, manual=manual), generation=1
        )
        if decision.reason not in {
            EpisodeDecisionReason.REQUEST_RESERVED, EpisodeDecisionReason.FOLLOWUP_RESERVED,
        }:
            assert decision.reason is EpisodeDecisionReason.FOLLOWUP_RATE_LIMITED
            return False
        assert decision.intent is not None
        intent_id = decision.intent.intent_id
        self.controller.acknowledge_admission(intent_id, admitted=True, occurred_monotonic=1000.1 + at)
        finish = self.controller.fail if fail else self.controller.complete
        finish(intent_id, occurred_monotonic=1000.2 + at)
        if self.incident:
            self.controller.link_incident(7)
        return True

    def run(self, seconds: range, **options: object) -> list[int]:
        return [at for at in seconds if self.notice(at, _tapo_motion(at), **options)]


@pytest.mark.parametrize("incident", [False, True])
def test_a_repeated_camera_notice_is_paced_while_motion_lasts(incident) -> None:
    assert _InstantChecks(incident=incident).run(range(25)) == [0, 1, 4, 7, 10, 13, 16, 19, 22]


def test_motion_after_an_end_is_checked_at_once() -> None:
    checks = _InstantChecks(incident=True)
    checks.run(range(5))
    checks.controller.note_motion_inactive(observed_monotonic=1005.0, generation=1)
    assert checks.run(range(5, 8)) == [5, 6]


def test_an_end_during_a_check_still_ends_the_repeats() -> None:
    checks = _InstantChecks()
    checks.run(range(4))
    decision = checks.controller.observe_camera(
        CameraNotice("gate", 4, 1004.0, _TAPO_TOPIC, _tapo_motion(4)), generation=1
    )
    assert decision.intent is not None
    checks.controller.acknowledge_admission(decision.intent.intent_id, admitted=True, occurred_monotonic=1004.1)
    checks.controller.note_motion_inactive(observed_monotonic=1004.5, generation=1)
    checks.controller.complete(decision.intent.intent_id, occurred_monotonic=1004.8)
    assert checks.notice(5, _tapo_motion(5))


def test_another_rule_or_topic_is_not_a_repeat() -> None:
    checks = _InstantChecks(incident=True)
    assert checks.run(range(5)) == [0, 1, 4]
    assert checks.notice(5, _tapo_motion(5, rule="Driveway"))
    assert not checks.notice(6, _tapo_motion(6))
    assert checks.notice(6.5, _tapo_motion(6), topic="tns1:RuleEngine/PeopleDetector/People")


def test_a_notice_that_began_during_another_check_gets_its_own_check() -> None:
    checks = _InstantChecks(incident=True)
    checks.run(range(4))
    people = "tns1:RuleEngine/PeopleDetector/People"
    running = checks.controller.observe_camera(
        CameraNotice("gate", 4, 1004.0, _TAPO_TOPIC, _tapo_motion(4)), generation=1
    )
    assert running.intent is not None
    checks.controller.acknowledge_admission(running.intent.intent_id, admitted=True, occurred_monotonic=1004.1)
    for at in (5, 6, 7):
        merged = checks.controller.observe_camera(
            CameraNotice("gate", at, 1000.0 + at, people, _tapo_motion(at)), generation=1
        )
        assert merged.reason is EpisodeDecisionReason.MERGED_WITH_REQUEST
    checks.controller.complete(running.intent.intent_id, occurred_monotonic=1007.5)
    assert checks.notice(8, _tapo_motion(8), topic=people)
    assert not checks.notice(9, _tapo_motion(9), topic=people)


def test_a_refused_camera_request_does_not_hold_back_the_next_notice() -> None:
    checks = _InstantChecks()
    checks.run(range(4))
    refused = checks.controller.observe_camera(
        CameraNotice("gate", 4, 1004.0, _TAPO_TOPIC, _tapo_motion(4)), generation=1
    )
    assert refused.intent is not None
    checks.controller.acknowledge_admission(refused.intent.intent_id, admitted=False, occurred_monotonic=1004.1)
    assert checks.notice(5, _tapo_motion(5))


def test_spaced_notices_and_failed_or_manual_checks_are_not_paced() -> None:
    assert _InstantChecks(incident=True).run(range(0, 40, 4)) == list(range(0, 40, 4))
    assert _InstantChecks().run(range(6), fail=True) == list(range(6))
    assert _InstantChecks(incident=True).run(range(6), manual=True) == list(range(6))
