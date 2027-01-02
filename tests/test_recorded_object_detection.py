from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from collections import defaultdict
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2
import numpy as np

from tests.detector_config_fake import detector_config
from survng.app.config import CameraConfig
from survng.app.ffmpeg_hw import ffmpeg_hwaccels, render_device_available
from survng.app.motion_pipeline import recorded_evidence
from survng.app.motion_pipeline.decision_handler import MotionDecisionHandler
from survng.app.motion_pipeline.object_detection import (
    _DecodedRecordedFrame,
    _EventRecordedSampler,
    _RecordedDetectionSample,
    RecordedMotionObjectDetector,
    RECORDED_EVENT_FRAME_STAGES,
    RECORDED_ROUTE_DENSE_EVENT_FRAME_STAGES,
    resolve_recorded_refinement_plan,
    TimestampedLiveFrame,
    _image_quality,
    _representative_needs_refinement,
    _temporal_consensus,
)


def measured_gap_rows(epoch):
    """A +4.5s sample falls between the measured end of cut 33 and the start of cut 34."""
    from survng.app.recording_names import segment_name

    rows = []
    for sequence, start in enumerate((epoch - 5.475, epoch + 4.524889), 33):
        name = segment_name(datetime.fromtimestamp(start, timezone.utc), "d" * 32, sequence, uncertain_start=False)
        rows.append(dict(path=name, start_epoch=start, end_epoch=start + 9.966556,
                         playback_duration_seconds=9.966556))
    return rows


