"""Recording chronology regressions from delayed and interrupted incident tracking."""
from datetime import datetime, timezone
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

from survng.app.config import CameraConfig, ObjectTrackingConfig
from survng.app.object_tracking import ObjectTrackingSession
from survng.app.object_track.types import TrackingFrameBatch


def detection():
    return {"label": "person", "confidence": 0.9,
            "box": {"x1": 10, "y1": 10, "x2": 40, "y2": 80}}


def run_session(provider, *, fps=2.0, seconds=15.0, detector=None, on_update=None,
                cap=2, cursor_aware=False, live_provider=None, window=None):
    seed = datetime.fromtimestamp(time.time() - 50.0, timezone.utc).timestamp()
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    updates, requests = [], []

    def read(start, end, sample_fps, width, *, after_epoch=None):
        requests.append((start - seed, end - seed))
        if cursor_aware:
            return provider(start - seed, end - seed, seed, frame, after=after_epoch - seed)
        return provider(start - seed, end - seed, seed, frame)

    def update(_id, payload, _objects):
        updates.append(payload)
        if on_update:
            on_update(session, payload)
        return {}

    session = ObjectTrackingSession(
        camera=CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
        config=ObjectTrackingConfig(sample_fps=fps, max_session_seconds=seconds,
                                    max_catchup_frames_per_tick=cap, lost_timeout_seconds=4,
                                    persist_interval_seconds=0),
        detector=detector or SimpleNamespace(
            config=SimpleNamespace(confidence_threshold=0.7, require_incident_zone=False),
            detect=lambda *_a, **_k: [detection()],
        ),
        frame_provider=(lambda: live_provider(seed, frame)) if live_provider else
                       (lambda: (frame, time.time(), time.monotonic())),
        catchup_frame_provider=read, update_event=update, publisher=None,
        window_provider=(lambda _id, _at: (seed + window[0], seed + window[1])) if window else None,
        limiter=threading.BoundedSemaphore(1),
    )
    session.set_accepting(True)
    with (
        patch("survng.app.object_track.session.TRACKING_CATCHUP_SETTLE_SECONDS", 0.03),
        patch("survng.app.object_track.session.TRACKING_CATCHUP_RETRY_SECONDS", 0.01),
    ):
        assert session.start(1, datetime.fromtimestamp(seed, timezone.utc), [detection()], frame)
        try:
            assert session.wait_stopped(2)
        finally:
            session.stop()
    assert session.limiter.acquire(blocking=False), "capacity must be released"
    session.limiter.release()
    return updates, requests, seed


def frames_at(offsets):
    def provider(start, end, seed, frame):
        return [(seed + offset, frame) for offset in offsets if start - 1e-6 <= offset <= end + 1e-6]
    return provider


def test_fifty_second_handoff_walks_all_batches_within_media_horizon():
    updates, requests, seed = run_session(frames_at([i / 2 for i in range(1, 31)]))
    result = updates[-1]
    assert result["state"] == "complete"
    assert result["completion_reason"] == "tracking_window_complete"
    assert result["frames_processed"] == 30
    assert len(requests) == 15
    assert all(end - start <= 1.0 + 1e-6 and end <= 15 + 1e-6 for start, end in requests)
    assert result["tracks"][0]["observations"] == 31
    assert result["tracks"][0]["state"] == "confirmed"  # wall time must not age it out
    assert abs(datetime.fromisoformat(result["analyzed_through"]).timestamp() - seed - 15) < 0.001


def test_front_side_irregular_timestamps_are_valid_observations():
    offsets = [0.529, 0.826, 1.16, 1.519, 1.882, 2.162, 2.37, 2.669, 3.158]
    updates, _, _ = run_session(frames_at(offsets), fps=3, seconds=4)
    assert updates[-1]["frames_processed"] >= 5
    assert len(updates[-1]["tracks"]) == 1


def test_readable_prefix_boundary_is_not_lost_on_next_batch():
    calls = []
    def provider(start, end, seed, frame):
        calls.append(start)
        return TrackingFrameBatch(((seed + 0.5, frame),), seed + 0.5, "recorder_epoch_changed")
    updates, _, _ = run_session(provider)
    assert len(calls) == 1
    assert updates[-1]["state"] == "interrupted"
    assert updates[-1]["completion_reason"] == "recorder_epoch_changed"
    assert updates[-1]["frames_processed"] == 1


