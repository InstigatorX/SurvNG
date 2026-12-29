from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import pytest

from survng.app.events import EventStore
from survng.app.motion import MotionQualificationResult
from survng.app.motion_analysis import FairMotionAnalysisLimiter
from survng.app.motion_analysis_service import (
    ANALYSIS_SLOT_WAKEUP,
    MotionAnalysisService,
    MotionFrameSubmission,
)
from survng.app.config import CameraTransitionRoute, MotionQualificationConfig
from survng.app.detection_watch import RouteDetectionWatch
from survng.app.ema_v2 import (
    CameraNotice,
    DetectionIntent,
    EmaPolicy,
    EpisodeDecision,
    EpisodeDecisionReason,
    MotionSource,
)
from survng.app.motion_events import MotionEventCoordinator
from survng.app.motion_ingress import MotionEventIngressService
from survng.app.motion_topics import SPEECH_TOPIC
from survng.app.motion_pipeline import (
    MotionContext,
    MotionDebugSnapshotStore,
    MotionPipelineFactory,
    adaptive_motion_stage_configs,
    build_builtin_motion_registry,
)


def _hooks(
    *,
    run_pipeline: Mock | None = None,
    with_source_evidence: Mock | None = None,
    publish_event: Mock | None = None,
    set_last_motion_at: Mock | None = None,
    increment_stat: Mock | None = None,
    trigger_mode: str = "camera_rescue",
    execute_continuous: Mock | None = None,
    preprocessor_implementation: str = "gray_blur",
    reset_temporal_runtime: Mock | None = None,
) -> SimpleNamespace:
    qualification = Mock()
    qualification.frame_analysis_required.return_value = True
    qualification.settings.return_value = (trigger_mode, "balanced", 320)
    qualification.preprocessor_implementation.return_value = preprocessor_implementation
    qualification.continuous_primary_required.return_value = True
    qualification.continuous_primary_due.return_value = True
    qualification.run_pipeline = run_pipeline or Mock()
    qualification.pipeline_generation.return_value = 1
    qualification.illumination_filter_enabled.return_value = False
    qualification.trigger_mode.return_value = trigger_mode
    qualification.with_source_evidence = with_source_evidence or Mock()
    qualification.visual_backup_settings.return_value = {
            "grace_seconds": 2.0,
            "minimum_score": 0.7,
            "minimum_consecutive": 3,
            "cooldown_seconds": 20.0,
            "maximum_triggers_5m": 3,
        }
    qualification.visual_backup_policy.return_value = EmaPolicy(
            warmup_seconds=10.0,
            grace_seconds=2.0,
            minimum_score=0.7,
            score_margin=0.15,
            minimum_consecutive=3,
            cooldown_seconds=20.0,
            maximum_triggers_5m=3,
            sample_fps=5.0,
            background_fps=2.0,
        )
    qualification.suppression_verification_rate.return_value = 0.0
    qualification.reset_runtime = reset_temporal_runtime or Mock()
    state = Mock()
    state.detection_enabled.return_value = True
    state.lifecycle_generation.return_value = 0
    state.publish_event = publish_event or Mock()
    state.set_last_motion_at = set_last_motion_at or Mock()
    state.increment_stat = increment_stat or Mock()
    media = Mock()
    media.sample_rejected_motion.return_value = ""
    media.sample_rejected_motion_frame.return_value = ""
    return SimpleNamespace(
        config=MotionQualificationConfig(
            sample_fps=5.0,
            frame_width=320,
            visual_backup_warmup_seconds=10.0,
        ),
        qualification=qualification,
        state=state,
        media=media,
        execute_continuous=execute_continuous,
    )


def _service(
    dependencies: SimpleNamespace,
    queue_size: int = 1,
    *,
    camera_id: str = "gate",
) -> MotionAnalysisService:
    service = MotionAnalysisService(
        camera_id=camera_id,
        frame_lock=threading.Lock(),
        analysis_lock=threading.Lock(),
        ring_size=8,
        queue_size=queue_size,
        limiter=FairMotionAnalysisLimiter(1),
        events=MotionEventCoordinator(
            queue_size=4,
            retry_limit=2,
            camera_id=camera_id,
        ),
        evidence=Mock(),
        audit_recorder=Mock(),
        debug_store=MotionDebugSnapshotStore(),
        config=dependencies.config,
        qualification=dependencies.qualification,
        media=dependencies.media,
        state=dependencies.state,
    )
    if dependencies.execute_continuous is not None:
        service.analyze_continuous = dependencies.execute_continuous
    return service


def test_detection_disabled_rejects_frames_before_copy_or_preprocessing() -> None:
    hooks = _hooks()
    service = _service(hooks)
    hooks.state.detection_enabled.return_value = False
    frame = np.zeros((90, 160, 3), dtype=np.uint8)
    stop = threading.Event()
    service.submit_frame(frame, 10.0, stop, 100.0)
    service.remember_frame(frame, 11.0, stop, 101.0)
    assert service.queue.empty()
    assert not service.frames
    assert frame.flags.writeable
    assert service.telemetry_snapshot()["preprocess_count"] == 0
    hooks.state.detection_enabled.return_value = True
    service.remember_frame(frame, 12.0, stop, 102.0)
    assert service.frames[-1][0] == 102.0


def test_frame_sampling_keeps_compact_gray_and_color_buffers() -> None:
    service = _service(_hooks())
    stop_event = threading.Event()
    frame = np.zeros((180, 640, 3), dtype=np.uint8)

    service.remember_frame(frame, 10.0, stop_event, 100.0)

    assert service.frames[-1][0] == 100.0
    assert service.frames[-1][1].shape == (90, 320)
    assert service.color_frames[-1][1].shape == (90, 320, 3)
    assert service.processed_frames[-1][1].shape == (90, 320)
    assert not service.frames[-1][1].flags.writeable
    assert not service.color_frames[-1][1].flags.writeable
    assert not service.processed_frames[-1][1].flags.writeable
    assert service.queue.get_nowait() == 100.0
    telemetry = service.telemetry_snapshot()
    assert telemetry["frames_sampled"] == 1
    assert telemetry["derived_frame_count"] == 3
    assert telemetry["derived_frame_bytes"] == 90 * 320 * 5
    assert telemetry["preprocess_count"] == 1
    assert telemetry["identity_color_reuse_count"] == 0


def test_analysis_sized_frozen_frame_reuses_its_color_buffer() -> None:
    service = _service(_hooks())
    frame = np.zeros((180, 320, 3), dtype=np.uint8)
    frame.setflags(write=False)

    prepared = service._preprocess_frame(frame, 100.0)

    assert prepared is not None
    assert service.color_frames[-1][1] is frame
    assert service.evidence_frames[-1].image is frame
    assert np.array_equal(service.frames[-1][1], np.zeros((180, 320), dtype=np.uint8))
    telemetry = service.telemetry_snapshot()
    assert telemetry["identity_color_reuse_count"] == 1
    assert telemetry["identity_color_reuse_bytes"] == 180 * 320 * 3
    assert telemetry["derived_frame_count"] == 2
    assert telemetry["derived_frame_bytes"] == 180 * 320 * 2


def test_analysis_sized_writeable_frame_still_copies_color() -> None:
    service = _service(_hooks())
    frame = np.zeros((180, 320, 3), dtype=np.uint8)

    service._preprocess_frame(frame, 100.0)

    assert service.color_frames[-1][1] is not frame
    assert frame.flags.writeable
    telemetry = service.telemetry_snapshot()
    assert telemetry["identity_color_reuse_count"] == 0
    assert telemetry["derived_frame_bytes"] == 180 * 320 * 5


def test_continuous_qualification_reuses_cached_gray() -> None:
    rejected = MotionQualificationResult(False, 0.1, 0.48, "low_score", 2, {})
    run_pipeline = Mock(return_value=rejected)
    service = _service(_hooks(run_pipeline=run_pipeline, trigger_mode="camera"))
    first = np.zeros((180, 320, 3), dtype=np.uint8)
    second = first.copy()
    first_gray = np.zeros((180, 320), dtype=np.uint8)
    second_gray = first_gray.copy()
    with service.frame_lock:
        service.color_frames.extend([(99.8, first), (100.0, second)])
        service.frames.extend([(99.8, first_gray), (100.0, second_gray)])

    service.analyze_continuous(100.0)

    assert run_pipeline.call_args.kwargs["luminance_frames"][0] is first_gray
    assert run_pipeline.call_args.kwargs["luminance_frames"][1] is second_gray