class RecordedBatchPolicyTest(unittest.TestCase):
    event = datetime.fromtimestamp(1000, timezone.utc)

    def backend(self, *, stages=None, rows=None, real_batch=False, **settings):
        config = detector_config(
            require_incident_zone=False, event_confirmation_frames=2,
            event_refinement_stages=stages or [[-1, -.5, 0, .5, 1]],
            recorded_adaptive_sampling=True, event_refinement_settle_seconds=0,
            **settings,
        )
        recorder = SimpleNamespace(
            recording_rows_between=lambda *a, **kw: rows if rows is not None else [
                {"path": "main.mp4", "start_epoch": 995, "end_epoch": 1010},
            ],
            recording_at=Mock(return_value=None),
        )
        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            SimpleNamespace(config=config), recorder, lambda: None,
        )
        if not real_batch:
            backend._read_recorded_frames = Mock(side_effect=self.decode)
        backend._read_recorded_frame = Mock(return_value=None)
        backend._detect_objects = Mock(side_effect=lambda *a, **kw: [
            detected("person", .95, (20, 20, 75, 75)),
        ])
        return backend

    @staticmethod
    def decode(path, offsets, **kwargs):
        from survng.app.motion_pipeline.object_detection import _DecodedRecordedFrame
        return {
            t: _DecodedRecordedFrame(np.full((100, 100, 3), round(t*10), np.uint8), t, True)
            for t in offsets
        }, 1

    def test_future_samples_wait_only_until_the_next_due_offset(self):
        now, waits = [1000.125], []
        backend = self.backend(stages=[[0, .5, 1]], event_refinement_retry_interval_seconds=1.)
        backend._detect_objects.side_effect = lambda *a, **kw: []

        def advance(seconds):
            self.assertGreater(seconds, 0)
            now[0] += seconds
            waits.append(seconds)

        with patch("time.time", side_effect=lambda: now[0]), patch("time.sleep", side_effect=advance):
            answer = backend.detect(self.event)
        self.assertCountEqual(answer.sampled_offsets, [0., .5, 1.])
        self.assertAlmostEqual(sum(waits), .875)
        self.assertAlmostEqual(waits[-1], .5)

    def test_first_subject_is_durable_before_bounded_secondary_sampling(self):
        from survng.app.events import EventStore
        from tests.test_scene_zone_admission import policy, zone

        for mode in ("weak", "late", "alone", "error", "edited", "existing", "overlap", "retry", "linked_retry",
                     "changed_retry", "linked_changed_retry"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                store = EventStore(Path(tmp), zone_alert_rules=lambda _: {"Approach": True})
                backend = self.backend(
                    stages=[[-1, -.5, 0, .5, 1], [1.5, 2, 2.5, 3], [5, 6]],
                    event_class_confirmation_frames={"parcel_robot": 3},
                )
                seen, emissions, calls = [], [], []
                backend._enrich_depth = Mock(wraps=backend._enrich_depth)

                def facts():
                    return [a for p in store.scene_pending_notifications() for a in p["payload"].get("zone_alerts", [])]

                def infer(frame, **kwargs):
                    at = frame[0, 0, 0].item() / 10 - 5
                    calls.append(at)
                    if at > 1 or (mode in ("alone", "late", "overlap") and at == 1):
                        seen.append([f["label"] for f in facts()])
                        if mode == "error":
                            raise RuntimeError("secondary sample unavailable")
                        if mode == "edited" and len(seen) == 1:
                            eid = store.scene_pending_notifications()[0]["payload"]["event_ids"][0]
                            current = store.get(eid)
                            edited = json.loads(current["objects_json"])
                            next(o for o in edited if o.get("label"))["confidence"] = .97
                            store.refine_event_evidence(eid, snapshot_path="", recording_path="",
                                                        objects_json=json.dumps(edited))
                            self.assertGreater(store.get(eid)["evidence_revision"], current["evidence_revision"])
                    choices = [("cart", .95, 8)]
                    if mode != "alone" and at >= (1 if mode in ("late", "overlap") else 0):
                        choices.append(("parcel_robot", .95 if at >= 1 else .55, 56))
                    return [dict(
                        detected(label, score, (int(18 + at * 9), y, int(54 + at * 9), y + 32)),
                        detection_frame_width=100, detection_frame_height=100, confidence_threshold=.7,
                        confidence_eligible=score >= .7, temporal_candidate_threshold=.25,
                        temporal_candidate_eligible=True, spatial_zone_eligible=True,
                        incident_eligible=score >= .7, zones=(
                            ["Approach", "New"] if mode == "overlap" and label == "cart" and at >= 1
                            else ["Approach"]
                        ),
                    ) for label, score, y in choices]

                def decode(*args, **kwargs):
                    frames, count = self.decode(*args, **kwargs)
                    for sample in frames.values():
                        sample.frame[1::2, ::2] = 240
                    return frames, count

                backend._detect_objects.side_effect = infer
                backend._read_recorded_frames.side_effect = decode
                handler = MotionDecisionHandler(
                    "gate", store, backend.detect, lambda *_: "", json.dumps,
                    event_callback=lambda kind, payload: emissions.append((kind, payload)),
                    establishment_zone_policy=lambda: policy(zone("Approach", "incident", 0, 1), confidence_threshold=.7),
                )
                owner = None
                if mode == "existing" or mode.startswith("linked_"):
                    owner = store.add_event("gate", "motion", created_at=self.event.isoformat())["id"]
                def refine():
                    return handler.refine(
                        "motion", "", self.event,
                        {"trigger_source": "visual_backup", "detection_intent_id": "durable-1"},
                        existing_event_id=owner, require_eligible_object=True,
                    )

                if mode.endswith("retry"):
                    original = store.refine_event_evidence

                    def interrupt(*args, **kwargs):
                        if facts():
                            raise OSError("interrupted after first write")
                        return original(*args, **kwargs)

                    with patch.object(store, "refine_event_evidence", side_effect=interrupt):
                        with self.assertRaises(OSError):
                            refine()
                    calls.clear()
                    if "changed" in mode:
                        from dataclasses import replace

                        def changed(*args, **kwargs):
                            frames, count = decode(*args, **kwargs)
                            if 5.5 in frames:
                                frames[5.5] = replace(frames[5.5], damaged=True)
                            return frames, count

                        backend._read_recorded_frames.side_effect = changed
                outcome = refine()
                self.assertTrue(outcome.object_detected)
                self.assertEqual(len(calls), len(set(calls)))
                self.assertLessEqual(max(calls), 3)
                if mode == "alone":
                    self.assertEqual(backend._enrich_depth.call_count, 1)
                self.assertTrue(seen, calls)
                self.assertTrue(all(labels == ["cart"] for labels in seen), seen)
                expected = ["cart", "parcel_robot"] if mode not in ("alone", "edited", "error") else ["cart"]
                if mode in ("existing", "retry", "linked_retry"):
                    # A crash after evidence commit can replay the whole job.
                    revision = store.get(outcome.event_id)["evidence_revision"]
                    self.assertEqual(refine().event_id, outcome.event_id)
                    self.assertEqual(store.get(outcome.event_id)["evidence_revision"], revision)
                self.assertCountEqual([f["label"] for f in facts()], expected)
                self.assertEqual(len({f["alert_id"] for f in facts()}), len(expected))
                self.assertEqual(sum(kind == "incident" for kind, _ in emissions), int(owner is None))
                if owner is not None:
                    self.assertEqual(outcome.event_id, owner)
                self.assertEqual(sum(kind == "object" for kind, _ in emissions), len(expected))
                self.assertEqual(store.scene_pending_notifications()[0]["payload"]["event_ids"], [outcome.event_id])

    def test_weak_track_must_not_cancel_the_next_confirmation_stage(self):
        from survng.app.events import EventStore
        from tests.test_scene_zone_admission import policy, zone

        # With the extra weak detection at +0.5 the first stage has a
        # plausible track but only one ordinary vote. The final three
        # samples supply the two other votes required by this class.
        original = {0: .6406, .5: .4009, 1: .8975, 1.5: .3823, 2: .7465, 2.5: .8894}

        def infer(frame, **kwargs):
            offset = frame[0, 0, 0].item() / 10 - 5
            if offset not in scores:
                return []
            score = scores[offset]
            left = int(15 + 10 * offset)
            return [dict(
                detected("parcel_robot", score, (left, 20, left + 45, 75)),
                detection_frame_width=100, detection_frame_height=100,
                confidence_threshold=.70, confidence_eligible=score >= .70,
                temporal_candidate_threshold=.25, temporal_candidate_eligible=True,
                spatial_zone_eligible=True, incident_eligible=score >= .70, zones=["Approach"],
            )]

        def decode(*args, **kwargs):
            frames, count = self.decode(*args, **kwargs)
            for sample in frames.values():
                sample.frame[1::2, ::2] = 240
            if damaged and 6.0 in frames:
                frames[6.0] = _DecodedRecordedFrame(frames[6.0].frame, 6.0, True, damaged=True)
            return frames, count

        for adaptive, damaged in [(True, False), (False, False), (True, True), (False, True)]:
            with self.subTest(adaptive=adaptive, damaged=damaged):
                scores = {**original, 3: .91} if damaged else original
                backend = self.backend(
                    stages=[[-1, -.5, 0, .5, 1], [1.5, 2, 2.5, 3]],
                    event_class_confirmation_frames={"parcel_robot": 3},
                )
                backend.detector.config.recorded_adaptive_sampling = adaptive
                backend._read_recorded_frames.side_effect = decode
                backend._detect_objects.side_effect = infer
                result = backend.detect(self.event)
                self.assertEqual(backend._detect_objects.call_count, 9 if damaged else 8)
                self.assertEqual(result.confirmed_early, not damaged)
                [decision] = [item for item in result.objects if item.get("label")]
                self.assertTrue(decision["incident_eligible"])
                self.assertEqual(decision["temporal_confirming_observations"], 3)
                if damaged:
                    # The +1 s source was flagged. The +3 s replacement
                    # supplies the third clean vote on the original track.
                    self.assertFalse(decision.get("decoder_damage"))
                    self.assertEqual(decision["temporal_first_confirmed_offset_seconds"], 2)
                else:
                    self.assertEqual(decision["semantic_median_confidence"], .6935)

                with tempfile.TemporaryDirectory() as tmp:
                    store = EventStore(Path(tmp), zone_alert_rules=lambda _: {"Approach": True})
                    handler = MotionDecisionHandler(
                        "gate", store, lambda *args: result, lambda *_: "", json.dumps,
                        establishment_zone_policy=lambda: policy(
                            zone("Approach", "incident", 0, 1), confidence_threshold=.7,
                        ),
                    )
                    outcome = handler.handle(
                        "adaptive/visual_backup", "", self.event,
                        {"trigger_source": "visual_backup"}, require_eligible_object=True,
                    )
                    self.assertTrue(outcome.object_detected)
                    [notice] = store.scene_pending_notifications()
                    [fact] = notice["payload"]["zone_alerts"]
                    self.assertEqual((fact["label"], fact["zone"]), ("parcel_robot", "Approach"))

    def test_expired_rescue_neither_claims_confirmation_nor_chases_empty_late_stages(self):
        backend = self.backend(
            stages=[[-1, -.5, 0, .5, 1], [1.5, 2, 2.5, 3], [8, 8.5]],
            event_class_confirmation_frames={"marten": 3},
        )

        def infer(frame, **kwargs):
            if frame[0, 0, 0] not in (50, 55, 60):
                return []
            return [dict(
                detected("marten", .61, (20, 20, 75, 75)),
                confidence_threshold=.70, confidence_eligible=False, temporal_candidate_threshold=.25,
                temporal_candidate_eligible=True, spatial_zone_eligible=True, incident_eligible=False,
            )]

        backend._detect_objects.side_effect = infer
        result = backend.detect(self.event)
        self.assertEqual(backend._detect_objects.call_count, 9)
        self.assertFalse(result.confirmed_early)
        self.assertFalse(result.objects[0]["incident_eligible"])
        self.assertIsNotNone(result.sampling_failure)

    def test_ordinary_confirmation_does_not_lookup_the_next_segment(self):
        backend = self.backend(stages=[[-1, -.5, 0, .5, 1], [2, 2.5, 3]])
        backend.recorder.segment_seconds = 10.0
        lookup = Mock(wraps=backend.recorder.recording_rows_between)
        backend.recorder.recording_rows_between = lookup
        backend.recorder.recording_clocks_current = Mock(return_value=True)
        result = backend.detect(self.event)
        self.assertIsNotNone(result.next_look)
        lookup.assert_called_once()
        backend.recorder.recording_clocks_current.assert_called_once_with("gate", {"main.mp4": 995.0}, fresh=True)

    def test_revoked_clock_cannot_supply_a_cached_frame_or_decision(self):
        from survng.app.recording_names import write_clock_fault

        for phase, expected_calls in (("prefetch", 0), ("decode", 0), ("inference", 1)):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as root:
                generation = "a" * 32
                path = Path(root, "2026-12-25", "08", f"20261225-085501.000000+0000-{generation}-000000005.mp4")
                path.parent.mkdir(parents=True)
                path.write_bytes(b"media")
                row = {"path": str(path), "start_epoch": 995, "end_epoch": 1010}
                backend = self.backend(rows=[row], event_refinement_retry_seconds=0)

                def revoke():
                    write_clock_fault(Path(root), generation, 5)

                def decode(*args, **kwargs):
                    if phase == "decode":
                        revoke()
                    return self.decode(*args, **kwargs)

                def infer(*args, **kwargs):
                    if phase == "inference":
                        revoke()
                    return [detected("person", .95, (20, 20, 75, 75))]

                backend._read_recorded_frames.side_effect = decode
                backend._detect_objects.side_effect = infer
                if phase == "prefetch":
                    revoke()
                result = backend.detect(self.event)
                self.assertEqual(backend._detect_objects.call_count, expected_calls)
                self.assertFalse(result.frame_timestamp_exact)
                self.assertFalse(result.recording_path)
                self.assertFalse(result.sampled_offsets)
                self.assertIsNotNone(result.sampling_failure)
                self.assertFalse(any(item.get("label") for item in result.objects))
                if phase == "prefetch":
                    backend._read_recorded_frames.assert_not_called()

    def test_corrected_start_during_inference_invalidates_the_fresh_result(self):
        from survng.app.motion_pipeline.recorded_evidence import SamplingFailure

        for person, removed in ((False, False), (True, False), (False, True)):
            with self.subTest(person=person, removed=removed):
                rows = [{"path": "main.mp4", "start_epoch": 995, "end_epoch": 1010}]
                backend = self.backend(rows=rows, stages=[[0]], event_refinement_retry_seconds=0)

                def correct(*args, **kwargs):
                    if removed:
                        rows.clear()
                    else:
                        rows[0] = dict(rows[0], start_epoch=995.4)
                    return [detected("person", .95, (20, 20, 75, 75))] if person else []

                backend._detect_objects.side_effect = correct
                result = backend.detect(self.event, {"route_requested_window": [1000, 1000]})
                self.assertIsNone(result.sampled_window)
                self.assertFalse(result.frame_timestamp_exact)
                self.assertFalse(result.recording_path)
                self.assertEqual(result.sampling_failure, SamplingFailure.INCOMPLETE)
                self.assertFalse(result.sampled_offsets)
                self.assertFalse(any(item.get("label") for item in result.objects))

    def test_a_cut_that_closes_with_a_new_origin_cannot_mix_two_sample_clocks(self):
        from survng.app.motion_pipeline.recorded_evidence import SamplingFailure

        for split in (False, True):
            with self.subTest(split=split):
                stages = [[0], [.5]] + ([[8]] if split else [])
                backend = self.backend(rows=[], stages=stages)
                opened = dict(path="main.mp4", start_epoch=995, end_epoch=1005, open=True)
                closed = dict(opened, start_epoch=995.4, open=False)
                backend.recorder.open_recording = Mock(side_effect=[opened, closed])
                backend.recorder.recording_clocks_current = (
                    lambda camera, clocks, **kw: clocks == {"main.mp4": closed["start_epoch"]}
                )
                backend._detect_objects.side_effect = lambda *a, **kw: []
                backend._predicted_index_epoch = lambda target, settle: time.time() + 30 if target > 1001 else 0
                with patch("survng.app.motion_pipeline.object_detection.RECORDED_OPEN_SEGMENT_MEMO_SECONDS", 0):
                    result = backend.detect(self.event, {
                        "route_requested_window": [1000, 1000], "refinement_split_allowed": split,
                    })
                self.assertEqual(backend.recorder.open_recording.call_count, 2)
                self.assertIsNone(result.sampled_window)
                self.assertIsNone(result.sampled_look)
                self.assertIsNone(result.resume_at)
                self.assertEqual(result.sampling_failure, SamplingFailure.INCOMPLETE)
                self.assertFalse(result.sampled_offsets)

    def test_a_filtered_reset_gap_cannot_hide_a_person_in_the_next_closed_cut(self):
        # The recorder can withhold a damaged row from the range and point
        # queries entirely. Only the settled successor remains visible.
        rows = [dict(path="fresh.mp4", start_epoch=1002, end_epoch=1010)]
        backend = self.backend(stages=[[0, 1], [2, 2.5]], rows=rows)
        now = 0.0

        def advance(seconds):
            nonlocal now
            now += seconds

        with (
            patch("survng.app.motion_pipeline.object_detection.time.monotonic", side_effect=lambda: now),
            patch("survng.app.motion_pipeline.object_detection.time.sleep", side_effect=advance) as wait,
        ):
            result = backend.detect(self.event, {"route_requested_window": [1000, 1000]})
        self.assertEqual(result.recording_path, "fresh.mp4")
        self.assertTrue(any(item.get("label") == "person" for item in result.objects))
        self.assertEqual(wait.call_count, 1)
        self.assertIsNone(result.sampled_window)
        self.assertFalse(result.sampled_offsets)

    def test_closed_segment_discovered_during_sampling_preserves_later_frames(self):
        from survng.app.motion_pipeline.recorded_evidence import SamplingFailure

        # A requested time falls between a measured video end and the next
        # cut. The successor closes after the initial range lookup.
        before = dict(path="first.mp4", start_epoch=990, end_epoch=999.972)
        after = dict(path="next.mp4", start_epoch=1000.006, end_epoch=1009.972, open=False)

        def lookup(camera_id, epoch, **kwargs):
            return after if epoch >= after["start_epoch"] else None

        for source in ("open_recording", "recording_at"):
            with self.subTest(source=source):
                backend = self.backend(stages=[[0, .5], [4, 4.5]], rows=[before])
                setattr(backend.recorder, source, lookup)
                now = 0.0

                def advance(seconds):
                    nonlocal now
                    now += seconds

                with (
                    patch("survng.app.motion_pipeline.object_detection.time.monotonic", side_effect=lambda: now),
                    patch("survng.app.motion_pipeline.object_detection.time.sleep", side_effect=advance) as wait,
                ):
                    result = backend.detect(self.event)

                self.assertEqual(wait.call_count, 1)
                self.assertTrue(any(item.get("label") == "person" for item in result.objects))
                self.assertEqual(result.sampling_failure, SamplingFailure.INCOMPLETE)
                self.assertFalse(result.sampled_offsets)

    def test_withdrawn_cut_and_settled_gap_do_not_starve_the_next_good_cut(self):
        from survng.app.motion_pipeline.recorded_evidence import SamplingFailure

        rows = [
            {"path": "reset.mp4", "start_epoch": 995, "end_epoch": 1000.1, "timing_uncertain": True},
            {"path": "fresh.mp4", "start_epoch": 1002, "end_epoch": 1010},
        ]
        backend = self.backend(stages=[[0, 1], [2, 2.5]], rows=rows)
        backend._detect_objects.side_effect = lambda *a, **k: []
        with patch("survng.app.motion_pipeline.object_detection.time.sleep", side_effect=[None]) as wait:
            result = backend.detect(self.event)
        self.assertEqual(wait.call_count, 1)
        self.assertEqual(backend._detect_objects.call_count, 2)
        self.assertEqual({call.args[0].name for call in backend._read_recorded_frames.call_args_list}, {"fresh.mp4"})
        self.assertEqual(result.sampling_failure, SamplingFailure.INCOMPLETE)
        self.assertFalse(result.sampled_offsets)
        self.assertIsNotNone(result.next_look)

    def test_closed_cut_prefers_a_timestamped_successor_to_a_nudged_fallback(self):
        for mode in ("adjacent", "no_pts", "fault", "open", "far", "new_epoch", "late", "failed",
                     "consecutive", "gap", "skipped_cut", "restart"):
            with self.subTest(mode=mode):
                first_path = "first.mp4"
                next_path = "next.mp4"
                end = 1000.02
                if mode == "new_epoch":
                    next_path = "19700101-001640.040000+0000-" + "d" * 32 + "-000000000.mp4"
                if mode in ("consecutive", "gap", "skipped_cut", "restart"):
                    first_path = "19700101-001635.000000+0000-" + "d" * 32 + "-000000004.mp4"
                    generation = ("e" if mode == "restart" else "d") * 32
                    seq = 6 if mode == "skipped_cut" else 5
                    next_path = f"19700101-001640.040000+0000-{generation}-{seq:09d}.mp4"
                    if mode != "gap":
                        end = 1000.04
                rows = [
                    dict(path=first_path, start_epoch=995, end_epoch=end),
                    dict(path=next_path, start_epoch=1001 if mode == "far" else 1000.04, end_epoch=1010,
                         timing_uncertain=mode == "fault", open=mode == "open"),
                ]
                backend = self.backend(stages=[[0]], rows=rows, event_refinement_retry_seconds=0)
                backend._detect_objects.side_effect = lambda *a, **kw: []
                earlier = np.zeros((100, 100, 3), np.uint8)
                later = np.ones_like(earlier)

                def decode(path, offsets, **kwargs):
                    if str(path) == first_path:
                        if mode == "failed":
                            from survng.app.motion_pipeline.recorded_evidence import SamplingFailure
                            kwargs["failed"](SamplingFailure.TIMEOUT)
                        return {}, 1
                    return {t: _DecodedRecordedFrame(later, .5 if mode == "late" else 0, mode != "no_pts")
                            for t in offsets}, 1

                backend._read_recorded_frames.side_effect = decode
                backend._read_recorded_frame.return_value = earlier
                result = backend.detect(self.event)
                if mode in ("adjacent", "consecutive"):
                    self.assertTrue(result.frame_timestamp_exact)
                    self.assertEqual(result.recording_path, next_path)
                    self.assertAlmostEqual(result.frame_captured_at_epoch, 1000.04)
                    self.assertIs(result.frame, later)
                    backend._read_recorded_frame.assert_not_called()
                else:
                    self.assertFalse(result.frame_timestamp_exact)
                    self.assertEqual(result.recording_path, first_path)
                # A single later PTS still does not span the trigger.
                self.assertIsNotNone(result.sampling_failure)
                self.assertFalse(result.sampled_offsets)

    def test_measured_video_can_reach_the_next_cut_past_the_indexed_end(self):
        generation = "d" * 32
        for end, duration, timing, continuous in (
            (999.993440, 10.022489, "capped", True),  # The request falls in the index hole.
            (1000.001440, 10.022489, "capped", True),  # The request just fits in the index.
            (999.993440, 10.022489, "measured_on_lookup", True),
            (999.993440, 10.022489, "validated", True),
            (999.993440, 10.010000, "capped", False),  # Video ends before the next cut.
            (999.993440, 10.010000, "measured_on_lookup", False),
            (999.993440, 10.050000, "capped", False),  # Measured video overlaps the next cut.
            (999.993440, 10.050000, "validated", False),
        ):
            with self.subTest(end=end, duration=duration, timing=timing):
                first = dict(path=f"19700101-001629.993440+0000-{generation}-000000004.mp4",
                             start_epoch=end - 10, end_epoch=end, playback_duration_seconds=duration)
                measured_end = first["start_epoch"] + duration
                if timing == "validated":
                    first["end_epoch"] = measured_end
                elif timing == "measured_on_lookup":
                    first["playback_duration_seconds"] = None
                second = dict(path=f"19700101-001640.015828+0000-{generation}-000000005.mp4",
                              start_epoch=end + .022388, end_epoch=end + 10)
                backend = self.backend(stages=[[-.5, 0, .5]], rows=[first, second],
                                       event_refinement_retry_seconds=0)
                backend.recorder.recording_for_index_hole = Mock(return_value=dict(
                    first, end_epoch=measured_end, duration_seconds=duration,
                ))
                backend._detect_objects.side_effect = lambda *a, **kw: []

                def decode(path, offsets, **kwargs):
                    # No more presentation timestamps after the last picture.
                    if str(path) == first["path"]:
                        offsets = [t for t in offsets if t < 9.99]
                    return self.decode(path, offsets)

                backend._read_recorded_frames.side_effect = decode
                backend._read_recorded_frame.return_value = np.zeros((100, 100, 3), np.uint8)
                result = backend.detect(self.event)
                if timing == "measured_on_lookup":
                    backend.recorder.recording_for_index_hole.assert_called_once_with("gate", 1000)
                if continuous:
                    backend._read_recorded_frame.assert_not_called()
                    self.assertIsNone(result.sampling_failure)
                    self.assertEqual(len(result.sampled_offsets), 3)
                    self.assertAlmostEqual(result.sampled_offsets[1], second["start_epoch"] - 1000)
                else:
                    self.assertIsNotNone(result.sampling_failure)
                    self.assertFalse(result.sampled_offsets)

    def test_clean_eof_inside_a_nominal_cut_measures_the_tail_once(self):
        generation = "d" * 32
        first = dict(path=f"19700101-001630.000000+0000-{generation}-000000004.mp4",
                     start_epoch=990, end_epoch=1000, playback_duration_seconds=None)
        second = dict(path=f"19700101-001640.010000+0000-{generation}-000000005.mp4",
                      start_epoch=1000.010, end_epoch=1010)

        def decode(path, offsets, **kwargs):
            # At 29.97 fps both requests are past the last PTS (999.9766).
            if str(path) == first["path"]:
                offsets = [t for t in offsets if t <= 9.9766]
            return self.decode(path, offsets)

        for measured_end in (1000.010, 1000.005, None):
            with self.subTest(measured_end=measured_end):
                backend = self.backend(stages=[[-.5, -.009, 0, .5]], rows=[first, second],
                                       event_refinement_retry_seconds=0)
                backend.recorder.recording_for_index_hole = Mock(return_value=(
                    dict(first, end_epoch=measured_end) if measured_end is not None else None
                ))
                backend._read_recorded_frames.side_effect = decode
                backend._detect_objects.side_effect = lambda *a, **kw: []
                result = backend.detect(datetime.fromtimestamp(999.994, timezone.utc))
                backend.recorder.recording_for_index_hole.assert_called_once_with("gate", 1000)
                if measured_end == second["start_epoch"]:
                    backend._read_recorded_frame.assert_not_called()
                    self.assertIsNone(result.sampling_failure)
                    self.assertEqual(len(result.sampled_offsets), 3)
                    self.assertAlmostEqual(result.sampled_offsets[1], .016)
                    self.assertEqual(result.timings_ms["recording_index_hole_lookups"], 1)
                else:
                    self.assertIsNotNone(result.sampling_failure)
                    self.assertFalse(result.sampled_offsets)

    def test_live_clip_boundary_uses_the_same_exact_frame_before_and_after_indexing(self):
        generation = "d" * 32
        first = dict(path=f"19700101-001638.007736+0000-{generation}-000000004.mp4",
                     start_epoch=998.007736, end_epoch=1008.007736, playback_duration_seconds=10.022489)
        closed = dict(path=first["path"], start_epoch=first["start_epoch"], end_epoch=1008.030225,
                      duration_seconds=10.022489, open=False, unindexed=True)
        second = dict(path=f"19700101-001648.030147+0000-{generation}-000000005.mp4",
                      start_epoch=1008.030147, end_epoch=1010.0346, open=True, unindexed=True)
        for phase in ("open", "neither_indexed", "duration_pending", "recently_closed", "indexed"):
            with self.subTest(phase=phase):
                rows = [first]
                if phase == "neither_indexed":
                    rows = []
                if phase == "duration_pending":
                    rows = [dict(first, playback_duration_seconds=None)]
                if phase == "indexed":
                    rows.append(dict(second, open=False, unindexed=False))
                backend = self.backend(stages=[[-.5, 0, .5], [4, 4.5], [8, 8.5]], rows=rows,
                                       event_refinement_retry_seconds=1)
                backend.recorder.recording_clocks_current = Mock(return_value=True)

                def edge(camera, epoch):
                    if epoch >= second["start_epoch"]:
                        return dict(second, open=phase != "recently_closed")
                    return closed if phase != "recently_closed" else None

                def decode(path, offsets, **kwargs):
                    if str(path) == first["path"]:
                        # The last PTS is 9.989078. The request at 9.992264
                        # reaches a clean EOF even though the clip spans it.
                        offsets = [t for t in offsets if t <= 9.989078]
                    return self.decode(path, offsets)

                backend.recorder.open_recording = edge
                backend._read_recorded_frame.return_value = np.zeros((100, 100, 3), np.uint8)
                backend._read_recorded_frames.side_effect = decode
                backend._detect_objects.side_effect = lambda *a, **kw: []
                result = backend.detect(self.event)
                backend._read_recorded_frame.assert_not_called()
                self.assertIsNone(result.sampling_failure)
                self.assertEqual(len(result.sampled_offsets), 7)
                self.assertAlmostEqual(result.sampled_offsets[-2], 8.030147)
                self.assertEqual(backend._detect_objects.call_count, 7)
                self.assertEqual(backend.recorder.recording_clocks_current.call_args.args[1],
                                 {r["path"]: r["start_epoch"] for r in (first, second)})

    def test_last_requested_frame_can_follow_a_live_cut_only_with_completed_video(self):
        generation = "d" * 32
        first_path = f"19700101-001630.010000+0000-{generation}-000000004.mp4"
        next_path = f"19700101-001640.030000+0000-{generation}-000000005.mp4"
        for phase in ("ready", "first_fragment_pending", "no_measurement", "gap"):
            with self.subTest(phase=phase):
                first = dict(path=first_path, start_epoch=990.010, end_epoch=1000.010,
                             playback_duration_seconds=10.0201)
                second = dict(path=next_path, start_epoch=1000.030, end_epoch=1001.032,
                              open=True, unindexed=True)
                if phase == "first_fragment_pending":
                    second["end_epoch"] = second["start_epoch"]
                elif phase == "no_measurement":
                    first.update(playback_duration_seconds=None, end_epoch=second["start_epoch"])
                elif phase == "gap":
                    first["playback_duration_seconds"] = 10.0
                backend = self.backend(stages=[[0]], rows=[first], event_refinement_retry_seconds=0)
                backend.recorder.open_recording = lambda camera, t: second if t >= second["start_epoch"] else None
                backend.recorder.recording_clocks_current = Mock(return_value=True)
                backend._read_recorded_frames.side_effect = lambda path, offsets, **kw: (
                    ({}, 1) if str(path) == first_path else self.decode(path, offsets)
                )
                result = backend.detect(self.event)
                if phase == "ready":
                    self.assertEqual(result.recording_path, next_path)
                    self.assertTrue(result.frame_timestamp_exact)
                    self.assertAlmostEqual(result.frame_captured_at_epoch, 1000.030)
                    backend._read_recorded_frame.assert_not_called()
                else:
                    self.assertEqual(backend._read_recorded_frames.call_count, 1)
                    backend._detect_objects.assert_not_called()
                    self.assertIsNotNone(result.sampling_failure)

    def test_last_picture_covers_a_request_before_a_real_video_gap(self):
        from survng.app.recorded_decoder import DecodeResult

        # Measured VFR cut. Its last picture is visible for 3,000 ticks,
        # then 33 ms of video is missing before the next file starts.
        with tempfile.TemporaryDirectory() as root:
            prefix = "19700101-001630.040390+0000-" + "d" * 32
            path = Path(root, prefix + "-000000033.mp4")
            following = Path(root, prefix + "-000000034.mp4")
            path.touch()
            following.touch()
            picture = np.zeros((8, 8, 3), np.uint8)
            trace = (b"[showinfo@event_tail] config in time_base: 1/90000, frame_rate: 30/1\n"
                     b"[showinfo@event_tail] n: 48 pts: 893991 pts_time:9.933233 duration: 3000\n")
            for request, covered in ((9.95961, True), (9.97961, False)):
                origin = 1000 - request
                rows = [
                    dict(path=str(path), start_epoch=origin, end_epoch=origin + 9.999888,
                         playback_duration_seconds=896991 / 90000),
                    dict(path=str(following), start_epoch=origin + 9.999888, end_epoch=1010),
                ]
                backend = self.backend(real_batch=True, stages=[[0]], rows=rows, event_refinement_retry_seconds=0)
                backend.recorder.ffmpeg_path = "ffmpeg"
                backend.recorder.hardware_acceleration = ""
                backend._detect_objects.side_effect = lambda *a, **kw: []
                with self.subTest(request=request), patch(
                    "survng.app.motion_pipeline.object_detection.run_decoder",
                    side_effect=[DecodeResult([], "cpu", 0, [], trace),
                                 DecodeResult([], "cpu", 0, [picture], b"[showinfo@event_sample] n:0 pts_time:9.933233\n")],
                ) as decode:
                    result = backend.detect(self.event)
                    if covered:
                        self.assertEqual(decode.call_count, 2)
                        self.assertIn("showinfo@event_tail", " ".join(decode.call_args_list[0].args[0]))
                        self.assertTrue(result.frame_timestamp_exact)
                        self.assertAlmostEqual(result.frame_captured_at_epoch, origin + 9.933233)
                        self.assertEqual(result.recording_path, str(path))
                        backend._read_recorded_frame.assert_not_called()
                    else:
                        self.assertEqual(decode.call_count, 1)
                        backend._detect_objects.assert_not_called()
                        self.assertIsNotNone(result.sampling_failure)

    def test_unpaired_or_damaged_batch_is_not_a_clean_end_of_cut(self):
        from survng.app.recorded_decoder import DecodeResult
        from survng.app.motion_pipeline.recorded_evidence import SamplingFailure

        frame = np.zeros((8, 8, 3), np.uint8)
        with tempfile.TemporaryDirectory() as root:
            first, second = Path(root, "first.mp4"), Path(root, "second.mp4")
            first.touch()
            second.touch()
            rows = [
                dict(path=str(first), start_epoch=995, end_epoch=1000.02),
                dict(path=str(second), start_epoch=1000.04, end_epoch=1010),
            ]
            for pictures, trace in (
                ([frame], b""),
                ([frame], b"[showinfo@event_sample] n:0 pts_time:4.9\n"),
                ([], b"[showinfo@event_sample] n:0 pts_time:5\n"),
                ([], b"cabac decode of qscale diff failed\n"),
            ):
                with self.subTest(trace=trace):
                    backend = self.backend(real_batch=True, stages=[[0]], rows=rows, event_refinement_retry_seconds=0)
                    backend.recorder.ffmpeg_path = "ffmpeg"
                    backend.recorder.hardware_acceleration = ""
                    backend._detect_objects.side_effect = lambda *a, **kw: []
                    with patch("survng.app.motion_pipeline.object_detection.run_decoder", side_effect=[
                        DecodeResult([], "cpu", 0, pictures, trace),
                        DecodeResult([], "cpu", 0, [frame], b"[showinfo@event_sample] n:0 pts_time:0\n"),
                    ]) as decode:
                        result = backend.detect(self.event)
                    self.assertEqual(decode.call_count, 1)
                    self.assertEqual(result.sampling_failure, SamplingFailure.DECODE)
                    self.assertFalse(result.sampled_offsets)

    def test_hevc_preroll_preserves_selection_times_on_both_sample_entries(self):
        from tests.test_recording_media import recording_file, video_entry
        from survng.app.recorded_decoder import DecodeResult

        backend = self.backend(real_batch=True)
        backend.recorder.ffmpeg_path = "ffmpeg"
        backend.recorder.hardware_acceleration = ""
        frame = np.zeros((8, 8, 3), np.uint8)
        trace = b"[showinfo@event_sample] n:0 pts_time:6.598633\n"
        for entry in (b"hev1", b"hvc1", b"avc1"):
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as root:
                path = Path(root) / "source.mp4"
                path.write_bytes(recording_file(video_entry(entry, b"config")))
                with patch("survng.app.motion_pipeline.object_detection.run_decoder",
                           return_value=DecodeResult([], "cpu", 0, [frame], trace)) as decode:
                    items, starts = backend._read_recorded_frames(path, [6.588])
                self.assertEqual(starts, 1)
                command = decode.call_args.args[0]
                seek = float(command[command.index("-ss") + 1])
                if entry == b"avc1":
                    self.assertEqual(seek, 6)
                else:
                    self.assertLessEqual(seek, 5.588)
                self.assertIn("6.588", command[command.index("-vf") + 1])
                self.assertEqual(items[6.588].actual_offset, 6.598633)

    def test_clean_exit_with_damaged_pictures_cannot_verify_empty_coverage(self):
        from survng.app.recorded_decoder import DecodeResult
        from survng.app.motion_pipeline.recorded_evidence import SamplingFailure

        for warning, damaged in (
            (b"[hevc @ 0xab] The cu_qp_delta 77 is outside the valid range", True),
            (b"[hevc @ 0xab] CABAC_MAX_BIN : 7", True),
            (b"[h264 @ 0x2] cabac decode of qscale diff failed at 0 7", True),
            (b"[h264 @ 0x2] error while decoding MB 3 4, bytestream 91", True),
            (b"[hevc @ 0xab] Reinit context to 1280x720, pix_fmt: yuv420p", False),
        ):
            with self.subTest(warning=warning), tempfile.TemporaryDirectory() as root:
                path = Path(root) / "source.mp4"
                path.touch()
                row = {"path": str(path), "start_epoch": 995, "end_epoch": 1010}
                backend = self.backend(stages=[[0]], rows=[row], real_batch=True)
                backend.recorder.ffmpeg_path = "ffmpeg"
                backend.recorder.hardware_acceleration = ""
                backend._detect_objects.side_effect = lambda *a, **k: []
                frame = np.zeros((100, 100, 3), np.uint8)
                trace = warning + b"\n[showinfo@event_sample] n:0 pts_time:5.0\n"
                with patch("survng.app.motion_pipeline.object_detection.run_decoder",
                           return_value=DecodeResult([], "cpu", 0, [frame], trace)):
                    result = backend.detect(self.event)
                self.assertTrue(result.frame_timestamp_exact)
                self.assertEqual(result.sampling_failure, SamplingFailure.DECODE if damaged else None)
                self.assertEqual(result.sampled_offsets, () if damaged else (0.0,))

    def test_untimestamped_fallback_cannot_prove_a_negative_after_timeout(self):
        from survng.app.motion_pipeline.recorded_evidence import SamplingFailure

        def timeout(path, offsets, **kwargs):
            kwargs["failed"](SamplingFailure.TIMEOUT)
            return {}, 1

        backend = self.backend(event_refinement_retry_seconds=0)
        backend._detect_objects.side_effect = lambda *a, **kw: []
        backend._read_recorded_frames.side_effect = timeout
        backend._read_recorded_frame.return_value = np.zeros((100, 100, 3), np.uint8)
        handler = MotionDecisionHandler("gate", Mock(), backend.detect, Mock(), json.dumps)
        outcome = handler.refine(
            "adaptive/visual_backup", "", self.event,
            {"features": {"route_detection_watch": {"source_camera_id": "garage", "source_event_id": 7}},
             "route_requested_window": [1000, 1000], "evidence_sampling": {"second_look": True}},
            existing_event_id=None, require_eligible_object=True,
        )
        self.assertTrue(backend._read_recorded_frame.called)
        self.assertIsNone(outcome.object_detected)
        self.assertIsNone(outcome.sampled_window)
        self.assertEqual(outcome.rejection_reason, "recording_decode_timeout")

    def test_verified_sighting_required_to_backdate_an_existing_alert(self):
        from survng.app.events import EventStore
        from survng.app.motion_pipeline.recorded_evidence import SamplingFailure
        from survng.app.scene_zone_admission import establishment_zone_policy

        def timeout(path, offsets, **kwargs):
            kwargs["failed"](SamplingFailure.TIMEOUT)
            return {}, 1

        for exact, policy in ((False, True), (True, False), (True, True)):
            with self.subTest(exact=exact, policy=policy), tempfile.TemporaryDirectory() as root:
                backend = self.backend(event_refinement_retry_seconds=0)
                if not exact:
                    backend._read_recorded_frames.side_effect = timeout
                    backend._read_recorded_frame.side_effect = lambda path, offset, **kw: np.full(
                        (100, 100, 3), round(offset * 10), np.uint8,
                    )
                backend._detect_objects.side_effect = lambda frame, **kw: [
                    detected("person", .95, (int(frame[0, 0, 0]) - 30, 20, int(frame[0, 0, 0]) + 25, 75)),
                ]
                store = EventStore(Path(root))
                intent = "route:gate:garage:7"
                admitted = datetime.fromtimestamp(1011, timezone.utc)
                store.add_event("gate", "motion", created_at=admitted.isoformat(), detection_intent_id=intent,
                                route_origin_camera_id="garage", route_origin_event_id=7)
                def zones():
                    config = backend.detector.config
                    return establishment_zone_policy(
                        backend.camera, require_incident_zone=config.require_incident_zone,
                        confidence_threshold=config.confidence_threshold,
                        class_confidence_thresholds=config.event_class_confidence_thresholds,
                        detector_config=config,
                    )

                handler = MotionDecisionHandler(
                    "gate", store, backend.detect, lambda *_: "", json.dumps,
                    establishment_zone_policy=zones if policy else None,
                )
                handler.refine(
                    "adaptive/visual_backup", "", self.event, {
                        "features": {"route_detection_watch": {"source_camera_id": "garage", "source_event_id": 7},
                                     "motion_regions": [[0, 0, 1, 1]]},
                        "route_requested_window": [1000, 1000], "evidence_sampling": {"second_look": True},
                        "trigger_source": "visual_backup", "detection_intent_id": intent,
                    }, existing_event_id=None, require_eligible_object=True, require_motion_correlation=True,
                )
                self.assertGreater(backend._detect_objects.call_count, 1)
                with store._connect() as conn:
                    event, = conn.execute("select created_at from events")
                    self.assertEqual(event[0], (self.event if exact and policy else admitted).isoformat())

    def test_missing_pts_at_trigger_cannot_prove_a_negative(self):
        backend = self.backend(event_refinement_retry_seconds=0)
        backend._detect_objects.side_effect = lambda *a, **kw: []
        frame = np.zeros((100, 100, 3), np.uint8)
        backend._read_recorded_frames.side_effect = lambda path, offsets, **kw: ({
            t: _DecodedRecordedFrame(frame, 6.5, True) for t in offsets
        }, 1)
        handler = MotionDecisionHandler("gate", Mock(), backend.detect, Mock(), json.dumps)
        outcome = handler.refine(
            "adaptive/visual_backup", "", self.event,
            {"features": {"route_detection_watch": {"source_camera_id": "garage", "source_event_id": 7}},
             "route_requested_window": [1000, 1000], "evidence_sampling": {"second_look": True}},
            existing_event_id=None, require_eligible_object=True,
        )
        self.assertIsNone(outcome.object_detected)
        self.assertEqual(outcome.rejection_reason, "recording_incomplete")

    def test_ordinary_visual_backup_cannot_clear_motion_using_one_late_picture(self):
        backend = self.backend(event_refinement_retry_seconds=0)
        backend._detect_objects.side_effect = lambda *a, **kw: []
        frame = np.zeros((100, 100, 3), np.uint8)
        backend._read_recorded_frames.side_effect = lambda path, offsets, **kw: ({
            t: _DecodedRecordedFrame(frame, 6.5, True) for t in offsets
        }, 1)
        handler = MotionDecisionHandler("gate", Mock(), backend.detect, Mock(), json.dumps)
        outcome = handler.refine(
            "adaptive/visual_backup", "", self.event, {"evidence_sampling": {"second_look": True}},
            existing_event_id=None, require_eligible_object=True,
        )
        self.assertIsNone(outcome.object_detected)
        self.assertEqual(outcome.rejection_reason, "recording_incomplete")

    def test_ordinary_shared_frames_are_valid_when_the_trigger_is_covered(self):
        backend = self.backend(event_refinement_retry_seconds=0)
        backend._detect_objects.side_effect = lambda *a, **kw: []
        frame = np.zeros((100, 100, 3), np.uint8)
        backend._read_recorded_frames.side_effect = lambda path, offsets, **kw: ({
            t: _DecodedRecordedFrame(frame, 5 if t == 4.5 else t, True) for t in offsets
        }, 1)
        result = backend.detect(self.event)
        self.assertIsNone(result.sampling_failure)
        self.assertEqual(len(result.sampled_offsets), 4)

    def test_damaged_frame_keeps_the_sighting_but_cannot_date_it(self):
        from survng.app.motion_pipeline.recorded_evidence import SamplingFailure

        backend = self.backend(event_refinement_retry_seconds=0)
        backend.detector.config.recorded_adaptive_sampling = False

        def decode(path, offsets, **kwargs):
            frames, count = self.decode(path, offsets)
            return {t: _DecodedRecordedFrame(value.frame, t, True, damaged=t < 5.5)
                    for t, value in frames.items()}, count

        backend._read_recorded_frames.side_effect = decode
        result = backend.detect(self.event)
        self.assertEqual(result.sampling_failure, SamplingFailure.DECODE)
        person = next(item for item in result.objects if item.get("label") == "person")
        self.assertEqual(person["temporal_first_confirmed_offset_seconds"], .5)
        scene = next(item for item in result.objects if item.get("status") == "scene_observations")
        damaged = [s for s in scene["samples"] if s["metadata"].get("decoder_damage")]
        self.assertTrue(damaged)
        self.assertTrue(all(s["status"] == "failed" for s in damaged))

    def test_second_look_preserves_the_failure_of_a_real_batch_reader(self):
        from survng.app.recorded_decoder import DecodeResult, FAILURE_TIMEOUT
        from survng.app.motion_pipeline.recorded_evidence import SamplingFailure
        for failure in (SamplingFailure.TIMEOUT, SamplingFailure.BUDGET, SamplingFailure.FILE_MISSING):
            with self.subTest(failure=failure):
                backend = self.backend(
                    real_batch=True, event_refinement_retry_seconds=0,
                    rows=[{"path": __file__ if failure != SamplingFailure.FILE_MISSING else "absent.mp4",
                           "start_epoch": 995, "end_epoch": 1010}],
                )
                backend.recorder.hardware_acceleration = "off"
                backend.recorder.ffmpeg_path = "ffmpeg"
                del backend._read_recorded_frame
                if failure == SamplingFailure.BUDGET:
                    backend.decode_budget = Mock()
                    backend.decode_budget.acquire_process.return_value = None
                handler = MotionDecisionHandler("gate", Mock(), backend.detect, Mock(), json.dumps)
                qualification = {
                    "features": {"route_detection_watch": {"source_camera_id": "garage", "source_event_id": 7}},
                    "evidence_sampling": {"second_look": True},
                }

                def timeout(command, *, backend, **kwargs):
                    return DecodeResult(command, backend, -9, None, b"", failure=FAILURE_TIMEOUT)

                with patch("survng.app.motion_pipeline.object_detection.run_decoder", side_effect=timeout) as decoder:
                    outcome = handler.refine(
                        "adaptive/visual_backup", "", self.event, qualification, existing_event_id=None,
                        require_eligible_object=True,
                    )
                self.assertEqual(decoder.called, failure == SamplingFailure.TIMEOUT)
                backend._detect_objects.assert_not_called()
                self.assertIsNone(outcome.object_detected)
                self.assertEqual(outcome.rejection_reason, failure.value)

    def test_adaptive_core_decodes_once_and_infers_in_priority_order(self):
        backend = self.backend()
        result = backend.detect(self.event)
        self.assertEqual(backend._read_recorded_frames.call_count, 1)
        self.assertEqual(sorted(backend._read_recorded_frames.call_args.args[1]), [4.5, 5, 5.5])
        self.assertEqual([int(c.args[0][0, 0, 0]) for c in backend._detect_objects.call_args_list], [50, 55, 45])
        self.assertEqual(result.timings_ms["recording_samples_decoded"], 3)
        self.assertEqual(result.objects[0]["temporal_observations"], 3)
        self.assertTrue(result.frame_timestamp_exact)
        self.assertIn(result.frame_captured_at_epoch, (999.5, 1000, 1000.5))

    def test_route_siblings_share_raw_inference_but_keep_distinct_evidence(self):
        backend = self.backend()
        del backend._detect_objects
        backend.detector.detect = Mock(side_effect=lambda *a, **kw: [
            detected("person", .95, (20, 20, 75, 75)),
        ])

        def probe(epoch, watch="route:1"):
            return backend.detect(datetime.fromtimestamp(epoch, timezone.utc), {
                "route_requested_window": [epoch, epoch],
                "route_refinement_attempt": 1,
                "detection_intent_id": watch,
                "route_occurrence_id": str(epoch),
                "route_siblings_pending": epoch == 1000,
            })

        first = probe(1000)
        self.assertTrue(first.objects)
        calls = backend.detector.detect.call_count
        first.objects[0]["label"] = "other"
        second = probe(1000.5)
        self.assertEqual(second.objects[0]["label"], "person")
        self.assertGreater(second.frame_captured_at_epoch, first.frame_captured_at_epoch)
        self.assertEqual(backend.detector.detect.call_count, calls + 1)
        self.assertEqual(second.timings_ms["route_inference_reused"], calls - 1)
        probe(1000)
        backend.detector.config = SimpleNamespace(**vars(backend.detector.config))
        self.assertNotIn("route_fingerprint_ms", probe(1000.5).timings_ms)
        probe(1000)
        other = probe(1000.5, "route:2")
        self.assertEqual(other.timings_ms["route_inference_reused"], calls - 1)
        self.assertNotIn("route_fingerprint_ms", probe(1000.5, "route:3").timings_ms)

    def test_interleaved_watches_share_predictions_and_keep_independent_results(self):
        backend = self.backend()
        del backend._detect_objects
        backend.detector.detect = Mock(side_effect=lambda *a, **kw: [
            detected("person", .95, (20, 20, 75, 75)),
        ])
        for epoch in (1000, 1000.5):
            for watch in ("first", "second"):
                before = backend.detector.detect.call_count
                result = backend.detect(datetime.fromtimestamp(epoch, timezone.utc), {
                    "route_requested_window": [epoch, epoch], "route_refinement_attempt": 1,
                    "detection_intent_id": f"route:{watch}", "route_occurrence_id": str(epoch),
                    "route_siblings_pending": epoch == 1000 or watch == "first",
                })
                self.assertEqual(result.objects[0]["label"], "person")
                if watch == "first":
                    self.assertGreater(backend.detector.detect.call_count, before)
                    captured = result.frame_captured_at_epoch
                    result.objects[0]["label"] = "modified"
                else:
                    self.assertEqual(result.frame_captured_at_epoch, captured)
                    self.assertEqual(backend.detector.detect.call_count, before)
                    self.assertGreater(result.timings_ms["route_inference_reused"], 0)

    def test_route_sibling_rechecks_changed_pixels_and_unavailable_inference(self):
        backend = self.backend()
        del backend._detect_objects
        backend.detector.detect = Mock(return_value=[])
        qualification = {
            "route_requested_window": [1000, 1000], "route_refinement_attempt": 1,
            "detection_intent_id": "route:1", "route_siblings_pending": True,
        }
        backend.detect(self.event, qualification)
        count = backend.detector.detect.call_count
        self.assertGreater(count, 0)
        backend.detect(self.event, qualification)
        self.assertEqual(backend.detector.detect.call_count, count)

        def changed(*args, **kwargs):
            frames, processes = self.decode(*args, **kwargs)
            for decoded in frames.values():
                decoded.frame[0, 0, 0] += 1
            return frames, processes

        backend._read_recorded_frames.side_effect = changed
        backend.detector.detect.side_effect = lambda *a, **kw: [{"status": "detector_unavailable"}]
        self.assertFalse(backend.detect(self.event, qualification).timings_ms.get("route_inference_reused"))
        backend.detector.detect.side_effect = lambda *a, **kw: [detected("person", .95, (20, 20, 75, 75))]
        self.assertEqual(backend.detect(self.event, qualification).objects[0]["label"], "person")

    def test_adaptive_route_defers_the_tail_until_confirmation_needs_it(self):
        qualification = {
            "features": {
                "security_verification_reason": "route_watch",
                "route_detection_watch": {
                    "target_camera_id": "gate", "source_event_id": 44,
                    "eligible_at": 999, "expires_at": 1010, "route_path": ["garage", "gate"],
                },
            },
            "route_requested_window": [1000, 1000],
        }
        # A subject enters as the first stage ends, at the end of the
        # bridge, or only in the final pair. A gap must reopen the tail.
        cases = (
            ({1, 1.5}, 2, 6, 6, 3),
            ({1, 1.5, 2}, 3, 9, 7, 3),
            ({3, 3.5}, 2, 10, 10, 4),
            ({1, 2.5, 3}, 2, 9, 8, 4),
            ({12, 12.5}, 2, 22, 22, 7),
            (set(), 2, 22, 22, 7),
        )
        for visible, required, decoded, inferred, processes in cases:
            with self.subTest(visible=visible):
                backend = self.backend(
                    stages=RECORDED_EVENT_FRAME_STAGES,
                    rows=[{"path": "main.mp4", "start_epoch": 995, "end_epoch": 1015}],
                    event_class_confirmation_frames={"person": required},
                )
                backend._detect_objects.side_effect = lambda frame, **kw: (
                    [detected("person", .95, (20, 20, 75, 75))]
                    if int(frame[0, 0, 0]) / 10 - 5 in visible else []
                )
                result = backend.detect(self.event, qualification)
                self.assertEqual(any(obj.get("temporal_consensus") for obj in result.objects), bool(visible))
                self.assertEqual(bool(result.sampled_look), not visible)
                calls = backend._read_recorded_frames.call_args_list
                self.assertEqual(sum(len(c.args[1]) for c in calls), decoded)
                self.assertEqual(backend._detect_objects.call_count, inferred)
                self.assertEqual(len(calls), processes)

    def test_a_complete_positive_stage_can_refine_once_without_proving_absence(self):
        for condition in ("confirmed", "adaptive_core", "cover", "missing_cover", "missing_core",
                          "damaged", "inexact", "ignored", "missing"):
            with self.subTest(condition=condition):
                rows = [dict(path="main.mp4", start_epoch=995, end_epoch=1010)]
                stages = ([[-6]] if condition == "missing" else []) + [[-.5, 0, .5], [4, 4.5], [8.5, 9]]
                if condition == "adaptive_core":
                    stages = [[-1, -.5, 0, .5, 1]]
                elif condition in ("cover", "missing_cover", "missing_core"):
                    stages = [list(stage) for stage in RECORDED_EVENT_FRAME_STAGES]
                backend = self.backend(rows=rows, stages=stages)
                missing = {"missing_cover": 9, "missing_core": 4.5}.get(condition)

                def decode(path, offsets, **kwargs):
                    return {t: _DecodedRecordedFrame(
                        np.zeros((100, 100, 3), np.uint8), t, condition != "inexact",
                        damaged=condition == "damaged",
                    ) for t in offsets if t != missing}, 1

                backend._read_recorded_frames.side_effect = decode
                check = backend.detect(self.event, {"evidence_sampling": {"second_look": True}})
                # Even a complete stage cannot confirm using damaged frames alone.
                self.assertEqual(check.objects[0]["temporal_consensus"], condition != "damaged")
                if condition == "adaptive_core":
                    self.assertEqual(backend._detect_objects.call_count, 3)
                elif condition == "cover":
                    self.assertEqual(backend._detect_objects.call_count, 6)
                self.assertIsNone(check.sampled_window)
                self.assertIsNone(check.sampled_look)
                self.assertFalse(check.sampled_offsets)
                # An existing incident can accept positive context that does
                # not qualify to send an alert on its own.
                for item in [check.objects[0], *check.objects[-1]["observations"]]:
                    item.update(incident_eligible=False, zone_admission_reason=(
                        "ignored_zone" if condition == "ignored" else "full_frame"
                    ))
                events = Mock()
                events.refine_event_evidence.return_value = {"id": 42}
                handler = MotionDecisionHandler("gate", events, lambda *_: check, lambda *_: "", json.dumps)
                result = handler.refine("motion", "", self.event, {}, existing_event_id=42,
                                        require_eligible_object=True)
                self.assertIsNone(result.sampled_window)
                if condition in ("confirmed", "adaptive_core", "cover"):
                    self.assertIs(result.object_detected, True)
                    events.refine_event_evidence.assert_called_once()
                else:
                    self.assertIsNone(result.object_detected)
                    events.refine_event_evidence.assert_not_called()

    def test_bridge_consensus_can_skip_a_tail_but_not_a_hole(self):
        for missing, late in ((None, False), (None, True), (7, False), (7, True)):
            with self.subTest(missing=missing, late=late):
                backend = self.backend(stages=[[0, .5], [1.5, 2, 2.5, 3], [4, 4.5]])
                waiting = late

                def decode(path, offsets, **kwargs):
                    nonlocal waiting
                    if waiting and 6.5 in offsets:
                        waiting = False
                        return {}, 1
                    return self.decode(path, [t for t in offsets if t != missing])

                backend._read_recorded_frames.side_effect = decode
                backend._detect_objects.side_effect = lambda frame, **kw: (
                    [detected("person", .95, (20, 20, 75, 75))] if frame[0, 0, 0] >= 65 else []
                )
                check = backend.detect(self.event, {"evidence_sampling": {"second_look": True}})
                self.assertFalse(waiting)
                self.assertTrue(check.objects[0]["temporal_consensus"])
                self.assertEqual([int(c.args[0][0, 0, 0]) for c in backend._detect_objects.call_args_list],
                                 [50, 55, 65, 70 if missing is None else 75])
                self.assertIs(check.confirmed_early, missing is None)
                self.assertIsNone(check.sampled_window)
                self.assertFalse(check.sampled_offsets)

    def test_adaptive_prefetch_uses_the_first_cut_file_clock(self):
        # The file starts at epoch 995, but its first video frame is 1.5 s later.
        backend = self.backend(rows=[{
            "path": f"19700101-001635.000000+0000-{'a' * 32}-000000000.mp4",
            "start_epoch": 996.5, "end_epoch": 1004,
        }])
        result = backend.detect(self.event)
        batch = backend._read_recorded_frames
        self.assertEqual(sorted(batch.call_args_list[0].args[1]), [4.5, 5, 5.5])
        batch.assert_called_once()
        backend._read_recorded_frame.assert_not_called()
        pixels = [int(c.args[0][0, 0, 0]) for c in backend._detect_objects.call_args_list]
        self.assertEqual(pixels, [50, 55, 45])
        self.assertTrue(result.frame_timestamp_exact)
        self.assertEqual(result.frame_captured_at_epoch, 995 + int(result.frame[0, 0, 0]) / 10)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required for software retry")
    def test_adaptive_core_retries_failed_qsv_batch_without_reusing_partial_output(self):
        from survng.app.recorded_decoder import DecodeResult, FAILURE_OTHER, FAILURE_TIMEOUT, run_decoder

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "settled.mp4"
            subprocess.run([
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc2=size=128x128:rate=10",
                "-t", "6", "-c:v", "libx264", "-g", "10", "-bf", "2",
                "-pix_fmt", "yuv420p", str(path),
            ], check=True, capture_output=True, timeout=30)

            def replay(mode):
                backend = self.backend(real_batch=True, rows=[{"path": str(path), "start_epoch": 995, "end_epoch": 1001}])
                backend.recorder.hardware_acceleration = mode
                backend.recorder.ffmpeg_path = "ffmpeg"
                result = backend.detect(self.event)
                backend._read_recorded_frame.assert_not_called()
                frames = [call.args[0] for call in backend._detect_objects.call_args_list]
                return result, frames

            reference, expected = replay("off")
            self.assertEqual(len(expected), 3)
            self.assertEqual(reference.timings_ms["recording_batch_processes"], 1)
            # A timed-out hardware process may have returned a plausible first
            # frame. An exit 69 can instead have no usable output at all.
            partial = [np.zeros_like(expected[0])]
            for failure, code, output in ((FAILURE_TIMEOUT, -9, partial), (FAILURE_OTHER, 69, [])):
                with self.subTest(failure=failure):
                    def decode(command, *, backend, **kwargs):
                        if backend == "cpu":
                            return run_decoder(command, backend=backend, **kwargs)
                        self.assertIn("qsv", command)
                        return DecodeResult(command, backend, code, output,
                                            b"[showinfo@event_sample] n: 0 pts_time:4.5\n" if output else b"",
                                            failure=failure)

                    with patch("survng.app.motion_pipeline.object_detection.run_decoder", side_effect=decode):
                        result, frames = replay("qsv")
                    self.assertEqual(result.timings_ms["recording_batch_processes"], 2)
                    self.assertEqual(result.timings_ms["recording_samples_decoded"], 3)
                    self.assertEqual(result.objects[0]["temporal_observations"], 3)
                    self.assertEqual(result.frame_captured_at_epoch, reference.frame_captured_at_epoch)
                    self.assertTrue(result.frame_timestamp_exact)
                    self.assertEqual(len(frames), len(expected))
                    for actual, original in zip(frames, expected):
                        np.testing.assert_array_equal(actual, original)

    def test_boundary_prefetch_never_changes_inference_order(self):
        backend = self.backend(rows=[
            {"path": "a.mp4", "start_epoch": 995, "end_epoch": 1000.5},
            {"path": "b.mp4", "start_epoch": 1000.5, "end_epoch": 1010},
        ])
        backend.detect(self.event)
        self.assertEqual([(c.args[0].name, sorted(c.args[1])) for c in backend._read_recorded_frames.call_args_list],
                         [("a.mp4", [4.5, 5]), ("b.mp4", [0])])
        self.assertEqual([int(c.args[0][0, 0, 0]) for c in backend._detect_objects.call_args_list], [50, 0, 45])

    def test_zero_retry_reads_available_stage_once_without_waiting_for_future(self):
        backend = self.backend(event_refinement_retry_seconds=0, stages=[[0, .5], [2]])
        with patch("survng.app.motion_pipeline.object_detection.time.time", return_value=1000.1), \
             patch("survng.app.motion_pipeline.object_detection.time.sleep") as sleep:
            result = backend.detect(self.event)
        self.assertIsNotNone(result.frame)
        self.assertEqual(backend._read_recorded_frames.call_args.args[1], [5])
        backend._read_recorded_frames.assert_called_once()
        sleep.assert_not_called()

    def test_zero_retry_skips_scheduling_delay_and_attempts_each_slot_once(self):
        backend = self.backend(event_refinement_retry_seconds=0, stages=[[-.5, 0, .5]])
        self.assertIsNone(backend.recorded_evidence_ready_at(self.event))
        backend._read_recorded_frames.side_effect = lambda *a, **kw: ({}, 1)
        backend.detect(self.event)
        self.assertEqual([c.args[1] for c in backend._read_recorded_frames.call_args_list],
                         [[5], [5.5], [4.5]])

    def test_zero_retry_miss_does_not_retry_or_advance(self):
        backend = self.backend(event_refinement_retry_seconds=0, stages=[[0], [2]], rows=[])
        with patch("survng.app.motion_pipeline.object_detection.time.sleep") as sleep:
            result = backend.detect(self.event)
        backend.recorder.recording_at.assert_called_once_with("gate", 1000)
        self.assertIsNone(result.frame)
        sleep.assert_not_called()

    def test_scene_confirmation_distinguishes_clock_rejection_and_budget(self):
        for cause in ("recording_clock_changed", "decode_budget_timeout"):
            with self.subTest(cause=cause):
                backend = self.backend()
                if cause == "recording_clock_changed":
                    backend.recorder.recording_clocks_current = Mock(return_value=False)
                else:
                    backend.decode_budget = Mock()
                    backend.decode_budget.reserve_workflow.return_value = None
                result = backend.detect(self.event, {"scene_confirmation": True})
                self.assertEqual(result.timings_ms["recording_samples_decoded"], 5 if cause.startswith("recording") else 0)
                samples = next(o["samples"] for o in result.objects if o.get("status") == "scene_observations")
                self.assertEqual([(s["status"], s["metadata"]["reason"]) for s in samples], [("failed", cause)] * 5)
                self.assertEqual(str(result.sampling_failure), cause)

    def test_scene_clock_revoked_during_inference_keeps_the_failure_cause(self):
        backend = self.backend()
        backend.recorder.recording_time_uncertain = Mock(return_value=False)

        def revoke(*args, **kwargs):
            backend.recorder.recording_time_uncertain.return_value = True
            return []

        backend._detect_objects.side_effect = revoke
        result = backend.detect(self.event, {"scene_confirmation": True})
        self.assertEqual(str(result.sampling_failure), "recording_clock_changed")
        self.assertIsNone(result.frame)

    def test_successful_first_pass_never_hashes_pixels_for_retries(self):
        backend = self.backend()
        del backend._detect_objects
        backend.detector.detect = Mock(return_value=[])
        result = backend.detect(self.event, {"scene_confirmation": True, "detection_intent_id": "scene-confirmation:a:1"})
        self.assertIsNone(result.sampling_failure)
        self.assertEqual(backend.detector.detect.call_count, 5)
        self.assertNotIn("scene_fingerprint_ms", result.timings_ms)

    def test_scene_confirmation_reuses_only_identical_valid_predictions(self):
        backend = self.backend()
        del backend._detect_objects
        backend.detector.detect = Mock(side_effect=lambda *a, **kw: [])
        qualification = {"scene_confirmation": True, "detection_intent_id": "scene-confirmation:a:1"}
        backend.recorder.recording_clocks_current = Mock(return_value=False)
        first = backend.detect(self.event, qualification)
        self.assertEqual(str(first.sampling_failure), "recording_clock_changed")
        self.assertEqual(backend.detector.detect.call_count, 5)
        backend.recorder.recording_clocks_current.return_value = True
        qualification["scene_retry_reason"] = "source_evidence_unavailable"

        def changed(*args, **kwargs):
            frames, processes = self.decode(*args, **kwargs)
            frames[5].frame[0, 0, 0] += 1
            return frames, processes

        backend._read_recorded_frames.side_effect = changed
        backend.detector.detect.side_effect = lambda *a, **kw: [{"status": "detector_unavailable"}]
        result = backend.detect(self.event, qualification)
        self.assertEqual(backend.detector.detect.call_count, 6)
        self.assertEqual(str(result.sampling_failure), "inference_error")
        backend.detector.detect.side_effect = lambda *a, **kw: [detected("custom-label", .98, (10, 10, 70, 70))]
        result = backend.detect(self.event, qualification)
        self.assertEqual(backend.detector.detect.call_count, 7)
        samples = next(o["samples"] for o in result.objects if o.get("status") == "scene_observations")
        self.assertTrue(any(o["label"] == "custom-label" for s in samples for o in s["observations"]))
        from copy import deepcopy
        backend.detector.config = deepcopy(backend.detector.config)
        backend.detect(self.event, qualification)
        self.assertEqual(backend.detector.detect.call_count, 12)

    def test_scene_recording_start_gap_polls_index_until_coverage_changes(self):
        rows = [{"path": "19700101-001640.000000+0000-" + "a"*32 + "-000000000.mp4",
                 "start_epoch": 1000, "end_epoch": 1010}]
        backend = self.backend(rows=rows)
        backend._detect_objects.side_effect = lambda *a, **kw: []
        qualification = {"scene_confirmation": True, "detection_intent_id": "scene-confirmation:a:1",
                         "scene_deadline_epoch": time.time() + 300}
        result = backend.detect(self.event, qualification)
        self.assertEqual(str(result.sampling_failure), "before_recording_start")
        calls = backend._read_recorded_frames.call_count
        self.assertGreater(calls, 0)
        qualification["scene_retry_reason"] = "before_recording_start"
        result = backend.detect(self.event, qualification)
        self.assertIsNotNone(result.resume_at)
        self.assertEqual(backend._read_recorded_frames.call_count, calls)
        rows.append({"path": "prior.mp4", "start_epoch": 995, "end_epoch": 1000})
        result = backend.detect(self.event, qualification)
        self.assertIsNone(result.resume_at)
        self.assertIsNone(result.sampling_failure)
        self.assertEqual(len(result.sampled_offsets), 5)

    def test_measured_gap_skips_only_unchanged_checks_and_preserves_final_read(self):
        # Upper Garage had a sample 6 ms past the last video frame and
        # 44 ms before the next cut. Neither file can supply that instant.
        rows = [{"path": "a.mp4", "start_epoch": 995, "end_epoch": 999.994,
                 "playback_duration_seconds": 4.994},
                {"path": "b.mp4", "start_epoch": 1000.044, "end_epoch": 1010}]
        backend = self.backend(rows=rows)
        backend._detect_objects.side_effect = lambda *a, **kw: []
        request = {"scene_confirmation": True, "detection_intent_id": "scene-confirmation:a:1",
                   "scene_deadline_epoch": time.time() + 300}
        result = backend.detect(self.event, request)
        self.assertEqual(str(result.sampling_failure), "recording_coverage_gap")
        request["scene_retry_reason"] = "recording_coverage_gap"
        self.assertIsNotNone(backend.detect(self.event, request).resume_at)
        merged = {**request, "detection_intent_id": "scene-confirmation:a:2"}
        self.assertIsNone(backend.detect(self.event, merged).resume_at)
        request["scene_deadline_epoch"] = time.time() + 20
        self.assertIsNone(backend.detect(self.event, request).resume_at)

    def test_only_a_proven_gap_can_finish_an_empty_recording_pass(self):
        from survng.app.motion_pipeline.recorded_evidence import SamplingFailure

        for case in ("unmeasured", "unverified_tail", "missing_cut", "restart", "revoked", "suppressed", "measured"):
            with self.subTest(case=case):
                rows = measured_gap_rows(self.event.timestamp())
                first, second = rows
                if case == "unmeasured":
                    del first["playback_duration_seconds"]
                elif case == "unverified_tail":
                    del second["playback_duration_seconds"]
                elif case == "missing_cut":
                    second["path"] = second["path"].replace("000000034.mp4", "000000035.mp4")
                elif case == "restart":
                    second["path"] = second["path"].replace("d" * 32, "e" * 32)
                backend = self.backend(rows=rows, stages=[[4, 4.5], [5, 5.5]],
                                       event_refinement_retry_interval_seconds=.005)
                backend.recorder.recording_clocks_current = Mock(return_value=case != "revoked")
                backend._detect_objects.side_effect = lambda *a, **kw: (
                    [detected("delivery_cart", .1, (20, 20, 75, 75))] if case == "suppressed" else []
                )
                result = backend.detect(self.event)
                self.assertEqual(result.sampling_failure,
                                 SamplingFailure.GAP if case == "measured" else SamplingFailure.INCOMPLETE)
                self.assertEqual(result.recording_gap, case == "measured")
                self.assertEqual(result.next_look is None, case == "measured")
                self.assertIsNone(result.sampled_window)
                self.assertFalse(result.sampled_offsets)
                self.assertIsNone(result.sampled_look)

    def test_gap_with_no_frames_still_waits_for_a_corrected_index(self):
        rows = measured_gap_rows(self.event.timestamp())
        backend = self.backend(rows=rows, stages=[[4.5]], event_refinement_retry_seconds=.25,
                               event_refinement_retry_interval_seconds=.005)
        corrected = dict(rows[0], end_epoch=1004.52, playback_duration_seconds=9.995)
        backend.recorder.recording_at.side_effect = [None, None, corrected]
        result = backend.detect(self.event)
        self.assertEqual(backend._detect_objects.call_count, 1)
        self.assertTrue(result.frame_timestamp_exact)
        self.assertFalse(result.recording_gap)

    def test_gap_at_either_edge_requires_a_verified_neighbor_without_sampling_outside_the_plan(self):
        from survng.app.motion_pipeline.recorded_evidence import SamplingFailure

        for edge in ("start", "end"):
            for neighbor in ("present", "missing", "changed", "revoked"):
                with self.subTest(edge=edge, neighbor=neighbor):
                    rows = measured_gap_rows(self.event.timestamp())
                    outside = rows[0 if edge == "start" else 1]
                    stages = [[4.5, 5]] if edge == "start" else [[4, 4.5]]
                    backend = self.backend(rows=rows, stages=stages, event_refinement_retry_seconds=.25,
                                           event_refinement_retry_interval_seconds=.005)
                    backend._detect_objects.side_effect = lambda *a, **kw: []

                    def lookup(camera, epoch):
                        if epoch != outside["start_epoch"] or neighbor == "missing":
                            return None
                        if neighbor == "changed":
                            return dict(outside, start_epoch=epoch + .1)
                        return dict(outside)

                    backend.recorder.recording_at.side_effect = lookup
                    backend.recorder.recording_clocks_current = lambda camera, clocks, **kw: (
                        neighbor != "revoked" or outside["path"] not in clocks
                    )
                    # Adaptive sampling can revisit the first slot while
                    # expanding its plan. Only one discovery wait is needed.
                    with patch("survng.app.motion_pipeline.object_detection.time.sleep", wraps=time.sleep) as wait:
                        result = backend.detect(self.event)
                    self.assertEqual(backend._detect_objects.call_count, 1)
                    self.assertEqual(result.sampling_failure,
                                     SamplingFailure.GAP if neighbor == "present" else SamplingFailure.INCOMPLETE)
                    self.assertEqual(result.recording_gap, neighbor == "present")
                    self.assertLessEqual(wait.call_count, 1)
                    backend.recorder.recording_at.assert_any_call("gate", outside["start_epoch"])
                    self.assertFalse(result.sampled_offsets)
                    self.assertIsNone(result.sampled_window)

    def test_resumed_gap_rechecks_cut_coverage_and_skipped_prefix_before_ending_retries(self):
        from survng.app.motion_pipeline.recorded_evidence import SamplingFailure

        for change in ("none", "longer", "prefix", "threshold"):
            with self.subTest(change=change):
                epoch = self.event.timestamp()
                rows = measured_gap_rows(epoch)
                rows.insert(0, dict(path="prefix.mp4", start_epoch=epoch - 15, end_epoch=epoch - 5.5,
                                    playback_duration_seconds=9.5))
                stages = ((-6,), (4, 4.5), (5, 5.5))
                backend = self.backend(stages=stages, event_refinement_retry_interval_seconds=.005)
                # The index returns fresh snapshots. Refinement can span an
                # update to playback duration that leaves both starts intact.
                backend.recorder.recording_rows_between = lambda *a, **kw: [dict(row) for row in rows]
                backend._detect_objects.side_effect = lambda *a, **kw: []
                with patch.object(backend, "_predicted_index_epoch", return_value=time.time() + 20):
                    paused = backend.detect(self.event, {"refinement_split_allowed": True})
                self.assertEqual(paused.resume_stage, 1)
                backend._detect_objects.reset_mock()

                def infer(*a, **kw):
                    if change == "longer":
                        rows[1].update(end_epoch=epoch + 4.52, playback_duration_seconds=9.995)
                    elif change == "prefix":
                        rows[0]["start_epoch"] = epoch - 14.9
                    elif change == "threshold":
                        backend.detector.config.event_candidate_confidence_threshold = .21
                    return []

                backend._detect_objects.side_effect = infer
                result = backend.detect(self.event, {
                    "refinement_split_allowed": True, "refinement_resume_stage": 1,
                    "sampled_look": paused.sampled_look,
                })
                self.assertEqual(backend._detect_objects.call_count, 3)
                self.assertEqual(result.sampling_failure,
                                 SamplingFailure.GAP if change == "none" else SamplingFailure.INCOMPLETE)
                self.assertEqual(result.recording_gap, change == "none")
                self.assertFalse(result.sampled_offsets)

    def test_measured_gap_still_checks_next_cut_for_a_confirmed_object(self):
        from survng.app.motion_pipeline.recorded_evidence import SamplingFailure

        rows = measured_gap_rows(self.event.timestamp())
        backend = self.backend(rows=rows, stages=[[4, 4.5], [5, 5.5]], event_refinement_retry_interval_seconds=.005)
        backend._detect_objects.side_effect = lambda *a, **kw: (
            [detected("delivery_cart", .95, (20, 20, 75, 75))] if kw["source"][0] == rows[1]["path"] else []
        )
        result = backend.detect(self.event)
        self.assertTrue(any(o.get("label") == "delivery_cart" and o.get("temporal_consensus")
                            for o in result.objects))
        self.assertEqual(result.sampling_failure, SamplingFailure.INCOMPLETE)
        self.assertFalse(result.recording_gap)
        self.assertFalse(result.sampled_offsets)

    def test_scene_consensus_retries_only_missing_offsets(self):
        backend = self.backend()
        attempts = []

        def partial(path, offsets, **kwargs):
            attempts.append(offsets)
            return self.decode(path, offsets[1:-1] if len(attempts) == 1 else offsets)

        backend._read_recorded_frames.side_effect = partial
        result = backend.detect(self.event, {"scene_confirmation": True})
        self.assertEqual(attempts, [[4, 4.5, 5, 5.5, 6], [4, 6]])
        self.assertEqual(backend._detect_objects.call_count, 5)
        batch = next(o for o in result.objects if o.get("status") == "scene_observations")
        self.assertEqual([s["status"] for s in batch["samples"]], ["complete"] * 5)

    def test_scene_shared_frame_is_satisfied_but_a_real_gap_is_failed(self):
        from survng.app.motion_pipeline.object_detection import _DecodedRecordedFrame
        from survng.app.scene_activity import evaluate_scene_activity

        for missing in (False, True):
            with self.subTest(missing=missing):
                backend = self.backend()
                backend._detect_objects.side_effect = lambda *args, **kwargs: []

                def decode(path, offsets, **kwargs):
                    # Two requested offsets share the same first frame after a gap.
                    pts = {4: 4, 4.5: 5.25, 5: 5.25, 5.5: 5.75, 6: 6}
                    return {
                        t: _DecodedRecordedFrame(np.zeros((100, 100, 3), np.uint8), pts[t], True)
                        for t in offsets if not (missing and t == 6)
                    }, 1

                backend._read_recorded_frames.side_effect = decode
                result = backend.detect(self.event, {
                    "scene_confirmation": True,
                    "evidence_sampling": {"timeout_seconds": .2},
                })
                samples = next(o["samples"] for o in result.objects if o.get("status") == "scene_observations")
                self.assertEqual(backend._detect_objects.call_count, 3 if missing else 4)
                self.assertTrue(all(s["metadata"]["confirmation_complete"] for s in samples))
                self.assertEqual([s["captured_epoch"] for s in samples], [999, 1000.25, 1000.75, 1001])
                self.assertEqual([s["captured_epoch"] for s in samples if s["status"] == "failed"],
                                 [1001] if missing else [])
                self.assertEqual(evaluate_scene_activity(samples)["status"] == "incomplete", missing)

    def test_batch_timestamp_gap_does_not_invent_a_second_observation(self):
        backend = self.backend()
        backend.recorder.hardware_acceleration = "off"
        backend.recorder.ffmpeg_path = "ffmpeg"
        image = np.zeros((20, 20, 3), np.uint8)
        result = SimpleNamespace(ok=True, output=[image, image.copy()], stderr=(
            b"[showinfo@event_sample] n: 0 pts_time:5.25\n"
            b"[showinfo@event_sample] n: 1 pts_time:5.75\n"
        ))
        with patch("survng.app.motion_pipeline.object_detection.run_decoder", return_value=result):
            frames, _ = RecordedMotionObjectDetector._read_recorded_frames(
                backend, Path(__file__), [4.5, 5, 5.5],
            )
        self.assertEqual([frames[t].actual_offset for t in [4.5, 5, 5.5]], [5.25, 5.25, 5.75])
        self.assertIs(frames[4.5].frame, frames[5].frame)

    def test_expired_caller_budget_remains_a_hard_stop(self):
        backend = self.backend(event_refinement_retry_seconds=0)
        backend.detect(self.event, {"evidence_sampling": {"timeout_seconds": 0}})
        backend._read_recorded_frames.assert_not_called()

    def test_decoder_budget_includes_time_waiting_for_a_process(self):
        from survng.app.motion_pipeline.recorded_evidence import SamplingFailure

        frame = np.zeros((16, 16, 3), np.uint8)
        for batch in (True, False):
            for wait in (1.75, 2.0):
                with self.subTest(batch=batch, wait=wait):
                    backend = self.backend(real_batch=True)
                    del backend._read_recorded_frame
                    backend.recorder.hardware_acceleration = "none"
                    backend.recorder.ffmpeg_path = "ffmpeg"
                    backend.decode_budget = Mock()
                    lease = Mock()
                    now = 100.0

                    def acquire(**kwargs):
                        nonlocal now
                        now += wait
                        return lease

                    backend.decode_budget.acquire_process.side_effect = acquire
                    result = SimpleNamespace(
                        ok=True,
                        output=[frame] if batch else cv2.imencode(".bmp", frame)[1].tobytes(),
                        stderr=b"[showinfo@event_sample] n: 0 pts_time:0.5\n",
                    )
                    failures = []
                    with (
                        patch("survng.app.motion_pipeline.object_detection.time.monotonic", lambda: now),
                        patch("survng.app.motion_pipeline.object_detection.run_decoder", return_value=result) as decode,
                    ):
                        read = backend._read_recorded_frames if batch else backend._read_recorded_frame
                        read(Path(__file__), [.5] if batch else .5, deadline=102., failed=failures.append)
                    lease.release.assert_called_once()
                    if wait == 2.0:
                        decode.assert_not_called()
                        self.assertEqual(failures, [SamplingFailure.BUDGET])
                    else:
                        self.assertEqual(decode.call_args.kwargs["timeout"], .25)
                        self.assertFalse(failures)

    def test_mutating_detector_stage_lists_cannot_modify_the_defaults(self):
        from survng.app.config import DetectorConfig
        mutated = DetectorConfig()
        mutated.event_refinement_stages[0].clear()
        mutated.event_route_refinement_stages[0].clear()
        fresh = DetectorConfig(event_refinement_stages=None, event_route_refinement_stages=None)
        self.assertEqual(fresh.event_refinement_stages, [list(s) for s in RECORDED_EVENT_FRAME_STAGES])
        self.assertEqual(fresh.event_route_refinement_stages, [list(s) for s in RECORDED_ROUTE_DENSE_EVENT_FRAME_STAGES])
        self.assertEqual(len(fresh.event_refinement_stages[0]), 5)

    def test_same_batch_counts_skipped_inference_once(self):
        backend = self.backend()
        backend.detector.config.recorded_adaptive_sampling = False
        result = backend.detect(self.event)
        self.assertEqual(backend._detect_objects.call_count, 4)
        self.assertEqual(result.timings_ms["refinement_early_exit_skipped"], 1)
        self.assertEqual(result.timings_ms["recording_samples_decoded"], 5)


class RecordedRefinementPlanTest(unittest.TestCase):
    def test_route_watch_selects_dense_plan_only_in_window_for_target(self) -> None:
        event_at = datetime.fromtimestamp(1005.0, timezone.utc)
        qualification = {"features": {"route_detection_watch": {
            "target_camera_id": "gate", "source_event_id": 44,
            "eligible_at": 1000.0, "expires_at": 1010.0,
            "route_path": ["back-left", "gate"],
        }, "security_verification_reason": "route_watch"}}
        stages, *_ = resolve_recorded_refinement_plan(
            SimpleNamespace(event_refinement_stages=[list(stage) for stage in RECORDED_EVENT_FRAME_STAGES]),
            qualification=qualification, event_at=event_at, camera_id="gate",
        )
        assert stages == RECORDED_ROUTE_DENSE_EVENT_FRAME_STAGES
        assert len({offset for stage in stages for offset in stage}) == 22

    def test_invalid_route_watch_uses_standard_plan(self) -> None:
        event_at = datetime.fromtimestamp(1005.0, timezone.utc)
        qualification = {"features": {"route_detection_watch": {
            "target_camera_id": "other", "source_event_id": 44,
            "eligible_at": 1000.0, "expires_at": 1001.0,
            "route_path": ["back-left", "other"],
        }}}
        stages, *_ = resolve_recorded_refinement_plan(
            SimpleNamespace(event_refinement_stages=[list(stage) for stage in RECORDED_EVENT_FRAME_STAGES]),
            qualification=qualification, event_at=event_at, camera_id="gate",
        )
        assert stages == RECORDED_EVENT_FRAME_STAGES

    def test_route_watch_without_route_verification_reason_uses_standard_plan(self) -> None:
        event_at = datetime.fromtimestamp(1005.0, timezone.utc)
        qualification = {"features": {"route_detection_watch": {
            "target_camera_id": "gate", "source_event_id": 44,
            "eligible_at": 1000.0, "expires_at": 1010.0,
            "route_path": ["back-left", "gate"],
        }, "security_verification_reason": "onvif_degraded"}}
        stages, *_ = resolve_recorded_refinement_plan(
            SimpleNamespace(event_refinement_stages=[list(stage) for stage in RECORDED_EVENT_FRAME_STAGES]),
            qualification=qualification, event_at=event_at, camera_id="gate",
        )
        assert stages == RECORDED_EVENT_FRAME_STAGES

    def test_route_refinement_deadline_is_a_bounded_24_second_workflow(self) -> None:
        """A future route frame cannot extend work past the configured deadline."""
        event_epoch = 1_800_000_000.0
        deadline = 100.0 + 24.0
        requested: list[float] = []

        class Recorder:
            def recording_at(self, _camera_id: str, epoch: float):
                requested.append(epoch - event_epoch)
                return {"path": "unused.mp4", "start_epoch": epoch}

        class Detector:
            config = detector_config(
                confidence_threshold=0.65,
                event_candidate_confidence_threshold=0.25,
                event_confirmation_frames=2,
                event_class_confirmation_frames={},
                event_refinement_stages=[list(stage) for stage in RECORDED_EVENT_FRAME_STAGES],
                event_route_refinement_stages=[list(stage) for stage in RECORDED_ROUTE_DENSE_EVENT_FRAME_STAGES],
                recorded_adaptive_sampling=False,
            )

        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            Detector(),
            Recorder(),
            lambda: None,
        )
        timing = {
            "recording_wait_ms": 0.0,
            "frame_decode_ms": 0.0,
            "detector_request_ms": 0.0,
            "detection_enrichment_ms": 0.0,
            "temporal_confirmation_wait_ms": 0.0,
            "recording_batch_processes": 0.0,
            "recording_fallback_samples": 0.0,
            "recording_samples_requested": 0.0,
            "recording_samples_decoded": 0.0,
            "decode_budget_wait_ms": 0.0,
            "refinement_early_exit_skipped": 0.0,
            "refinement_route_dense_plan": 1.0,
        }
        with patch(
            "survng.app.motion_pipeline.object_detection.time.monotonic",
            return_value=deadline,
        ):
            result = backend._detect_with_budget(
                stages=tuple(tuple(stage) for stage in RECORDED_ROUTE_DENSE_EVENT_FRAME_STAGES),
                settle_seconds=0.0,
                retry_interval_seconds=1.0,
                representative_timeout_seconds=6.0,
                allow_representative_refinement=False,
                refinement_pending=False,
                workflow_started=100.0,
                timing=timing,
                event_epoch=event_epoch,
                deadline=deadline,
                planned_offsets=tuple(
                    offset
                    for stage in RECORDED_ROUTE_DENSE_EVENT_FRAME_STAGES
                    for offset in stage
                ),
                prefetched_rows=[],
            )
        self.assertEqual(deadline - 100.0, 24.0)
        self.assertEqual(requested, [])
        self.assertEqual(result.objects[0]["status"], "no_recorded_frame")