def test_missing_interior_frames_never_jump_to_newer_recording_or_live():
    updates, _, _ = run_session(frames_at([0.5, 6, 6.5, 7]))
    assert updates[-1]["frames_processed"] == 1
    assert updates[-1]["state"] == "interrupted"
    assert updates[-1]["coverage_incomplete"]
    assert updates[-1]["tracks"][0]["state"] == "confirmed"
    assert updates[-1]["completion_reason"] == "missing_media_while_object_active"


def test_deferred_inference_retries_same_frame_before_later_frames():
    seen = []
    def detect(frame, **kwargs):
        index = int(frame[0, 0, 0])
        seen.append(index)
        return [{"status": "inference_deferred"}] if len(seen) <= 5 else [detection()]
    detector = SimpleNamespace(config=SimpleNamespace(confidence_threshold=0.7, require_incident_zone=False), detect=detect)
    def provider(start, end, seed, frame):
        return [(seed + i / 2, np.full_like(frame, i)) for i in range(1, 7) if start - 1e-6 <= i / 2 <= end + 1e-6]
    updates, _, _ = run_session(provider, seconds=3, detector=detector)
    assert seen == [1, 1, 1, 1, 1, 1, 2, 3, 4, 5, 6]
    assert updates[-1]["state"] == "complete"


def test_processing_budget_exhaustion_preserves_cursor_and_reports_incomplete():
    def exhaust(session, payload):
        if payload["frames_processed"] == 1:
            session._deadline = time.monotonic() - 1
    updates, _, seed = run_session(frames_at([0.5, 1, 1.5]), on_update=exhaust)
    assert updates[-1]["state"] == "interrupted"
    assert updates[-1]["completion_reason"] == "processing_budget_exhausted"
    assert updates[-1]["frames_processed"] == 1
    assert updates[-1]["tracks"][0]["state"] == "confirmed"
    assert abs(datetime.fromisoformat(updates[-1]["analyzed_through"]).timestamp() - seed - 0.5) < 0.001


def test_explicit_stop_does_not_claim_completion():
    def stop(session, payload):
        if payload["frames_processed"] == 1:
            session.request_stop()
    updates, _, _ = run_session(frames_at([0.5, 1, 1.5]), on_update=stop)
    assert updates[-1]["state"] == "interrupted"
    assert updates[-1]["coverage_incomplete"]
    assert updates[-1]["completion_reason"] == "session_stopped"


def test_subsample_tail_completes_without_claiming_extra_analyzed_frames():
    updates, _, seed = run_session(frames_at([0.5, 1, 1.5, 2, 2.5]), fps=3, seconds=3)
    assert updates[-1]["state"] == "complete"
    assert updates[-1]["frames_processed"] == 5
    assert abs(datetime.fromisoformat(updates[-1]["analyzed_through"]).timestamp() - seed - 2.5) < 0.001
    assert updates[-1]["updated_at"] == updates[-1]["analyzed_through"]


def test_empty_boundary_batch_preserves_specific_continuity_reason():
    def provider(start, end, seed, frame):
        return TrackingFrameBatch((), seed + start, "capture_generation_changed")
    updates, requests, _ = run_session(provider)
    assert len(requests) == 1
    assert updates[-1]["frames_processed"] == 0
    assert updates[-1]["state"] == "interrupted"
    assert updates[-1]["completion_reason"] == "capture_generation_changed"
    assert updates[-1]["coverage_interruption"] == "capture_generation_changed"


def buffered_timeline_provider(offsets, *, boundary_at=None):
    from unittest.mock import Mock
    from survng.app.tracking_frames import CameraFrameTimeline
    timeline = None

    def provider(start, end, seed, frame, *, after):
        nonlocal timeline
        if timeline is None:
            recorder = Mock()
            recorder.recording_rows_between.return_value = []
            timeline = CameraFrameTimeline(
                camera=CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
                capture=Mock(), recorder=recorder, stop_event=threading.Event(), sample_fps=lambda: 2,
            )
            timeline.frames.extend((seed + offset, frame) for offset in offsets)
            if boundary_at is not None:
                # A live restart records a continuity boundary without erasing
                # the separately retained main frames used by this fixture.
                timeline.clear("live", captured_at=seed + boundary_at)
        return timeline.read_recorded_frames(seed + start, seed + end, 2, 100,
                                             after_epoch=seed + after)
    return provider


