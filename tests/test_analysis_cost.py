"""Each analysis stage reports what its passes cost, per camera."""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from tests.detector_config_fake import detector_config
from survng.app.analysis_cost import FIELDS, LEDGER, STAGES, AnalysisCostLedger
from survng.app.config import CameraConfig, ObjectTrackingConfig
from survng.app.events import EventStore
from survng.app.local_observability import _camera_snapshot
from survng.app.motion_pipeline.object_detection import RecordedDetectionResult, RecordedMotionObjectDetector
from survng.app.object_track.session import ObjectTrackingSession


@pytest.fixture(autouse=True)
def fresh_ledger():
    LEDGER.reset()
    yield
    LEDGER.reset()


def test_ledger_adds_passes_per_camera_and_stage():
    ledger = AnalysisCostLedger()
    ledger.record("gate", "confirmation", detector_calls=8, detector_ms=120.5, decode_processes=2)
    ledger.record("gate", "confirmation", detector_calls=8, detector_ms=float("nan"), decode_ms=-4)
    ledger.record("yard", "tracking", detector_calls=3)

    gate = ledger.snapshot("gate")
    assert list(gate) == list(STAGES)
    assert gate["confirmation"] == {
        "passes": 2, "detector_calls": 16, "detector_ms": 120.5, "frames_decoded": 0, "memory_frames": 0,
        "decode_processes": 2, "frame_reads": 0, "decode_ms": 0.0, "elapsed_ms": 0.0,
    }
    assert gate["tracking"] == {name: 0 for name in FIELDS}
    assert ledger.snapshot("yard")["tracking"]["detector_calls"] == 3
    assert ledger.snapshot("unknown")["live"]["passes"] == 0


def test_ledger_rejects_names_it_does_not_report():
    ledger = AnalysisCostLedger()
    with pytest.raises(ValueError):
        ledger.record("gate", "enrichment")
    with pytest.raises(ValueError):
        ledger.record("gate", "live", gpu_ms=1)


def test_sampling_pass_counts_fallback_reads_as_decode_processes():
    ledger = AnalysisCostLedger()
    ledger.record_sampling_pass("gate", "refinement", {
        "detector_request_ms": 90.0, "recording_samples_decoded": 3.0,
        "recording_batch_processes": 1.0, "recording_fallback_samples": 2.0,
        "frame_decode_ms": 410.0, "workflow_ms": 900.0,
    }, 3)
    assert ledger.snapshot("gate")["refinement"] == {
        "passes": 1, "detector_calls": 3, "detector_ms": 90.0, "frames_decoded": 3, "memory_frames": 0,
        "decode_processes": 3, "frame_reads": 0, "decode_ms": 410.0, "elapsed_ms": 900.0,
    }


def recorded_detector():
    return RecordedMotionObjectDetector(
        CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
        SimpleNamespace(config=detector_config(require_incident_zone=False)),
        SimpleNamespace(recording_rows_between=lambda *a, **kw: [], recording_at=Mock(return_value=None)),
        lambda: None,
    )


@pytest.mark.parametrize("qualification,stage", [
    (None, "refinement"),
    ({"scene_discovery": True}, "discovery"),
    ({"scene_discovery": True, "scene_confirmation": True}, "confirmation"),
    ({"cover_only": True}, "cover"),
])
def test_recorded_pass_is_recorded_under_its_stage(qualification, stage):
    backend = recorded_detector()
    result = RecordedDetectionResult(frame=None, objects=[], recording_path="", timings_ms={
        "detector_request_ms": 200.0, "recording_samples_decoded": 8.0,
        "recording_batch_processes": 2.0, "frame_decode_ms": 600.0, "workflow_ms": 1500.0,
    }, detector_calls=8)
    backend._detect_pass = Mock(return_value=result)

    assert backend.detect(datetime.fromtimestamp(1000, timezone.utc), qualification) is result

    recorded = LEDGER.snapshot("gate")
    assert recorded[stage]["passes"] == 1
    assert recorded[stage]["detector_calls"] == 8
    assert recorded[stage]["decode_processes"] == 2
    assert sum(recorded[name]["passes"] for name in STAGES) == 1