def detected(
    label: str,
    confidence: float,
    box: tuple[int, int, int, int],
) -> dict:
    x1, y1, x2, y2 = box
    return {
        "label": label,
        "confidence": confidence,
        "box": {"x1": x1, "y1": y1, "x2": x2, "y2": y2},
        "incident_eligible": True,
    }


def sample(offset: float, objects: list[dict]) -> _RecordedDetectionSample:
    return _RecordedDetectionSample(
        offset=offset,
        frame=np.full((20, 30, 3), int((offset + 1) * 10), dtype=np.uint8),
        objects=objects,
        recording_path=f"sample-{offset}.mp4",
    )


class RecordedObjectConsensusTest(unittest.TestCase):
    def test_first_cut_refinement_uses_file_time_but_reports_wall_time(self) -> None:
        row = {
            "path": f"19700101-000140.000000+0000-{'a' * 32}-000000000.mp4",
            "start_epoch": 101.5, "end_epoch": 105.5,
        }
        image = np.zeros((40, 60, 3), np.uint8)
        for exact in (True, False):
            with self.subTest(exact=exact):
                backend = RecordedMotionObjectDetector(
                    CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
                    SimpleNamespace(config=detector_config(event_confirmation_frames=1)),
                    SimpleNamespace(
                        recording_at=lambda *_: row,
                        recording_rows_between=lambda *args, **kwargs: [row],
                    ), lambda: None,
                )
                # The first frame after the request has a later source PTS.
                decoded = {2.0: _DecodedRecordedFrame(image, 2.125, True)} if exact else {}
                with (
                    patch.object(backend, "_read_recorded_frames", return_value=(decoded, 1)) as batch,
                    patch.object(backend, "_read_recorded_frame", return_value=image) as fallback,
                    patch.object(backend, "_detect_objects", return_value=[]),
                ):
                    result = backend._detect_with_budget(
                        stages=((0.0,),),
                        allow_representative_refinement=False, refinement_pending=False,
                        workflow_started=time.monotonic(), timing=defaultdict(float), event_epoch=102,
                        deadline=time.monotonic() + 1, planned_offsets=(0.0,), prefetched_rows=[row],
                        scene_confirmation=True, settle_seconds=0,
                    )
                self.assertEqual(batch.call_args.args[1], [2.0])
                if exact:
                    fallback.assert_not_called()
                else:
                    self.assertEqual(fallback.call_args.args[1], 2.0)
                self.assertEqual(result.frame_captured_at_epoch, 102.125 if exact else 102.0)
                self.assertEqual(result.frame_timestamp_exact, exact)

    def test_recording_geometry_uses_largest_prefetched_segment(self) -> None:
        rows = [
            {"path": "/recordings/low.mp4"},
            {"path": "/recordings/high.mp4"},
        ]
        with patch(
            "survng.app.motion_pipeline.object_detection.mp4_video_dimensions",
            side_effect=[(1920, 1080), (4512, 2512)],
        ):
            self.assertEqual(
                RecordedMotionObjectDetector._frame_bytes_for_rows(rows),
                4512 * 2512 * 3,
            )

    def test_semantic_tiers_respect_candidate_rescue_and_standard_boundaries(self) -> None:
        expected = (
            (0.4849, "evidence", False),
            (0.4850, "rescue_candidate", False),
            (0.7199, "rescue_candidate", False),
            (0.7200, "standard", True),
        )
        for confidence, tier, eligible in expected:
            with self.subTest(confidence=confidence):
                samples = []
                for offset in (-0.5, 0.0, 0.5):
                    candidate = detected("person", confidence, (2, 2, 20, 19))
                    candidate.update({
                        "incident_eligible": confidence >= 0.72,
                        "confidence_eligible": confidence >= 0.72,
                        "confidence_threshold": 0.72,
                        "temporal_candidate_eligible": True,
                        "temporal_candidate_threshold": 0.25,
                        "spatial_zone_eligible": True,
                    })
                    samples.append(sample(offset, [candidate]))

                _selected, objects = _temporal_consensus(samples, minimum_confirmations=2)

                self.assertEqual(objects[0]["semantic_tier"], tier)
                self.assertIs(objects[0]["incident_eligible"], eligible)

    def test_class_threshold_derives_its_own_rescue_floor(self) -> None:
        samples = []
        for offset in (-0.5, 0.0, 0.5):
            candidate = detected("robot_lawnmower", 0.525, (2, 2, 20, 19))
            candidate.update({
                "incident_eligible": False,
                "confidence_eligible": False,
                "confidence_threshold": 0.8,
                "temporal_candidate_eligible": True,
                "temporal_candidate_threshold": 0.25,
                "spatial_zone_eligible": True,
            })
            samples.append(sample(offset, [candidate]))

        _selected, objects = _temporal_consensus(samples, minimum_confirmations=2)

        self.assertEqual(objects[0]["semantic_rescue_threshold"], 0.525)
        self.assertEqual(objects[0]["semantic_tier"], "rescue_candidate")
        self.assertFalse(objects[0]["incident_eligible"])

    def test_three_consistent_low_confidence_candidates_remain_pending(self) -> None:
        observations = []
        for offset in (-0.5, 0.0, 0.5):
            candidate = detected("person", 0.55, (2, 2, 20, 19))
            candidate.update({
                "incident_eligible": False,
                "confidence_eligible": False,
                "temporal_candidate_eligible": True,
                "temporal_candidate_threshold": 0.25,
                "confidence_threshold": 0.72,
                "spatial_zone_eligible": True,
            })
            observations.append(sample(offset, [candidate]))

        analysis = recorded_evidence._RecordedEvidenceCache(2, None).analyze(observations)
        _selected, objects = analysis.consensus

        self.assertFalse(analysis.stage_complete)
        self.assertTrue(objects[0]["temporal_consensus"])
        self.assertFalse(objects[0]["incident_eligible"])
        self.assertTrue(objects[0]["temporal_low_confidence_confirmation"])
        self.assertTrue(objects[0]["temporal_rescue_candidate"])
        self.assertEqual(objects[0]["semantic_tier"], "rescue_candidate")
        self.assertEqual(objects[0]["semantic_rescue_threshold"], 0.485)
        self.assertEqual(objects[0]["temporal_observations"], 3)

    def test_normally_eligible_consensus_is_not_labeled_low_confidence(self) -> None:
        observations = [
            sample(offset, [detected("person", 0.9, (2, 2, 20, 19))])
            for offset in (-0.5, 0.0, 0.5)
        ]

        _selected, objects = _temporal_consensus(
            observations,
            minimum_confirmations=2,
        )

        self.assertTrue(objects[0]["incident_eligible"])
        self.assertFalse(objects[0]["temporal_low_confidence_confirmation"])

    def test_low_confidence_representative_cannot_use_stale_eligibility(self) -> None:
        observations = []
        for offset, confidence in ((-0.5, 0.8), (0.0, 0.49)):
            candidate = detected("car", confidence, (2, 2, 20, 19))
            candidate.update({
                "confidence_threshold": 0.72,
                "confidence_eligible": True,
                "temporal_candidate_eligible": True,
                "temporal_candidate_threshold": 0.25,
                "spatial_zone_eligible": True,
            })
            objects = [candidate]
            if offset == 0.0:
                objects.append(detected("person", 0.8, (22, 2, 29, 19)))
            observations.append(sample(offset, objects))

        selected, objects = _temporal_consensus(observations, minimum_confirmations=2)

        self.assertEqual(selected.offset, 0.0)
        car = next(item for item in objects if item.get("label") == "car")
        self.assertFalse(car["incident_eligible"])
        self.assertEqual(car["temporal_incident_observations"], 1)

    def test_one_high_confidence_detection_cannot_confirm_a_two_frame_event(self) -> None:
        observations = []
        for offset, confidence in ((-0.5, 0.895), (0.0, 0.3649), (0.5, 0.36)):
            candidate = detected("person", confidence, (2, 2, 20, 19))
            candidate.update({
                "confidence_threshold": 0.72,
                "confidence_eligible": confidence >= 0.72,
                "temporal_candidate_eligible": confidence >= 0.25,
                "temporal_candidate_threshold": 0.25,
                "spatial_zone_eligible": True,
            })
            observations.append(sample(offset, [candidate]))

        _selected, objects = _temporal_consensus(observations, minimum_confirmations=2)

        self.assertFalse(objects[0]["temporal_consensus"])
        self.assertFalse(objects[0]["incident_eligible"])
        self.assertEqual(objects[0]["temporal_incident_observations"], 1)

    def test_incompatible_labels_do_not_share_temporal_identity(self) -> None:
        _selected, objects = _temporal_consensus(
            [
                sample(-0.5, [detected("person", 0.9, (2, 2, 20, 19))]),
                sample(0.0, [detected("face", 0.9, (2, 2, 20, 19))]),
            ],
            minimum_confirmations=2,
        )

        self.assertFalse(any(item.get("temporal_consensus") for item in objects))

    def test_event_sampler_reuses_segment_lookup_and_successful_decode(self) -> None:
        class Recorder:
            def __init__(self) -> None:
                self.calls = 0

            def recording_at(self, _camera_id, _epoch):
                self.calls += 1
                return {
                    "path": "segment.mp4",
                    "start_epoch": 100.0,
                    "end_epoch": 110.0,
                }

        recorder = Recorder()
        reads: list[tuple[str, float]] = []

        def read(path, offset, **_kwargs):
            reads.append((str(path), offset))
            return np.zeros((10, 10, 3), dtype=np.uint8)

        sampler = _EventRecordedSampler(
            camera_id="gate",
            recorder=recorder,
            frame_reader=read,
        )

        self.assertEqual(sampler.recording_at(101.0)["path"], "segment.mp4")
        self.assertEqual(sampler.recording_at(109.0)["path"], "segment.mp4")
        first = sampler.frame_at(Path("segment.mp4"), 1.0, deadline=None)
        second = sampler.frame_at(Path("segment.mp4"), 1.0, deadline=None)

        self.assertIs(first, second)
        self.assertEqual(recorder.calls, 1)
        self.assertEqual(reads, [("segment.mp4", 1.0)])

    def test_event_sampler_prefers_new_segment_at_shared_boundary(self) -> None:
        recorder = SimpleNamespace(recording_at=lambda *_args: None)
        sampler = _EventRecordedSampler(
            camera_id="gate",
            recorder=recorder,
            frame_reader=lambda *_args, **_kwargs: None,
            rows=[
                {"path": "new.mp4", "start_epoch": 110.0, "end_epoch": 120.0},
                {"path": "old.mp4", "start_epoch": 100.0, "end_epoch": 110.0},
            ],
        )

        self.assertEqual(sampler.recording_at(110.0)["path"], "new.mp4")

    def test_event_sampler_batches_uncached_offsets_and_reuses_results(self) -> None:
        calls: list[list[float]] = []

        def batch_read(_path, offsets, **_kwargs):
            calls.append(list(offsets))
            return ({
                offset: np.full((4, 4, 3), int(offset * 10), dtype=np.uint8)
                for offset in offsets
            }, 1)

        sampler = _EventRecordedSampler(
            camera_id="gate",
            recorder=SimpleNamespace(recording_at=lambda *_args: None),
            frame_reader=lambda *_args, **_kwargs: None,
            batch_frame_reader=batch_read,
        )
        first, batch_count, fallback_count = sampler.frames_at(
            Path("segment.mp4"), [0.5, 1.0], deadline=None
        )
        second, second_batch_count, second_fallback_count = sampler.frames_at(
            Path("segment.mp4"), [0.5, 1.0], deadline=None
        )

        self.assertEqual(set(first), {0.5, 1.0})
        self.assertIs(first[0.5], second[0.5])
        self.assertEqual(calls, [[0.5, 1.0]])
        self.assertEqual((batch_count, fallback_count), (1, 0))
        self.assertEqual((second_batch_count, second_fallback_count), (0, 0))

    def test_detector_prefetches_event_recording_range_once(self) -> None:
        event_epoch = 1_800_000_000.0

        class Recorder:
            ffmpeg_path = "ffmpeg"
            hardware_acceleration = "off"

            def __init__(self) -> None:
                self.range_calls = 0
                self.point_calls = 0

            def recording_clocks_current(self, camera_id, clocks, *, fresh):
                self.verified = (camera_id, clocks, fresh)
                return True

            def recording_rows_between(self, _camera_id, start, end, source, **kwargs):
                self.range_calls += 1
                self.asserted = (start, end, source, kwargs)
                return [{
                    "path": "segment.mp4",
                    "start_epoch": event_epoch - 2.0,
                    "end_epoch": event_epoch + 20.0,
                }]

            def recording_at(self, _camera_id, _epoch):
                self.point_calls += 1
                return None

        class Detector:
            config = detector_config(
                confidence_threshold=0.5,
                require_incident_zone=False,
                event_confirmation_frames=1,
                event_class_confirmation_frames={},
            )

            def detect(self, _frame, confidence_threshold=None):
                return [detected("person", 0.9, (2, 2, 12, 18))]

        recorder = Recorder()
        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            Detector(),
            recorder,
            lambda: None,
        )
        with (
            patch("survng.app.motion_pipeline.object_detection.time.time", return_value=event_epoch + 20.0),
            patch.object(
                backend,
                "_read_recorded_frame",
                return_value=np.zeros((20, 20, 3), dtype=np.uint8),
            ),
        ):
            backend.detect(datetime.fromtimestamp(event_epoch, timezone.utc))

        self.assertEqual(recorder.range_calls, 1)
        self.assertEqual(recorder.point_calls, 0)
        self.assertEqual(recorder.verified, ("gate", {"segment.mp4": event_epoch - 2}, True))

    def test_object_detector_faces_are_auxiliary_evidence(self) -> None:
        class Detector:
            config = detector_config(
                confidence_threshold=0.45,
                event_class_confidence_thresholds={},
                require_incident_zone=False,
            )

            def detect(self, _frame, confidence_threshold=None):
                return [
                    detected("person", 0.9, (10, 5, 80, 95)),
                    detected("face", 0.8, (28, 12, 52, 40)),
                ]

        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            Detector(),
            SimpleNamespace(),
            lambda: None,
        )

        objects = backend._detect_objects(np.zeros((100, 100, 3), dtype=np.uint8))

        [face] = [item for item in objects if item["label"] == "face"]
        self.assertFalse(face["incident_eligible"])
        self.assertTrue(face["auxiliary_detection"])
        self.assertIn("face_quality_score", face)
        [person] = [item for item in objects if item["label"] == "person"]
        self.assertNotIn("auxiliary_detection", person)

    def test_object_detector_faces_never_count_as_confirmed_after_consensus(self) -> None:
        face = {**detected("face", 0.8, (5, 3, 14, 13)), "temporal_consensus": True, "zone_eligible": True}
        person = {**detected("person", 0.9, (2, 2, 25, 19)), "temporal_consensus": True}

        objects = RecordedMotionObjectDetector._auxiliary_faces_last([face, person])

        self.assertEqual([item["label"] for item in objects], ["person", "face"])
        self.assertIs(objects[0], person)
        self.assertFalse(objects[1]["temporal_consensus"])
        self.assertFalse(objects[1]["zone_eligible"])
        self.assertFalse(objects[1]["incident_eligible"])
        self.assertTrue(objects[1]["auxiliary_detection"])
        self.assertEqual(objects[1]["detection_source"], "object_detector")

    def test_auxiliary_faces_are_retained_only_alongside_confirmed_incident_objects(self) -> None:
        person = detected("person", 0.9, (2, 2, 25, 19))
        face = {
            **detected("face", 0.8, (5, 3, 14, 13)),
            "incident_eligible": False,
            "auxiliary_detection": True,
            "detection_source": "dedicated_face",
            "face_quality_score": 0.8,
        }
        samples = [
            sample(0.0, [dict(person), dict(face)]),
            sample(0.5, [dict(person), dict(face)]),
        ]

        _selected, objects = _temporal_consensus(samples, minimum_confirmations=2)

        retained_face = next(item for item in objects if item["label"] == "face")
        self.assertTrue(retained_face["temporal_consensus"])
        self.assertFalse(retained_face["incident_eligible"])

    def test_best_face_quality_selects_temporal_incident_snapshot(self) -> None:
        person = detected("person", 0.9, (2, 2, 25, 19))

        def face(quality: float) -> dict:
            return {
                **detected("face", 0.8, (5, 3, 14, 13)),
                "incident_eligible": False,
                "auxiliary_detection": True,
                "face_quality_score": quality,
            }

        samples = [
            sample(0.0, [dict(person), face(0.2)]),
            sample(0.5, [dict(person), face(0.9)]),
        ]

        selected, _objects = _temporal_consensus(samples, minimum_confirmations=2)

        self.assertEqual(selected.offset, 0.5)

    def test_visual_quality_breaks_ties_between_equally_valid_object_frames(self) -> None:
        rows, columns = np.indices((80, 80))
        checker = ((rows // 4) + (columns // 4)) % 2
        sharp = np.repeat((checker * 255).astype(np.uint8)[..., None], 3, axis=2)
        blurred = cv2.GaussianBlur(sharp, (21, 21), 0)
        object_in_both = detected("person", 0.82, (8, 8, 72, 72))
        samples = [
            _RecordedDetectionSample(0.0, blurred, [dict(object_in_both)], "blurred.mp4"),
            _RecordedDetectionSample(0.5, sharp, [dict(object_in_both)], "sharp.mp4"),
        ]

        selected, objects = _temporal_consensus(samples, minimum_confirmations=2)

        self.assertEqual(selected.recording_path, "sharp.mp4")
        self.assertTrue(objects[0]["temporal_consensus"])
        self.assertGreater(objects[0]["snapshot_sharpness_score"], 0.5)
        self.assertLess(objects[0]["snapshot_sharpness_score"], 1.0)
        self.assertGreater(objects[0]["snapshot_edge_detail_score"], 0.5)
        self.assertGreater(objects[0]["snapshot_quality_score"], 0.5)

    def test_representative_prefers_fully_framed_active_subject_over_stationary_context(self) -> None:
        rows, columns = np.indices((100, 100))
        checker = (((rows // 4) + (columns // 4)) % 2 * 255).astype(np.uint8)
        frame = np.repeat(checker[..., None], 3, axis=2)
        stationary_car = detected("car", 0.9, (40, 55, 80, 80))
        clipped_person = detected("person", 0.88, (0, 10, 22, 95))
        centered_person = detected("person", 0.84, (25, 10, 55, 95))
        samples = [
            _RecordedDetectionSample(-0.5, frame, [dict(stationary_car)], "before.mp4"),
            _RecordedDetectionSample(0.5, frame, [dict(stationary_car), clipped_person], "clipped.mp4"),
            _RecordedDetectionSample(1.0, frame, [dict(stationary_car), centered_person], "centered.mp4"),
        ]

        selected, objects = _temporal_consensus(samples, minimum_confirmations=2)

        self.assertEqual(selected.recording_path, "centered.mp4")
        selected_person = next(item for item in objects if item["label"] == "person")
        self.assertTrue(selected_person["snapshot_primary_subject"])
        self.assertGreaterEqual(
            selected_person["snapshot_edge_clearance_ratio"],
            0.01,
        )
        self.assertFalse(_representative_needs_refinement(objects))

    def test_representative_prefers_primary_subject_over_more_stationary_context(self) -> None:
        frame = np.full((40, 60, 3), 127, dtype=np.uint8)
        car = detected("car", 0.94, (2, 10, 22, 30))
        bus = detected("bus", 0.92, (35, 8, 57, 32))
        first_person = {
            **detected("person", 0.86, (18, 5, 42, 38)),
            "detection_frame_width": 60,
            "detection_frame_height": 40,
        }
        best_person = {**first_person, "confidence": 0.9}
        samples = [
            _RecordedDetectionSample(-0.5, frame, [dict(car), dict(bus)], "before-1.mp4"),
            _RecordedDetectionSample(0.0, frame, [dict(car), dict(bus)], "before-2.mp4"),
            _RecordedDetectionSample(0.5, frame, [first_person], "person-1.mp4"),
            _RecordedDetectionSample(1.0, frame, [best_person], "person-2.mp4"),
        ]

        selected, objects = _temporal_consensus(samples, minimum_confirmations=2)

        self.assertEqual(selected.recording_path, "person-2.mp4")
        retained_person = next(item for item in objects if item["label"] == "person")
        self.assertTrue(retained_person["temporal_consensus"])
        self.assertTrue(retained_person["incident_eligible"])
        self.assertTrue(retained_person["snapshot_primary_subject"])
        self.assertNotIn("snapshot_visible", retained_person)
        self.assertEqual(retained_person["temporal_sample_offset_seconds"], 1.0)
        self.assertEqual(retained_person["detection_frame_width"], 60)
        self.assertEqual(retained_person["detection_frame_height"], 40)

    def test_consensus_preserves_each_primary_track_when_none_contains_all(self) -> None:
        frame = np.full((40, 60, 3), 127, dtype=np.uint8)
        person = {
            **detected("person", 0.9, (18, 5, 42, 38)),
            "detection_frame_width": 60,
            "detection_frame_height": 40,
        }
        bicycle = {
            **detected("bicycle", 0.88, (5, 15, 28, 35)),
            "detection_frame_width": 60,
            "detection_frame_height": 40,
        }
        samples = [
            _RecordedDetectionSample(-1.0, frame, [], "before-1.mp4"),
            _RecordedDetectionSample(-0.5, frame, [], "before-2.mp4"),
            _RecordedDetectionSample(0.0, frame, [dict(person)], "person-1.mp4"),
            _RecordedDetectionSample(0.5, frame, [dict(person)], "person-2.mp4"),
            _RecordedDetectionSample(1.0, frame, [dict(bicycle)], "bicycle-1.mp4"),
            _RecordedDetectionSample(1.5, frame, [dict(bicycle)], "bicycle-2.mp4"),
        ]

        selected, objects = _temporal_consensus(samples, minimum_confirmations=2)

        self.assertEqual(selected.recording_path, "person-1.mp4")
        self.assertEqual({item["label"] for item in objects}, {"person", "bicycle"})
        retained_bicycle = next(item for item in objects if item["label"] == "bicycle")
        self.assertTrue(retained_bicycle["temporal_consensus"])
        self.assertTrue(retained_bicycle["snapshot_primary_subject"])
        self.assertFalse(retained_bicycle["snapshot_visible"])
        self.assertEqual(retained_bicycle["temporal_sample_offset_seconds"], 1.0)
        self.assertTrue(_representative_needs_refinement(objects))

    def test_selected_frame_depth_skips_off_frame_consensus_evidence(self) -> None:
        estimate_depth = Mock(side_effect=lambda _frame, objects, **_kwargs: (
            [{**item, "depth_stats": {"median_m": 4.0}} for item in objects],
            {},
        ))
        detector = SimpleNamespace(
            config=detector_config(
                confidence_threshold=0.5,
                depth=SimpleNamespace(enabled=True),
            ),
            estimate_depth_for_objects=estimate_depth,
        )
        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            detector,
            SimpleNamespace(ffmpeg_path="ffmpeg", hardware_acceleration="off"),
            lambda: None,
        )
        visible = detected("car", 0.9, (2, 2, 12, 12))
        off_frame = {
            **detected("person", 0.9, (20, 5, 40, 35)),
            "snapshot_visible": False,
        }

        enriched = backend._enrich_depth(
            np.zeros((40, 60, 3), dtype=np.uint8),
            [visible, off_frame],
            0.0,
        )

        depth_objects = estimate_depth.call_args.args[1]
        self.assertEqual([item["label"] for item in depth_objects], ["car"])
        self.assertEqual(enriched[0]["depth_stats"], {"median_m": 4.0})
        self.assertNotIn("depth_stats", enriched[1])
        self.assertFalse(enriched[1]["snapshot_visible"])

    def test_representative_prefers_close_fully_framed_subject_over_tiny_centered_subject(self) -> None:
        """Gate-like approach should favor useful detail after framing is safe."""
        rows, columns = np.indices((200, 300))
        checker = (((rows // 4) + (columns // 4)) % 2 * 220).astype(np.uint8)
        frame = np.repeat(checker[..., None], 3, axis=2)
        distant = detected("car", 0.88, (140, 95, 150, 100))
        approaching = detected("car", 0.93, (165, 75, 260, 145))
        samples = [
            _RecordedDetectionSample(-1.0, frame, [distant], "distant.mp4"),
            _RecordedDetectionSample(4.0, frame, [approaching], "approaching.mp4"),
        ]

        selected, objects = _temporal_consensus(samples, minimum_confirmations=2)

        self.assertEqual(selected.recording_path, "approaching.mp4")
        self.assertEqual(objects[0]["temporal_sample_offset_seconds"], 4.0)
        self.assertGreater(objects[0]["snapshot_subject_area_ratio"], 0.05)

    def test_clipped_new_subject_requests_one_bounded_refinement_stage(self) -> None:
        frame = np.full((100, 100, 3), 127, dtype=np.uint8)
        person = detected("person", 0.88, (0, 10, 22, 95))
        samples = [
            _RecordedDetectionSample(-0.5, frame, [], "before.mp4"),
            _RecordedDetectionSample(0.5, frame, [dict(person)], "first.mp4"),
            _RecordedDetectionSample(1.0, frame, [dict(person)], "second.mp4"),
        ]

        _selected, objects = _temporal_consensus(samples, minimum_confirmations=2)

        self.assertTrue(objects[0]["snapshot_primary_subject"])
        self.assertTrue(_representative_needs_refinement(objects))

    def test_quality_score_preserves_separation_between_detailed_frames(self) -> None:
        rows, columns = np.indices((256, 256))
        checker = ((rows // 4) + (columns // 4)) % 2
        sharp = np.repeat((checker * 255).astype(np.uint8)[..., None], 3, axis=2)
        lightly_blurred = cv2.GaussianBlur(sharp, (5, 5), 0)

        sharp_quality = _image_quality(sharp)
        blurred_quality = _image_quality(lightly_blurred)

        self.assertLess(sharp_quality.sharpness, 1.0)
        self.assertGreater(sharp_quality.sharpness, blurred_quality.sharpness)
        self.assertGreater(sharp_quality.edge_detail, blurred_quality.edge_detail)

    def test_recorded_frame_transport_is_lossless_bmp_instead_of_mjpeg(self) -> None:
        expected = np.arange(24 * 32 * 3, dtype=np.uint8).reshape((24, 32, 3))
        success, encoded = cv2.imencode(".bmp", expected)
        self.assertTrue(success)
        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            SimpleNamespace(config=detector_config()),
            SimpleNamespace(ffmpeg_path="ffmpeg", hardware_acceleration="off"),
            lambda: None,
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            recording = Path(tmpdir) / "sample.mp4"
            recording.touch()
            completed = SimpleNamespace(
                returncode=0,
                stdout=BytesIO(encoded.tobytes()),
                stderr=BytesIO(b""),
                wait=lambda timeout=None: 0,
            )
            with patch(
                "survng.app.recorded_decoder.subprocess.Popen",
                return_value=completed,
            ) as run:
                actual = backend._read_recorded_frame(recording, 1.25)

        self.assertTrue(np.array_equal(actual, expected))
        command = run.call_args.args[0]
        self.assertIn("bmp", command)
        self.assertIn("bgr24", command)
        self.assertNotIn("mjpeg", command)
        self.assertLess(command.index("-copyts"), command.index("-i"))
        self.assertLess(command.index("-start_at_zero"), command.index("-i"))

    def test_recorded_frame_batch_uses_one_process_and_splits_lossless_frames(self) -> None:
        first = np.full((12, 16, 3), 17, dtype=np.uint8)
        second = np.full((12, 16, 3), 39, dtype=np.uint8)
        ok_first, encoded_first = cv2.imencode(".bmp", first)
        ok_second, encoded_second = cv2.imencode(".bmp", second)
        self.assertTrue(ok_first and ok_second)
        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            SimpleNamespace(config=detector_config()),
            SimpleNamespace(ffmpeg_path="ffmpeg", hardware_acceleration="off"),
            lambda: None,
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            recording = Path(tmpdir) / "sample.mp4"
            recording.touch()
            class Process:
                def __init__(self) -> None:
                    self.returncode = None
                    self.stdout = BytesIO(
                        encoded_first.tobytes() + encoded_second.tobytes()
                    )
                    self.stderr = BytesIO(
                        b"[showinfo@event_sample] n: 0 pts: 45000 pts_time:0.5\n"
                        b"[showinfo@event_sample] n: 1 pts: 94500 pts_time:1.05\n"
                    )

                def wait(self, timeout=None):
                    self.returncode = 0
                    return 0

                def kill(self):
                    self.returncode = -9

            with patch(
                "survng.app.recorded_decoder.subprocess.Popen",
                return_value=Process(),
            ) as popen:
                frames, process_count = backend._read_recorded_frames(
                    recording, [0.5, 1.0]
                )

        self.assertEqual(popen.call_count, 1)
        self.assertEqual(process_count, 1)
        self.assertTrue(np.array_equal(frames[0.5].frame, first))
        self.assertTrue(np.array_equal(frames[1.0].frame, second))
        self.assertEqual(frames[0.5].actual_offset, 0.5)
        self.assertEqual(frames[1.0].actual_offset, 1.05)
        self.assertTrue(frames[1.0].exact_timestamp)
        command = popen.call_args.args[0]
        self.assertIn("-fps_mode", command)
        self.assertIn("select=", " ".join(command))
        self.assertIn("showinfo@event_sample", " ".join(command))
        self.assertNotIn("-ss", command)

    def test_recorded_frame_batch_seeks_and_downloads_only_selected_surfaces(self) -> None:
        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            SimpleNamespace(config=detector_config()),
            SimpleNamespace(ffmpeg_path="ffmpeg", hardware_acceleration="vaapi"),
            lambda: None,
        )
        _ok, encoded = cv2.imencode(".bmp", np.full((12, 16, 3), 9, dtype=np.uint8))
        with tempfile.TemporaryDirectory() as tmpdir:
            recording = Path(tmpdir) / "sample.mp4"
            recording.touch()

            class Process:
                def __init__(self) -> None:
                    self.returncode = None
                    self.stdout = BytesIO(encoded.tobytes() * 2)
                    self.stderr = BytesIO(
                        b"[showinfo@event_sample] n: 0 pts: 630000 pts_time:7\n"
                        b"[showinfo@event_sample] n: 1 pts: 679500 pts_time:7.55\n"
                    )

                def wait(self, timeout=None):
                    self.returncode = 0
                    return 0

                def kill(self):
                    self.returncode = -9

            with patch(
                "survng.app.recorded_decoder.subprocess.Popen",
                return_value=Process(),
            ) as popen:
                frames, _count = backend._read_recorded_frames(recording, [7.0, 7.5])

        command = popen.call_args.args[0]
        self.assertEqual(command[command.index("-ss") + 1], "6")
        self.assertLess(command.index("-hwaccel"), command.index("-ss"))
        self.assertLess(command.index("-ss"), command.index("-i"))
        self.assertLess(command.index("-copyts"), command.index("-i"))
        self.assertLess(command.index("-start_at_zero"), command.index("-i"))
        video_filter = command[command.index("-vf") + 1]
        self.assertIn("gte(t\\,7.000)", video_filter)
        self.assertIn("gte(t\\,7.500)", video_filter)
        self.assertLess(video_filter.index("select="), video_filter.index("hwdownload"))
        self.assertLess(video_filter.index("hwdownload"), video_filter.index("showinfo@event_sample"))
        self.assertEqual(frames[7.0].actual_offset, 7.0)
        self.assertEqual(frames[7.5].actual_offset, 7.55)

        backend.recorder.hardware_acceleration = "qsv"
        with tempfile.TemporaryDirectory() as tmpdir:
            recording = Path(tmpdir) / "sample.mp4"
            recording.touch()
            with patch(
                "survng.app.recorded_decoder.subprocess.Popen",
                side_effect=OSError("not run"),
            ) as popen:
                backend._read_recorded_frames(recording, [7.0, 7.5])
        qsv_command = popen.call_args_list[0].args[0]
        self.assertIn("qsv", qsv_command)
        self.assertEqual(qsv_command[qsv_command.index("-ss") + 1], "6")
        self.assertIn("-copyts", qsv_command)
        self.assertIn("-start_at_zero", qsv_command)
        cpu_command = popen.call_args_list[1].args[0]
        self.assertNotIn("-hwaccel", cpu_command)
        self.assertEqual(cpu_command[cpu_command.index("-vf") + 1], video_filter.replace("hwdownload,format=nv12,", ""))
        self.assertIn("-copyts", cpu_command)
        self.assertIn("-start_at_zero", cpu_command)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required for seek equivalence")
    def test_recorded_frame_batch_seek_matches_decoding_from_segment_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "short-gop.mp4"
            subprocess.run([
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc2=size=96x64:rate=20",
                "-t", "10", "-c:v", "libx264", "-g", "23", "-bf", "2",
                "-pix_fmt", "yuv420p", str(path),
            ], check=True, capture_output=True, timeout=30)
            backend = RecordedMotionObjectDetector(
                CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
                SimpleNamespace(config=detector_config()),
                SimpleNamespace(ffmpeg_path="ffmpeg", hardware_acceleration="off"),
                lambda: None,
            )
            requests = ([0.3, 0.8], [2.0, 2.05, 2.5], [4.25, 4.3], [7.0, 7.5, 8.0], [9.1, 9.95])
            seeked = [backend._read_recorded_frames(path, offsets)[0] for offsets in requests]
            with patch(
                "survng.app.motion_pipeline.object_detection.RECORDED_BATCH_SEEK_MARGIN_SECONDS",
                1e9,
            ):
                unseeked = [backend._read_recorded_frames(path, offsets)[0] for offsets in requests]

        for offsets, with_seek, without_seek in zip(requests, seeked, unseeked):
            self.assertEqual(set(with_seek), set(offsets))
            self.assertEqual(set(with_seek), set(without_seek))
            for offset in offsets:
                self.assertEqual(with_seek[offset].actual_offset, without_seek[offset].actual_offset)
                self.assertTrue(np.array_equal(with_seek[offset].frame, without_seek[offset].frame))

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required for timestamp normalization")
    def test_recorded_reads_normalize_container_start_offsets(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            source = Path(tmpdir) / "source.mp4"
            subprocess.run([
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc2=size=96x64:rate=30000/1001",
                "-t", "10", "-c:v", "libx264", "-g", "23", "-bf", "2",
                "-pix_fmt", "yuv420p", str(source),
            ], check=True, capture_output=True, timeout=30)
            backend = RecordedMotionObjectDetector(
                CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
                SimpleNamespace(config=detector_config()),
                SimpleNamespace(ffmpeg_path="ffmpeg", hardware_acceleration="off"),
                lambda: None,
            )
            offsets = [2.0, 7.0]
            reference, _count = backend._read_recorded_frames(source, offsets)
            self.assertEqual(set(reference), set(offsets))
            single_reference = backend._read_recorded_frame(source, 2.0)
            self.assertIsNotNone(single_reference)
            for start_offset in (0.125, 2.0):
                with self.subTest(start_offset=start_offset):
                    recording = Path(tmpdir) / f"offset-{start_offset}.mp4"
                    subprocess.run([
                        "ffmpeg", "-hide_banner", "-loglevel", "error",
                        "-i", str(source), "-c", "copy",
                        "-output_ts_offset", str(start_offset), str(recording),
                    ], check=True, capture_output=True, timeout=30)
                    frames, _count = backend._read_recorded_frames(recording, offsets)
                    self.assertEqual(set(frames), set(offsets))
                    for offset in offsets:
                        self.assertEqual(frames[offset].actual_offset, reference[offset].actual_offset)
                        self.assertTrue(np.array_equal(frames[offset].frame, reference[offset].frame))
                    single = backend._read_recorded_frame(recording, 2.0)
                    self.assertTrue(np.array_equal(single, single_reference))

    @unittest.skipUnless(
        shutil.which("ffmpeg") and render_device_available() and "qsv" in ffmpeg_hwaccels("ffmpeg"),
        "QSV decode is required for seek content regression",
    )
    def test_qsv_seeked_reads_return_the_image_at_the_reported_offset(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "bframes.mp4"
            subprocess.run([
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=30000/1001",
                "-t", "10", "-c:v", "libx264", "-g", "23", "-bf", "2",
                "-pix_fmt", "yuv420p", str(path),
            ], check=True, capture_output=True, timeout=30)
            decoded = subprocess.run(
                ["ffmpeg", "-v", "info", "-i", str(path), "-vf", "showinfo",
                 "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"],
                check=True, capture_output=True, timeout=30,
            )
            times = [float(value) for value in re.findall(rb"pts_time:([0-9.]+)", decoded.stderr)]
            reference = np.frombuffer(decoded.stdout, dtype=np.uint8).reshape(-1, 240, 320, 3)

            def content_time(image):
                distances = [np.abs(frame.astype(int) - image.astype(int)).mean() for frame in reference]
                return times[int(np.argmin(distances))]

            for start_offset in (0.0, 0.125, 2.0):
                with self.subTest(start_offset=start_offset):
                    recording = Path(tmpdir) / f"offset-{start_offset}.mp4"
                    subprocess.run([
                        "ffmpeg", "-hide_banner", "-loglevel", "error",
                        "-i", str(path), "-c", "copy",
                        "-output_ts_offset", str(start_offset), str(recording),
                    ], check=True, capture_output=True, timeout=30)
                    backend = RecordedMotionObjectDetector(
                        CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
                        SimpleNamespace(config=detector_config()),
                        SimpleNamespace(ffmpeg_path="ffmpeg", hardware_acceleration="qsv"),
                        lambda: None,
                    )
                    real_popen = subprocess.Popen
                    with patch(
                        "survng.app.recorded_decoder.subprocess.Popen",
                        side_effect=real_popen,
                    ) as popen:
                        frames, _count = backend._read_recorded_frames(recording, [2.0, 7.0])
                    if popen.call_count != 1:
                        self.skipTest("QSV decode fell back to software")
                    self.assertEqual(set(frames), {2.0, 7.0})
                    command = popen.call_args.args[0]
                    self.assertIn("qsv", command)
                    self.assertEqual(command[command.index("-ss") + 1], "1")
                    for offset, item in frames.items():
                        self.assertEqual(content_time(item.frame), item.actual_offset)
                    single = backend._read_recorded_frame(recording, 2.0)
                    self.assertEqual(content_time(single), frames[2.0].actual_offset)

    @staticmethod
    def _textured_sample(
        offset: float,
        objects: list[dict],
        *,
        blur: int = 0,
        seed: int = 0,
    ) -> _RecordedDetectionSample:
        frame = np.random.default_rng(seed).integers(40, 216, (216, 384, 3), dtype=np.uint8)
        if blur:
            frame = cv2.GaussianBlur(frame, (blur, blur), 0)
        return _RecordedDetectionSample(
            offset=offset,
            frame=frame,
            objects=objects,
            recording_path=f"sample-{offset}.mp4",
        )

    def test_unconfirmed_zone_subject_outranks_sharper_empty_frames_for_cover(self) -> None:
        # A subject that enters late is sampled only twice. With three required
        # confirmations it stays unconfirmed, but scene establishment can still
        # accept it, so the cover must not fall back to an empty frame.
        empty = [
            self._textured_sample(offset, [], seed=index)
            for index, offset in enumerate((-1.0, -0.5, 0.0, 0.5, 1.0, 3.5, 4.0, 4.5))
        ]
        subject = [
            self._textured_sample(8.0, [detected("car", 0.98, (113, 80, 241, 182))], blur=9, seed=20),
            self._textured_sample(8.5, [detected("car", 0.98, (148, 68, 253, 148))], blur=9, seed=21),
        ]

        selected, objects = _temporal_consensus([*empty, *subject], minimum_confirmations=3)

        self.assertIn(selected, subject)
        # Presentation only: the subject is still not confirmed for admission.
        cars = [item for item in objects if item.get("label") == "car"]
        self.assertEqual(len(cars), 1)
        self.assertFalse(cars[0]["temporal_consensus"])
        self.assertFalse(cars[0]["incident_eligible"])
        self.assertTrue(cars[0]["snapshot_primary_subject"])

    def test_unconfirmed_cover_prefers_best_supported_zone_subject(self) -> None:
        outside = {**detected("bicycle", 0.99, (10, 10, 200, 200)), "incident_eligible": False}
        stray = detected("person", 0.95, (20, 20, 220, 210))
        samples = [
            self._textured_sample(0.0, [outside], seed=1),
            self._textured_sample(2.0, [stray], seed=2),
            self._textured_sample(8.0, [detected("car", 0.9, (260, 60, 330, 120))], blur=9, seed=3),
            self._textured_sample(8.5, [detected("car", 0.9, (270, 60, 340, 120))], blur=9, seed=4),
        ]

        selected, _objects = _temporal_consensus(samples, minimum_confirmations=3)

        # Larger boxes lose: one is outside the incident zone, the other was
        # seen once while the small car has two admitted observations.
        self.assertIn(selected.offset, (8.0, 8.5))

    def test_cover_without_zone_admitted_candidates_still_uses_frame_quality(self) -> None:
        outside = {**detected("car", 0.99, (10, 10, 200, 200)), "incident_eligible": False}
        samples = [
            self._textured_sample(0.0, [outside], blur=9, seed=1),
            self._textured_sample(0.5, [], seed=2),
        ]

        selected, _objects = _temporal_consensus(samples, minimum_confirmations=2)

        self.assertEqual(selected.offset, 0.5)

    def test_cover_weighs_subject_sharpness_against_size(self) -> None:
        large = (60, 40, 260, 180)
        smaller = (150, 60, 310, 172)

        def consensus(large_blur: int):
            samples = [
                self._textured_sample(0.0, [detected("car", 0.9, large)], blur=large_blur, seed=1),
                self._textured_sample(0.5, [detected("car", 0.9, smaller)], seed=2),
            ]
            return _temporal_consensus(samples, minimum_confirmations=2)[0]

        # Equally sharp views still order by subject size.
        self.assertEqual(consensus(0).offset, 0.0)
        # A heavily blurred larger view loses to the clear, slightly smaller one.
        self.assertEqual(consensus(15).offset, 0.5)

    def test_nonselected_recorded_frames_are_released(self) -> None:
        samples = [
            sample(-0.5, [detected("car", 0.8, (2, 2, 12, 12))]),
            sample(0.0, [detected("car", 0.85, (2, 2, 12, 12))]),
            sample(0.5, [detected("car", 0.82, (2, 2, 12, 12))]),
        ]
        selected = samples[1]

        RecordedMotionObjectDetector._release_nonselected_frames(samples, selected)

        self.assertIsNotNone(selected.frame)
        self.assertIsNone(samples[0].frame)
        self.assertIsNone(samples[2].frame)

    def test_per_class_alert_confidence_does_not_change_scene_acquisition_floor(self) -> None:
        class Detector:
            config = detector_config(
                confidence_threshold=0.45,
                event_class_confidence_thresholds={"car": 0.7, "person": 0.3},
                require_incident_zone=False,
            )

            def __init__(self) -> None:
                self.requested_threshold = None

            def detect(self, _frame, confidence_threshold=None):
                self.requested_threshold = confidence_threshold
                return [
                    detected("car", 0.69, (2, 2, 12, 12)),
                    detected("person", 0.35, (14, 2, 24, 12)),
                ]

        detector = Detector()
        backend = RecordedMotionObjectDetector(
            CameraConfig(
                id="gate",
                name="Gate",
                stream_url="rtsp://example.invalid/main",
            ),
            detector,
            SimpleNamespace(),
            lambda: None,
        )

        objects = backend._detect_objects(np.zeros((20, 30, 3), dtype=np.uint8))

        self.assertEqual(detector.requested_threshold, 0.25)
        self.assertFalse(objects[0]["incident_eligible"])
        self.assertEqual(objects[0]["confidence_threshold"], 0.7)
        self.assertEqual(objects[0]["detection_frame_width"], 30)
        self.assertEqual(objects[0]["detection_frame_height"], 20)
        self.assertTrue(objects[1]["incident_eligible"])
        self.assertEqual(objects[1]["confidence_threshold"], 0.3)

    def test_non_finite_confidence_cannot_win_temporal_selection(self) -> None:
        samples = [
            sample(-0.5, [detected("ghost", float("nan"), (10, 10, 30, 30))]),
            sample(0.0, [detected("car", 0.8, (100, 100, 150, 150))]),
        ]

        selected, objects = _temporal_consensus(samples, minimum_confirmations=1)

        self.assertEqual(selected.offset, 0.0)
        self.assertEqual(objects[0]["label"], "car")
        self.assertEqual(objects[0]["confidence"], 0.8)

    def test_single_high_confidence_outlier_is_not_incident_eligible(self) -> None:
        samples = [
            sample(-1.0, []),
            sample(-0.5, [detected("robot_lawnmower", 0.83, (100, 100, 140, 140))]),
            sample(0.0, []),
            sample(0.5, []),
            sample(1.0, []),
        ]

        selected, objects = _temporal_consensus(samples, minimum_confirmations=2)

        self.assertEqual(selected.offset, -0.5)
        self.assertEqual(len(objects), 1)
        self.assertFalse(objects[0]["incident_eligible"])
        self.assertFalse(objects[0]["temporal_consensus"])
        self.assertEqual(objects[0]["temporal_observations"], 1)
        self.assertEqual(objects[0]["temporal_required_observations"], 2)

    def test_repeatable_label_uses_median_instead_of_peak_confidence(self) -> None:
        samples = [
            sample(-0.5, [detected("car", 0.75, (100, 100, 150, 150))]),
            sample(0.0, [detected("car", 0.99, (104, 101, 154, 151))]),
            sample(0.5, [detected("car", 0.80, (108, 102, 158, 152))]),
        ]

        _selected, objects = _temporal_consensus(samples, minimum_confirmations=2)

        self.assertEqual(len(objects), 1)
        self.assertTrue(objects[0]["incident_eligible"])
        self.assertEqual(objects[0]["confidence"], 0.8)
        self.assertEqual(objects[0]["temporal_peak_confidence"], 0.99)
        self.assertEqual(objects[0]["temporal_observations"], 3)
        self.assertEqual(objects[0]["temporal_sample_offset_seconds"], 0.0)
        self.assertGreater(objects[0]["temporal_center_displacement_ratio"], 0)
        self.assertGreaterEqual(
            objects[0]["temporal_center_path_ratio"],
            objects[0]["temporal_center_displacement_ratio"],
        )

    def test_temporal_consensus_marks_object_that_appears_after_empty_sample(self) -> None:
        samples = [
            sample(-0.5, []),
            sample(0.0, [detected("car", 0.82, (100, 100, 160, 160))]),
            sample(0.5, [detected("car", 0.84, (101, 100, 161, 160))]),
        ]

        _selected, objects = _temporal_consensus(samples, minimum_confirmations=2)

        self.assertTrue(objects[0]["temporal_newly_appeared"])
        self.assertEqual(objects[0]["temporal_first_observation_offset_seconds"], 0.0)
        self.assertEqual(objects[0]["temporal_last_observation_offset_seconds"], 0.5)

    def test_temporal_consensus_requires_clean_pretrigger_samples_for_appearance(self) -> None:
        car = detected("car", 0.9, (4, 4, 20, 18))
        samples = [
            sample(-0.8, []),
            sample(-0.4, []),
            sample(0.0, [dict(car)]),
            sample(1.0, [dict(car)]),
        ]

        _selected, objects = _temporal_consensus(samples, minimum_confirmations=2)

        self.assertEqual(objects[0]["temporal_pretrigger_samples"], 2)
        self.assertEqual(objects[0]["temporal_pretrigger_observations"], 0)
        self.assertEqual(objects[0]["temporal_posttrigger_observations"], 2)
        self.assertTrue(objects[0]["temporal_robust_new_appearance"])

    def test_temporal_consensus_rejects_association_flicker_as_new_appearance(self) -> None:
        car = detected("car", 0.9, (4, 4, 20, 18))
        samples = [
            sample(-0.8, [dict(car)]),
            sample(-0.4, []),
            sample(0.0, [dict(car)]),
            sample(1.0, [dict(car)]),
        ]

        _selected, objects = _temporal_consensus(samples, minimum_confirmations=2)

        self.assertTrue(objects[0]["temporal_same_label_seen_pretrigger"])
        self.assertFalse(objects[0]["temporal_robust_new_appearance"])

    def test_spatial_track_votes_prevent_high_confidence_label_outliers(self) -> None:
        samples = [
            sample(-1.0, [detected("robot_lawnmower", 0.93, (100, 100, 150, 150))]),
            sample(-0.5, [detected("car", 0.76, (102, 100, 152, 150))]),
            sample(0.0, [detected("robot_lawnmower", 0.91, (104, 100, 154, 150))]),
            sample(0.5, [detected("car", 0.78, (106, 100, 156, 150))]),
            sample(1.0, [detected("car", 0.80, (108, 100, 158, 150))]),
        ]

        _selected, objects = _temporal_consensus(samples, minimum_confirmations=2)

        self.assertEqual(len(objects), 1)
        self.assertEqual(objects[0]["label"], "car")
        self.assertEqual(objects[0]["confidence"], 0.78)
        self.assertEqual(objects[0]["temporal_label_votes"], {
            "robot_lawnmower": 2,
            "car": 3,
        })
        self.assertEqual(objects[0]["temporal_track_observations"], 5)

    def test_distant_one_frame_objects_do_not_form_false_consensus(self) -> None:
        samples = [
            sample(-0.5, [detected("person", 0.90, (10, 10, 30, 50))]),
            sample(0.5, [detected("person", 0.88, (500, 400, 520, 440))]),
        ]

        _selected, objects = _temporal_consensus(samples, minimum_confirmations=2)

        self.assertEqual(len(objects), 1)
        self.assertFalse(objects[0]["incident_eligible"])
        self.assertEqual(objects[0]["temporal_observations"], 1)

    def test_damaged_picture_cannot_confirm_or_supply_the_zone_for_a_clean_track(self):
        for damage, outside, expected in [
            ({0}, set(), 2), ({1, 2}, set(), 1), ({0}, {1, 2}, 2),
        ]:
            with self.subTest(damage=damage, outside=outside):
                samples = []
                for index in range(3):
                    item = detected("parcel_robot", .99 if index == 0 else .84, (4, 4, 20, 18))
                    item.update(incident_eligible=index not in outside, spatial_zone_eligible=index not in outside)
                    shot = sample(index * .5, [item])
                    shot.exact_timestamp = True
                    shot.decoder_damage = index in damage
                    samples.append(shot)
                selected, [obj] = _temporal_consensus(samples, minimum_confirmations=2)
                self.assertEqual(obj["temporal_confirming_observations"], expected)
                self.assertEqual(obj["temporal_incident_observations"], len(set(range(3)) - damage - outside))
                self.assertEqual(obj["incident_eligible"], expected >= 2 and not outside)
                if obj["incident_eligible"]:
                    self.assertFalse(selected.decoder_damage)
                    self.assertEqual(obj["temporal_first_confirmed_offset_seconds"], .5)

    def test_repeat_source_or_late_damage_cannot_supply_an_extra_vote(self):
        cache = recorded_evidence._RecordedEvidenceCache(2, None)
        rows = [sample(t, [detected("parcel_robot", .85, (4, 4, 20, 18))]) for t in (0, 0, .5)]
        for shot in rows:
            shot.exact_timestamp = True
        self.assertFalse(cache.analyze(rows[:2]).normal)
        self.assertTrue(cache.analyze(rows).normal)
        # A repeat decode can upgrade a retained sample's damage flag.
        rows[-1].decoder_damage = True
        self.assertFalse(cache.analyze(rows).normal)

    def test_votes_from_different_model_versions_cannot_confirm_a_single_subject(self):
        samples = [
            sample(t, [dict(detected("parcel_robot", .85, (4, 4, 20, 18)), model_version=version)])
            for t, version in [(0.0, "one"), (.5, "two")]
        ]
        _, objects = _temporal_consensus(samples, minimum_confirmations=2)
        self.assertFalse(any(item["incident_eligible"] for item in objects))

    def test_zone_admission_in_one_frame_carries_across_the_same_confirmed_track(self) -> None:
        admitted = detected("car", 0.82, (100, 100, 180, 180))
        admitted["zones"] = ["Driveway"]
        corroborating = detected("car", 0.88, (120, 100, 200, 180))
        corroborating["incident_eligible"] = False
        corroborating["zones"] = []
        samples = [
            sample(0.0, [admitted]),
            sample(0.5, [corroborating]),
        ]

        selected, objects = _temporal_consensus(samples, minimum_confirmations=2)

        self.assertEqual(selected.offset, 0.0)
        self.assertTrue(objects[0]["incident_eligible"])
        self.assertTrue(objects[0]["temporal_consensus"])
        self.assertEqual(objects[0]["temporal_observations"], 2)
        self.assertEqual(objects[0]["temporal_incident_observations"], 1)
        self.assertEqual(objects[0]["temporal_confirming_observations"], 2)
        self.assertEqual(objects[0]["zones"], ["Driveway"])

    def test_track_never_admitted_by_incident_policy_remains_ineligible(self) -> None:
        first = detected("car", 0.91, (100, 100, 180, 180))
        second = detected("car", 0.93, (120, 100, 200, 180))
        first["incident_eligible"] = False
        second["incident_eligible"] = False

        _selected, objects = _temporal_consensus(
            [sample(0.0, [first]), sample(0.5, [second])],
            minimum_confirmations=2,
        )

        self.assertFalse(objects[0]["incident_eligible"])
        self.assertFalse(objects[0]["temporal_consensus"])
        self.assertEqual(objects[0]["temporal_observations"], 2)
        self.assertEqual(objects[0]["temporal_incident_observations"], 0)

    def test_class_override_can_require_stronger_confirmation(self) -> None:
        samples = [
            sample(-0.5, [detected("robot_lawnmower", 0.84, (100, 100, 140, 140))]),
            sample(0.0, [detected("robot_lawnmower", 0.82, (102, 100, 142, 140))]),
            sample(0.5, []),
        ]

        _selected, objects = _temporal_consensus(
            samples,
            minimum_confirmations=2,
            class_confirmations={"robot_lawnmower": 3},
        )

        self.assertFalse(objects[0]["incident_eligible"])
        self.assertEqual(objects[0]["temporal_observations"], 2)
        self.assertEqual(objects[0]["temporal_required_observations"], 3)

    def _index_lag_backend(self, event_epoch: float, *, indexed_after_refresh: bool):
        """A recorder whose just-closed segment appears only once discovery has run."""
        import threading as _threading

        class Recorder:
            ffmpeg_path = "ffmpeg"
            hardware_acceleration = "none"

            def __init__(self) -> None:
                self.ticket = 0
                self.completed = 0
                self.indexed = False
                self.requests: list[float] = []
                self.rereads = 0
                self.waits: list[float] = []
                self.done = _threading.Condition()

            def _discover(self, taken: int) -> None:
                with self.done:
                    self.indexed = indexed_after_refresh
                    self.completed = max(self.completed, taken)
                    self.done.notify_all()

            def recording_at(self, _camera_id: str, epoch: float, request_refresh: bool = True):
                if not request_refresh:
                    self.rereads += 1
                if self.indexed:
                    # Discovery exposes one closed cut with a fixed time base.
                    return {"path": "segment.mp4", "start_epoch": event_epoch - 1, "end_epoch": event_epoch + 9}
                if not request_refresh:
                    return None
                # Keep discovery pending for the whole pass. If a timer
                # fires between offsets, a later lookup can find the clip
                # and correctly skip the very wait this test exercises.
                with self.done:
                    self.ticket += 1
                self.requests.append(time.monotonic())
                return None

            def recording_edge_refresh_ticket(self, _camera_id: str) -> int:
                with self.done:
                    return self.ticket

            def wait_for_recording_edge_refresh(self, _camera_id, ticket, timeout):
                self.waits.append(timeout)
                assert ticket == self.ticket
                _threading.Timer(0.05, self._discover, args=(ticket,)).start()
                with self.done:
                    return self.done.wait_for(lambda: self.completed >= ticket, timeout)

        class Detector:
            config = detector_config(
                confidence_threshold=0.5,
                require_incident_zone=False,
                event_confirmation_frames=1,
                event_class_confirmation_frames={},
            )

            def detect(self, _frame, confidence_threshold=None):
                return [detected("car", 0.8, (2, 2, 12, 12))]

        recorder = Recorder()
        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            Detector(),
            recorder,
            lambda: None,
        )
        return backend, recorder

    @staticmethod
    def _request_bursts(requests: list[float]) -> int:
        """Lookups of one pass arrive together; count the passes that requested."""
        bursts = 0
        previous = float("-inf")
        for at in requests:
            if at - previous > 0.1:
                bursts += 1
            previous = at
        return bursts

    def test_index_miss_waits_for_the_requested_discovery_not_a_full_retry_interval(self) -> None:
        event_epoch = 1_800_000_000.0
        backend, recorder = self._index_lag_backend(event_epoch, indexed_after_refresh=True)
        with (
            patch("survng.app.motion_pipeline.object_detection.RECORDED_EVENT_SETTLE_SECONDS", 0.0),
            patch("survng.app.motion_pipeline.object_detection.RECORDED_EVENT_RETRY_SECONDS", 5.0),
            patch("survng.app.motion_pipeline.object_detection.RECORDED_EVENT_RETRY_INTERVAL_SECONDS", 1.0),
            patch("survng.app.motion_pipeline.object_detection.time.time", return_value=event_epoch + 20.0),
            patch.object(backend, "_read_recorded_frame", return_value=np.zeros((20, 20, 3), dtype=np.uint8)),
        ):
            started = time.monotonic()
            result = backend.detect(datetime.fromtimestamp(event_epoch, timezone.utc))
            elapsed = time.monotonic() - started

        self.assertEqual(result.frame_source, "recorded_main")
        self.assertEqual(len(recorder.waits), 1)
        self.assertGreater(recorder.rereads, 0)
        self.assertEqual(self._request_bursts(recorder.requests), 1)
        # Without the wait this costs the whole 1 s retry interval.
        self.assertLess(elapsed, 0.6)

    def test_a_segment_that_is_still_open_is_not_rediscovered_more_often(self) -> None:
        event_epoch = 1_800_000_000.0
        backend, recorder = self._index_lag_backend(event_epoch, indexed_after_refresh=False)
        with (
            patch("survng.app.motion_pipeline.object_detection.RECORDED_EVENT_SETTLE_SECONDS", 0.0),
            patch("survng.app.motion_pipeline.object_detection.RECORDED_EVENT_RETRY_SECONDS", 1.3),
            patch("survng.app.motion_pipeline.object_detection.RECORDED_EVENT_RETRY_INTERVAL_SECONDS", 0.4),
            patch("survng.app.motion_pipeline.object_detection.time.time", return_value=event_epoch + 20.0),
        ):
            backend.detect(datetime.fromtimestamp(event_epoch, timezone.utc))

        # Each requesting pass costs a directory listing on the media store.
        # A fixed 0.4 s interval over 1.3 s gives four passes (0, 0.4, 0.8,
        # 1.2). Waiting on the first discovery must not add a fifth: the
        # re-read that follows it does not request.
        self.assertEqual(len(recorder.waits), 1)
        self.assertGreater(recorder.rereads, 0)
        self.assertLessEqual(self._request_bursts(recorder.requests), 4)

    def _hole_backend(self, event_epoch: float, *, confirmations: int, see_car):
        """Every sample of the first stage falls in an index hole before next.mp4."""
        next_start = event_epoch + 0.75

        class Recorder:
            ffmpeg_path = "ffmpeg"
            hardware_acceleration = "none"
            bridge = True

            def recording_at(self, _camera_id: str, epoch: float):
                return None

            def recording_for_index_hole(self, _camera_id: str, epoch: float):
                if self.bridge and epoch < next_start:
                    return {"path": "next.mp4", "start_epoch": next_start, "end_epoch": next_start + 10.0}
                return None

        class Detector:
            config = detector_config(
                confidence_threshold=0.5,
                require_incident_zone=False,
                event_confirmation_frames=confirmations,
                event_class_confirmation_frames={},
            )

            def detect(self, frame, confidence_threshold=None):
                return see_car(frame)

        recorder = Recorder()
        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            Detector(),
            recorder,
            lambda: None,
        )
        return backend, recorder

    def test_a_sample_in_an_index_hole_reads_the_next_segment_instead_of_waiting(self) -> None:
        event_epoch = 1_800_000_000.0
        reads: list[tuple[str, float]] = []

        def read(path, offset, **_kwargs):
            reads.append((str(path), offset))
            return np.zeros((20, 20, 3), dtype=np.uint8)

        def run(bridge: bool):
            backend, recorder = self._hole_backend(
                event_epoch, confirmations=1,
                see_car=lambda _frame: [detected("car", 0.8, (2, 2, 12, 12))],
            )
            recorder.bridge = bridge
            with (
                patch("survng.app.motion_pipeline.object_detection.RECORDED_EVENT_SETTLE_SECONDS", 0.0),
                patch("survng.app.motion_pipeline.object_detection.RECORDED_EVENT_RETRY_SECONDS", 1.5),
                patch("survng.app.motion_pipeline.object_detection.RECORDED_EVENT_RETRY_INTERVAL_SECONDS", 0.25),
                patch("survng.app.motion_pipeline.object_detection.time.time", return_value=event_epoch + 20.0),
                patch.object(backend, "_read_recorded_frame", side_effect=read),
            ):
                started = time.monotonic()
                result = backend.detect(datetime.fromtimestamp(event_epoch, timezone.utc))
                return result, time.monotonic() - started

        # No row can ever appear for these samples: without the bridge the
        # job waits out its whole retry budget and ends with no recorded frame.
        waited, waited_for = run(bridge=False)
        self.assertGreaterEqual(waited_for, 1.4)
        self.assertNotEqual(waited.frame_source, "recorded_main")
        self.assertEqual(reads, [])

        bridged, bridged_for = run(bridge=True)
        self.assertLess(bridged_for, 1.0)
        self.assertEqual(bridged.frame_source, "recorded_main")
        # Read from the very start of the segment that follows the hole.
        self.assertEqual({read for read in reads}, {("next.mp4", 0.0)})

    def test_hole_answers_are_kept_and_a_miss_is_not_asked_again_at_once(self) -> None:
        calls: list[float] = []
        answers: dict[float, dict | None] = {
            100.5: {"path": "next.mp4", "start_epoch": 101.0, "end_epoch": 111.0},
            200.5: None,
        }

        class Recorder:
            def recording_at(self, _camera_id: str, _epoch: float):
                return None

            def recording_for_index_hole(self, _camera_id: str, epoch: float):
                calls.append(epoch)
                return answers[epoch]

        sampler = _EventRecordedSampler(
            camera_id="gate", recorder=Recorder(), frame_reader=lambda *args, **kwargs: None,
        )
        clock = [1000.0]
        with patch("survng.app.motion_pipeline.object_detection.time.monotonic", side_effect=lambda: clock[0]):
            for _ in range(4):
                self.assertEqual(sampler.recording_at(100.5)["path"], "next.mp4")
                self.assertIsNone(sampler.recording_at(200.5))
                clock[0] += 0.5
            # Four passes: one question each.
            self.assertEqual(calls, [100.5, 200.5])
            self.assertEqual(sampler.index_hole_lookups, 1)
            # A real gap is asked about again later, in case a segment came.
            clock[0] += 5.0
            answers[200.5] = {"path": "late.mp4", "start_epoch": 201.0, "end_epoch": 211.0}
            self.assertEqual(sampler.recording_at(200.5)["path"], "late.mp4")
            self.assertEqual(calls, [100.5, 200.5, 200.5])

    def test_a_reread_after_a_waited_discovery_asks_about_the_hole_again(self) -> None:
        answers: list[dict | None] = [None, {"path": "next.mp4", "start_epoch": 101.0, "end_epoch": 111.0}]

        class Recorder:
            def recording_at(self, _camera_id: str, _epoch: float, request_refresh: bool = True):
                return None

            def recording_for_index_hole(self, _camera_id: str, _epoch: float):
                return answers.pop(0)

        sampler = _EventRecordedSampler(
            camera_id="gate", recorder=Recorder(), frame_reader=lambda *args, **kwargs: None,
        )
        with patch("survng.app.motion_pipeline.object_detection.time.monotonic", return_value=1000.0):
            self.assertIsNone(sampler.recording_at(100.5))
            self.assertIsNone(sampler.recording_at(100.5))   # remembered
            # The stage loop waited for a discovery; the segment after the
            # hole may be exactly what it indexed.
            sampler.request_index_refresh = False
            self.assertEqual(sampler.recording_at(100.5)["path"], "next.mp4")

    def test_an_instant_at_a_rows_very_end_prefers_the_segment_that_holds_it(self) -> None:
        first = {"path": "first.mp4", "start_epoch": 90.0, "end_epoch": 100.0}
        found: list[dict | None] = [None]

        class Recorder:
            def recording_at(self, _camera_id: str, _epoch: float, request_refresh: bool = True):
                return None

            def recording_for_index_hole(self, _camera_id: str, _epoch: float):
                return found[0]

        def sampler():
            return _EventRecordedSampler(
                camera_id="gate", recorder=Recorder(), rows=[first, {"path": "third.mp4", "start_epoch": 111.0, "end_epoch": 121.0}],
                frame_reader=lambda *args, **kwargs: None,
            )

        # Nothing else holds 100.0: the earlier row is still the answer.
        self.assertEqual(sampler().recording_at(100.0)["path"], "first.mp4")
        # A read at first.mp4's offset 10.0 is past its last frame; the hole
        # lookup knows the segment whose first frame this is.
        found[0] = {"path": "next.mp4", "start_epoch": 101.0, "end_epoch": 111.0}
        self.assertEqual(sampler().recording_at(100.0)["path"], "next.mp4")
        # A row that starts there wins outright.
        adjoining = _EventRecordedSampler(
            camera_id="gate", recorder=Recorder(),
            rows=[first, {"path": "second.mp4", "start_epoch": 100.0, "end_epoch": 110.0}],
            frame_reader=lambda *args, **kwargs: None,
        )
        self.assertEqual(adjoining.recording_at(100.0)["path"], "second.mp4")

    def test_one_frame_shared_by_several_hole_samples_is_one_observation(self) -> None:
        event_epoch = 1_800_000_000.0
        backend, _recorder = self._hole_backend(
            event_epoch, confirmations=2,
            see_car=lambda _frame: [detected("car", 0.8, (2, 2, 12, 12))],
        )
        reads: list[float] = []

        def read(_path, offset, **_kwargs):
            reads.append(offset)
            return np.zeros((20, 20, 3), dtype=np.uint8)

        with (
            patch("survng.app.motion_pipeline.object_detection.RECORDED_EVENT_SETTLE_SECONDS", 0.0),
            patch("survng.app.motion_pipeline.object_detection.RECORDED_EVENT_RETRY_SECONDS", 0.5),
            patch("survng.app.motion_pipeline.object_detection.RECORDED_EVENT_RETRY_INTERVAL_SECONDS", 0.1),
            patch("survng.app.motion_pipeline.object_detection.time.time", return_value=event_epoch + 20.0),
            # The single-frame path: its frames carry no exact timestamp.
            patch.object(backend, "_read_recorded_frame", side_effect=read),
        ):
            _frame, objects, _path = backend.detect(datetime.fromtimestamp(event_epoch, timezone.utc))

        # Three requested offsets (-0.5, 0, +0.5) all landed on frame 0 of
        # the next segment. That is one sighting of the car, not three, and
        # two are required.
        self.assertEqual(set(reads), {0.0})
        cars = [item for item in objects if item.get("label") == "car"]
        self.assertTrue(all(item.get("temporal_observations", 1) == 1 for item in cars))
        self.assertFalse(any(item.get("incident_eligible") for item in cars))

    def test_detector_retries_missing_offsets_until_confirmation_is_possible(self) -> None:
        event_epoch = 1_800_000_000.0
        calls_by_offset: dict[float, int] = {}

        class Recorder:
            ffmpeg_path = "ffmpeg"
            hardware_acceleration = "none"

            def recording_at(self, _camera_id: str, epoch: float):
                offset = round(epoch - event_epoch, 1)
                calls_by_offset[offset] = calls_by_offset.get(offset, 0) + 1
                if offset == -1.0 or (
                    offset == -0.5 and calls_by_offset[offset] >= 2
                ):
                    return {"path": f"sample-{offset}.mp4", "start_epoch": epoch}
                return None

        class Detector:
            config = detector_config(
                confidence_threshold=0.5,
                require_incident_zone=False,
                event_confirmation_frames=2,
                event_class_confirmation_frames={},
            )

            def __init__(self) -> None:
                self.calls = 0

            def detect(self, _frame, confidence_threshold=None):
                self.calls += 1
                return [detected("car", 0.8, (2, 2, 12, 12))]

        detector = Detector()
        backend = RecordedMotionObjectDetector(
            CameraConfig(
                id="gate",
                name="Gate",
                stream_url="rtsp://example.invalid/main",
            ),
            detector,
            Recorder(),
            lambda: None,
        )
        with (
            patch(
                "survng.app.motion_pipeline.object_detection.RECORDED_EVENT_SETTLE_SECONDS",
                0.0,
            ),
            patch(
                "survng.app.motion_pipeline.object_detection.RECORDED_EVENT_RETRY_SECONDS",
                0.1,
            ),
            patch(
                "survng.app.motion_pipeline.object_detection.RECORDED_EVENT_RETRY_INTERVAL_SECONDS",
                0.001,
            ),
            patch(
                "survng.app.motion_pipeline.object_detection.time.time",
                return_value=event_epoch + 20.0,
            ),
            patch.object(
                backend,
                "_read_recorded_frame",
                return_value=np.zeros((20, 20, 3), dtype=np.uint8),
            ),
        ):
            result = backend.detect(
                datetime.fromtimestamp(event_epoch, timezone.utc)
            )
            _frame, objects, _path = result

        self.assertEqual(detector.calls, 2)
        self.assertGreaterEqual(calls_by_offset[-0.5], 2)
        self.assertTrue(objects[0]["incident_eligible"])
        self.assertEqual(objects[0]["temporal_observations"], 2)
        self.assertEqual(result.frame_source, "recorded_main")
        self.assertEqual(
            result.frame_captured_at_epoch,
            event_epoch + objects[0]["temporal_sample_offset_seconds"],
        )

    def test_detector_retries_when_sample_count_is_met_without_object_consensus(self) -> None:
        event_epoch = 1_800_000_000.0
        calls_by_offset: dict[float, int] = {}

        class Recorder:
            ffmpeg_path = "ffmpeg"
            hardware_acceleration = "none"

            def recording_at(self, _camera_id: str, epoch: float):
                offset = round(epoch - event_epoch, 1)
                calls_by_offset[offset] = calls_by_offset.get(offset, 0) + 1
                if offset in {-1.0, -0.5} or (offset == 0.0 and calls_by_offset[offset] >= 2):
                    return {"path": f"sample-{offset}.mp4", "start_epoch": epoch}
                return None

        class Detector:
            config = detector_config(
                confidence_threshold=0.5,
                require_incident_zone=False,
                event_confirmation_frames=2,
                event_class_confirmation_frames={},
            )

            def detect(self, frame, confidence_threshold=None):
                return [detected("car", 0.85, (2, 2, 12, 12))] if int(frame[0, 0, 0]) != 2 else []

        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            Detector(),
            Recorder(),
            lambda: None,
        )

        def read_frame(path, _offset, **_kwargs):
            value = 2 if "-0.5" in str(path) else 1
            return np.full((20, 20, 3), value, dtype=np.uint8)

        with (
            patch("survng.app.motion_pipeline.object_detection.RECORDED_EVENT_SETTLE_SECONDS", 0.0),
            patch("survng.app.motion_pipeline.object_detection.RECORDED_EVENT_RETRY_SECONDS", 0.1),
            patch("survng.app.motion_pipeline.object_detection.RECORDED_EVENT_RETRY_INTERVAL_SECONDS", 0.001),
            patch(
                "survng.app.motion_pipeline.object_detection.time.time",
                return_value=event_epoch + 20.0,
            ),
            patch.object(backend, "_read_recorded_frame", side_effect=read_frame),
        ):
            _frame, objects, _path = backend.detect(datetime.fromtimestamp(event_epoch, timezone.utc))

        self.assertGreaterEqual(calls_by_offset[0.0], 2)
        self.assertTrue(objects[0]["incident_eligible"])
        self.assertEqual(objects[0]["temporal_observations"], 2)

    def test_adaptive_stage_stops_after_three_causal_confirmations(self) -> None:
        event_epoch = 1_800_000_000.0
        requested_offsets: list[float] = []

        class Recorder:
            ffmpeg_path = "ffmpeg"
            hardware_acceleration = "none"

            def recording_at(self, _camera_id: str, epoch: float):
                offset = round(epoch - event_epoch, 1)
                requested_offsets.append(offset)
                return {"path": f"sample-{offset}.mp4", "start_epoch": epoch}

        class Detector:
            config = detector_config(
                confidence_threshold=0.5,
                require_incident_zone=False,
                event_confirmation_frames=2,
                event_class_confirmation_frames={},
                recorded_adaptive_sampling=True,
            )

            def __init__(self) -> None:
                self.calls = 0

            def detect(self, _frame, confidence_threshold=None):
                self.calls += 1
                return [detected("car", 0.85, (20, 20, 70, 70))]

        detector = Detector()
        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            detector,
            Recorder(),
            lambda: None,
        )
        rows, columns = np.indices((100, 100))
        checker = (((rows // 4) + (columns // 4)) % 2 * 200).astype(np.uint8)
        frame = np.repeat(checker[..., None], 3, axis=2)
        with (
            patch(
                "survng.app.motion_pipeline.object_detection.time.time",
                return_value=event_epoch + 20.0,
            ),
            patch.object(
                backend,
                "_read_recorded_frame",
                return_value=frame,
            ),
        ):
            result = backend.detect(datetime.fromtimestamp(event_epoch, timezone.utc))

        self.assertEqual(detector.calls, 3)
        self.assertEqual(requested_offsets, [0.0, 0.5, -0.5])
        self.assertTrue(result.objects[0]["temporal_consensus"])

    def test_detector_uses_sparse_late_stage_when_object_appears_after_trigger(self) -> None:
        event_epoch = 1_800_000_000.0
        requested_offsets: list[float] = []

        class Recorder:
            ffmpeg_path = "ffmpeg"
            hardware_acceleration = "none"

            def recording_at(self, _camera_id: str, epoch: float):
                offset = round(epoch - event_epoch, 1)
                requested_offsets.append(offset)
                return {"path": f"sample-{offset}.mp4", "start_epoch": epoch}

        class Detector:
            config = detector_config(
                confidence_threshold=0.5,
                require_incident_zone=False,
                event_confirmation_frames=2,
                event_class_confirmation_frames={},
            )

            def detect(self, frame, confidence_threshold=None):
                if int(frame[0, 0, 0]) < 8:
                    return []
                return [detected("car", 0.86, (2, 2, 12, 12))]

        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            Detector(),
            Recorder(),
            lambda: None,
        )

        def read_frame(path, _offset, **_kwargs):
            offset = float(str(path).removeprefix("sample-").removesuffix(".mp4"))
            return np.full((20, 20, 3), max(0, int(offset)), dtype=np.uint8)

        with (
            patch("survng.app.motion_pipeline.object_detection.time.time", return_value=event_epoch + 20.0),
            patch.object(backend, "_read_recorded_frame", side_effect=read_frame),
        ):
            _frame, objects, _path = backend.detect(datetime.fromtimestamp(event_epoch, timezone.utc))

        self.assertIn(8.0, requested_offsets)
        self.assertIn(8.5, requested_offsets)
        self.assertNotIn(12.0, requested_offsets)
        self.assertTrue(objects[0]["incident_eligible"])
        self.assertEqual(objects[0]["temporal_observations"], 2)
        self.assertEqual(objects[0]["temporal_sample_offset_seconds"], 8.0)
        self.assertEqual(objects[0]["temporal_peak_confidence_offset_seconds"], 8.0)

    def test_initial_detection_uses_fresh_live_frame_without_touching_recordings(self) -> None:
        event_epoch = 1_800_000_000.0
        requested_offsets: list[float] = []

        class Recorder:
            ffmpeg_path = "ffmpeg"
            hardware_acceleration = "none"

            def recording_at(self, _camera_id: str, epoch: float):
                requested_offsets.append(round(epoch - event_epoch, 1))
                return {"path": "sample.mp4", "start_epoch": epoch}

        class Detector:
            config = detector_config(
                confidence_threshold=0.5,
                require_incident_zone=False,
                event_confirmation_frames=2,
                event_class_confirmation_frames={},
            )

            def detect(self, _frame, confidence_threshold=None):
                return []

        frame = np.zeros((20, 20, 3), dtype=np.uint8)
        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            Detector(),
            Recorder(),
            lambda: None,
            timestamped_live_frame_provider=lambda: TimestampedLiveFrame(
                frame=frame,
                captured_at_epoch=event_epoch + 19.5,
                received_at_monotonic=time.monotonic() - 0.2,
                sequence=1,
                camera_generation=1,
                capture_generation=1,
            ),
        )
        with (
            patch("survng.app.motion_pipeline.object_detection.time.time", return_value=event_epoch + 20.0),
            patch.object(
                backend,
                "_read_recorded_frame",
                return_value=np.zeros((20, 20, 3), dtype=np.uint8),
            ),
        ):
            result = backend.detect_initial(datetime.fromtimestamp(event_epoch, timezone.utc))

        self.assertTrue(result.refinement_pending)
        self.assertEqual(requested_offsets, [])
        self.assertIs(result.frame, frame)
        self.assertEqual(result.objects[0]["status"], "scene_observations")
        self.assertEqual(result.objects[0]["observations"], [])
        self.assertEqual(
            set(result.timings_ms),
            {
                "recording_wait_ms",
                "frame_decode_ms",
                "detector_request_ms",
                "detection_enrichment_ms",
                "temporal_confirmation_wait_ms",
                "recording_batch_processes",
                "recording_fallback_samples",
                "recording_samples_requested",
                "recording_samples_decoded",
                "workflow_ms",
            },
        )

    def test_initial_detection_prefers_generation_qualified_evidence_frame(self) -> None:
        event_epoch = 1_800_000_000.0
        latest = np.full((20, 20, 3), 99, dtype=np.uint8)
        evidence = np.full((20, 20, 3), 17, dtype=np.uint8)
        observed: list[int] = []

        class Detector:
            config = detector_config(
                confidence_threshold=0.5,
                require_incident_zone=False,
                event_confirmation_frames=2,
                event_class_confirmation_frames={},
            )

            def detect(self, frame, confidence_threshold=None):
                observed.append(int(frame[0, 0, 0]))
                return []

        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            Detector(),
            SimpleNamespace(),
            lambda: None,
            timestamped_live_frame_provider=lambda: TimestampedLiveFrame(
                frame=latest,
                captured_at_epoch=event_epoch + 1.0,
                received_at_monotonic=1.0,
                sequence=9,
                camera_generation=4,
                capture_generation=8,
            ),
            timestamped_evidence_frame_provider=lambda token: TimestampedLiveFrame(
                frame=evidence,
                captured_at_epoch=float(token["evidence_frame_at_epoch"]),
                received_at_monotonic=time.monotonic() - 0.2,
                sequence=int(token["evidence_frame_sequence"]),
                camera_generation=int(token["evidence_lifecycle_generation"]),
                capture_generation=int(token["evidence_capture_generation"]),
            ),
        )
        with patch(
            "survng.app.motion_pipeline.object_detection.time.time",
            return_value=event_epoch + 0.5,
        ):
            result = backend.detect_initial(
                datetime.fromtimestamp(event_epoch, timezone.utc),
                {
                    "evidence_frame_at_epoch": event_epoch,
                    "evidence_frame_sequence": 7,
                    "evidence_capture_generation": 8,
                    "evidence_lifecycle_generation": 4,
                },
            )

        self.assertEqual(observed, [17])
        self.assertIs(result.frame, evidence)
        self.assertEqual(result.frame_captured_at_epoch, event_epoch)
        self.assertTrue(result.refinement_pending)

    def test_initial_detection_missing_evidence_does_not_fall_forward_to_latest(self) -> None:
        event_epoch = 1_800_000_000.0
        latest_calls = 0

        def latest():
            nonlocal latest_calls
            latest_calls += 1
            return None

        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            SimpleNamespace(config=detector_config()),
            SimpleNamespace(),
            lambda: None,
            timestamped_live_frame_provider=latest,
            timestamped_evidence_frame_provider=lambda _token: None,
        )
        result = backend.detect_initial(
            datetime.fromtimestamp(event_epoch, timezone.utc),
            {
                "evidence_frame_at_epoch": event_epoch,
                "evidence_frame_sequence": 7,
                "evidence_capture_generation": 8,
                "evidence_lifecycle_generation": 4,
            },
        )

        self.assertEqual(latest_calls, 0)
        self.assertIsNone(result.frame)
        self.assertEqual(result.objects[0]["status"], "fast_frame_unavailable")
        self.assertTrue(result.refinement_pending)

    def test_wrong_frame_type_is_reported_once_and_treated_as_no_frame(self) -> None:
        event_epoch = 1_800_000_000.0
        frame = np.zeros((20, 20, 3), dtype=np.uint8)
        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            SimpleNamespace(config=detector_config()),
            SimpleNamespace(),
            lambda: None,
            timestamped_live_frame_provider=lambda: (frame, event_epoch),
        )
        with self.assertLogs(
            "survng.app.motion_pipeline.object_detection", level="WARNING"
        ) as logs:
            results = [
                backend.detect_initial(datetime.fromtimestamp(event_epoch, timezone.utc))
                for _ in range(2)
            ]

        for result in results:
            self.assertIsNone(result.frame)
            self.assertEqual(result.objects[0]["status"], "fast_frame_unavailable")
        self.assertEqual(
            [line for line in logs.output if "instead of TimestampedLiveFrame" in line],
            [logs.output[0]],
        )
        self.assertIn("gate returned tuple", logs.output[0])

    def test_initial_detection_rejects_stale_live_frame_but_keeps_refinement_pending(self) -> None:
        event_epoch = 1_800_000_000.0

        class Detector:
            config = detector_config(
                confidence_threshold=0.5,
                require_incident_zone=False,
                event_confirmation_frames=2,
                event_class_confirmation_frames={},
            )

            def detect(self, _frame, confidence_threshold=None):
                raise AssertionError("stale fast frame must not reach inference")

        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            Detector(),
            SimpleNamespace(),
            lambda: None,
            timestamped_live_frame_provider=lambda: TimestampedLiveFrame(
                frame=np.zeros((20, 20, 3), dtype=np.uint8),
                captured_at_epoch=event_epoch + 10.0,
                received_at_monotonic=time.monotonic() - 0.2,
                sequence=1,
                camera_generation=1,
                capture_generation=1,
            ),
        )
        with patch(
            "survng.app.motion_pipeline.object_detection.time.time",
            return_value=event_epoch + 20.0,
        ):
            result = backend.detect_initial(datetime.fromtimestamp(event_epoch, timezone.utc))

        self.assertTrue(result.refinement_pending)
        self.assertIsNone(result.frame)
        self.assertEqual(result.objects[0]["status"], "fast_frame_stale")

    def test_a_live_frame_is_fresh_by_receipt_and_by_capture(self) -> None:
        event_at = datetime.now(timezone.utc)
        for received_ago, captured_ago, status in (
            (0.1, 1.2, None),
            (0.9, 2.9, None),
            (1.1, 1.5, "fast_frame_stale"),
            # Released by FFmpeg's start-up buffer: just received, long past.
            (0.1, 3.2, "fast_frame_stale"),
            (0.1, -0.6, "fast_frame_stale"),
        ):
            with self.subTest(received_ago=received_ago, captured_ago=captured_ago):
                backend = RecordedMotionObjectDetector(
                    CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
                    SimpleNamespace(config=detector_config(), detect=lambda *_args, **_kwargs: []),
                    SimpleNamespace(),
                    lambda: None,
                    timestamped_live_frame_provider=lambda: TimestampedLiveFrame(
                        frame=np.zeros((20, 20, 3), dtype=np.uint8),
                        captured_at_epoch=time.time() - captured_ago,
                        received_at_monotonic=time.monotonic() - received_ago,
                        sequence=7, camera_generation=2, capture_generation=3,
                    ),
                )
                result = backend.detect_initial(event_at)
                self.assertEqual(result.objects[0]["status"] if status else result.frame is None, status or False)

    def test_initial_detection_rejects_invalid_capture_provenance(self) -> None:
        class Detector:
            config = detector_config(
                confidence_threshold=0.5,
                require_incident_zone=False,
                event_confirmation_frames=2,
                event_class_confirmation_frames={},
            )

            def detect(self, _frame, confidence_threshold=None):
                raise AssertionError("invalid fast frame must not reach inference")

        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            Detector(),
            SimpleNamespace(),
            lambda: None,
            timestamped_live_frame_provider=lambda: TimestampedLiveFrame(
                frame=np.zeros((20, 20, 3), dtype=np.uint8),
                captured_at_epoch=float("nan"),
                received_at_monotonic=1.0,
                sequence=7,
                camera_generation=2,
                capture_generation=3,
            ),
        )

        result = backend.detect_initial(datetime.now(timezone.utc))

        self.assertTrue(result.refinement_pending)
        self.assertIsNone(result.frame)
        self.assertEqual(
            result.objects[0]["status"],
            "fast_frame_invalid_provenance",
        )

    def test_untrusted_live_geometry_cannot_admit_zone_object_provisionally(self) -> None:
        class Detector:
            config = detector_config(
                confidence_threshold=0.5,
                require_incident_zone=True,
                event_confirmation_frames=1,
                event_class_confirmation_frames={},
                event_class_confidence_thresholds={},
            )

            def detect_initial(self, _frame, confidence_threshold=None):
                return [{
                    "label": "person",
                    "confidence": 0.9,
                    "box": {"x1": 5, "y1": 5, "x2": 15, "y2": 15},
                }]

            detect = detect_initial

        camera = CameraConfig(
            id="gate",
            name="Gate",
            stream_url="rtsp://example.invalid/main",
            zones=[{
                "name": "Walkway",
                "points": [
                    {"x": 0.0, "y": 0.0},
                    {"x": 1.0, "y": 0.0},
                    {"x": 1.0, "y": 1.0},
                    {"x": 0.0, "y": 1.0},
                ],
            }],
        )
        backend = RecordedMotionObjectDetector(
            camera,
            Detector(),
            SimpleNamespace(),
            lambda: None,
            timestamped_live_frame_provider=lambda: TimestampedLiveFrame(
                frame=np.zeros((20, 20, 3), dtype=np.uint8),
                captured_at_epoch=time.time(),
                received_at_monotonic=time.monotonic(),
                sequence=7,
                camera_generation=2,
                capture_generation=3,
                geometry_trusted=False,
            ),
        )

        result = backend.detect_initial(datetime.now(timezone.utc))

        self.assertTrue(result.refinement_pending)
        self.assertFalse(result.objects[0]["incident_eligible"])
        self.assertTrue(result.objects[0]["provisional_zone_eligible"])
        self.assertTrue(result.objects[0]["fast_geometry_untrusted"])

    def test_unaligned_live_admission_uses_only_full_frame_confidence(self) -> None:
        for override, default, confidence, ignores, eligible in (
            (False, True, .9, [], True),
            (None, False, .9, ["car"], True),
            (True, False, .9, [], False),
            (False, True, .4, [], False),
            (None, False, .9, ["person"], False),
        ):
            with self.subTest(override=override, confidence=confidence, ignores=ignores):
                points = [{"x": x, "y": y} for x, y in ((0, 0), (1, 0), (1, 1), (0, 1))]
                zones = [{"name": "Yard", "behavior": "incident", "points": points, "confidence_threshold": .3}]
                if ignores:
                    zones.append({"name": "Road", "behavior": "ignore", "points": points, "object_classes": ignores})
                camera = CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main",
                                      require_incident_zone=override, zones=zones)
                event = datetime.now(timezone.utc)
                sample = TimestampedLiveFrame(
                    np.zeros((20, 20, 3), dtype=np.uint8), event.timestamp(), time.monotonic(),
                    sequence=7, camera_generation=2, capture_generation=3, geometry_trusted=False,
                )
                backend = RecordedMotionObjectDetector(
                    camera, SimpleNamespace(
                        config=detector_config(
                            require_incident_zone=default, confidence_threshold=.35,
                            event_confirmation_frames=1,
                            event_class_confidence_thresholds={"person": .6},
                            event_refinement_stages=[[0]], event_refinement_retry_seconds=0,
                            event_refinement_settle_seconds=0,
                        ),
                        detect=lambda *a, **kw: [detected("person", confidence, (5, 5, 15, 15))],
                    ),
                    SimpleNamespace(recording_at=lambda *_: None), lambda: None, lambda: sample,
                )
                for result in (backend.detect_initial(event), backend.detect(event),
                               backend.detect(event, {"scene_discovery": True})):
                    item = result.objects[0]
                    self.assertIs(item["incident_eligible"], eligible)
                    self.assertEqual(item["zones"], [])
                    self.assertEqual(item["spatial_zones"], [])
                    self.assertNotIn("zone_point", item)
                    self.assertIs(item["confidence_eligible"], confidence >= .6)

    def test_live_fallback_preserves_geometry_and_zone_admission(self) -> None:
        event_at = datetime.now(timezone.utc)
        frame = np.zeros((20, 20, 3), dtype=np.uint8)
        for behavior, trusted, eligible in (
            ("incident", False, False),
            ("incident", True, True),
            ("ignore", False, False),
            ("ignore", True, False),
            (None, False, True),
        ):
            with self.subTest(behavior=behavior, trusted=trusted):
                camera = CameraConfig(
                    id="gate", name="Gate", stream_url="rtsp://example.invalid/main",
                    zones=[{
                        "name": "Yard", "behavior": behavior,
                        "points": [{"x": x, "y": y} for x, y in ((0, 0), (1, 0), (1, 1), (0, 1))],
                    }] if behavior else [],
                )
                sample = TimestampedLiveFrame(
                    frame=frame, captured_at_epoch=event_at.timestamp(),
                    received_at_monotonic=time.monotonic(), sequence=7,
                    camera_generation=2, capture_generation=3, geometry_trusted=trusted,
                )
                backend = RecordedMotionObjectDetector(
                    camera,
                    SimpleNamespace(
                        config=detector_config(
                            event_refinement_stages=[[0.0]], event_refinement_settle_seconds=0.0,
                            event_refinement_retry_seconds=0.0, require_incident_zone=True,
                        ),
                        detect=lambda *_args, **_kwargs: [detected("person", 0.9, (5, 5, 15, 15))],
                    ),
                    SimpleNamespace(recording_at=lambda *_args: None),
                    lambda: None,
                    timestamped_live_frame_provider=lambda: sample,
                )
                result = backend.detect(event_at)
                self.assertEqual(result.frame_source, "live_fallback")
                self.assertFalse(result.refinement_pending)
                observation = result.objects[-1]["observations"][0]
                for item in (result.objects[0], observation):
                    self.assertIs(item["incident_eligible"], eligible)
                    self.assertIs(item["frame_geometry_trusted"], trusted)
                    self.assertEqual(item["frame_sequence"], 7)
                    self.assertEqual(item["camera_generation"], 2)
                    self.assertEqual(item["capture_generation"], 3)
                    self.assertEqual(bool(item.get("fast_geometry_untrusted")), bool(behavior and not trusted))

    def test_initial_and_refinement_use_distinct_inference_workloads(self) -> None:
        event_epoch = 1_800_000_000.0
        calls: list[str] = []

        class Detector:
            config = detector_config(
                confidence_threshold=0.5,
                require_incident_zone=False,
                event_confirmation_frames=1,
                event_class_confirmation_frames={},
            )

            def detect(self, _frame, confidence_threshold=None):
                raise AssertionError("generic detection must not be used")

            def detect_initial(self, _frame, confidence_threshold=None):
                calls.append("initial")
                return []

            def detect_refinement(self, _frame, confidence_threshold=None):
                calls.append("refinement")
                return []

        frame = np.zeros((20, 20, 3), dtype=np.uint8)
        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            Detector(),
            SimpleNamespace(),
            lambda: frame,
            timestamped_live_frame_provider=lambda: TimestampedLiveFrame(
                frame=frame,
                captured_at_epoch=event_epoch,
                received_at_monotonic=time.monotonic() - 0.2,
                sequence=1,
                camera_generation=1,
                capture_generation=1,
            ),
        )
        with patch(
            "survng.app.motion_pipeline.object_detection.time.time",
            return_value=event_epoch,
        ):
            backend.detect_initial(datetime.fromtimestamp(event_epoch, timezone.utc))
        backend._detect_objects(frame, workload="refinement")

        self.assertEqual(calls, ["initial", "refinement"])

    def test_refinement_rejects_live_frame_outside_event_time_window(self) -> None:
        event_epoch = 1_800_000_000.0

        class Detector:
            config = detector_config(
                confidence_threshold=0.5,
                require_incident_zone=False,
                event_confirmation_frames=1,
                event_class_confirmation_frames={},
            )

            def __init__(self):
                self.calls = 0

            def detect_refinement(self, _frame, confidence_threshold=None):
                self.calls += 1
                return [detected("person", 0.9, (2, 2, 18, 18))]

        detector = Detector()
        frame = np.zeros((20, 20, 3), dtype=np.uint8)
        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            detector,
            SimpleNamespace(recording_at=lambda *_args: None),
            lambda: frame,
            timestamped_live_frame_provider=lambda: TimestampedLiveFrame(
                frame=frame,
                captured_at_epoch=event_epoch + 20.0,
                received_at_monotonic=10.0,
                sequence=7,
                camera_generation=2,
                capture_generation=3,
            ),
        )

        with (
            patch("survng.app.motion_pipeline.object_detection.RECORDED_EVENT_SETTLE_SECONDS", 0.0),
            patch("survng.app.motion_pipeline.object_detection.RECORDED_EVENT_RETRY_SECONDS", 0.0),
        ):
            result = backend.detect(datetime.fromtimestamp(event_epoch, timezone.utc))

        self.assertIsNone(result.frame)
        self.assertEqual(result.objects, [{"status": "no_recorded_frame"}])
        self.assertEqual(detector.calls, 0)

    def test_detector_uses_one_followup_stage_to_replace_clipped_cover_frame(self) -> None:
        event_epoch = 1_800_000_000.0
        requested_offsets: list[float] = []

        class Recorder:
            ffmpeg_path = "ffmpeg"
            hardware_acceleration = "none"

            def recording_at(self, _camera_id: str, epoch: float):
                offset = round(epoch - event_epoch, 1)
                requested_offsets.append(offset)
                return {"path": f"sample-{offset}.mp4", "start_epoch": epoch}

        class Detector:
            config = detector_config(
                confidence_threshold=0.5,
                require_incident_zone=False,
                event_confirmation_frames=2,
                event_class_confirmation_frames={},
            )

            def detect(self, frame, confidence_threshold=None):
                offset = float(frame[0, 0, 0]) / 10.0 - 2.0
                # Keep the stationary corroborating object assigned before the
                # new subject so this fixture exercises representative choice,
                # not deliberately label-tolerant temporal association.
                car = detected("car", 0.96, (40, 55, 80, 80))
                if offset < 0.5:
                    return [car]
                person_box = (0, 10, 22, 95) if offset < 4.0 else (25, 10, 55, 95)
                return [car, detected("person", 0.88, person_box)]

        backend = RecordedMotionObjectDetector(
            CameraConfig(id="front-door", name="Front Door", stream_url="rtsp://example.invalid/main"),
            Detector(),
            Recorder(),
            lambda: None,
        )

        def read_frame(path, _offset, **_kwargs):
            offset = float(str(path).removeprefix("sample-").removesuffix(".mp4"))
            rows, columns = np.indices((100, 100))
            checker = (((rows // 4) + (columns // 4)) % 2 * 200).astype(np.uint8)
            frame = np.repeat(checker[..., None], 3, axis=2)
            frame[0, 0, :] = int(round((offset + 2.0) * 10.0))
            return frame

        with (
            patch("survng.app.motion_pipeline.object_detection.time.time", return_value=event_epoch + 20.0),
            patch.object(backend, "_read_recorded_frame", side_effect=read_frame),
        ):
            _frame, objects, path = backend.detect(datetime.fromtimestamp(event_epoch, timezone.utc))

        self.assertIn(4.0, requested_offsets)
        self.assertIn(4.5, requested_offsets)
        self.assertEqual(path, "sample-4.0.mp4")
        selected_person = next(item for item in objects if item.get("label") == "person")
        self.assertGreaterEqual(selected_person["snapshot_edge_clearance_ratio"], 0.01)
        self.assertFalse(_representative_needs_refinement(objects))

    def test_refinement_stops_early_once_all_tracks_are_confirmed(self) -> None:
        event_epoch = 1_800_000_000.0

        class Recorder:
            ffmpeg_path = "ffmpeg"
            hardware_acceleration = "none"

            def recording_at(self, _camera_id: str, epoch: float):
                return {
                    "path": f"sample-{round(epoch - event_epoch, 1)}.mp4",
                    "start_epoch": epoch,
                }

        class Detector:
            config = detector_config(
                confidence_threshold=0.5,
                require_incident_zone=False,
                event_confirmation_frames=2,
                event_class_confirmation_frames={},
                event_refinement_stages=[[0.0, 0.5, 1.0]],
                recorded_adaptive_sampling=False,
            )

            def __init__(self) -> None:
                self.calls = 0

            def detect(self, _frame, confidence_threshold=None):
                self.calls += 1
                return [detected("person", 0.9, (4, 4, 16, 16))]

        detector = Detector()
        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            detector,
            Recorder(),
            lambda: None,
        )
        with (
            patch(
                "survng.app.motion_pipeline.object_detection.RECORDED_EVENT_SETTLE_SECONDS",
                0.0,
            ),
            patch(
                "survng.app.motion_pipeline.object_detection.RECORDED_EVENT_RETRY_SECONDS",
                1.0,
            ),
            patch(
                "survng.app.motion_pipeline.object_detection.time.time",
                return_value=event_epoch + 20.0,
            ),
            patch.object(
                backend,
                "_read_recorded_frame",
                return_value=np.zeros((20, 20, 3), dtype=np.uint8),
            ),
        ):
            result = backend.detect(datetime.fromtimestamp(event_epoch, timezone.utc))

        self.assertEqual(detector.calls, 2)
        self.assertEqual(result.timings_ms["refinement_early_exit_skipped"], 1.0)
        self.assertTrue(result.objects[0]["incident_eligible"])
        self.assertEqual(result.objects[0]["temporal_observations"], 2)

    def test_custom_cover_recovery_uses_first_followup_without_four_second_stage(self) -> None:
        event_epoch = 1_800_000_000.0
        requested: list[float] = []

        class Recorder:
            ffmpeg_path = "ffmpeg"
            hardware_acceleration = "none"

            def recording_at(self, _camera_id: str, epoch: float):
                offset = round(epoch - event_epoch, 1)
                requested.append(offset)
                return {"path": f"sample-{offset}.mp4", "start_epoch": epoch}

        class Detector:
            config = detector_config(
                confidence_threshold=0.5,
                require_incident_zone=False,
                event_confirmation_frames=2,
                event_class_confirmation_frames={},
                event_refinement_stages=[[-0.5, 0.0, 0.5], [2.0, 2.5], [8.0, 8.5]],
                recorded_adaptive_sampling=False,
            )

            def detect(self, frame, confidence_threshold=None):
                offset = float(frame[0, 0, 0]) / 10.0 - 2.0
                box = (0, 10, 22, 95) if offset < 2.0 else (25, 10, 55, 95)
                return [detected("person", 0.9, box)]

        backend = RecordedMotionObjectDetector(
            CameraConfig(id="front-door", name="Front Door", stream_url="rtsp://example.invalid/main"),
            Detector(),
            Recorder(),
            lambda: None,
        )

        def read_frame(path, _offset, **_kwargs):
            offset = float(str(path).removeprefix("sample-").removesuffix(".mp4"))
            rows, columns = np.indices((100, 100))
            checker = (((rows // 4) + (columns // 4)) % 2 * 200).astype(np.uint8)
            frame = np.repeat(checker[..., None], 3, axis=2)
            frame[0, 0, :] = int(round((offset + 2.0) * 10.0))
            return frame

        with (
            patch("survng.app.motion_pipeline.object_detection.time.time", return_value=event_epoch + 20.0),
            patch.object(backend, "_read_recorded_frame", side_effect=read_frame),
        ):
            _frame, objects, path = backend.detect(
                datetime.fromtimestamp(event_epoch, timezone.utc)
            )

        self.assertIn(2.0, requested)
        self.assertNotIn(8.0, requested)
        self.assertEqual(path, "sample-2.0.mp4")
        self.assertFalse(_representative_needs_refinement(objects))

    def test_refinement_keeps_sampling_while_a_new_subject_is_unconfirmed(self) -> None:
        event_epoch = 1_800_000_000.0

        class Recorder:
            ffmpeg_path = "ffmpeg"
            hardware_acceleration = "none"

            def recording_at(self, _camera_id: str, epoch: float):
                return {
                    "path": f"sample-{round(epoch - event_epoch, 1)}.mp4",
                    "start_epoch": epoch,
                }

        class Detector:
            config = detector_config(
                confidence_threshold=0.5,
                require_incident_zone=False,
                event_confirmation_frames=2,
                event_class_confirmation_frames={},
                event_refinement_stages=[[-1.0, -0.5, 0.0, 0.5, 1.0]],
                recorded_adaptive_sampling=False,
            )

            def __init__(self) -> None:
                self.calls = 0

            def detect(self, frame, confidence_threshold=None):
                self.calls += 1
                offset = float(frame[0, 0, 0]) / 10.0 - 2.0
                car = detected("car", 0.95, (40, 40, 70, 70))
                if offset < 0.0:
                    return [car]
                return [car, detected("person", 0.9, (2, 2, 18, 18))]

        detector = Detector()
        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            detector,
            Recorder(),
            lambda: None,
        )

        def read_frame(path, _offset, **_kwargs):
            offset = float(str(path).removeprefix("sample-").removesuffix(".mp4"))
            frame = np.zeros((80, 80, 3), dtype=np.uint8)
            frame[0, 0, :] = int(round((offset + 2.0) * 10.0))
            return frame

        with (
            patch(
                "survng.app.motion_pipeline.object_detection.RECORDED_EVENT_SETTLE_SECONDS",
                0.0,
            ),
            patch(
                "survng.app.motion_pipeline.object_detection.RECORDED_EVENT_RETRY_SECONDS",
                1.0,
            ),
            patch(
                "survng.app.motion_pipeline.object_detection.time.time",
                return_value=event_epoch + 20.0,
            ),
            patch.object(backend, "_read_recorded_frame", side_effect=read_frame),
        ):
            result = backend.detect(datetime.fromtimestamp(event_epoch, timezone.utc))

        self.assertGreaterEqual(detector.calls, 4)
        labels = {item["label"] for item in result.objects if item.get("incident_eligible")}
        self.assertIn("person", labels)

    def test_adaptive_sampling_confirms_each_same_class_subject(self) -> None:
        event_epoch = 1_800_000_000.0
        event_at = datetime.fromtimestamp(event_epoch, timezone.utc)
        requested: list[float] = []
        rows, columns = np.indices((100, 200))
        checker = (((rows // 2) + (columns // 2)) % 2 * 220).astype(np.uint8)
        clear_frame = np.repeat(checker[..., None], 3, axis=2)

        class Recorder:
            def recording_at(self, _camera_id, epoch):
                offset = round(epoch - event_epoch, 1)
                requested.append(offset)
                return {"path": f"sample-{offset}.mp4", "start_epoch": epoch}

        class Detector:
            config = detector_config(
                confidence_threshold=0.5,
                require_incident_zone=False,
                event_confirmation_frames=2,
                event_class_confirmation_frames={},
                event_refinement_stages=[[-1.0, -0.5, 0.0, 0.5, 1.0]],
            )

            def detect(self, frame, confidence_threshold=None):
                offset = float(frame[0, 0, 0]) / 10.0 - 2.0
                first = detected("person", 0.9, (20, 20, 40, 70))
                second = detected("person", 0.9, (140, 20, 160, 70))
                return [first, second] if offset >= 0.5 else [first]

        def read_frame(path, _offset, **_kwargs):
            offset = float(str(path).removeprefix("sample-").removesuffix(".mp4"))
            frame = clear_frame.copy()
            frame[0, 0, :] = int(round((offset + 2.0) * 10.0))
            return frame

        for adaptive in (True, False):
            with self.subTest(adaptive=adaptive):
                requested.clear()
                detector = Detector()
                detector.config.recorded_adaptive_sampling = adaptive
                backend = RecordedMotionObjectDetector(
                    CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
                    detector, Recorder(), lambda: None,
                )
                with (
                    patch("survng.app.motion_pipeline.object_detection.time.time", return_value=event_epoch + 20),
                    patch.object(backend, "_read_recorded_frame", side_effect=read_frame),
                ):
                    result = backend.detect(event_at)
                self.assertIn(1.0, requested)
                eligible = [item for item in result.objects if item.get("incident_eligible")]
                self.assertEqual({item["box"]["x1"] for item in eligible}, {20, 140})
                self.assertEqual(next(item for item in eligible if item["box"]["x1"] == 140)["temporal_observations"], 2)
                events = Mock()
                events.add_event.return_value = {"id": 1}
                publish = Mock()
                handler = MotionDecisionHandler(
                    "gate", events, lambda _at, _qualification=None: result,
                    lambda _frame, _at: "snapshot.jpg", json.dumps,
                    event_callback=publish,
                )
                outcome = handler.handle("manual", "test", event_at, {}, require_eligible_object=True)
                self.assertTrue(outcome.object_detected)
                self.assertEqual(len(outcome.detected_objects), 2)
                payload = next(call.args[1] for call in publish.call_args_list if call.args[0] == "object")
                self.assertEqual(len(payload["incident_objects"]), 2)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required for source-PTS regression")
    def test_low_fps_confirmation_counts_distinct_decoded_frames(self) -> None:
        start_epoch = 1_800_000_000.0
        event_at = datetime.fromtimestamp(start_epoch + 1.2, timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "low-fps.mp4"
            subprocess.run([
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc=size=160x120:rate=1",
                "-t", "6", "-c:v", "mpeg4", "-q:v", "2",
                "-pix_fmt", "yuv420p", str(path),
            ], check=True, capture_output=True, timeout=15)

            class Recorder:
                ffmpeg_path = "ffmpeg"
                hardware_acceleration = "none"

                def recording_at(self, _camera_id, _epoch):
                    return {"path": str(path), "start_epoch": start_epoch, "duration_seconds": 6}

            class Detector:
                config = detector_config(
                    confidence_threshold=0.5,
                    require_incident_zone=False,
                    event_confirmation_frames=2,
                    event_class_confirmation_frames={},
                    event_refinement_stages=[[-1.0, -0.5, 0.0, 0.5, 1.0]],
                    event_refinement_retry_seconds=10.0,
                    recorded_adaptive_sampling=True,
                )
                targets: list[np.ndarray] = []
                calls = 0
                detections = 0

                def detect(self, frame, confidence_threshold=None):
                    self.calls += 1
                    if any(np.array_equal(frame, target) for target in self.targets):
                        self.detections += 1
                        return [detected("person", 0.9, (40, 20, 100, 100))]
                    return []

            for distinct_confirmations in (False, True):
                with self.subTest(distinct_confirmations=distinct_confirmations):
                    detector = Detector()
                    backend = RecordedMotionObjectDetector(
                        CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
                        detector, Recorder(), lambda: None,
                    )
                    reference, _ = backend._read_recorded_frames(path, [2.0, 3.0])
                    self.assertEqual(set(reference), {2.0, 3.0})
                    detector.targets = [reference[2.0].frame]
                    if distinct_confirmations:
                        detector.targets.append(reference[3.0].frame)
                    decoded_pts: list[float] = []
                    read_frames = backend._read_recorded_frames

                    def read(path, offsets, **kwargs):
                        decoded, processes = read_frames(path, offsets, **kwargs)
                        decoded_pts.extend(item.actual_offset for item in decoded.values())
                        return decoded, processes

                    with (
                        patch("survng.app.motion_pipeline.object_detection.time.time", return_value=start_epoch + 20),
                        patch.object(backend, "_read_recorded_frames", side_effect=read),
                    ):
                        result = backend.detect(event_at)
                    self.assertGreaterEqual(decoded_pts.count(2.0), 2)
                    self.assertEqual(detector.calls, len(set(decoded_pts)))
                    self.assertEqual(detector.detections, 2 if distinct_confirmations else 1)
                    eligible = [item for item in result.objects if item.get("incident_eligible")]
                    self.assertEqual(len(eligible), 1 if distinct_confirmations else 0)
                    if distinct_confirmations:
                        self.assertEqual(eligible[0]["temporal_observations"], 2)
                        self.assertTrue(eligible[0]["temporal_consensus"])

    def test_configured_refinement_stages_limit_requested_offsets(self) -> None:
        event_epoch = 1_800_000_000.0
        requested: list[float] = []

        class Recorder:
            ffmpeg_path = "ffmpeg"
            hardware_acceleration = "none"

            def recording_at(self, _camera_id: str, epoch: float):
                offset = round(epoch - event_epoch, 1)
                requested.append(offset)
                return {"path": f"sample-{offset}.mp4", "start_epoch": epoch}

        class Detector:
            config = detector_config(
                confidence_threshold=0.5,
                require_incident_zone=False,
                event_confirmation_frames=1,
                event_class_confirmation_frames={},
                event_refinement_stages=[[-0.5, 0.0, 0.5]],
                recorded_adaptive_sampling=False,
            )

            def detect(self, _frame, confidence_threshold=None):
                return [detected("person", 0.9, (2, 2, 12, 12))]

        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            Detector(),
            Recorder(),
            lambda: None,
        )
        with (
            patch(
                "survng.app.motion_pipeline.object_detection.RECORDED_EVENT_SETTLE_SECONDS",
                0.0,
            ),
            patch(
                "survng.app.motion_pipeline.object_detection.RECORDED_EVENT_RETRY_SECONDS",
                1.0,
            ),
            patch(
                "survng.app.motion_pipeline.object_detection.time.time",
                return_value=event_epoch + 20.0,
            ),
            patch.object(
                backend,
                "_read_recorded_frame",
                return_value=np.zeros((20, 20, 3), dtype=np.uint8),
            ),
        ):
            backend.detect(datetime.fromtimestamp(event_epoch, timezone.utc))

        self.assertEqual(requested, [-0.5, 0.0, 0.5])
        self.assertNotIn(4.0, requested)
        self.assertNotIn(-1.0, requested)

    def test_early_bridge_confirms_yellow_car_before_later_stages(self) -> None:
        event_epoch = 1_800_000_000.0
        requested: list[float] = []
        confidences = {2.0: 0.683, 2.5: 0.409, 3.0: 0.710}

        class Recorder:
            ffmpeg_path = "ffmpeg"
            hardware_acceleration = "none"

            def recording_at(self, _camera_id: str, epoch: float):
                offset = round(epoch - event_epoch, 1)
                requested.append(offset)
                return {"path": f"sample-{offset}.mp4", "start_epoch": epoch}

        class Detector:
            config = detector_config(
                confidence_threshold=0.65,
                event_candidate_confidence_threshold=0.25,
                require_incident_zone=False,
                event_confirmation_frames=2,
                event_class_confirmation_frames={},
                recorded_adaptive_sampling=False,
            )

            def detect(self, frame, confidence_threshold=None):
                offset = float(frame[0, 0, 0]) / 10.0 - 2.0
                confidence = confidences.get(round(offset, 1))
                return [] if confidence is None else [
                    detected("car", confidence, (30, 35, 80, 85))
                ]

        backend = RecordedMotionObjectDetector(
            CameraConfig(id="back-left", name="Back-Left", stream_url="rtsp://example.invalid/main"),
            Detector(),
            Recorder(),
            lambda: None,
        )

        def read_frame(path, _offset, **_kwargs):
            offset = float(str(path).removeprefix("sample-").removesuffix(".mp4"))
            frame = np.zeros((100, 100, 3), dtype=np.uint8)
            frame[0, 0, :] = int(round((offset + 2.0) * 10.0))
            return frame

        with (
            patch("survng.app.motion_pipeline.object_detection.time.time", return_value=event_epoch + 20.0),
            patch.object(backend, "_read_recorded_frame", side_effect=read_frame),
        ):
            _frame, objects, _path = backend.detect(
                datetime.fromtimestamp(event_epoch, timezone.utc)
            )

        car = next(item for item in objects if item.get("label") == "car")
        self.assertEqual(car["temporal_incident_observations"], 2)
        self.assertIn(2.0, requested)
        self.assertIn(3.0, requested)
        self.assertNotIn(3.5, requested)
        self.assertNotIn(8.0, requested)

    def test_route_bridge_confirmation_skips_later_dense_stages(self) -> None:
        event_epoch = 1_800_000_000.0
        requested: list[float] = []

        class Recorder:
            ffmpeg_path = "ffmpeg"
            hardware_acceleration = "none"

            def recording_at(self, _camera_id: str, epoch: float):
                offset = round(epoch - event_epoch, 1)
                requested.append(offset)
                if offset == 4.0:
                    return None
                return {"path": f"sample-{offset}.mp4", "start_epoch": epoch}

        class Detector:
            config = detector_config(
                confidence_threshold=0.65,
                event_candidate_confidence_threshold=0.25,
                require_incident_zone=False,
                event_confirmation_frames=2,
                event_class_confirmation_frames={},
                event_refinement_stages=[list(stage) for stage in RECORDED_EVENT_FRAME_STAGES],
                event_route_refinement_stages=[list(stage) for stage in RECORDED_ROUTE_DENSE_EVENT_FRAME_STAGES],
                recorded_adaptive_sampling=False,
            )

            def detect(self, frame, confidence_threshold=None):
                offset = float(frame[0, 0, 0]) / 10.0 - 2.0
                if round(offset, 1) not in (5.0, 5.5):
                    return []
                return [detected("car", 0.9, (30, 35, 80, 85))]

        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            Detector(),
            Recorder(),
            lambda: None,
        )

        def read_frame(path, _offset, **_kwargs):
            offset = float(str(path).removeprefix("sample-").removesuffix(".mp4"))
            frame = np.zeros((100, 100, 3), dtype=np.uint8)
            frame[0, 0, :] = int(round((offset + 2.0) * 10.0))
            return frame

        qualification = {"features": {"security_verification_reason": "route_watch", "route_detection_watch": {
            "target_camera_id": "gate", "source_event_id": 44,
            "eligible_at": event_epoch - 1.0, "expires_at": event_epoch + 10.0,
            "route_path": ["back-left", "gate"],
        }}}
        with (
            patch("survng.app.motion_pipeline.object_detection.time.time", return_value=event_epoch + 20.0),
            patch.object(backend, "_read_recorded_frame", side_effect=read_frame),
        ):
            _frame, objects, _path = backend.detect(
                datetime.fromtimestamp(event_epoch, timezone.utc), qualification
            )

        car = next(item for item in objects if item.get("label") == "car")
        self.assertGreaterEqual(car["temporal_incident_observations"], 2)
        self.assertIn(5.0, requested)
        self.assertIn(5.5, requested)
        self.assertNotIn(6.5, requested)
        self.assertNotIn(7.0, requested)
        self.assertNotIn(7.5, requested)
        self.assertNotIn(8.0, requested)


class RecordedEvidenceReadinessTest(unittest.TestCase):
    def backend(self, rows: list[dict]) -> RecordedMotionObjectDetector:
        recorder = SimpleNamespace(
            segment_seconds=10.0,
            recording_rows_between=Mock(return_value=rows),
        )
        detector = SimpleNamespace(config=detector_config(recorded_adaptive_sampling=True))
        return RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            detector, recorder, lambda: None,
        )

    def test_a_look_covers_only_its_unbroken_samples(self) -> None:
        backend = self.backend([])
        config = backend.detector.config
        event_at = datetime.fromtimestamp(1000.0, timezone.utc)
        route = {"features": {
            "security_verification_reason": "route_watch",
            "route_detection_watch": {
                "target_camera_id": "gate", "source_event_id": 7, "route_path": ["garage", "gate"],
                "eligible_at": 999.0, "expires_at": 1030.0,
            },
        }}
        # The route plan samples every half second to 8.5 s, then 12 to 12.5 s.
        # Motion in the last 2 s of that would hardly be followed.
        self.assertEqual(backend.recorded_look_covers(event_at, route), (999.0, 1006.5))
        # A batch that began before its watch opened is sampled just as closely.
        before = datetime.fromtimestamp(997.0, timezone.utc)
        self.assertEqual(
            backend.recorded_look_covers(before, {**route, "route_trigger_at_epoch": 1000.0}), (996.0, 1003.5),
        )
        # The ordinary plan leaves 4.5 to 8 s out, leaving 2.5 s with follow-through.
        self.assertEqual(backend.recorded_look_covers(event_at, {}), (999.0, 1002.5))
        config.event_route_refinement_stages = [[-3.0, 0.5, 1.0], [2.0], [6.5]]
        self.assertEqual(backend.recorded_look_covers(event_at, route), (1000.5, 1000.5))
        # Without retries a check reads its first stage and nothing else.
        config.event_route_refinement_stages = None
        config.event_refinement_retry_seconds = 0.0
        self.assertEqual(backend.recorded_look_covers(event_at, route), (999.0, 1000.0))

    def test_ready_time_follows_predicted_segment_closure(self) -> None:
        event_at = datetime.fromtimestamp(1000.0, timezone.utc)
        _stages, _retry, settle, *_ = resolve_recorded_refinement_plan(
            SimpleNamespace(recorded_adaptive_sampling=True), event_at=event_at, camera_id="gate",
        )
        # The adaptive first frame is +0.5s; the open segment began at 998.
        open_segment = self.backend([{"start_epoch": 988.0, "end_epoch": 998.0}])
        self.assertAlmostEqual(open_segment.recorded_evidence_ready_at(event_at), 1009.0)
        closed = self.backend([{"start_epoch": 998.0, "end_epoch": 1008.0}])
        self.assertAlmostEqual(closed.recorded_evidence_ready_at(event_at), 1000.5 + settle)
        unknown = self.backend([])
        self.assertAlmostEqual(unknown.recorded_evidence_ready_at(event_at), 1000.5 + settle)
        stalled = self.backend([{"start_epoch": 890.0, "end_epoch": 900.0}])
        self.assertLessEqual(stalled.recorded_evidence_ready_at(event_at), 1000.5 + 10.0 + 1.0)

    def split_backend(self, event_epoch: float, indexed_until: float, objects: list[dict]):
        row = {"path": "segment.mp4", "start_epoch": event_epoch - 5.0, "end_epoch": indexed_until}
        recorder = SimpleNamespace(
            segment_seconds=10.0,
            recording_rows_between=Mock(return_value=[row]),
            recording_at=lambda _camera, epoch: row if row["start_epoch"] <= epoch <= row["end_epoch"] else None,
        )
        config = detector_config(
            recorded_adaptive_sampling=True, event_confirmation_frames=2,
            event_refinement_stages=[[0.0], [6.0]], event_refinement_retry_seconds=0.5,
            event_refinement_settle_seconds=0.0, event_refinement_retry_interval_seconds=0.05,
        )
        backend = RecordedMotionObjectDetector(
            CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
            SimpleNamespace(config=config), recorder, lambda: None,
        )
        backend._detect_objects = Mock(return_value=objects)
        return backend

    @staticmethod
    def decoded(_sampler, _path, offsets, *, deadline=None, prefetch=()):
        from survng.app.motion_pipeline.object_detection import _DecodedRecordedFrame
        frame = np.zeros((20, 30, 3), dtype=np.uint8)
        return {offset: _DecodedRecordedFrame(frame, offset, True) for offset in offsets}, 1, 0

    def test_an_early_stop_says_how_far_the_plan_would_have_run(self) -> None:
        # A parked car is confirmed at once; a person passes 4.5 to 5.5 s later.
        event_epoch = 1_800_000_000.0
        backend = self.split_backend(event_epoch, event_epoch + 15, [])
        config = backend.detector.config
        config.event_refinement_stages = [[-0.5, 0.0, 0.5], [2.0, 2.5, 3.0], [3.5, 4.5, 5.0, 5.5], [6.0, 6.5]]
        event_at = datetime.fromtimestamp(event_epoch, timezone.utc)
        read = []
        unreadable = set()

        def decoded(sampler, path, offsets, **kwargs):
            offsets = [offset for offset in offsets if round(offset - 5.0, 3) not in unreadable]
            read.extend(round(offset - 5.0, 3) for offset in offsets)
            return self.decoded(sampler, path, offsets, **kwargs)

        def detected(*_args, **_kwargs):
            car = {"label": "car", "confidence": 0.9, "box": {"x1": 2, "y1": 2, "x2": 12, "y2": 12},
                   "incident_eligible": True, "confidence_eligible": True}
            person = {**car, "label": "person", "box": {"x1": 16, "y1": 4, "x2": 24, "y2": 18}}
            return [car, person] if 4.5 <= read[-1] <= 5.5 else [car]

        backend._detect_objects = Mock(side_effect=detected)

        def look(qualification):
            read.clear()
            result = backend.detect(event_at, qualification)
            labels = {item["label"] for item in result.objects if item.get("temporal_consensus")}
            return result.next_look() if result.next_look else None, labels

        with (
            patch("survng.app.motion_pipeline.object_detection.time.time", return_value=event_epoch + 20),
            patch.object(_EventRecordedSampler, "frames_at", decoded),
        ):
            stopped_before, labels = look({})
            settle = config.event_refinement_settle_seconds
            left_out = (6.5, event_epoch + 6.5 + settle)
            self.assertEqual((stopped_before, labels), (left_out, {"car"}))
            self.assertLess(max(read), 6.0)
            whole = {"evidence_sampling": {
                "minimum_last_offset_seconds": stopped_before[0], "second_look": True,
            }}
            self.assertEqual(look(whole), (None, {"car", "person"}))
            self.assertEqual(sorted(set(read)), [-0.5, 0.0, 0.5, 2.0, 2.5, 3.0, 3.5, 4.5, 5.0, 5.5, 6.0, 6.5])
            # An unreadable frame does not keep it from what comes after.
            unreadable.add(-0.5)
            self.assertEqual(look(whole)[1], {"car", "person"})
            self.assertEqual(sorted(set(read)), [0.0, 0.5, 2.0, 2.5, 3.0, 3.5, 4.5, 5.0, 5.5, 6.0, 6.5])
            unreadable.clear()
            # A cover that could be better, but may take no extra time.
            config.event_representative_refinement_timeout_seconds = 0.0
            self.assertEqual(look({}), (left_out, {"car"}))
            self.assertEqual(max(read), 0.5)
            # So does recording that is not there when its time is up. It will be
            # once its 10 s segment, open since +1 s, has closed and is indexed.
            row = backend.recorder.recording_rows_between.return_value[0]
            row["end_epoch"] = event_epoch + 1.0
            backend._detect_objects.side_effect = lambda *_args, **_kwargs: []
            self.assertEqual(look({}), ((6.5, event_epoch + 12.0), set()))
            backend._detect_objects.side_effect = detected
            row["end_epoch"] = event_epoch + 15
            good_cover = patch(
                "survng.app.motion_pipeline.object_detection._representative_needs_refinement",
                return_value=False,
            )
            with good_cover:
                self.assertEqual(look({})[0], left_out)
                # Without retries one stage is all that is asked for.
                config.event_refinement_retry_seconds = 0.0
                self.assertIsNone(look({})[0])
                # A plan that has run to its end left nothing out.
                config.event_refinement_retry_seconds = 0.5
                config.event_refinement_stages = [[-0.5, 0.0, 0.5]]
                self.assertIsNone(look({})[0])

    def test_empty_job_scores_each_frame_once_and_reuses_unchanged_associations(self) -> None:
        for adaptive in (True, False):
            with self.subTest(adaptive=adaptive):
                event_epoch = 1_800_000_000.0
                backend = self.split_backend(event_epoch, event_epoch + 15, [])
                backend.detector.config.event_refinement_stages = RECORDED_EVENT_FRAME_STAGES
                backend.detector.config.recorded_adaptive_sampling = adaptive
                event_at = datetime.fromtimestamp(event_epoch, timezone.utc)
                with (
                    patch("survng.app.motion_pipeline.object_detection.time.time", return_value=event_epoch + 20),
                    patch.object(_EventRecordedSampler, "frames_at", self.decoded),
                    patch.object(recorded_evidence, "_image_quality", wraps=_image_quality) as quality,
                    patch.object(recorded_evidence, "_collect_temporal_evidence",
                                 wraps=recorded_evidence._collect_temporal_evidence) as collect,
                ):
                    result = backend.detect(event_at)
                self.assertEqual(backend._detect_objects.call_count, 16)
                self.assertEqual(result.frame_captured_at_epoch, event_epoch)
                self.assertEqual(quality.call_count, 16)
                orders = [tuple(item.offset for item in call.args[0]) for call in collect.call_args_list]
                self.assertEqual(len(orders), len(set(orders)))
                self.assertEqual(len(orders[-1]), 16)

    def test_pretrigger_insert_recomputes_votes_and_preserves_scene_identity(self) -> None:
        event_epoch = 1_800_000_000.0
        backend = self.split_backend(event_epoch, event_epoch + 15, [])
        backend.detector.config.event_refinement_stages = [[-0.5, 0.0, 0.5]]
        # Adaptive inference sees the truck first, then two cars. The last
        # sample belongs at the beginning of the association timeline.
        backend._detect_objects.side_effect = [
            [detected(label, confidence, (3, 3, 19, 17))]
            for label, confidence in (("truck", .95), ("car", .8), ("car", .9))
        ]
        with (
            patch("survng.app.motion_pipeline.object_detection.time.time", return_value=event_epoch + 20),
            patch.object(_EventRecordedSampler, "frames_at", self.decoded),
            patch.object(recorded_evidence, "_image_quality", wraps=_image_quality) as quality,
        ):
            result = backend.detect(datetime.fromtimestamp(event_epoch, timezone.utc))
        car = result.objects[0]
        self.assertEqual(car["label"], "car")
        self.assertEqual(car["temporal_label_votes"], {"car": 2, "truck": 1})
        self.assertEqual(car["temporal_first_observation_offset_seconds"], -0.5)
        self.assertEqual(result.frame_captured_at_epoch, event_epoch - 0.5)
        scene = next(item for item in result.objects if item.get("status") == "scene_observations")
        self.assertEqual([item["label"] for item in scene["observations"]], ["car", "truck", "car"])
        self.assertEqual(len({item["scene_track_key"] for item in scene["observations"]}), 1)
        # Same crop across changing winners is measured once per source.
        crops = [call for call in quality.call_args_list if call.args[0].shape[:2] == (14, 16)]
        self.assertEqual(len(crops), 3)

    def test_empty_prefix_pauses_before_unindexed_stage(self) -> None:
        event_epoch = time.time() - 2.0
        event_at = datetime.fromtimestamp(event_epoch, timezone.utc)
        backend = self.split_backend(event_epoch, event_epoch + 1.0, [])
        with patch.object(_EventRecordedSampler, "frames_at", self.decoded):
            paused = backend.detect(event_at, {"refinement_split_allowed": True})
            unsplit = backend.detect(event_at, {})
        self.assertEqual(paused.resume_stage, 1)
        # The open segment started at +1s, so +6s is indexed when it closes.
        self.assertAlmostEqual(paused.resume_at, event_epoch + 12.0)
        self.assertIsNone(unsplit.resume_at)

    def test_candidate_in_prefix_keeps_one_continuous_pass(self) -> None:
        event_epoch = time.time() - 2.0
        backend = self.split_backend(
            event_epoch, event_epoch + 1.0, [detected("person", 0.3, (1, 1, 10, 10))],
        )
        with patch.object(_EventRecordedSampler, "frames_at", self.decoded):
            result = backend.detect(
                datetime.fromtimestamp(event_epoch, timezone.utc), {"refinement_split_allowed": True},
            )
        self.assertIsNone(result.resume_at)

    def test_resumed_pass_samples_only_remaining_stages(self) -> None:
        event_epoch = time.time() - 10.0
        backend = self.split_backend(event_epoch, event_epoch + 7.0, [])
        requested: list[float] = []
        at = datetime.fromtimestamp(event_epoch, timezone.utc)
        with patch.object(_EventRecordedSampler, "frames_at", self.decoded), patch.object(
            backend, "_predicted_index_epoch", return_value=time.time() + 20,
        ):
            prefix = backend.detect(at, {"refinement_split_allowed": True})
        self.assertEqual(prefix.resume_stage, 1)
        backend._detect_objects.reset_mock()

        def decoded(sampler, path, offsets, *, deadline=None, prefetch=()):
            requested.extend(offsets)
            return self.decoded(sampler, path, offsets, deadline=deadline)

        with patch.object(_EventRecordedSampler, "frames_at", decoded):
            result = backend.detect(
                at, {"refinement_split_allowed": True, "refinement_resume_stage": 1,
                     "sampled_look": prefix.sampled_look},
            )
        self.assertIsNone(result.resume_at)
        # Frame offsets are relative to the segment start at -5s.
        self.assertEqual([round(offset, 3) for offset in requested], [11.0])
        self.assertEqual(backend._detect_objects.call_count, 1)

    def test_suppressed_raw_box_cannot_furnish_a_shareable_empty_route_prefix(self) -> None:
        epoch = time.time() - 2.0
        box = dict(detected("car", .12, (1, 1, 10, 10)), temporal_candidate_eligible=False,
                   confidence_eligible=False, incident_eligible=False)
        backend = self.split_backend(epoch, epoch + 1.0, [box])
        with patch.object(_EventRecordedSampler, "frames_at", self.decoded):
            result = backend.detect(datetime.fromtimestamp(epoch, timezone.utc), {
                "refinement_split_allowed": True, "route_requested_window": [epoch, epoch],
            })
        self.assertIsNone(result.resume_at)
        self.assertTrue(result.had_raw_observations)
        self.assertIsNone(result.sampled_window)

    def test_route_prefix_needs_a_versioned_empty_detector_result(self) -> None:
        epoch = round(time.time() - 10.0, 6)
        for version, expected_calls in ((None, 2), (1, 2), (2, 2)):
            with self.subTest(version=version), patch.object(_EventRecordedSampler, "frames_at", self.decoded):
                backend = self.split_backend(epoch, epoch + 7, [])
                result = backend.detect(datetime.fromtimestamp(epoch, timezone.utc), {
                    "refinement_split_allowed": True, "refinement_resume_stage": 1,
                    "route_sampled_offsets": [0], "route_sampled_offsets_version": version,
                    "route_requested_window": [epoch, epoch],
                })
                self.assertEqual(backend._detect_objects.call_count, expected_calls)
                self.assertFalse(result.had_raw_observations)
                self.assertIsNotNone(result.sampled_window)

    def test_resume_revalidates_prefix_clocks_and_the_executing_sampling_policy(self):
        epoch = round(time.time() - 10, 6)
        at = datetime.fromtimestamp(epoch, timezone.utc)
        for route in (False, True):
            for change in ("none", "clock", "shift", "threshold", "stages", "midflight"):
                with self.subTest(route=route, change=change), patch.object(
                    _EventRecordedSampler, "frames_at", self.decoded,
                ):
                    backend = self.split_backend(epoch, epoch + 7, [])
                    row = backend.recorder.recording_rows_between.return_value[0]
                    original = row["path"]
                    withdrawn = set()
                    backend.recorder.recording_time_uncertain = lambda path: str(path) in withdrawn
                    q = {"refinement_split_allowed": True}
                    if route:
                        q["route_requested_window"] = [epoch, epoch]
                    with patch.object(backend, "_predicted_index_epoch", return_value=time.time() + 20):
                        prefix = backend.detect(at, q)
                    self.assertEqual(prefix.resume_stage, 1)
                    self.assertEqual(backend._detect_objects.call_count, 1)
                    q.update(refinement_resume_stage=1, sampled_look=json.loads(json.dumps(prefix.sampled_look)))
                    rows = backend.recorder.recording_rows_between.return_value
                    rows.append(dict(row, path="fresh.mp4", start_epoch=epoch + 1))
                    row["end_epoch"] = epoch + 1
                    if change == "clock":
                        withdrawn.add(original)
                        rows.pop(0)
                        rows[0]["start_epoch"] = epoch - 5
                    elif change == "shift":
                        row["start_epoch"] += .4
                    elif change == "threshold":
                        backend.detector.config.event_candidate_confidence_threshold = .21
                    elif change == "stages":
                        backend.detector.config.event_refinement_stages = [[0, .5], [6]]
                    elif change == "midflight":
                        def expire(*args, **kwargs):
                            withdrawn.add(original)
                            return []
                        backend._detect_objects.side_effect = expire
                    result = backend.detect(at, q)
                    self.assertEqual(backend._detect_objects.call_count, {
                        "none": 2, "clock": 3, "shift": 3, "threshold": 3, "stages": 4, "midflight": 2,
                    }[change])
                    if change == "midflight":
                        self.assertIsNotNone(result.sampling_failure)
                        self.assertIsNone(result.sampled_window)
                        self.assertFalse(result.sampled_offsets)
                    else:
                        self.assertIsNone(result.sampling_failure)
                        self.assertEqual(result.sampled_window is not None, route)

    def test_scene_readiness_requires_all_offsets_and_a_completed_fragment(self):
        first = dict(path="first.mp4", start_epoch=990, end_epoch=1000)
        last = dict(path="last.mp4", start_epoch=1000, end_epoch=1005.25, open=True)
        backend = self.backend([first])
        recorder = backend.recorder
        recorder.open_recording = Mock(return_value=last)
        recorder.recording_time_uncertain = Mock(return_value=False)
        recorder.recording_at = Mock(side_effect=AssertionError("unexpected discovery"))
        self.assertTrue(backend.scene_evidence_ready(1000, 990, 1005))
        self.assertFalse(recorder.recording_rows_between.call_args.kwargs["discover_missing"])
        recorder.open_recording.assert_called_once()
        last["end_epoch"] = 1005.24
        self.assertFalse(backend.scene_evidence_ready(1000, 990, 1005))
        last.update(open=False, end_epoch=1005)
        self.assertFalse(backend.scene_evidence_ready(1000, 990, 1005))
        last["end_epoch"] = 1006
        self.assertTrue(backend.scene_evidence_ready(1000, 990, 1005))
        first["end_epoch"] = 999.5  # Only the near-trigger sample at -0.5 is missing.
        self.assertFalse(backend.scene_evidence_ready(1000, 990, 1005))
        first["end_epoch"] = 1000
        recorder.recording_time_uncertain.return_value = True
        self.assertFalse(backend.scene_evidence_ready(1000, 990, 1005))

    def test_scene_work_has_no_recorded_readiness(self) -> None:
        backend = self.backend([{"start_epoch": 988.0, "end_epoch": 998.0}])
        event_at = datetime.fromtimestamp(1000.0, timezone.utc)
        self.assertIsNone(backend.recorded_evidence_ready_at(event_at, {"scene_discovery": True}))
        self.assertIsNone(backend.recorded_evidence_ready_at(event_at, {"scene_confirmation": True}))


if __name__ == "__main__":
    unittest.main()