def test_single_frame_batch_reads_positive_duration_through_actual_timeline():
    updates, requests, _ = run_session(
        buffered_timeline_provider([0.5, 1, 1.5, 2, 2.5, 3]),
        seconds=3, cap=1, cursor_aware=True,
    )
    assert updates[-1]["state"] == "complete"
    assert updates[-1]["frames_processed"] == 6
    assert all(0 < end - start <= 0.5 + 1e-6 for start, end in requests if start < 3 - 1e-6)
    assert requests[0][1] > requests[0][0]


def test_boundary_between_cursor_and_next_sample_is_not_skipped():
    updates, _, _ = run_session(
        buffered_timeline_provider([0.5, 1, 1.5, 2, 2.5, 3], boundary_at=1.25),
        seconds=3, cap=1, cursor_aware=True,
    )
    assert updates[-1]["state"] == "interrupted"
    assert updates[-1]["frames_processed"] == 2
    assert updates[-1]["completion_reason"] == "capture_generation_changed"


def test_available_tail_frame_is_analyzed_before_applying_horizon_tolerance():
    updates, _, seed = run_session(frames_at([0.5, 1, 1.5, 2, 2.5, 3]), fps=3, seconds=3)
    assert updates[-1]["state"] == "complete"
    assert updates[-1]["frames_processed"] == 6
    assert abs(datetime.fromisoformat(updates[-1]["analyzed_through"]).timestamp() - seed - 3) < 0.001


def test_boundary_in_tolerated_tail_is_not_hidden_by_completion():
    updates, _, _ = run_session(
        buffered_timeline_provider([0.5, 1, 1.5, 2, 2.5], boundary_at=2.8),
        seconds=3, cursor_aware=True,
    )
    assert updates[-1]["state"] == "interrupted"
    assert updates[-1]["completion_reason"] == "capture_generation_changed"


def test_deferred_live_inference_retries_retained_sample_beyond_media_settle_timeout():
    calls, live_reads = [], []
    def live(seed, frame):
        live_reads.append(True)
        # The live capture slot may disappear or advance after the first read.
        return (frame, seed + 0.5, 1.0) if len(live_reads) == 1 else None
    def detect(frame, **kwargs):
        calls.append(True)
        return [{"status": "inference_deferred"}] if len(calls) <= 5 else [detection()]
    def stop_after_success(session, payload):
        if payload["frames_processed"]:
            session.request_stop()
    detector = SimpleNamespace(config=SimpleNamespace(confidence_threshold=0.7, require_incident_zone=False), detect=detect)
    updates, _, seed = run_session(frames_at([]), seconds=3, detector=detector,
                                   live_provider=live, on_update=stop_after_success)
    assert len(calls) == 6
    assert len(live_reads) == 1
    assert updates[-1]["frames_processed"] == 1
    assert updates[-1]["completion_reason"] == "session_stopped"
    assert abs(datetime.fromisoformat(updates[-1]["analyzed_through"]).timestamp() - seed - 0.5) < 0.001


def test_live_fallback_checks_boundary_beyond_decoded_batch():
    def stop_after_success(session, payload):
        if payload["frames_processed"]:
            session.request_stop()
    updates, requests, _ = run_session(
        buffered_timeline_provider([], boundary_at=1.25), seconds=3, cap=1,
        cursor_aware=True, live_provider=lambda seed, frame: (frame, seed + 1.5, 1),
        on_update=stop_after_success,
    )
    assert updates[-1]["frames_processed"] == 0
    assert updates[-1]["completion_reason"] == "capture_generation_changed"
    assert updates[-1]["state"] == "interrupted"
    assert requests == [(0.5, 1.0), (1.5, 1.5)]  # Continuity check does not expand decoding.