def test_live_check_is_recorded_as_live():
    backend = recorded_detector()
    backend._detect_initial_pass = Mock(return_value=RecordedDetectionResult(
        frame=None, objects=[], recording_path="", timings_ms={"detector_request_ms": 30.0}, detector_calls=1,
    ))
    backend.detect_initial(datetime.fromtimestamp(1000, timezone.utc))
    assert LEDGER.snapshot("gate")["live"] == {
        "passes": 1, "detector_calls": 1, "detector_ms": 30.0, "frames_decoded": 0, "memory_frames": 0,
        "decode_processes": 0, "frame_reads": 0, "decode_ms": 0.0, "elapsed_ms": 0.0,
    }


def test_each_detector_request_is_counted_in_the_pass_timings():
    backend = recorded_detector()
    backend.detector.detect = Mock(return_value=[])
    timing = {"detector_request_ms": 0.0, "detection_enrichment_ms": 0.0}
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    backend._detect_objects(frame, timing=timing)
    backend._detect_objects(frame, timing=timing)
    assert timing["detector_calls"] == 2.0
    result = backend._result(None, [], "", timing, time.monotonic(), refinement_pending=False)
    assert result.detector_calls == 2
    assert "detector_calls" not in result.timings_ms


def test_tracking_session_reports_its_detector_calls_once():
    reached = threading.Event()
    calls = {"count": 0}

    class Detector:
        config = SimpleNamespace(confidence_threshold=0.7, require_incident_zone=False)

        def detect(self, _frame, confidence_threshold=None):
            calls["count"] += 1
            return [{"label": "person", "confidence": 0.9, "box": {"x1": 10, "y1": 10, "x2": 40, "y2": 80}}]

    def catchup_provider(start_epoch, end_epoch, sample_fps, frame_width):
        captured_at = start_epoch
        while captured_at <= end_epoch:
            yield captured_at, np.zeros((100, 100, 3), dtype=np.uint8)
            captured_at += 1.0 / sample_fps

    def update_event(_event_id, tracking, _tracked_objects):
        if int(tracking.get("catchup_frames_processed") or 0) >= 2:
            reached.set()
        return {}

    session = ObjectTrackingSession(
        camera=CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
        config=ObjectTrackingConfig(sample_fps=2.0, max_session_seconds=3.0,
                                    max_catchup_frames_per_tick=2, persist_interval_seconds=0.0),
        detector=Detector(), frame_provider=lambda: None, catchup_frame_provider=catchup_provider,
        update_event=update_event, publisher=None, limiter=threading.BoundedSemaphore(1),
    )
    session.set_accepting(True)
    assert session.start(
        41, datetime.fromtimestamp(time.time() - 5.0, timezone.utc),
        [{"label": "person", "confidence": 0.95, "box": {"x1": 10, "y1": 10, "x2": 40, "y2": 80}}],
        np.zeros((100, 100, 3), dtype=np.uint8),
    )
    assert reached.wait(2.0)
    session.stop()

    tracking = LEDGER.snapshot("gate")["tracking"]
    assert tracking["passes"] == 1
    assert tracking["detector_calls"] == calls["count"] >= 2
    assert tracking["frames_decoded"] >= 2
    assert tracking["frame_reads"] >= 1
    # A plain iterable provider reports no decoder launches and no memory frames.
    assert tracking["decode_processes"] == 0
    assert tracking["memory_frames"] == 0