def test_scene_change_signal_ignores_quiet_and_illumination_results() -> None:
    run_pipeline = Mock()
    hooks = _hooks(run_pipeline=run_pipeline, trigger_mode="camera")
    service = _service(hooks)
    frame = np.zeros((180, 320, 3), dtype=np.uint8)
    with service.frame_lock:
        service.color_frames.extend([(99.8, frame), (100.0, frame.copy())])
    for at, reason in ((100.0, "no_motion_blobs"), (101.0, "global_illumination_change"),
                       (102.0, "insect_like_motion")):
        run_pipeline.return_value = MotionQualificationResult(False, 0.0, 0.48, reason, 2, {})
        service.analyze_continuous(at)
    assert service.scene_change_since(0.0) is False
    run_pipeline.return_value = MotionQualificationResult(False, 0.2, 0.48, "stationary_foreground", 2, {})
    service.analyze_continuous(103.0)
    assert service.scene_change_since(102.5) is True
    assert service.scene_change_since(103.0) is False
    hooks.qualification.continuous_primary_required.return_value = False
    assert service.scene_change_since(103.0) is True


def _submit_and_preprocess(
    service: MotionAnalysisService,
    frame: np.ndarray,
    *,
    clock: float,
    epoch: float,
    sequence: int,
) -> None:
    service.submit_frame(
        frame,
        clock,
        threading.Event(),
        epoch,
        capture_sequence=sequence,
        capture_generation=7,
        lifecycle_generation=3,
    )
    submitted = service.queue.get_nowait()
    assert isinstance(submitted, MotionFrameSubmission)
    service._preprocess_frame(
        submitted.image,
        submitted.captured_at_epoch,
        received_at_monotonic=submitted.received_at_monotonic,
        capture_sequence=submitted.capture_sequence,
        capture_generation=submitted.capture_generation,
        lifecycle_generation=submitted.lifecycle_generation,
    )


def test_evidence_frame_keeps_full_resolution_live_capture() -> None:
    service = _service(_hooks())
    live = np.full((360, 640, 3), 33, dtype=np.uint8)
    live.setflags(write=False)

    _submit_and_preprocess(service, live, clock=10.0, epoch=100.0, sequence=5)

    selected = service.evidence_frame_near(
        100.0, sequence=5, capture_generation=7, lifecycle_generation=3,
    )
    assert selected is not None
    # EMA scored the analysis-width copy; detection uses the capture itself.
    assert selected.image.shape == (180, 320, 3)
    assert selected.detection_image is live
    assert selected.detection_image.shape == (360, 640, 3)


def test_evidence_source_frames_respect_byte_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    live = np.zeros((360, 640, 3), dtype=np.uint8)
    monkeypatch.setattr(
        "survng.app.motion_analysis_service.EVIDENCE_SOURCE_FRAME_BUDGET_BYTES",
        int(live.nbytes * 2),
    )
    service = _service(_hooks())
    for index in range(5):
        frame = np.full((360, 640, 3), index, dtype=np.uint8)
        frame.setflags(write=False)
        _submit_and_preprocess(
            service, frame, clock=10.0 + index, epoch=100.0 + index, sequence=index + 1,
        )

    with service.frame_lock:
        retained = [item.source_image is not None for item in service.evidence_frames]
    assert retained == [False, False, False, True, True]
    oldest = service.evidence_frame_near(
        100.0, sequence=1, capture_generation=7, lifecycle_generation=3,
    )
    assert oldest is not None
    assert oldest.detection_image is oldest.image