def test_cancellation_during_tail_read_cannot_claim_completion():
    for cancellation in ("stop", "deadline"):
        session_ref = []
        def remember(session, payload):
            if not session_ref:
                session_ref.append(session)
        def provider(start, end, seed, frame):
            if start > 2.7:
                if cancellation == "stop":
                    session_ref[0].request_stop()
                else:
                    session_ref[0]._deadline = time.monotonic() - 1
            return [(seed + offset, frame) for offset in [0.5, 1, 1.5, 2, 2.5, 3]
                    if start - 1e-6 <= offset <= end + 1e-6]
        updates, _, _ = run_session(provider, fps=3, seconds=3, cap=1, on_update=remember)
        assert updates[-1]["frames_processed"] == 5
        assert updates[-1]["state"] == "interrupted"
        assert updates[-1]["completion_reason"] == (
            "session_stopped" if cancellation == "stop" else "processing_budget_exhausted"
        )


def test_cancellation_during_empty_live_acquisition_cannot_complete_tail():
    for cancellation in ("stop", "deadline"):
        session_ref = []
        def remember(session, payload):
            if not session_ref:
                session_ref.append(session)
        def live(seed, frame):
            if cancellation == "stop":
                session_ref[0].request_stop()
            else:
                session_ref[0]._deadline = time.monotonic() - 1
            return None
        updates, _, _ = run_session(frames_at([0.5, 1, 1.5, 2, 2.5]), fps=3,
                                     seconds=3, cap=1, on_update=remember, live_provider=live)
        assert updates[-1]["frames_processed"] == 5
        assert updates[-1]["state"] == "interrupted"
        assert updates[-1]["completion_reason"] == (
            "session_stopped" if cancellation == "stop" else "processing_budget_exhausted"
        )


def test_known_boundary_at_horizon_takes_priority_over_deadline_completion():
    def expire(session, payload):
        if payload["frames_processed"] == 6:
            session._deadline = time.monotonic() - 1
    updates, _, _ = run_session(
        buffered_timeline_provider([0.5, 1, 1.5, 2, 2.5, 3], boundary_at=3),
        seconds=3, cursor_aware=True, on_update=expire,
    )
    assert updates[-1]["state"] == "interrupted"
    assert updates[-1]["coverage_incomplete"]
    assert updates[-1]["completion_reason"] == "capture_generation_changed"


def test_deferred_recorded_batch_retains_exact_frames_and_closes_provider():
    seen, closed, yielded = [], [], []

    def provider(start, end, seed, frame):
        try:
            for i in range(1, 7):
                if start - 1e-6 <= i / 2 <= end + 1e-6:
                    sample = np.full_like(frame, i)
                    yielded.append(sample)
                    yield seed + i / 2, sample
        finally:
            closed.append(True)

    def detect(frame, **kwargs):
        assert closed, "provider resources must close before inference/retry"
        seen.append(frame)
        return [{"status": "inference_deferred"}] if len(seen) <= 5 else [detection()]

    detector = SimpleNamespace(config=SimpleNamespace(confidence_threshold=0.7, require_incident_zone=False), detect=detect)
    updates, requests, _ = run_session(provider, seconds=3, cap=2, detector=detector)
    assert all(frame is seen[0] for frame in seen[:6])
    assert [int(frame[0, 0, 0]) for frame in seen] == [1] * 6 + [2, 3, 4, 5, 6]
    assert len(requests) == len(closed) == 3
    assert len(yielded) == 6  # Retained frames stay bounded by cap, even for generators.
    result = updates[-1]
    assert result["state"] == "complete"
    assert result["tracks"][0]["observations"] == 7
    assert result["processing"]["decode_batches"] == 3
    assert result["processing"]["frames_buffered"] == 6
    assert result["processing"]["inference_deferrals"] == 5
    assert result["processing"]["recorded_frame_retries"] == 5