def test_tracking_session_reports_decoder_launches_and_memory_frames():
    from survng.app.object_track.types import TrackingFrameBatch
    from survng.app.video_frames import DecodedVideoFrame

    reached = threading.Event()

    class Detector:
        config = SimpleNamespace(confidence_threshold=0.7, require_incident_zone=False)

        def detect(self, _frame, confidence_threshold=None):
            return [{"label": "person", "confidence": 0.9, "box": {"x1": 10, "y1": 10, "x2": 40, "y2": 80}}]

    def catchup_provider(start_epoch, end_epoch, sample_fps, frame_width, *, after_epoch=None):
        image = np.zeros((100, 100, 3), dtype=np.uint8)
        # One recording file decoded for the first frame; the second from memory.
        return TrackingFrameBatch(
            (DecodedVideoFrame(start_epoch, image), (start_epoch + 0.5, image)),
            start_epoch + 0.5, decoder_processes=1,
        )

    def update_event(_event_id, tracking, _tracked_objects):
        if int(tracking.get("catchup_frames_processed") or 0) >= 2:
            reached.set()
        return {}

    session = ObjectTrackingSession(
        camera=CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
        config=ObjectTrackingConfig(sample_fps=2.0, max_session_seconds=3.0,
                                    max_catchup_frames_per_tick=2, persist_interval_seconds=0.0),
        detector=Detector(), frame_provider=lambda: None, catchup_frame_provider=catchup_provider,
        update_event=update_event, publisher=None, limiter=threading.BoundedSemaphore(1),
    )
    session.set_accepting(True)
    assert session.start(
        41, datetime.fromtimestamp(time.time() - 5.0, timezone.utc),
        [{"label": "person", "confidence": 0.95, "box": {"x1": 10, "y1": 10, "x2": 40, "y2": 80}}],
        np.zeros((100, 100, 3), dtype=np.uint8),
    )
    assert reached.wait(2.0)
    session.stop()

    tracking = LEDGER.snapshot("gate")["tracking"]
    assert tracking["passes"] == 1
    assert tracking["frame_reads"] >= 1
    assert tracking["decode_processes"] == tracking["frame_reads"]
    # Each read yields one decoded frame then one from memory; stopping may cut
    # the last read short, never the other way round.
    assert tracking["memory_frames"] >= 1
    assert tracking["frame_reads"] >= tracking["frames_decoded"] >= tracking["memory_frames"]


def test_new_incident_view_is_counted_once(tmp_path):
    store = EventStore(tmp_path)

    def add(second):
        observation = {"label": "person", "confidence": .9, "captured_at_epoch": 1800000000 + second,
                       "scene_track_key": "recorded:R", "frame_source": "recorded_main",
                       "frame_timestamp_exact": True, "recording_path": "recordings/gate.mp4",
                       "detection_frame_width": 100, "detection_frame_height": 100,
                       "box": {"x1": 10, "y1": 10, "x2": 30, "y2": 60}}
        store.add_event("gate", "motion", created_at=datetime.fromtimestamp(1800000000 + second, timezone.utc).isoformat(),
                        objects_json=json.dumps([{"status": "scene_observations", "observations": [observation]}]))

    add(0)
    add(5)   # same view: within the quiet window
    assert LEDGER.views("gate") == 1
    add(600)
    assert LEDGER.views("gate") == 2


def test_status_snapshot_reports_cost_for_the_camera():
    LEDGER.record_view("gate")
    LEDGER.record("gate", "tracking", detector_calls=40, decode_ms=1234.5678)
    snapshot = _camera_snapshot({"id": "gate"})["analysis_cost"]
    assert snapshot["incident_views"] == 1
    assert snapshot["stages"]["tracking"]["detector_calls"] == 40
    assert snapshot["stages"]["tracking"]["decode_ms"] == 1234.568
    assert json.dumps(snapshot, allow_nan=False)
    assert _camera_snapshot({"id": "yard"})["analysis_cost"]["incident_views"] == 0