def test_live_frame_above_the_inference_limit_falls_back_to_the_analysis_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Inference rejects frames above MAX_INFERENCE_FRAME_BYTES (an ~8K BGR
    # frame is 95 MB). Keeping such a frame would make the fast check fail
    # with no fallback, although the analysis-width copy is right there.
    live = np.full((360, 640, 3), 33, dtype=np.uint8)
    live.setflags(write=False)
    monkeypatch.setattr(
        "survng.app.motion_analysis_service.MAX_INFERENCE_FRAME_BYTES", int(live.nbytes - 1),
    )
    service = _service(_hooks())

    _submit_and_preprocess(service, live, clock=10.0, epoch=100.0, sequence=5)

    selected = service.evidence_frame_near(
        100.0, sequence=5, capture_generation=7, lifecycle_generation=3,
    )
    assert selected is not None
    assert selected.source_image is None
    assert selected.detection_image is selected.image
    assert selected.detection_image.shape == (180, 320, 3)


def test_detection_image_never_returns_a_frame_inference_rejects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from survng.app.motion_analysis_service import MotionEvidenceFrame

    analysis = np.zeros((180, 320, 3), dtype=np.uint8)
    source = np.zeros((360, 640, 3), dtype=np.uint8)
    frame = MotionEvidenceFrame(
        image=analysis, captured_at_epoch=1.0, received_at_monotonic=1.0, sequence=1,
        capture_generation=1, lifecycle_generation=1, source_image=source,
    )
    assert frame.detection_image is source
    monkeypatch.setattr(
        "survng.app.motion_analysis_service.MAX_INFERENCE_FRAME_BYTES", int(source.nbytes - 1),
    )
    assert frame.detection_image is analysis

def test_evidence_frame_selection_is_nearest_and_generation_bounded() -> None:
    service = _service(_hooks())
    stop_event = threading.Event()
    first = np.full((18, 32, 3), 11, dtype=np.uint8)
    second = np.full((18, 32, 3), 22, dtype=np.uint8)

    service.submit_frame(
        first,
        10.0,
        stop_event,
        100.0,
        capture_sequence=41,
        capture_generation=7,
        lifecycle_generation=3,
    )
    submitted = service.queue.get_nowait()
    assert isinstance(submitted, MotionFrameSubmission)
    service._preprocess_frame(
        submitted.image,
        submitted.captured_at_epoch,
        received_at_monotonic=submitted.received_at_monotonic,
        capture_sequence=submitted.capture_sequence,
        capture_generation=submitted.capture_generation,
        lifecycle_generation=submitted.lifecycle_generation,
    )
    service.submit_frame(
        second,
        10.3,
        stop_event,
        100.3,
        capture_sequence=42,
        capture_generation=7,
        lifecycle_generation=3,
    )
    submitted = service.queue.get_nowait()
    assert isinstance(submitted, MotionFrameSubmission)
    service._preprocess_frame(
        submitted.image,
        submitted.captured_at_epoch,
        received_at_monotonic=submitted.received_at_monotonic,
        capture_sequence=submitted.capture_sequence,
        capture_generation=submitted.capture_generation,
        lifecycle_generation=submitted.lifecycle_generation,
    )

    selected = service.evidence_frame_near(
        100.01,
        sequence=41,
        capture_generation=7,
        lifecycle_generation=3,
    )
    assert selected is not None
    assert selected.sequence == 41
    assert int(selected.image[0, 0, 0]) == 11
    assert service.evidence_frame_near(
        100.0,
        sequence=41,
        capture_generation=8,
        lifecycle_generation=3,
    ) is None
    assert service.evidence_frame_near(
        100.0,
        sequence=41,
        capture_generation=7,
        lifecycle_generation=4,
    ) is None
    assert service.evidence_frame_near(
        105.0,
        sequence=41,
        capture_generation=7,
        lifecycle_generation=3,
    ) is None

    @dataclass(frozen=True)
    class QualifiedWithProvenance:
        captured_at: float
        evidence_frame_at_epoch: float | None = None
        evidence_frame_sequence: int = 0
        evidence_capture_generation: int = 0

    qualified, retained = service._attach_evidence_provenance(
        QualifiedWithProvenance(captured_at=100.29),  # type: ignore[arg-type]
        lifecycle_generation=3,
    )
    assert retained is not None
    assert retained.sequence == 42
    assert getattr(qualified, "evidence_frame_at_epoch") == 100.3
    assert getattr(qualified, "evidence_frame_sequence") == 42
    assert getattr(qualified, "evidence_capture_generation") == 7


def test_portrait_sampling_caps_the_long_edge_instead_of_expanding_pixels() -> None:
    service = _service(_hooks())

    service.remember_frame(
        np.zeros((640, 480, 3), dtype=np.uint8),
        10.0,
        threading.Event(),
        100.0,
    )

    assert service.color_frames[-1][1].shape == (320, 240, 3)
    assert service.telemetry_snapshot()["derived_frame_bytes"] == 320 * 240 * 5


def test_extreme_aspect_sampling_preserves_geometry() -> None:
    service = _service(_hooks())

    service.remember_frame(
        np.zeros((1000, 100, 3), dtype=np.uint8),
        10.0,
        threading.Event(),
        100.0,
    )

    assert service.color_frames[-1][1].shape == (320, 32, 3)


def test_cached_derivatives_are_bounded_to_the_reusable_four_frame_window() -> None:
    service = _service(_hooks())
    stop_event = threading.Event()

    for index in range(6):
        service.remember_frame(
            np.full((180, 640, 3), index, dtype=np.uint8),
            10.0 + index,
            stop_event,
            100.0 + index,
        )

    assert len(service.frames) == 6
    assert len(service.color_frames) == 4
    assert len(service.processed_frames) == 4
    assert [timestamp for timestamp, _frame in service.processed_frames] == [
        102.0,
        103.0,
        104.0,
        105.0,
    ]


def test_unrecognized_preprocessor_does_not_create_gray_blur_cache() -> None:
    service = _service(_hooks(preprocessor_implementation="future_gpu"))
    stop_event = threading.Event()

    service.remember_frame(
        np.zeros((180, 640, 3), dtype=np.uint8),
        10.0,
        stop_event,
        100.0,
    )

    assert len(service.frames) == 1
    assert not service.processed_frames
    telemetry = service.telemetry_snapshot()
    assert telemetry["derived_frame_count"] == 2
    assert telemetry["derived_frame_bytes"] == 90 * 320 * 4


def test_raw_submission_defers_preprocessing_to_analysis_worker() -> None:
    stop_event = threading.Event()
    execute_continuous = Mock(side_effect=lambda _at: stop_event.set())
    service = _service(_hooks(execute_continuous=execute_continuous))
    captured_at = time.time()

    service.submit_frame(
        np.zeros((180, 640, 3), dtype=np.uint8),
        10.0,
        stop_event,
        captured_at,
    )

    assert not service.frames
    assert service.telemetry_snapshot()["preprocess_count"] == 0
    queued = service.queue.queue[0]
    assert isinstance(queued, MotionFrameSubmission)
    assert queued.captured_at_epoch == captured_at

    service.run(stop_event)

    assert service.frames[-1][0] == captured_at
    assert service.frames[-1][1].shape == (90, 320)
    assert service.color_frames[-1][1].shape == (90, 320, 3)
    telemetry = service.telemetry_snapshot()
    assert telemetry["raw_frames_submitted"] == 1
    assert telemetry["preprocess_count"] == 1
    execute_continuous.assert_called_once_with(captured_at)


def test_raw_submission_mailbox_replaces_stale_frame_before_preprocessing() -> None:
    increment_stat = Mock()
    service = _service(_hooks(increment_stat=increment_stat))
    stop_event = threading.Event()
    stale = np.zeros((180, 320, 3), dtype=np.uint8)
    latest = np.ones((180, 320, 3), dtype=np.uint8)

    service.submit_frame(stale, 10.0, stop_event, 100.0)
    service.submit_frame(latest, 11.0, stop_event, 101.0)

    queued = service.queue.get_nowait()
    assert isinstance(queued, MotionFrameSubmission)
    assert queued.captured_at_epoch == 101.0
    assert queued.image is not latest
    assert not queued.image.flags.writeable
    latest.fill(7)
    assert int(queued.image[0, 0, 0]) == 1
    assert not service.frames
    increment_stat.assert_called_once_with("analysis_frames_dropped", 1)
    telemetry = service.telemetry_snapshot()
    assert telemetry["mailbox_replacements"] == 1
    assert telemetry["copies_by_reason"]["submission_safety"]["count"] == 2


def test_read_only_view_is_copied_before_async_submission() -> None:
    service = _service(_hooks())
    stop_event = threading.Event()
    owner = np.ones((90, 160, 3), dtype=np.uint8)
    view = owner[:, :, :]
    view.setflags(write=False)

    service.submit_frame(view, 10.0, stop_event, 100.0)
    queued = service.queue.get_nowait()
    owner.fill(9)

    assert isinstance(queued, MotionFrameSubmission)
    assert queued.image.flags.owndata
    assert not queued.image.flags.writeable
    assert int(queued.image[0, 0, 0]) == 1
    assert service.telemetry_snapshot()["copy_count"] == 1


def test_worker_preserves_temporal_history_while_analysis_slot_is_busy() -> None:
    increment_stat = Mock()
    stop_event = threading.Event()
    execute_continuous = Mock(side_effect=lambda _at: stop_event.set())
    limiter = FairMotionAnalysisLimiter(1)
    service = _service(_hooks(
        increment_stat=increment_stat,
        execute_continuous=execute_continuous,
    ))
    service.limiter = limiter
    first = np.zeros((180, 320, 3), dtype=np.uint8)
    latest = np.ones((180, 320, 3), dtype=np.uint8)

    with limiter.acquire("blocker"):
        first_at = time.time()
        service.submit_frame(first, 10.0, stop_event, first_at)
        worker = threading.Thread(target=service.run, args=(stop_event,))
        worker.start()
        deadline = time.monotonic() + 1.0
        while limiter.status()["pending"] != 1 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert limiter.status()["pending"] == 1
        latest_at = time.time()
        service.submit_frame(latest, 11.0, stop_event, latest_at)

    worker.join(timeout=1.0)

    assert not worker.is_alive()
    assert [captured_at for captured_at, _frame in service.frames] == [
        first_at,
        latest_at,
    ]
    assert len(service.frames) == 2
    assert int(service.color_frames[-1][1][0, 0, 0]) == 1
    increment_stat.assert_not_called()
    telemetry = service.telemetry_snapshot()
    assert telemetry["mailbox_replacements"] == 0
    assert telemetry["analysis_slot_deferrals"] >= 1


def test_released_analysis_slot_wakes_worker_without_polling_delay() -> None:
    limiter = FairMotionAnalysisLimiter(1)
    stop_event = threading.Event()
    executed = threading.Event()
    service = _service(_hooks(
        execute_continuous=Mock(side_effect=lambda _at: executed.set()),
    ))
    service.limiter = limiter
    worker = threading.Thread(target=service.run, args=(stop_event,))

    with limiter.acquire("blocker"):
        worker.start()
        service.submit_frame(
            np.zeros((90, 160, 3), dtype=np.uint8),
            10.0,
            stop_event,
            100.0,
        )
        deadline = time.monotonic() + 1.0
        while limiter.status()["pending"] != 1 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert limiter.status()["pending"] == 1
        assert not executed.is_set()

    # The queue fallback is 500 ms; completion well before that proves the
    # limiter release callback woke the frame lane directly.
    assert executed.wait(timeout=0.25)
    service.request_stop()
    worker.join(timeout=1.0)
    assert not worker.is_alive()
    telemetry = service.telemetry_snapshot()
    assert telemetry["analysis_slot_deferrals"] == 1
    assert telemetry["qualification_count"] == 1


def test_fleet_contention_preserves_each_cameras_sampled_history() -> None:
    limiter = FairMotionAnalysisLimiter(2)
    blocker_release = threading.Event()
    blockers_ready = threading.Barrier(3)

    def hold_slot(camera_id: str) -> None:
        with limiter.acquire(camera_id):
            blockers_ready.wait()
            assert blocker_release.wait(2.0)

    blocker_threads = [
        threading.Thread(target=hold_slot, args=(f"blocker-{index}",))
        for index in range(2)
    ]
    for thread in blocker_threads:
        thread.start()
    blockers_ready.wait()

    stop_events = [threading.Event() for _index in range(12)]
    services = [_service(_hooks()) for _index in range(12)]
    workers = []
    for index, service in enumerate(services):
        service.camera_id = f"camera-{index}"
        service.limiter = limiter
        worker = threading.Thread(target=service.run, args=(stop_events[index],))
        worker.start()
        workers.append(worker)

    for sample in range(4):
        for index, service in enumerate(services):
            service.submit_frame(
                np.full((90, 160, 3), sample, dtype=np.uint8),
                10.0 + sample,
                stop_events[index],
                100.0 + sample,
            )
        deadline = time.monotonic() + 2.0
        while (
            any(len(service.frames) < sample + 1 for service in services)
            and time.monotonic() < deadline
        ):
            time.sleep(0.005)
        assert all(len(service.frames) == sample + 1 for service in services)

    assert all(
        service.telemetry_snapshot()["analysis_slot_deferrals"] >= 1
        for service in services
    )
    blocker_release.set()
    for thread in blocker_threads:
        thread.join(timeout=1.0)
    for service in services:
        service.request_stop()
    for worker in workers:
        worker.join(timeout=1.0)
        assert not worker.is_alive()


def test_a_notice_is_matched_to_frames_by_when_both_were_received() -> None:
    service = _service(_hooks())
    now, wall = time.monotonic(), time.time()
    assert service.first_captured_since_receipt(wall) == wall
    # Video from 0.7 s before each frame was received, 0.2 s apart.
    for index in range(5):
        received = index * 0.2
        assert service._preprocess_frame(
            np.zeros((90, 160, 3), dtype=np.uint8), wall + received - 0.7,
            received_at_monotonic=now + received,
        )
    assert service.first_captured_since_receipt(wall + 0.3) == pytest.approx(wall - 0.3)
    assert service.first_captured_since_receipt(wall - 5) == pytest.approx(wall - 0.7)
    assert service.first_captured_since_receipt(wall + 1.0) == float("inf")
    result = MotionQualificationResult(True, 0.8, 0.5, "qualified", 4, {})
    service.qualification_results.extend((wall + index * 0.2 - 0.7, result) for index in range(5))
    since = service.first_captured_since_receipt(wall + 0.3)
    assert len(service.qualification_results_since(since)) == 3
    service.reset()
    assert service.first_captured_since_receipt(wall) == wall


def test_backward_wall_clock_step_resets_runtime_without_suspending_frames() -> None:
    stop_event = threading.Event()
    reset_runtime = Mock()
    analyzed: list[float] = []

    def execute(captured_at: float) -> None:
        analyzed.append(captured_at)
        if len(analyzed) == 2:
            stop_event.set()

    service = _service(_hooks(
        execute_continuous=Mock(side_effect=execute),
        reset_temporal_runtime=reset_runtime,
    ))
    worker = threading.Thread(target=service.run, args=(stop_event,))
    worker.start()
    service.submit_frame(
        np.zeros((90, 160, 3), dtype=np.uint8),
        10.0,
        stop_event,
        100.0,
    )
    deadline = time.monotonic() + 1.0
    while len(analyzed) < 1 and time.monotonic() < deadline:
        time.sleep(0.005)
    stale_result = MotionQualificationResult(True, 0.8, 0.5, "qualified", 4, {})
    service.qualification_results.append((100.0, stale_result))
    service.last_continuous_result = stale_result
    service.submit_frame(
        np.ones((90, 160, 3), dtype=np.uint8),
        11.0,
        stop_event,
        90.0,
    )
    worker.join(timeout=1.0)

    assert analyzed == [100.0, 90.0]
    assert service.last_processed_sequence == 2
    assert service.last_processed_at == 90.0
    assert [timestamp for timestamp, _frame in service.frames] == [90.0]
    assert service.qualification_results_since(0.0) == []
    assert service.last_continuous_result is None
    reset_runtime.assert_called_once()
    assert callable(reset_runtime.call_args.kwargs["clear_observation_evidence"])
    assert service.telemetry_snapshot()["clock_discontinuity_resets"] == 1


def test_runtime_reset_clears_both_ema_conditioners_and_route_replay_history() -> None:
    service = _service(_hooks())
    service._record_timing("qualification", 1.25)
    before = service.telemetry_snapshot()
    service.ema_v2.scene_ready = True
    service.ema_verification.scene_ready = True
    service.recent_accepted_results.append(
        (100.0, MotionQualificationResult(True, 0.6, 0.48, "qualified", 3, {}))
    )

    service.reset()

    assert service.ema_v2.scene_ready is False
    assert service.ema_verification.scene_ready is False
    assert list(service.recent_accepted_results) == []
    after = service.telemetry_snapshot()
    assert after["metrics_started_monotonic"] == before["metrics_started_monotonic"]
    assert after["qualification_total_ms"] == before["qualification_total_ms"] == 1.25
    replacement = _service(_hooks())
    assert replacement.telemetry_snapshot()["metrics_started_monotonic"] != before["metrics_started_monotonic"]


def test_failed_deferred_analysis_is_not_retried_in_idle_loop() -> None:
    failure = RuntimeError("pipeline failed")
    execute = Mock(side_effect=failure)
    service = _service(_hooks(execute_continuous=execute))
    service._pending_analysis_at = 100.0

    with pytest.raises(RuntimeError, match="pipeline failed"):
        service._try_execute_pending_analysis()

    assert service._pending_analysis_at == 0.0
    execute.assert_called_once_with(100.0)
    assert service.telemetry_snapshot()["qualification_count"] == 1


def test_latest_only_schedule_replaces_stale_pending_work() -> None:
    increment_stat = Mock()
    service = _service(_hooks(increment_stat=increment_stat))
    stop_event = threading.Event()

    service.schedule(100.0, stop_event)
    service.schedule(101.0, stop_event)

    assert service.queue.get_nowait() == 101.0
    increment_stat.assert_called_once_with("analysis_frames_dropped", 1)
    telemetry = service.telemetry_snapshot()
    assert telemetry["mailbox_high_water"] == 1
    assert telemetry["mailbox_replacements"] == 1


def test_raw_frame_replacing_slot_wakeup_is_not_counted_as_frame_drop() -> None:
    increment_stat = Mock()
    service = _service(_hooks(increment_stat=increment_stat))
    stop_event = threading.Event()
    service.queue.put_nowait(ANALYSIS_SLOT_WAKEUP)

    service.schedule(101.0, stop_event)

    assert service.queue.get_nowait() == 101.0
    increment_stat.assert_not_called()
    assert service.telemetry_snapshot()["mailbox_replacements"] == 0


def test_schedule_does_not_report_drop_when_consumer_wins_full_queue_race() -> None:
    increment_stat = Mock()
    service = _service(_hooks(increment_stat=increment_stat))
    stop_event = threading.Event()
    service.queue.put_nowait(100.0)
    original_get = service.queue.get_nowait

    def drained_before_eviction() -> float:
        original_get()
        raise queue.Empty

    service.queue.get_nowait = Mock(side_effect=drained_before_eviction)

    service.schedule(101.0, stop_event)

    assert service.queue.queue[0] == 101.0
    increment_stat.assert_not_called()


def test_schedule_rejects_work_after_stop_requested() -> None:
    service = _service(_hooks())
    service.request_stop()

    service.schedule(100.0, threading.Event())

    assert list(service.queue.queue) == [None]


def test_thread_start_failure_disables_frame_admission_until_restarted() -> None:
    service = _service(_hooks())
    stop_event = threading.Event()

    with patch("survng.app.motion_analysis_service.threading.Thread.start", side_effect=RuntimeError("start failed")):
        with pytest.raises(RuntimeError, match="start failed"):
            service.start(stop_event)

    service.schedule(100.0, stop_event)
    assert service.thread is None
    assert service.queue.empty()
    assert service._stop_requested.is_set()
    assert service._accepting_frames is False


def test_worker_loop_uses_injected_execution_boundary_and_stops_cleanly() -> None:
    stop_event = threading.Event()
    execute_continuous = Mock(side_effect=lambda _at: stop_event.set())
    service = _service(_hooks(execute_continuous=execute_continuous))
    with service.frame_lock:
        service.frames.append((100.0, np.zeros((90, 160), dtype=np.uint8)))
    service.queue.put_nowait(100.0)

    service.run(stop_event)

    execute_continuous.assert_called_once_with(100.0)
    assert service.last_processed_at == 100.0
    telemetry = service.telemetry_snapshot()
    assert telemetry["capture_to_analysis_count"] == 1
    assert telemetry["analysis_cycle_count"] == 1
    assert telemetry["copy_count"] == 0
    assert telemetry["shared_read_count"] == 1
    assert telemetry["shared_reads_by_reason"]["analysis_latest"]["count"] == 1


def test_adaptive_analysis_promotes_accepted_fused_motion() -> None:
    accepted = MotionQualificationResult(True, 0.8, 0.48, "qualified", 3, {})
    run_pipeline = Mock(return_value=accepted)
    with_source_evidence = Mock(return_value=accepted)
    publish_event = Mock()
    set_last_motion_at = Mock()
    service = _service(
        _hooks(
            run_pipeline=run_pipeline,
            with_source_evidence=with_source_evidence,
            publish_event=publish_event,
            set_last_motion_at=set_last_motion_at,
            trigger_mode="adaptive",
        )
    )
    with service.frame_lock:
        first_processed = np.zeros((90, 160), dtype=np.uint8)
        second_processed = np.zeros((90, 160), dtype=np.uint8)
        service.color_frames.extend(
            [
                (99.5, np.full((90, 160, 3), 10, dtype=np.uint8)),
                (100.0, np.full((90, 160, 3), 60, dtype=np.uint8)),
            ]
        )
        service.processed_frames.extend(
            [(99.5, first_processed), (100.0, second_processed)]
        )

    service.analyze_continuous(100.0)

    trigger = service.events.next_trigger(timeout=0.01)
    assert trigger is not None
    assert trigger.topic == "adaptive/motion"
    assert trigger.prequalified.features["ema_v2"] is True
    assert trigger.prequalified.score == accepted.score
    assert trigger.detection_intent_id
    set_last_motion_at.assert_called_once()
    publish_event.assert_called_once()
    assert service.events.episode_controller.snapshot()["request_status"] == "admitted"
    cached = run_pipeline.call_args.kwargs["processed_frames"]
    assert cached[0] is first_processed
    assert cached[1] is second_processed
    assert (
        run_pipeline.call_args.kwargs["processed_frame_implementation"]
        == "gray_blur"
    )
    telemetry = service.telemetry_snapshot()
    assert telemetry["cached_derivative_reuse_count"] == 2
    assert telemetry["cached_derivative_reuse_bytes"] == 90 * 160 * 2


def test_adaptive_analysis_anchors_new_track_during_active_episode() -> None:
    activation = MotionQualificationResult(
        True,
        0.8,
        0.48,
        "qualified",
        3,
        {
            "event_state_phase": "active",
            "event_state_key": "gate:100000",
            "event_state_transition": "activation_threshold",
            "motion_region_track_id": 1,
            "motion_regions": [[0.05, 0.05, 0.25, 0.2]],
        },
    )
    active_new_track = MotionQualificationResult(
        True,
        0.82,
        0.48,
        "qualified",
        3,
        {
            "event_state_phase": "active",
            "event_state_key": "gate:100000",
            "event_state_transition": "active_confirmed",
            "motion_region_track_id": 7,
            "motion_regions": [[0.55, 0.55, 0.85, 0.9]],
        },
    )
    stats = Mock()
    service = _service(_hooks(
        run_pipeline=Mock(side_effect=[activation, active_new_track]),
        increment_stat=stats,
        trigger_mode="adaptive",
    ))
    service.events.episode_controller.minimum_followup_interval_seconds = 0.0
    with service.frame_lock:
        service.color_frames.extend([
            (99.5, np.full((90, 160, 3), 15, dtype=np.uint8)),
            (100.0, np.full((90, 160, 3), 80, dtype=np.uint8)),
        ])

    service.analyze_continuous(100.0)
    first = service.events.next_trigger(timeout=0.01)
    now_monotonic = time.monotonic()
    service.events.episode_controller.mark_running(
        first.detection_intent_id, occurred_monotonic=now_monotonic
    )
    service.events.episode_controller.complete(
        first.detection_intent_id, occurred_monotonic=now_monotonic
    )
    service.analyze_continuous(103.0)

    second = service.events.next_trigger(timeout=0.01)
    assert first is not None and first.topic == "adaptive/motion"
    assert second is not None and second.topic == "adaptive/active_followup"
    assert second.event_at.timestamp() == 103.0
    assert second.prequalified is not None
    assert second.prequalified.accepted
    assert second.prequalified.reason == "ema_v2_qualified"
    assert second.prequalified.features["active_event_followup"] is True
    stats.assert_any_call("active_followup_triggers", 1)


def test_request_stop_replaces_pending_work_with_sentinel() -> None:
    service = _service(_hooks())
    service.queue.put_nowait(100.0)

    service.request_stop()

    assert service.queue.get_nowait() is None
    try:
        service.queue.get_nowait()
    except queue.Empty:
        pass
    else:
        raise AssertionError("stop queue should contain only the sentinel")


def test_reset_cancels_pending_fair_limiter_request() -> None:
    limiter = FairMotionAnalysisLimiter(1)
    service = _service(_hooks())
    service.limiter = limiter
    service._pending_analysis_at = 100.0

    with limiter.acquire("holder"):
        assert not service._try_execute_pending_analysis()
        assert limiter.status()["pending"] == 1
        service.reset()
        assert limiter.status()["pending"] == 0

    with limiter.try_acquire("foyer") as waited:
        assert waited is not None


def test_unexpected_worker_exit_cancels_pending_fair_limiter_request() -> None:
    limiter = FairMotionAnalysisLimiter(1)
    service = _service(_hooks())
    service.limiter = limiter

    def fail_with_pending(_stop_event: threading.Event) -> None:
        service._pending_analysis_at = 100.0
        with limiter.try_acquire("gate") as waited:
            assert waited is None
        raise RuntimeError("unexpected worker failure")

    service._run = fail_with_pending
    with limiter.acquire("holder"):
        with pytest.raises(RuntimeError, match="unexpected worker failure"):
            service.run(threading.Event())
        assert limiter.status()["pending"] == 0

    with limiter.try_acquire("foyer") as waited:
        assert waited is not None


def test_stopped_service_rejects_late_capture_callbacks() -> None:
    service = _service(_hooks())
    stop_event = threading.Event()
    stop_event.set()
    service.request_stop()

    service.remember_frame(
        np.zeros((180, 320, 3), dtype=np.uint8),
        10.0,
        stop_event,
        100.0,
    )

    assert not service.frames
    assert service.queue.get_nowait() is None
    assert service.queue.empty()


def test_stop_wins_over_frame_admitted_before_mailbox_enqueue() -> None:
    service = _service(_hooks())
    stop_event = threading.Event()
    admitted = threading.Event()
    release_submitter = threading.Event()
    original_admit = service._admit_frame

    def pause_after_admission(
        frame_clock: float,
        submitted_stop: threading.Event,
    ) -> bool:
        result = original_admit(frame_clock, submitted_stop)
        admitted.set()
        assert release_submitter.wait(1.0)
        return result

    service._admit_frame = pause_after_admission
    submitter = threading.Thread(
        target=service.submit_frame,
        args=(np.zeros((180, 320, 3), dtype=np.uint8), 10.0, stop_event, 100.0),
    )
    submitter.start()
    assert admitted.wait(1.0)

    service.request_stop()
    release_submitter.set()
    submitter.join(timeout=1.0)

    assert not submitter.is_alive()
    assert list(service.queue.queue) == [None]
    assert service.telemetry_snapshot()["raw_frames_submitted"] == 0


def test_adaptive_enqueue_failure_releases_reservation() -> None:
    accepted = MotionQualificationResult(True, 0.8, 0.48, "qualified", 3, {})
    service = _service(
        _hooks(
            run_pipeline=Mock(return_value=accepted),
            with_source_evidence=Mock(return_value=accepted),
            trigger_mode="adaptive",
        )
    )
    with service.frame_lock:
        service.color_frames.extend(
            [
                (99.5, np.full((90, 160, 3), 18, dtype=np.uint8)),
                (100.0, np.full((90, 160, 3), 90, dtype=np.uint8)),
            ]
        )
    service.events.enqueue = Mock(side_effect=RuntimeError("queue unavailable"))

    try:
        service.analyze_continuous(100.0)
    except RuntimeError:
        pass
    else:
        raise AssertionError("enqueue failure should remain visible to the worker")

    assert service.events.episode_controller.snapshot()["request_status"] == "aborted"


@pytest.mark.parametrize("reason", [
    EpisodeDecisionReason.REQUEST_RESERVED,
    EpisodeDecisionReason.FOLLOWUP_RESERVED,
])
def test_aborted_ema_reservation_admits_retained_camera_notice(reason) -> None:
    service = _service(_hooks())
    controller = Mock()
    service.events.episode_controller = controller
    enqueue = Mock(return_value=True)
    service._enqueue_trigger = enqueue
    notice = CameraNotice(
        camera_id="gate",
        event_at=100.0,
        observed_monotonic=10.0,
        topic="tns1:RuleEngine/CellMotionDetector/Motion",
        message="camera motion",
    )
    intent = DetectionIntent(
        intent_id="camera-intent",
        episode_id="episode-1",
        camera_id="gate",
        generation=4,
        event_at=100.0,
        created_monotonic=10.1,
        primary_source=MotionSource.CAMERA,
        sources=(MotionSource.CAMERA,),
        camera_notice=notice,
    )

    admitted = service._enqueue_replacement_camera_notice(EpisodeDecision(
        reason,
        "episode-1",
        intent,
    ))

    assert admitted
    trigger = enqueue.call_args.args[0]
    assert trigger.topic == notice.topic
    assert trigger.message == notice.message
    assert trigger.event_at.timestamp() == notice.event_at
    assert trigger.episode_id == intent.episode_id
    assert trigger.detection_intent_id == intent.intent_id
    assert trigger.lifecycle_generation == intent.generation
    controller.acknowledge_admission.assert_called_once_with(
        intent.intent_id,
        expected_episode_id=intent.episode_id,
        admitted=True,
        occurred_monotonic=controller.acknowledge_admission.call_args.kwargs[
            "occurred_monotonic"
        ],
    )


@pytest.mark.parametrize("source", ["camera", "manual", "speech"])
def test_failed_ema_handoff_preserves_selected_notice_on_durable_replay(tmp_path, source):
    hooks = _hooks()
    hooks.state.begin_ingress.return_value = 0
    service = _service(hooks)
    service.events.durable_store = EventStore(tmp_path)
    controller = service.events.episode_controller
    ingress = MotionEventIngressService(
        camera_id="gate", events=service.events, qualification=hooks.qualification,
        state=hooks.state, epoch_now=lambda: 100.75, model_labels=lambda: ["car"],
    )
    stamped = datetime.fromtimestamp(100, timezone.utc)
    enqueue = service.events.enqueue
    if source == "speech":
        # A stale camera notice remains in this episode but is not pending.
        ingress.handle("onvif/motion", "earlier", stamped)
        prior = service.events.next_trigger(0.1)
        controller.complete(prior.detection_intent_id, occurred_monotonic=time.monotonic())
        controller.minimum_followup_interval_seconds = 0

    def overlap(trigger, **kwargs):
        if trigger.prequalified is not None:
            if source == "speech":
                assert not ingress.handle_speech(stamped, message="speech")
            else:
                ingress.handle("manual" if source == "manual" else "RuleEngine/VehicleDetect",
                               source, stamped, received_epoch=100.375)
            return False
        return enqueue(trigger, **kwargs)

    service.events.enqueue = overlap
    accepted = MotionQualificationResult(
        True, 0.8, 0.48, "qualified", 3, {"motion_regions": [[0.1, 0.1, 0.4, 0.4]]},
    )
    # Force the rescue conditioner's qualified edge, retaining its actual
    # admission, overlap, failure and fallback paths.
    service._rescue_signal_decision = lambda result, at, now, watch: service._adaptive_signal_decision(result, at, now)
    assert not service.consider_visual_backup(accepted, [], 100.0)
    service.events.clear()
    restored = service.events.next_trigger(0.1)
    assert restored is not None
    assert restored.message == source
    assert restored.received_at == (100.75 if source == "speech" else 100.375)
    assert restored.event_timing.received_at.timestamp() == restored.received_at
    assert restored.event_at == restored.event_timing.sampling_at == stamped
    if source == "camera":
        assert restored.event_timing.camera_event_at == stamped
        assert restored.camera_semantics["reports"][0]["candidate_model_classes"] == ["car"]
    else:
        assert restored.topic == (SPEECH_TOPIC if source == "speech" else "manual")
        assert restored.event_timing.selection_reason == source + "_time"
        assert restored.camera_semantics is None


def test_small_motion_reaches_scene_aware_pipeline() -> None:
    rejected = MotionQualificationResult(False, 0.1, 0.48, "low_score", 2, {})
    run_pipeline = Mock(return_value=rejected)
    dependencies = _hooks(
        run_pipeline=run_pipeline,
        trigger_mode="camera",
    )
    service = _service(dependencies)
    first = np.zeros((180, 320, 3), dtype=np.uint8)
    second = first.copy()
    first[80:100, 100:110] = 255
    second[80:100, 101:111] = 255
    with service.frame_lock:
        service.color_frames.extend(
            [
                (99.8, first),
                (100.0, second),
            ]
        )

    service.analyze_continuous(100.0)

    run_pipeline.assert_called_once()
    assert len(run_pipeline.call_args.args[0]) == 2
    assert run_pipeline.call_args.args[0][0] is first
    assert run_pipeline.call_args.args[0][1] is second
    assert service.telemetry_snapshot()["temporal_filter_skips"] == 0
    assert service.primary_last_processed_at == 100.0


def test_quiet_frames_advance_stationary_foreground_learning() -> None:
    pipeline = MotionPipelineFactory(build_builtin_motion_registry()).create(
        "gate",
        adaptive_motion_stage_configs(),
        required_artifacts={"scoring"},
    )

    def run_pipeline(
        frames: list[np.ndarray],
        sensitivity: str,
        captured_at: float,
        frame_timestamps: list[float],
        **_kwargs: object,
    ) -> MotionQualificationResult:
        processed = pipeline.process(MotionContext(
            camera_id="gate",
            captured_at=captured_at,
            original_frame=frames[-1],
            frame_history=tuple(frames),
            frame_timestamps=tuple(frame_timestamps),
            configuration={
                "sample_fps": 5.0,
                "sensitivity": sensitivity,
                "stationary_object_tolerance": "balanced",
                "illumination_filter_enabled": False,
            },
            runtime=pipeline.runtime,
        ))
        return MotionQualificationResult(
            processed.scoring.accepted,
            processed.scoring.score,
            processed.scoring.threshold,
            processed.scoring.reason,
            processed.scoring.frame_count,
            dict(processed.scoring.features),
        )

    qualification = _hooks(
        run_pipeline=Mock(side_effect=run_pipeline),
        trigger_mode="camera",
    )
    service = _service(qualification)
    base = np.zeros((40, 60, 3), dtype=np.uint8)
    stationary = base.copy()
    stationary[12:30, 20:40] = 180
    try:
        with service.frame_lock:
            service.color_frames.extend([(100.0, base), (100.2, stationary)])
        service.analyze_continuous(100.2)
        for index in range(1, 46):
            captured_at = 100.2 + index * 0.2
            with service.frame_lock:
                service.color_frames.append((captured_at, stationary.copy()))
            service.analyze_continuous(captured_at)

        background = pipeline.runtime.stage_state["background"].background
        assert background is not None
        assert float(np.mean(background[15:27, 23:37])) > 20.0
        assert qualification.qualification.run_pipeline.call_count == 46
    finally:
        pipeline.close()


def test_quiet_scene_runs_pipeline_and_refreshes_continuous_result() -> None:
    stable = MotionQualificationResult(False, 0.0, 0.48, "no_motion_blobs", 2, {})
    run_pipeline = Mock(return_value=stable)
    service = _service(_hooks(run_pipeline=run_pipeline, trigger_mode="camera"))
    service.debug_store.set_enabled(True)
    frame = np.full((90, 160, 3), 45, dtype=np.uint8)
    with service.frame_lock:
        service.color_frames.extend([(99.5, frame), (100.0, frame.copy())])

    service.analyze_continuous(100.0)

    run_pipeline.assert_called_once()
    assert run_pipeline.call_args.kwargs["capture_debug"] is True
    assert service.last_continuous_result is stable
    assert service.qualification_results[-1] == (100.0, stable)


def test_worker_captures_motion_debug_while_analysis_slot_is_busy() -> None:
    accepted = MotionQualificationResult(False, 0.1, 0.48, "quiet", 2, {})
    run_pipeline = Mock(return_value=accepted)
    limiter = FairMotionAnalysisLimiter(1)
    stop_event = threading.Event()
    service = _service(_hooks(run_pipeline=run_pipeline))
    service.limiter = limiter
    gray = np.zeros((90, 160), dtype=np.uint8)
    gray.setflags(write=False)
    with service.frame_lock:
        service.frames.extend([(99.0, gray), (100.0, gray)])
    service.debug_store.set_enabled(True)

    with limiter.acquire("blocker"):
        worker = threading.Thread(target=service.run, args=(stop_event,))
        worker.start()
        service.submit_frame(
            np.zeros((90, 160, 3), dtype=np.uint8),
            12.0,
            stop_event,
            102.0,
        )
        deadline = time.monotonic() + 2.0
        while not run_pipeline.called and time.monotonic() < deadline:
            time.sleep(0.01)
        stop_event.set()
    worker.join(timeout=2.0)

    assert not worker.is_alive()
    run_pipeline.assert_called()
    assert run_pipeline.call_args.kwargs.get("capture_debug") is True
    assert run_pipeline.call_args.kwargs.get("isolated") is True


def test_quiet_pipeline_results_warm_visual_backup() -> None:
    stable = MotionQualificationResult(False, 0.0, 0.48, "no_motion_blobs", 2, {})
    run_pipeline = Mock(return_value=stable)
    service = _service(_hooks(run_pipeline=run_pipeline, trigger_mode="camera_rescue"))
    frame = np.full((90, 160, 3), 45, dtype=np.uint8)

    for captured_at in (100.0, 103.0, 106.0, 109.0, 112.0):
        with service.frame_lock:
            service.color_frames.extend(
                [(captured_at - 0.5, frame.copy()), (captured_at, frame.copy())]
            )
        service.analyze_continuous(captured_at)

    assert run_pipeline.call_count == 5
    assert service.ema_v2.scene_ready is True
    assert service.ema_verification.scene_ready is True
    assert service.primary_last_processed_at == 112.0


def test_stop_requested_before_adaptive_admission_prevents_publication() -> None:
    accepted = MotionQualificationResult(True, 0.8, 0.48, "qualified", 3, {})
    publish_event = Mock()
    fusion = Mock()
    service = _service(
        _hooks(
            run_pipeline=Mock(return_value=accepted),
            with_source_evidence=fusion,
            publish_event=publish_event,
            trigger_mode="adaptive",
        )
    )

    service.request_stop()
    with service.frame_lock:
        service.color_frames.extend(
            [
                (99.5, np.full((90, 160, 3), 12, dtype=np.uint8)),
                (100.0, np.full((90, 160, 3), 70, dtype=np.uint8)),
            ]
        )

    service.analyze_continuous(100.0)

    assert list(service.events.queue.queue) == []
    publish_event.assert_not_called()


def test_ema_v2_qualified_edge_bypasses_legacy_fusion_gate() -> None:
    accepted = MotionQualificationResult(True, 0.9, 0.48, "qualified", 3, {})
    service = _service(
        _hooks(
            with_source_evidence=Mock(side_effect=RuntimeError("fusion unavailable")),
        )
    )
    service.ema_v2.scene_ready = True
    service.ema_v2.analysis_started_at = 90.0
    service.ema_v2.observation_count = 3
    samples = [
        (99.5, np.zeros((90, 160, 3), dtype=np.uint8)),
        (100.0, np.zeros((90, 160, 3), dtype=np.uint8)),
    ]

    for captured_at in (100.0, 101.0, 102.0):
        service.consider_visual_backup(accepted, samples, captured_at)

    service.qualification.with_source_evidence.assert_not_called()
    trigger = service.events.queue.get_nowait()
    assert trigger.prequalified.reason == "ema_v2_qualified"
    assert trigger.detection_intent_id


def test_persistent_accepted_ema_below_rescue_score_still_requests_analysis() -> None:
    service = _service(_hooks())
    for conditioner in (service.ema_v2, service.ema_verification):
        conditioner.scene_ready = True
        conditioner.analysis_started_at = 90.0
        conditioner.observation_count = 3
    accepted = MotionQualificationResult(True, 0.61, 0.48, "qualified", 3, {})
    samples = [(100.0, np.zeros((90, 160, 3), dtype=np.uint8))]

    for captured_at in (100.0, 100.5, 101.0, 101.5, 102.0, 102.5, 103.0):
        service.consider_visual_backup(accepted, samples, captured_at)

    trigger = service.events.queue.get_nowait()
    assert trigger.prequalified.features["security_verification"] is True
    assert (
        trigger.prequalified.features["security_verification_reason"]
        == "persistent_ema"
    )
    assert trigger.prequalified.features["visual_backup_required_score"] == 0.48


def test_route_watch_accelerates_below_score_ema_verification() -> None:
    service = _service(_hooks())
    onvif_observer = Mock()
    service.set_onvif_effectiveness_observer(onvif_observer)
    watch = SimpleNamespace(as_dict=lambda: {
        "source_camera_id": "gate",
        "target_camera_id": "back-left",
        "source_event_id": 44,
    })
    service.set_security_verification_context(
        route_watch=lambda _camera_id, _captured_at: watch,
    )
    accepted = MotionQualificationResult(True, 0.61, 0.48, "qualified", 3, {})
    samples = [(100.0, np.zeros((90, 160, 3), dtype=np.uint8))]

    service.consider_visual_backup(accepted, samples, 100.0)

    trigger = service.events.queue.get_nowait()
    features = trigger.prequalified.features
    assert features["security_verification_reason"] == "route_watch"
    assert features["route_detection_watch"]["source_event_id"] == 44
    assert features["security_verification_bypass_limits"] is True
    onvif_observer.assert_not_called()


def test_overlapping_route_replays_keep_their_own_durable_occurrences(tmp_path) -> None:
    service = _service(_hooks())
    store = EventStore(tmp_path)
    service.events = MotionEventCoordinator(
        camera_id="gate", queue_size=4, retry_limit=2, durable_store=store,
    )
    watches = RouteDetectionWatch([
        CameraTransitionRoute(from_camera=source, to_camera="gate", max_seconds=30)
        for source in ("garage", "drive")
    ])
    service.set_security_verification_context(route_watch=watches.match)
    older, newer = [
        watches.observe_incident(
            camera_id=source, event_id=event_id, event_at=at, objects=[{"label": "car"}],
        )[0]
        for source, event_id, at in (("garage", 1, 100.0), ("drive", 2, 105.0))
    ]
    result = MotionQualificationResult(True, 0.56, 0.48, "qualified", 3, {})
    service.recent_accepted_results.append((107.0, result))

    assert watches.match("gate", 107.0) is newer
    assert service.consider_route_watch(older)
    assert service.consider_route_watch(newer)
    assert service.consider_route_watch(older)
    assert store.motion_trigger_status("gate") == {"queued": 2}
    assert service.events.queue.qsize() == 2
    for watch in (older, newer):
        trigger = service.events.next_trigger(timeout=0.1)
        assert trigger is not None
        assert trigger.detection_intent_id == f"route:gate:{watch.source_camera_id}:{watch.source_event_id}"
        assert trigger.prequalified.features["route_detection_watch"] == watch.as_dict()

    # A consumed watch must not fall through to an unrelated live match.
    assert watches.consume_origin("gate", "garage", 1) == (older,)
    assert not service.consider_route_watch(older)
    assert watches.match("gate", 107.0) is newer
    # Expired watches stay expired even with historical samples in memory.
    assert watches.snapshot(136.0) == ()
    assert not service.consider_route_watch(newer)


def test_route_replay_returns_false_when_queue_rejects_trigger() -> None:
    service = _service(_hooks())
    watches = RouteDetectionWatch([
        CameraTransitionRoute(from_camera="garage", to_camera="gate", max_seconds=30)
    ])
    watch = watches.observe_incident(
        camera_id="garage", event_id=1, event_at=100.0, objects=[{"label": "car"}],
    )[0]
    service.set_security_verification_context(route_watch=watches.match)
    service.recent_accepted_results.append((
        107.0, MotionQualificationResult(True, 0.56, 0.48, "qualified", 3, {}),
    ))
    service.events.enqueue = Mock(return_value=False)

    assert not service.consider_route_watch(watch)
    service.events.enqueue.assert_called_once()
    service.state.publish_event.assert_not_called()


def test_route_watch_replays_recent_accepted_ema_seen_before_confirmation() -> None:
    service = _service(_hooks())
    accepted = MotionQualificationResult(True, 0.56, 0.48, "qualified", 3, {})
    service.recent_accepted_results.append((105.0, accepted))
    watch = SimpleNamespace(
        target_camera_id="gate",
        eligible_at=100.0,
        expires_at=110.0,
        as_dict=lambda: {
            "source_camera_id": "lower-garage",
            "target_camera_id": "gate",
            "source_event_id": 45,
        },
    )
    service.set_security_verification_context(
        route_watch=lambda _camera_id, captured_at, _requested=None: (
            watch if 100.0 <= captured_at <= 110.0 else None
        ),
    )

    assert service.consider_route_watch(watch) is True

    trigger = service.events.queue.get_nowait()
    assert trigger.event_at.timestamp() == 105.0
    assert (
        trigger.prequalified.features["security_verification_reason"]
        == "route_watch"
    )


def test_route_watch_replays_durable_ema_after_service_restart() -> None:
    service = _service(_hooks(), camera_id="back-right")
    watch = SimpleNamespace(
        target_camera_id="back-right",
        eligible_at=100.0,
        expires_at=110.0,
        as_dict=lambda: {
            "source_camera_id": "back-middle",
            "target_camera_id": "back-right",
            "source_event_id": 44723,
        },
    )
    service.set_security_verification_context(
        route_watch=lambda _camera_id, captured_at, _requested=None: (
            watch if 100.0 <= captured_at <= 110.0 else None
        ),
        load_ema_candidates=lambda _camera_id, _start, _end: [(
            105.0,
            {
                "accepted": True,
                "score": 0.5545,
                "threshold": 0.48,
                "reason": "qualified",
                "frame_count": 3,
                "features": {"motion_regions": [[0.1, 0.2, 0.3, 0.4]]},
                "telemetry": {},
            },
        )],
    )

    assert service.consider_route_watch(watch) is True

    trigger = service.events.queue.get_nowait()
    assert trigger.event_at.timestamp() == 105.0
    assert trigger.detection_intent_id == "route:back-right:back-middle:44723"
    assert (
        trigger.prequalified.features["security_verification_reason"]
        == "route_watch"
    )


def test_confirmed_route_chain_replays_reported_multi_camera_vehicle_trace() -> None:
    watches = RouteDetectionWatch([
        CameraTransitionRoute(
            from_camera="lower-garage",
            to_camera="gate",
            max_seconds=30,
        ),
        CameraTransitionRoute(
            from_camera="lower-garage",
            to_camera="upper-garage",
            max_seconds=30,
        ),
        CameraTransitionRoute(
            from_camera="gate",
            to_camera="back-left",
            max_seconds=30,
        ),
        CameraTransitionRoute(
            from_camera="back-left",
            to_camera="back-middle",
            max_seconds=30,
        ),
        CameraTransitionRoute(
            from_camera="back-middle",
            to_camera="back-right",
            max_seconds=30,
        ),
    ])
    observations = {
        "gate": (1001.0, 0.7250),
        "upper-garage": (1004.0, 0.7651),
        "back-left": (1027.0, 0.7101),
        "back-middle": (1029.0, 0.6107),
        "back-right": (1048.0, 0.5545),
    }
    services: dict[str, MotionAnalysisService] = {}
    route_paths: dict[str, tuple[str, ...]] = {}
    route_origins: dict[str, tuple[str, int]] = {}
    for camera_id, (captured_at, score) in observations.items():
        service = _service(_hooks(), camera_id=camera_id)
        service.recent_accepted_results.append((
            captured_at,
            MotionQualificationResult(
                True,
                score,
                0.48,
                "qualified",
                3,
                {},
            ),
        ))
        service.set_security_verification_context(
            route_watch=watches.match,
        )
        services[camera_id] = service

    def confirm(camera_id: str, event_id: int, event_at: float) -> None:
        origin_camera_id, origin_event_id = route_origins.get(camera_id, ("", 0))
        for watch in watches.observe_incident(
            camera_id=camera_id,
            event_id=event_id,
            event_at=event_at,
            objects=[{"label": "car", "incident_eligible": True}],
            route_path=route_paths.get(camera_id, ()),
            origin_camera_id=origin_camera_id,
            origin_event_id=origin_event_id,
        ):
            route_paths[watch.target_camera_id] = watch.route_path
            route_origins[watch.target_camera_id] = (
                watch.origin_camera_id,
                watch.origin_event_id,
            )
            assert services[watch.target_camera_id].consider_route_watch(watch)

    confirm("lower-garage", 44720, 1000.0)
    confirm("gate", 44721, 1001.0)
    confirm("back-left", 44722, 1027.0)
    confirm("back-middle", 44723, 1029.0)

    for camera_id, service in services.items():
        trigger = service.events.queue.get_nowait()
        assert trigger.prequalified.features["security_verification_reason"] == "route_watch"
        assert trigger.prequalified.features["security_verification_bypass_limits"] is True
        assert trigger.event_at.timestamp() == observations[camera_id][0]
        watch_details = trigger.prequalified.features["route_detection_watch"]
        assert watch_details["origin_camera_id"] == "lower-garage"
        assert watch_details["origin_event_id"] == 44720

    # EMA admission alone must not consume any watch before durable event admission.
    assert watches.status(1048.0)["consumed"] == 0


def test_route_verification_wins_when_ordinary_conditioner_also_qualifies() -> None:
    service = _service(_hooks())
    accepted = MotionQualificationResult(True, 0.9, 0.48, "qualified", 3, {})
    service.ema_v2.scene_ready = True
    service.ema_v2.analysis_started_at = 90.0
    service.ema_v2.observation_count = 3
    policy = service.qualification.visual_backup_policy()
    service.ema_v2.evaluate(accepted, 98.0, 998.0, policy, detection_enabled=True)
    service.ema_v2.evaluate(accepted, 99.0, 999.0, policy, detection_enabled=True)
    watch = SimpleNamespace(as_dict=lambda: {
        "source_camera_id": "lower-garage",
        "target_camera_id": "gate",
        "source_event_id": 46,
    })
    service.set_security_verification_context(
        route_watch=lambda _camera_id, _captured_at: watch,
    )

    service.consider_visual_backup(
        accepted,
        [(100.0, np.zeros((90, 160, 3), dtype=np.uint8))],
        100.0,
    )

    trigger = service.events.queue.get_nowait()
    assert trigger.prequalified.features["security_verification_reason"] == "route_watch"


@pytest.mark.parametrize("terminal", [False, True])
def test_route_watch_gets_distinct_durable_intent_during_existing_episode(
    terminal: bool,
) -> None:
    service = _service(_hooks())
    service.ema_v2.scene_ready = True
    service.ema_v2.analysis_started_at = 80.0
    service.ema_v2.observation_count = 3
    strong = MotionQualificationResult(True, 0.9, 0.48, "qualified", 3, {})
    samples = [(100.0, np.zeros((90, 160, 3), dtype=np.uint8))]
    for captured_at in (100.0, 101.0, 102.0):
        service.consider_visual_backup(strong, samples, captured_at)
    original = service.events.queue.get_nowait()
    if terminal:
        service.events.episode_controller.complete(
            original.detection_intent_id,
            occurred_monotonic=time.monotonic(),
        )

    watch = SimpleNamespace(as_dict=lambda: {
        "source_camera_id": "lower-garage",
        "target_camera_id": "gate",
        "source_event_id": 44720,
    })
    service.set_security_verification_context(
        route_watch=lambda _camera_id, _captured_at: watch,
    )
    route_result = MotionQualificationResult(
        True,
        0.55,
        0.48,
        "qualified",
        3,
        {},
    )

    service.consider_visual_backup(route_result, samples, 120.0)

    routed = service.events.queue.get_nowait()
    assert routed.detection_intent_id == "route:gate:lower-garage:44720"
    assert routed.detection_intent_id != original.detection_intent_id
    assert routed.event_at.timestamp() == 120.0


def test_degraded_onvif_accelerates_below_score_ema_verification() -> None:
    service = _service(_hooks())
    for conditioner in (service.ema_v2, service.ema_verification):
        conditioner.scene_ready = True
        conditioner.analysis_started_at = 90.0
        conditioner.observation_count = 3
    service.set_security_verification_context(
        onvif_effectiveness=lambda: {
            "signal_degraded": True,
            "signal_effectiveness_status": "degraded",
        },
    )
    accepted = MotionQualificationResult(True, 0.55, 0.48, "qualified", 3, {})
    samples = [(100.0, np.zeros((90, 160, 3), dtype=np.uint8))]

    for captured_at in (100.0, 101.0, 102.0):
        service.consider_visual_backup(accepted, samples, captured_at)

    trigger = service.events.queue.get_nowait()
    assert (
        trigger.prequalified.features["security_verification_reason"]
        == "onvif_degraded"
    )
    assert (
        trigger.prequalified.features["onvif_signal_effectiveness_status"]
        == "degraded"
    )


def test_visual_backup_audits_one_summary_for_sustained_below_gate_episode() -> None:
    dependencies = _hooks()
    service = _service(dependencies)
    below_gate = [
        MotionQualificationResult(True, score, 0.48, "qualified", 3, {})
        for score in (0.61, 0.69, 0.65)
    ]
    quiet = MotionQualificationResult(False, 0.1, 0.48, "low_score", 3, {})
    service.ema_v2.scene_ready = True
    service.ema_v2.analysis_started_at = 90.0
    service.ema_v2.observation_count = 3
    frames = [
        np.full((90, 160, 3), value, dtype=np.uint8)
        for value in (10, 20, 30, 40)
    ]

    for index, result in enumerate([*below_gate, quiet]):
        service.consider_visual_backup(
            result,
            [(100.0 + index * 0.5, frames[index])],
            100.0 + index * 0.5,
        )

    service.audit_recorder.record_audit.assert_called_once()
    audit = service.audit_recorder.record_audit.call_args.kwargs
    assert audit["category"] == "visual_backup"
    assert audit["reason"] == "visual_backup_below_threshold"
    assert audit["score"] == 0.69
    assert audit["features"]["visual_backup_required_score"] == 0.7
    assert audit["features"]["visual_backup_credible_frames"] == 3
    assert audit["features"]["visual_backup_episode_duration_seconds"] == 1.0
    dependencies.media.sample_rejected_motion_frame.assert_called_once()
    stored_frame = dependencies.media.sample_rejected_motion_frame.call_args.args[2]
    assert stored_frame is frames[1]


def test_visual_backup_does_not_audit_one_frame_below_gate_noise() -> None:
    dependencies = _hooks()
    service = _service(dependencies)
    accepted = MotionQualificationResult(True, 0.69, 0.48, "qualified", 3, {})
    quiet = MotionQualificationResult(False, 0.1, 0.48, "low_score", 3, {})
    service.ema_v2.scene_ready = True
    service.ema_v2.analysis_started_at = 90.0
    service.ema_v2.observation_count = 3
    frame = np.zeros((90, 160, 3), dtype=np.uint8)

    service.consider_visual_backup(accepted, [(100.0, frame)], 100.0)
    service.consider_visual_backup(quiet, [(100.5, frame)], 100.5)

    service.audit_recorder.record_audit.assert_not_called()
    dependencies.media.sample_rejected_motion_frame.assert_not_called()


def test_first_ema_candidate_persist_failure_is_logged_shortly_after_boot() -> None:
    # time.monotonic() counts from boot on Linux; "never logged" must not be
    # treated as monotonic time 0, or the first failure within 60 s of boot
    # is silently dropped.
    dependencies = _hooks()
    service = _service(dependencies)
    service.set_security_verification_context(
        record_ema_candidate=Mock(side_effect=RuntimeError("ledger unavailable"))
    )

    with patch(
        "survng.app.motion_analysis_service.time.monotonic",
        side_effect=[5.0, 6.0],
    ), patch("survng.app.motion_analysis_service.LOGGER") as logger:
        result = MotionQualificationResult(True, 0.56, 0.48, "qualified", 3, {})
        service._persist_ema_route_candidate(100.0, result)
        service._persist_ema_route_candidate(101.0, result)

    logger.exception.assert_called_once()


def test_route_cache_targets_follow_reload_and_preserve_preconfirmation_evidence() -> None:
    watches = RouteDetectionWatch()
    outgoing = CameraTransitionRoute(from_camera="gate", to_camera="garage")
    hooks = _hooks()
    service = _service(hooks)
    sink = Mock()
    service.set_security_verification_context(
        route_watch=watches.match, record_ema_candidate=sink,
        is_route_target=watches.is_inbound_target,
    )
    accepted = MotionQualificationResult(True, 0.56, 0.48, "qualified", 3, {})
    hooks.qualification.run_pipeline.return_value = accepted
    frame = np.zeros((8, 8, 3), dtype=np.uint8)
    service.color_frames.append((99.0, frame))

    def sample(at: float) -> None:
        service.color_frames.append((at, frame))
        service.analyze_continuous(at)

    sample(100.0)
    watches.reconfigure([outgoing, CameraTransitionRoute(
        from_camera="drive", to_camera="gate", enabled=False,
    )])
    sample(101.0)
    sink.assert_not_called()
    assert service._last_submitted_ema_candidate_at == 0.0
    watches.reconfigure([outgoing.model_copy(update={"bidirectional": True})])
    assert watches.is_inbound_target("garage")
    assert watches.is_inbound_target("gate")
    sample(102.0)
    sink.assert_called_once()
    assert sink.call_args.args[:2] == ("gate", 102.0)
    watch, = watches.observe_incident(
        camera_id="garage", event_id=7, event_at=101.5,
        objects=[{"label": "car", "incident_eligible": True}],
    )
    assert service.consider_route_watch(watch)
    assert service.events.queue.get_nowait().detection_intent_id == "route:gate:garage:7"
    watches.reconfigure([])
    sample(103.0)
    sink.assert_called_once()