def test_persistent_recorded_deferral_preserves_cause_at_deadline():
    session_ref, calls = [], []

    def remember(session, payload):
        session_ref[:] = [session]

    def detect(frame, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            return [detection()]
        if len(calls) == 3:
            session_ref[0]._deadline = time.monotonic() - 1
        return [{"status": "inference_deferred"}]

    detector = SimpleNamespace(config=SimpleNamespace(confidence_threshold=0.7, require_incident_zone=False), detect=detect)
    updates, requests, seed = run_session(frames_at([0.5, 1, 1.5]), detector=detector, on_update=remember)
    result = updates[-1]
    assert len(requests) == 1
    assert result["state"] == "interrupted"
    assert result["completion_reason"] == "inference_unavailable"
    assert result["frames_processed"] == 1
    assert result["processing"]["inference_deferrals"] == 2
    assert result["processing"]["recorded_frame_retries"] == 1
    assert datetime.fromisoformat(result["analyzed_through"]).timestamp() == seed + 0.5


def test_boundary_survives_deferred_and_truncated_readable_prefix():
    seen = []

    def provider(start, end, seed, frame):
        # Simulate a provider returning more than the retained-frame cap.
        frames = tuple((seed + offset, np.full_like(frame, int(offset * 2)))
                       for offset in [0.5, 1, 1.5] if offset >= start - 1e-6)
        return TrackingFrameBatch(frames, seed + 1.5, "recorder_epoch_changed")

    def detect(frame, **kwargs):
        seen.append(int(frame[0, 0, 0]))
        if seen[-1] == 2 and seen.count(2) <= 2:
            return [{"status": "inference_deferred"}]
        return [detection()]

    detector = SimpleNamespace(config=SimpleNamespace(confidence_threshold=0.7, require_incident_zone=False), detect=detect)
    updates, requests, seed = run_session(provider, detector=detector, cap=2)
    assert seen == [1, 2, 2, 2, 3]
    assert len(requests) == 2
    result = updates[-1]
    assert result["frames_processed"] == 3
    assert result["completion_reason"] == "recorder_epoch_changed"
    assert datetime.fromisoformat(result["analyzed_through"]).timestamp() == seed + 1.5


def test_cancellation_during_recorded_retry_does_not_advance_or_decode_again():
    session_ref, calls = [], []

    def remember(session, payload):
        session_ref[:] = [session]

    def detect(frame, **kwargs):
        calls.append(True)
        if len(calls) == 2:
            session_ref[0].request_stop()
        return [{"status": "inference_deferred"}]

    detector = SimpleNamespace(config=SimpleNamespace(confidence_threshold=0.7, require_incident_zone=False), detect=detect)
    updates, requests, seed = run_session(frames_at([0.5, 1]), detector=detector, on_update=remember)
    assert len(requests) == 1
    assert len(calls) == 2
    assert updates[-1]["frames_processed"] == 0
    assert updates[-1]["completion_reason"] == "session_stopped"
    assert datetime.fromisoformat(updates[-1]["analyzed_through"]).timestamp() == seed


def test_cancelled_lazy_decode_closes_without_materializing_remaining_frames():
    for cancellation in ("stop", "deadline"):
        session_ref, yielded, closed, inferred = [], [], [], []

        def remember(session, payload):
            session_ref[:] = [session]

        def provider(start, end, seed, frame):
            try:
                for offset in [0.5, 1, 1.5, 2]:
                    yielded.append(offset)
                    if cancellation == "stop":
                        session_ref[0].request_stop()
                    else:
                        session_ref[0]._deadline = time.monotonic() - 1
                    yield seed + offset, frame
            finally:
                closed.append(True)

        def detect(frame, **kwargs):
            inferred.append(True)
            return [detection()]

        detector = SimpleNamespace(config=SimpleNamespace(confidence_threshold=0.7, require_incident_zone=False), detect=detect)
        updates, requests, _ = run_session(provider, cap=4, detector=detector, on_update=remember)
        assert yielded == [0.5]
        assert closed == [True]
        assert not inferred
        assert len(requests) == 1
        assert updates[-1]["state"] == "interrupted"
        assert updates[-1]["frames_processed"] == 0
        assert updates[-1]["completion_reason"] == (
            "session_stopped" if cancellation == "stop" else "processing_budget_exhausted"
        )


def test_recorded_window_starts_empty_and_tracks_forward_through_snapshot_and_tail():
    calls = []

    def provider(start, end, seed, frame):
        return [(seed + offset, np.full_like(frame, int((offset + 2) * 2)))
                for offset in [-2, -1.5, -1, -.5, .5, 1, 1.5, 2]
                if start - 1e-6 <= offset <= end + 1e-6]

    def detect(frame, **kwargs):
        value = int(frame[0, 0, 0]); calls.append(value)
        return [] if value < 2 or value >= 6 else [detection()]

    detector = SimpleNamespace(config=SimpleNamespace(confidence_threshold=0.7, require_incident_zone=False), detect=detect)
    updates, _, seed = run_session(provider, detector=detector, window=(-2, 2))
    assert updates[0]["tracks"] == []
    assert updates[0]["analyzed_through"] is None
    result = updates[-1]
    assert result["state"] == "complete"
    assert calls == [0, 1, 2, 3, 5, 6, 7, 8]
    assert datetime.fromisoformat(result["analyzed_from"]).timestamp() == seed - 2
    assert datetime.fromisoformat(result["analyzed_through"]).timestamp() == seed + 2
    track = result["tracks"][0]
    assert len(result["tracks"]) == 1
    assert datetime.fromisoformat(track["first_seen"]).timestamp() == seed - 1
    assert result["snapshot_track_assignments"][0]["track_id"] == track["track_id"]
    assert any(abs(sample[0] - seed) < .001 for sample in track["box_history"])


def test_recorded_window_continues_after_tracks_expire_to_discover_later_objects():
    def provider(start, end, seed, frame):
        return [(seed + offset, np.full_like(frame, int(offset * 2 + 2)))
                for offset in [i / 2 for i in range(-2, 17)]
                if start - 1e-6 <= offset <= end + 1e-6]

    def detect(frame, **kwargs):
        value = int(frame[0, 0, 0])
        return [detection()] if value >= 16 else []

    detector = SimpleNamespace(config=SimpleNamespace(confidence_threshold=0.7, require_incident_zone=False), detect=detect)
    updates, _, seed = run_session(provider, detector=detector, window=(-1, 8))
    assert updates[-1]["state"] == "complete"
    assert len(updates[-1]["tracks"]) == 2
    assert datetime.fromisoformat(updates[-1]["analyzed_through"]).timestamp() == seed + 8


def test_recorded_window_cancel_before_seed_does_not_invent_snapshot_history():
    def stop_early(session, payload):
        if payload["frames_processed"] == 1:
            session.request_stop()
    updates, _, seed = run_session(frames_at([-2, -1.5, -1, -.5, .5, 1]),
                                   window=(-2, 1), on_update=stop_early,
                                   detector=SimpleNamespace(config=SimpleNamespace(confidence_threshold=.7, require_incident_zone=False), detect=lambda *_a, **_k: []))
    assert updates[-1]["tracks"] == []
    assert updates[-1]["snapshot_track_assignments"] == []
    assert updates[-1]["completion_reason"] == "session_stopped"
    assert datetime.fromisoformat(updates[-1]["analyzed_through"]).timestamp() == seed - 2


def test_recorded_window_reports_boundary_even_without_detected_objects():
    updates, _, _ = run_session(
        lambda start, end, seed, frame: TrackingFrameBatch((), seed + start, "recorder_epoch_changed"),
        window=(-2, 2),
    )
    assert updates[-1]["state"] == "interrupted"
    assert updates[-1]["completion_reason"] == "recorder_epoch_changed"
    assert updates[-1]["analyzed_through"] is None


def test_activity_baseline_is_prepared_once_and_survives_capture_buffer_reuse():
    from survng.app.scene_activity_evidence import frame_is_monochrome

    def provider(start, end, seed, frame):
        # One mutable buffer for the whole stream. The baseline advances from
        # t=1 to t=11 before this local change is seen at t=12.
        if start >= 12:
            frame[10:80, 10:40] = 230
        return [(seed + start, frame)]

    with patch(
        "survng.app.scene_activity_evidence.frame_is_monochrome", wraps=frame_is_monochrome,
    ) as measured:
        updates, _, seed = run_session(provider, fps=1, seconds=12, cap=1)
    witnesses = [witness for update in updates for sample in update["scene_samples"]
                 for witness in sample["metadata"]["activity_witnesses"]]
    assert [(item["from_epoch"], item["to_epoch"]) for item in witnesses] == [(seed + 11, seed + 12)]
    assert measured.call_count == updates[-1]["frames_processed"] == 12


def test_tracking_comparisons_preserve_native_size_and_separate_sources():
    from pathlib import Path
    from survng.app.video_frames import DecodedVideoFrame, VideoFrameReference

    def provider(start, end, seed, frame):
        # Both sizes produce the same 320x320 thumbnail.
        width = 400 if start == 1 else 800
        image = np.zeros((width, width, 3), np.uint8)
        if start in (2, 4):
            image[10:80, 10:40] = 230
        if start < 3:
            return [(seed + start, image)]
        ref = VideoFrameReference(Path("main.mp4"), start, int(start), start, 1, 1, seed + start)
        return [DecodedVideoFrame(seed + start, image, ref)]

    updates, _, seed = run_session(provider, fps=1, seconds=4, cap=1)
    current = [update["scene_samples"][-1] for update in updates if update["scene_samples"]]
    assert [item["metadata"]["frame_width"] for item in current] == [400, 800, 800, 800]
    assert [item["metadata"]["source"] for item in current] == ["tracking"] * 2 + ["recorded_main"] * 2
    assert all(not item["metadata"]["activity_witnesses"] for item in current[:3])
    [witness] = current[-1]["metadata"]["activity_witnesses"]
    assert witness["from_epoch"] == seed + 3
    assert witness["to_epoch"] == seed + 4
    assert witness["from_sample_id"] == current[2]["id"]
    assert current[2]["metadata"]["frame_timestamp_exact"]


def test_tracking_uses_one_summary_snapshot_per_persisted_frame():
    from survng.app.object_track.sparse_identity import SparseIdentityObjectTracker

    original = SparseIdentityObjectTracker.summaries
    with patch.object(SparseIdentityObjectTracker, "summaries", autospec=True, side_effect=original) as snapshots:
        updates, _, seed = run_session(frames_at([1, 2, 3]), fps=1, seconds=3)
    assert updates[-1]["frames_processed"] == 3
    assert updates[-1]["tracks"][0]["observations"] == 4
    # Check the interior frame, distinct from seed and finalization.
    assert sum(call.args[1] == seed + 2 for call in snapshots.call_args_list) == 1


@pytest.mark.parametrize("live", [False, True])
def test_expired_or_superseded_session_drops_pending_frame_before_dispatch(live):
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import Mock
    from survng.app.config import DetectorConfig
    from survng.app.inference import InferenceSupervisor

    for cancellation in ("stop", "deadline"):
        supervisor = InferenceSupervisor(DetectorConfig(enabled=False, object_worker_count=2))
        worker = supervisor._object_workers[1]
        worker.request = Mock(return_value=[detection()])
        supervisor._optional_object_workers.add(worker)
        session_ref = []

        def remember(session, _payload):
            session_ref[:] = [session]

        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(
                run_session, frames_at([] if live else [0.5]),
                detector=supervisor, on_update=remember,
                live_provider=(lambda seed, frame: (frame, seed + 0.5, 1)) if live else None,
            )
            deadline = time.monotonic() + 1
            while not supervisor.workload_status()["optional_object_queue"]["waiting"]:
                assert time.monotonic() < deadline
                time.sleep(0.001)
            if cancellation == "stop":
                session_ref[0].request_stop()
            else:
                session_ref[0]._deadline = time.monotonic() - 1
            with supervisor._device_condition:
                supervisor._optional_object_workers.remove(worker)
                supervisor._device_condition.notify_all()
            updates, _, seed = job.result(timeout=2)
        supervisor.stop()
        worker.request.assert_not_called()
        assert updates[-1]["state"] == "interrupted"
        assert updates[-1]["frames_processed"] == 0
        assert datetime.fromisoformat(updates[-1]["analyzed_through"]).timestamp() == seed
        assert updates[-1]["completion_reason"] == (
            "session_stopped" if cancellation == "stop" else "processing_budget_exhausted"
        )


@pytest.mark.parametrize("interrupt", ["stop", "deadline"])
def test_tracking_drains_inflight_reply_and_preserves_work_completed_at_deadline(interrupt):
    from unittest.mock import Mock
    from survng.app.config import DetectorConfig
    from survng.app.inference import InferenceSupervisor

    supervisor = InferenceSupervisor(DetectorConfig(enabled=False, object_worker_count=2))
    worker = supervisor._object_workers[1]
    session_ref = []

    def remember(session, _payload):
        session_ref[:] = [session]

    def poll(_timeout):
        if interrupt == "stop":
            session_ref[0].request_stop()
        else:
            session_ref[0]._deadline = time.monotonic() - 1
        return True

    connection = Mock()
    connection.poll.side_effect = poll
    connection.recv.side_effect = lambda: {
        "id": connection.send.call_args.args[0]["id"], "ok": True, "result": [detection()],
    }
    try:
        with (
            patch.object(worker, "_connection", connection),
            patch.object(worker, "_ensure_worker_locked", return_value=True),
            patch.object(worker, "_write_frame_locked", return_value={}),
        ):
            updates, _, seed = run_session(frames_at([0.5, 1]), detector=supervisor, on_update=remember)
        connection.send.assert_called_once()
        connection.recv.assert_called_once()
        assert worker.pending_requests() == 0
        assert supervisor.workload_status()["optional_active"] == 0
        result = updates[-1]
        assert result["state"] == "interrupted"
        assert result["frames_processed"] == int(interrupt == "deadline")
        assert datetime.fromisoformat(result["analyzed_through"]).timestamp() == (
            seed if interrupt == "stop" else seed + 0.5
        )
        assert result["completion_reason"] == (
            "session_stopped" if interrupt == "stop" else "processing_budget_exhausted"
        )
    finally:
        supervisor.stop()


def test_stopping_during_tracked_cover_admission_cancels_verification():
    from unittest.mock import Mock
    from survng.app.evidence_work import check_evidence_cancellation

    def verify(*args, **kwargs):
        session.request_stop()
        check_evidence_cancellation()
        dispatched.append(True)
        return [detection()]

    dispatched = []
    session = ObjectTrackingSession(
        camera=CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
        config=ObjectTrackingConfig(), detector=SimpleNamespace(detect=verify),
        frame_provider=lambda: None, update_event=Mock(), publisher=None,
        limiter=threading.BoundedSemaphore(1), snapshot_writer=Mock(), cover_promoter=Mock(),
        cover_frame_provider=lambda *_: np.full((100, 100, 3), 127, dtype=np.uint8),
    )
    session._frame_width = session._frame_height = 100
    session._cover_baseline = SimpleNamespace(
        captured_at=100, fully_framed=False, subject_area_ratio=0.01, quality_score=0.5,
    )
    session._cover_candidate = SimpleNamespace(
        captured_at=102, subject_area_ratio=0.3, edge_clearance_ratio=0.1,
        quality_score=0.7, frame_reference=SimpleNamespace(exact=True),
        tracked_objects=[dict(detection(), track_id=1)], primary_track_id=1,
    )
    session._promote_cover_candidate(1)
    assert not dispatched
    assert session._cover_promotion["cover_promotion_result"] == "cancelled"
    session.cover_promoter.assert_not_called()


def test_inference_wait_combines_cancellation_without_changing_outer_priority():
    from survng.app.evidence_work import (
        cancellable_evidence_work,
        cancellable_inference_wait,
        evidence_cancelled,
        inference_source,
        optional_evidence_work_active,
    )

    session_stopped, outer_stop = threading.Event(), threading.Event()
    with cancellable_evidence_work(outer_stop.is_set, source="outer"):
        with cancellable_inference_wait(session_stopped.is_set):
            assert optional_evidence_work_active()
            assert inference_source() == "outer"
            assert not evidence_cancelled()
            outer_stop.set()
            assert evidence_cancelled()
            outer_stop.clear()
            session_stopped.set()
            assert evidence_cancelled()
            # A just-completed dispatch must leave the scope successfully.
        assert not evidence_cancelled()