def test_shareable_report_keeps_cost_and_drops_camera_identity():
    from survng.app.analysis_cost import shareable_report

    LEDGER.record_view("front-door")
    LEDGER.record("front-door", "tracking", detector_calls=40, decode_ms=10.5)
    LEDGER.record("back-yard", "confirmation", detector_calls=8)
    status = {
        "generated_at": "2026-12-17T14:00:00+00:00",
        "process": {"instance_id": "abc", "uptime_seconds": 7200.0, "pid": 4242},
        "tracking": {"settings": {"enabled": True, "analysis_mode": "eager"}},
        "cameras": [
            {**_camera_snapshot({"id": camera, "name": name, "detection_enabled": True})}
            for camera, name in (("front-door", "Front Door"), ("back-yard", "Back Yard"))
        ],
    }
    report = shareable_report(status)
    text = json.dumps(report, allow_nan=False)
    for private in ("front-door", "Front Door", "back-yard", "Back Yard", "4242"):
        assert private not in text
    assert [camera["camera"] for camera in report["cameras"]] == ["camera-01", "camera-02"]
    assert report["cameras"][1]["stages"]["tracking"]["detector_calls"] == 40
    assert report["analysis_mode"] == "eager"
    assert report["incident_views"] == 1
    assert report["totals"]["tracking"] == {
        "passes": 1, "detector_calls": 40, "detector_ms": 0.0, "frames_decoded": 0, "memory_frames": 0,
        "decode_processes": 0, "frame_reads": 0, "decode_ms": 10.5, "elapsed_ms": 0.0,
    }
    assert report["totals"]["confirmation"]["detector_calls"] == 8
    assert shareable_report({})["cameras"] == []


def test_live_comparison_counts_outcome_pairs_per_camera():
    from survng.app.analysis_cost import LIVE_OUTCOMES, REFINEMENT_OUTCOMES

    ledger = AnalysisCostLedger()
    ledger.record_live_comparison("gate", "nothing", "incident")
    ledger.record_live_comparison("gate", "nothing", "incident")
    ledger.record_live_comparison("gate", "unavailable", "nothing")
    ledger.record_live_comparison("gate", None, "candidates")
    ledger.record_live_comparison("gate", "something", None)

    table = ledger.live_comparison("gate")
    assert list(table) == [*LIVE_OUTCOMES, "unclassified"]
    assert all(list(table[live]) == list(REFINEMENT_OUTCOMES) for live in LIVE_OUTCOMES)
    assert table["nothing"]["incident"] == 2
    assert table["unavailable"]["nothing"] == 1
    assert table["unclassified"] == 2
    assert sum(table["something"].values()) == 0
    assert ledger.live_comparison("yard")["nothing"]["incident"] == 0
    with pytest.raises(ValueError):
        ledger.record_live_comparison("gate", "stale", "nothing")
    with pytest.raises(ValueError):
        ledger.record_live_comparison("gate", "nothing", "joined")


def _live_vs_refinement_service(tmp_path, live, refined_objects, **store_overrides):
    """The real decision handler, event store and refinement worker, with fixed frames."""
    from survng.app.motion_incidents import MotionIncidentService
    from survng.app.motion_pipeline.decision_handler import MotionDecisionHandler

    store = EventStore(tmp_path)
    for name, value in store_overrides.items():
        setattr(store, name, value)
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    refined = RecordedDetectionResult(
        frame=frame, objects=refined_objects, recording_path="", timings_ms={},
        frame_captured_at_epoch=time.time(), frame_source="recorded_main", frame_timestamp_exact=True,
    )
    handler = MotionDecisionHandler(
        camera_id="gate",
        events=store,
        detection_provider=lambda _event_at, _qualification=None: refined,
        initial_detection_provider=lambda _event_at, _qualification: live,
        snapshot_writer=lambda _frame, _at: "",
        object_serializer=json.dumps,
    )
    service = MotionIncidentService(
        camera_id="gate", decision_processor=handler, tracking_enabled=lambda: False,
        has_trackable_objects=lambda _objects: False, start_tracking=Mock(return_value=None),
        prewarm_tracking=Mock(), image_reader=Mock(return_value=None), refinement_store=store,
    )
    return service


def _run_notice(service, *, require_eligible_object=False):
    stop = threading.Event()
    service.start(stop)
    try:
        initial = service.process(
            "camera/motion", "motion", datetime.now(timezone.utc),
            {"accepted": True, "detection_intent_id": "intent-1"},
            require_eligible_object=require_eligible_object,
        )
        deadline = time.monotonic() + 5.0
        while service.status()["refinements_completed"] < 1 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert service.status()["refinements_completed"] == 1
    finally:
        stop.set()
        service.request_stop()
        assert service.wait_stopped(5.0)
    return initial


def _person():
    return {"label": "person", "confidence": 0.9, "incident_eligible": True,
            "box": {"x1": 10, "y1": 10, "x2": 40, "y2": 90}}


def _live(objects):
    return RecordedDetectionResult(
        frame=np.zeros((100, 100, 3), dtype=np.uint8), objects=objects, recording_path="", timings_ms={},
        refinement_pending=True, frame_captured_at_epoch=time.time(), frame_source="live_fast_path",
    )


def test_live_miss_then_refinement_incident_is_counted(tmp_path):
    service = _live_vs_refinement_service(tmp_path, _live([]), [_person()])
    initial = _run_notice(service)

    assert initial.object_detected is False
    table = LEDGER.live_comparison("gate")
    assert table["nothing"] == {"nothing": 0, "candidates": 0, "incident": 1}
    assert table["unclassified"] == 0
    assert LEDGER.views("gate") == 1


def test_stale_live_frame_is_counted_as_unavailable(tmp_path):
    stale = RecordedDetectionResult(
        frame=None, objects=[{"status": "fast_frame_stale", "frame_source": "live_fast_path"}],
        recording_path="", timings_ms={}, refinement_pending=True,
    )
    service = _live_vs_refinement_service(tmp_path, stale, [])
    _run_notice(service, require_eligible_object=True)

    table = LEDGER.live_comparison("gate")
    assert table["unavailable"] == {"nothing": 1, "candidates": 0, "incident": 0}


def test_refined_event_outside_an_incident_is_candidates(tmp_path):
    service = _live_vs_refinement_service(
        tmp_path, _live([_person()]), [_person()], event_in_scene_incident=lambda _event_id: False,
    )
    _run_notice(service)
    assert LEDGER.live_comparison("gate")["something"] == {"nothing": 0, "candidates": 1, "incident": 0}


def test_unreadable_incident_membership_is_unclassified_and_completes_the_job(tmp_path):
    def broken(_event_id):
        raise OSError("database is locked")

    service = _live_vs_refinement_service(tmp_path, _live([]), [_person()], event_in_scene_incident=broken)
    _run_notice(service)
    table = LEDGER.live_comparison("gate")
    assert table["unclassified"] == 1
    assert sum(sum(table[live].values()) for live in ("unavailable", "nothing", "something")) == 0


def test_status_snapshot_and_shareable_report_carry_the_comparison():
    from survng.app.analysis_cost import shareable_report

    LEDGER.record_live_comparison("front-door", "nothing", "incident")
    LEDGER.record_live_comparison("back-yard", "nothing", "incident")
    LEDGER.record_live_comparison("back-yard", "something", "candidates")
    snapshot = _camera_snapshot({"id": "back-yard"})["analysis_cost"]["live_vs_refinement"]
    assert snapshot["nothing"]["incident"] == 1
    assert snapshot["something"]["candidates"] == 1

    report = shareable_report({"cameras": [
        _camera_snapshot({"id": camera, "name": camera}) for camera in ("front-door", "back-yard")
    ]})
    assert report["schema"] == 3
    assert report["live_vs_refinement"]["nothing"]["incident"] == 2
    assert report["live_vs_refinement"]["something"]["candidates"] == 1
    assert report["cameras"][0]["live_vs_refinement"]["nothing"]["incident"] == 1
    assert "front-door" not in json.dumps(report)
