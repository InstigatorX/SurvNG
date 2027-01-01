from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

import numpy as np

from survng.app.config import CameraConfig, DetectionZone
from survng.app.object_activity import ObjectActivityAttributor
from survng.app.stationary_policy import SCENE_MEMORY_MIN_KNOWN_SECONDS_BALANCED
from survng.app.motion_pipeline import MotionDecisionHandler
from survng.app.motion_pipeline.decision_handler import motion_correlated_objects
from survng.app.motion_pipeline.object_detection import RecordedDetectionResult
from survng.app.zones import apply_depth_zone_filters, apply_detection_zones


class RecordingEventStore:
    def __init__(self) -> None:
        self.payload: dict | None = None
        self.audit_payload: dict | None = None

    def add_event(self, **payload):
        self.payload = payload
        return {"id": 42, **payload}

    def add_motion_audit(self, **payload):
        self.audit_payload = payload
        return {"id": 7, **payload}


class MotionDecisionHandlerTest(unittest.TestCase):
    def test_off_frame_evidence_uses_its_detection_frame_geometry(self) -> None:
        events = RecordingEventStore()
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        detected = {
            "label": "person",
            "incident_eligible": True,
            "snapshot_visible": False,
            "box": {"x1": 100, "y1": 20, "x2": 140, "y2": 60},
            "detection_frame_width": 200,
            "detection_frame_height": 100,
            "temporal_track_observations": 2,
            "temporal_robust_new_appearance": True,
        }
        handler = MotionDecisionHandler(
            camera_id="gate",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (
                frame,
                [detected],
                "recording.mp4",
            ),
            snapshot_writer=lambda _frame, _event_at: "snapshot.jpg",
            object_serializer=json.dumps,
        )

        outcome = handler.handle(
            "adaptive/visual_backup",
            "backup",
            datetime(2026, 8, 1, 22, 10, tzinfo=timezone.utc),
            {"features": {"motion_regions": [[0.45, 0.1, 0.75, 0.7]]}},
            require_eligible_object=True,
            require_motion_correlation=True,
        )

        self.assertEqual(outcome.event_id, 42)
        self.assertEqual(outcome.detected_objects, ())
        self.assertEqual(outcome.motion_correlation["new_appearance_match_count"], 1)
        stored = json.loads(events.payload["objects_json"])
        stored_person = next(item for item in stored if item.get("label") == "person")
        self.assertFalse(stored_person["snapshot_visible"])
        self.assertEqual(stored_person["detection_frame_width"], 200)
        self.assertEqual(stored_person["motion_correlation"], "appearance")

    def test_depth_attribution_shadow_is_decision_scoped_and_preserves_result(self) -> None:
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        detected = {
            "label": "person",
            "incident_eligible": True,
            "box": {"x1": 20, "y1": 20, "x2": 40, "y2": 40},
            "depth_stats": {"median_m": 4.0},
            "frame_offset_s": 0.5,
            "temporal_sample_count": 1,
            "temporal_track_observations": 2,
        }

        correlated, summary = motion_correlated_objects(
            frame,
            [detected],
            {"features": {"motion_regions": [[0.1, 0.1, 0.5, 0.5]]}},
            depth_attribution_mode="shadow",
        )

        self.assertEqual(correlated, [])
        self.assertFalse(detected["incident_eligible"])
        self.assertEqual(detected["depth_attribution"], {
            "mode": "shadow",
            "decision_scoped": True,
            "median_m": 4.0,
            "valid_depth": True,
            "near_depth": True,
            "maximum_m": 10.0,
            "alignment_reliable": True,
            "spatial_match": True,
            "stable_geometry": False,
            "normal_motion_correlated": False,
            "would_admit": True,
            "provenance": {"frame_offset_s": 0.5, "temporal_sample_count": 1},
        })
        self.assertEqual(summary["correlated_object_count"], 0)

    def test_depth_attribution_is_off_by_default(self) -> None:
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        detected = {
            "label": "person",
            "incident_eligible": True,
            "box": {"x1": 20, "y1": 20, "x2": 40, "y2": 40},
            "depth_stats": {"median_m": 4.0},
        }

        motion_correlated_objects(
            frame,
            [detected],
            {"features": {"motion_regions": [[0.1, 0.1, 0.5, 0.5]]}},
        )

        self.assertNotIn("depth_attribution", detected)

    def test_route_duplicate_does_not_publish_or_start_downstream_side_effects(self) -> None:
        events = Mock()
        events.add_event.return_value = {"id": 42, "created": False}
        published: list[tuple[str, dict]] = []
        admitted = Mock()
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        handler = MotionDecisionHandler(
            camera_id="upper-garage",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (
                frame,
                [{"label": "car", "confidence": 0.9, "incident_eligible": True}],
                "recording.mp4",
            ),
            snapshot_writer=lambda _frame, _at: "alternate.webp",
            object_serializer=json.dumps,
            event_callback=lambda kind, payload: published.append((kind, payload)),
            route_admission_callback=admitted,
        )
        qualification = {"features": {"route_detection_watch": {
            "source_camera_id": "lower-garage",
            "source_event_id": 99,
            "origin_camera_id": "gate",
            "origin_event_id": 10,
        }}}

        outcome = handler.handle(
            "adaptive/visual_backup",
            "backup",
            datetime(2026, 8, 27, 21, 13, tzinfo=timezone.utc),
            qualification,
            require_eligible_object=True,
        )

        self.assertIsNone(outcome.event_id)
        self.assertFalse(outcome.object_detected)
        self.assertEqual(outcome.rejection_reason, "route_target_already_admitted")
        add_kwargs = events.add_event.call_args.kwargs
        self.assertEqual(add_kwargs["route_origin_camera_id"], "gate")
        self.assertEqual(add_kwargs["route_origin_event_id"], 10)
        admitted.assert_called_once_with("upper-garage", "gate", 10)
        self.assertEqual(published, [])

    def test_same_intent_route_replay_recovers_canonical_event_refinement(self) -> None:
        events = Mock()
        events.add_event.return_value = {
            "id": 42,
            "created": False,
            "canonical_detection_intent_id": "route:gate:upper-garage:10",
        }
        published: list[tuple[str, dict]] = []
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        result = RecordedDetectionResult(
            frame=frame,
            objects=[{"label": "car", "confidence": 0.9, "incident_eligible": True}],
            recording_path="recording.mp4",
            timings_ms={},
            refinement_pending=True,
        )
        handler = MotionDecisionHandler(
            camera_id="upper-garage",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: result,
            snapshot_writer=lambda _frame, _at: "replayed.webp",
            object_serializer=json.dumps,
            event_callback=lambda kind, payload: published.append((kind, payload)),
        )
        qualification = {
            "detection_intent_id": "route:gate:upper-garage:10",
            "features": {"route_detection_watch": {
                "origin_camera_id": "gate",
                "origin_event_id": 10,
            }},
        }

        outcome = handler.handle(
            "adaptive/visual_backup",
            "backup",
            datetime(2026, 8, 27, 21, 13, tzinfo=timezone.utc),
            qualification,
            require_eligible_object=True,
        )

        self.assertIsNone(outcome.event_id)
        self.assertEqual(outcome.refinement_event_id, 42)
        self.assertTrue(outcome.refinement_pending)
        self.assertEqual(outcome.rejection_reason, "route_target_already_admitted")
        self.assertEqual(published, [])

    def test_competing_route_duplicate_cannot_refine_winning_event(self) -> None:
        events = Mock()
        events.add_event.return_value = {
            "id": 42,
            "created": False,
            "canonical_detection_intent_id": "route:gate:upper-garage:winner",
        }
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        result = RecordedDetectionResult(
            frame=frame,
            objects=[{"label": "car", "confidence": 0.9, "incident_eligible": True}],
            recording_path="recording.mp4",
            timings_ms={},
            refinement_pending=True,
        )
        handler = MotionDecisionHandler(
            camera_id="upper-garage",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: result,
            snapshot_writer=lambda _frame, _at: "alternate.webp",
            object_serializer=json.dumps,
        )
        qualification = {
            "detection_intent_id": "route:gate:upper-garage:alternate",
            "features": {"route_detection_watch": {
                "origin_camera_id": "gate",
                "origin_event_id": 10,
            }},
        }

        outcome = handler.handle(
            "adaptive/visual_backup",
            "backup",
            datetime(2026, 8, 27, 21, 13, tzinfo=timezone.utc),
            qualification,
            require_eligible_object=True,
        )

        self.assertIsNone(outcome.event_id)
        self.assertIsNone(outcome.refinement_event_id)
        self.assertFalse(outcome.refinement_pending)

    def test_winning_route_event_can_still_receive_refined_evidence(self) -> None:
        events = Mock()
        published: list[tuple[str, dict]] = []
        admitted = Mock()
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        handler = MotionDecisionHandler(
            camera_id="upper-garage",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (
                frame,
                [{"label": "car", "confidence": 0.94, "incident_eligible": True}],
                "recording.mp4",
            ),
            snapshot_writer=lambda _frame, _at: "refined.webp",
            object_serializer=json.dumps,
            event_callback=lambda kind, payload: published.append((kind, payload)),
            route_admission_callback=admitted,
        )
        qualification = {"features": {"route_detection_watch": {
            "origin_camera_id": "gate",
            "origin_event_id": 10,
        }}}

        outcome = handler.refine(
            "adaptive/visual_backup",
            "backup",
            datetime(2026, 8, 27, 21, 13, tzinfo=timezone.utc),
            qualification,
            existing_event_id=42,
            require_eligible_object=True,
        )

        self.assertTrue(outcome.object_detected)
        self.assertEqual(outcome.event_id, 42)
        events.add_event.assert_not_called()
        events.refine_event_evidence.assert_called_once()
        admitted.assert_called_once_with("upper-garage", "gate", 10)
        self.assertEqual([kind for kind, _payload in published], ["object"])

    def test_empty_refinement_publishes_incident_correction(self) -> None:
        events = Mock()
        published = []
        handler = MotionDecisionHandler(
            camera_id="gate", events=events,
            detection_provider=lambda _at, _qualification=None: (np.zeros((100, 100, 3), dtype=np.uint8), [], "recording.mp4"),
            snapshot_writer=lambda _frame, _at: "refined.webp",
            object_serializer=json.dumps,
            event_callback=lambda kind, payload: published.append((kind, payload)),
        )
        outcome = handler.refine("motion", "test", datetime(2026, 9, 13, tzinfo=timezone.utc), {}, existing_event_id=42)
        self.assertFalse(outcome.object_detected)
        events.refine_event_evidence.assert_called_once()
        self.assertEqual(published, [("incident_update", {
            "event_id": 42, "camera_id": "gate", "updated": True, "reason": "evidence_refined",
        })])

    def test_refinement_whose_frame_was_not_kept_reports_no_snapshot(self) -> None:
        for kept, expected in ((True, ""), (False, "refined.webp")):
            with self.subTest(cover_kept=kept):
                events = Mock()
                events.refine_event_evidence.return_value = {"id": 42, **({"cover_kept": True} if kept else {})}
                handler = MotionDecisionHandler(
                    camera_id="gate", events=events,
                    detection_provider=lambda _at, _qualification=None: (
                        np.zeros((100, 100, 3), dtype=np.uint8), [], "recording.mp4"),
                    snapshot_writer=lambda _frame, _at: "refined.webp",
                    object_serializer=json.dumps,
                )
                outcome = handler.refine(
                    "motion", "test", datetime(2026, 9, 13, tzinfo=timezone.utc), {}, existing_event_id=42)
                self.assertEqual(outcome.snapshot_path, expected)

    def test_outcome_of_a_refinement_whose_frame_was_not_kept_lists_no_objects(self) -> None:
        # The store deleted that frame; its boxes describe no picture that exists.
        person = {"label": "person", "confidence": 0.31, "box": {"x1": 1, "y1": 1, "x2": 9, "y2": 9}}
        for kept, listed in ((True, []), (False, ["person"])):
            with self.subTest(cover_kept=kept):
                events = Mock()
                events.refine_event_evidence.return_value = {"id": 42, **({"cover_kept": True} if kept else {})}
                handler = MotionDecisionHandler(
                    camera_id="gate", events=events,
                    detection_provider=lambda _at, _qualification=None: (
                        np.zeros((100, 100, 3), dtype=np.uint8), [dict(person)], "recording.mp4"),
                    snapshot_writer=lambda _frame, _at: "refined.webp",
                    object_serializer=json.dumps,
                )
                outcome = handler.refine(
                    "motion", "test", datetime(2026, 9, 13, tzinfo=timezone.utc), {}, existing_event_id=42)
                self.assertEqual([item["label"] for item in outcome.detected_objects], listed)

    def test_failed_refinement_preserves_existing_provisional_evidence(self) -> None:
        events = Mock()
        snapshot_writer = Mock()
        failed = RecordedDetectionResult(
            frame=None,
            objects=[{"status": "detector_unavailable", "error": "busy"}],
            recording_path="",
            timings_ms={"workflow_ms": 1.0},
        )
        handler = MotionDecisionHandler(
            camera_id="gate",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: failed,
            snapshot_writer=snapshot_writer,
            object_serializer=json.dumps,
        )

        outcome = handler.refine(
            "onvif/motion",
            "motion",
            datetime(2026, 8, 15, 12, 0, tzinfo=timezone.utc),
            {},
            existing_event_id=42,
        )

        self.assertEqual(outcome.event_id, 42)
        self.assertIsNone(outcome.object_detected)
        self.assertEqual(outcome.rejection_reason, "refinement_unavailable_preserved")
        snapshot_writer.assert_not_called()
        events.refine_event_evidence.assert_not_called()

    def test_empty_recorded_refinement_cannot_replace_existing_cover(self) -> None:
        events = Mock()
        promoter = Mock()
        result = RecordedDetectionResult(
            frame=np.zeros((1080, 1920, 3), dtype=np.uint8),
            objects=[],
            recording_path="main.mp4",
            timings_ms={},
            frame_captured_at_epoch=1004.0,
            frame_source="recorded_main",
            frame_timestamp_exact=True,
        )
        handler = MotionDecisionHandler(
            camera_id="lower-garage",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: result,
            snapshot_writer=lambda _frame, _at: "empty-main.webp",
            object_serializer=json.dumps,
            refinement_cover_promoter=promoter,
        )

        outcome = handler.refine(
            "adaptive/visual_backup",
            "backup",
            datetime.fromtimestamp(1000.0, timezone.utc),
            {"features": {"motion_regions": [[0.1, 0.1, 0.3, 0.3]]}},
            existing_event_id=42,
            require_eligible_object=True,
            require_motion_correlation=True,
        )

        self.assertEqual(outcome.event_id, 42)
        self.assertFalse(outcome.object_detected)
        self.assertEqual(outcome.rejection_reason, "no_eligible_object")
        self.assertFalse(outcome.cover_promoted)
        events.refine_event_evidence.assert_not_called()
        promoter.assert_not_called()

    def test_uncorrelated_refinement_can_promote_compatible_cover_without_changing_decision(self) -> None:
        events = Mock()
        promoter = Mock(return_value={"id": 42})
        published = []
        writes = []
        captured_at = datetime(2026, 8, 15, 19, 8, 42, tzinfo=timezone.utc)
        result = RecordedDetectionResult(
            frame=np.zeros((1080, 1920, 3), dtype=np.uint8),
            objects=[{
                "label": "person",
                "confidence": 0.91,
                "confidence_eligible": True,
                "zone_eligible": True,
                "incident_eligible": True,
                "temporal_consensus": True,
                "temporal_track_observations": 3,
                "temporal_center_displacement_ratio": 0.001,
                "temporal_center_path_ratio": 0.002,
                "box": {"x1": 1400, "y1": 200, "x2": 1700, "y2": 900},
            }],
            recording_path="main.mp4",
            timings_ms={},
            frame_captured_at_epoch=captured_at.timestamp(),
            frame_source="recorded_main",
            frame_timestamp_exact=True,
        )
        handler = MotionDecisionHandler(
            camera_id="back-right",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: result,
            snapshot_writer=lambda _frame, at: writes.append(at) or "main.webp",
            object_serializer=json.dumps,
            event_callback=lambda kind, payload: published.append((kind, payload)),
            spatial_alignment={"mode": "auto", "reliable": False, "confidence": 0.0},
            refinement_cover_promoter=promoter,
        )

        outcome = handler.refine(
            "adaptive/visual_backup",
            "backup",
            datetime(2026, 8, 15, 19, 8, 37, tzinfo=timezone.utc),
            {"cover_only": True, "features": {"motion_regions": [[0.5, 0.4, 0.8, 0.8]]}},
            existing_event_id=42,
            require_eligible_object=True,
            require_motion_correlation=True,
        )

        self.assertFalse(outcome.object_detected)
        self.assertEqual(outcome.rejection_reason, "object_not_motion_correlated")
        self.assertTrue(outcome.cover_promoted)
        self.assertEqual(writes, [captured_at])
        kwargs = promoter.call_args.kwargs
        self.assertEqual(kwargs["frame_width"], 1920)
        self.assertEqual(kwargs["captured_at"], captured_at.timestamp())
        self.assertFalse(kwargs["cover_objects"][0]["incident_eligible"])
        self.assertEqual(published[0][0], "incident_update")
        events.refine_event_evidence.assert_not_called()

    def test_cover_promotion_failure_does_not_retry_completed_security_decision(self) -> None:
        result = RecordedDetectionResult(
            frame=np.zeros((1080, 1920, 3), dtype=np.uint8),
            objects=[{
                "label": "person",
                "confidence": 0.9,
                "incident_eligible": True,
                "temporal_consensus": True,
                "temporal_track_observations": 3,
                "temporal_center_displacement_ratio": 0.0,
                "temporal_center_path_ratio": 0.0,
                "box": {"x1": 200, "y1": 100, "x2": 500, "y2": 900},
            }],
            recording_path="main.mp4",
            timings_ms={},
            frame_captured_at_epoch=1004.0,
            frame_source="recorded_main",
        )
        handler = MotionDecisionHandler(
            camera_id="back-right",
            events=Mock(),
            detection_provider=lambda _event_at, _qualification=None: result,
            snapshot_writer=lambda _frame, _at: "main.webp",
            object_serializer=json.dumps,
            spatial_alignment={"mode": "auto", "reliable": False},
            refinement_cover_promoter=Mock(side_effect=OSError("storage busy")),
        )

        with self.assertLogs("survng.app.motion_pipeline.decision_handler", level="ERROR"):
            outcome = handler.refine(
                "adaptive/visual_backup",
                "backup",
                datetime.fromtimestamp(1000.0, timezone.utc),
                {"cover_only": True, "features": {"motion_regions": []}},
                existing_event_id=42,
                require_eligible_object=True,
                require_motion_correlation=True,
            )

        self.assertFalse(outcome.object_detected)
        self.assertEqual(outcome.rejection_reason, "object_not_motion_correlated")
        self.assertEqual(
            outcome.cover_promotion_reason,
            "refinement_cover_promotion_failed",
        )

    def test_handler_marks_evidence_pending_while_refinement_continues(self) -> None:
        events = RecordingEventStore()
        frame = np.zeros((40, 40, 3), dtype=np.uint8)
        result = RecordedDetectionResult(
            frame=frame,
            objects=[{"label": "person", "confidence": 0.9, "incident_eligible": True}],
            recording_path="recording.mp4",
            timings_ms={},
            refinement_pending=True,
        )
        handler = MotionDecisionHandler(
            camera_id="front-door",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: result,
            snapshot_writer=lambda _frame, _at: "snapshot.webp",
            object_serializer=json.dumps,
        )

        handler.handle(
            "onvif/motion",
            "motion",
            datetime(2026, 8, 8, 12, 0, tzinfo=timezone.utc),
            {},
        )

        stored = json.loads(events.payload["objects_json"])
        self.assertIn("face_evidence_pending", {item.get("status") for item in stored})

    def test_disabled_object_activity_does_not_evaluate_or_learn(self) -> None:
        events = RecordingEventStore()
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        detected = {
            "label": "car",
            "confidence": 0.91,
            "incident_eligible": True,
            "box": {"x1": 10, "y1": 10, "x2": 40, "y2": 40},
            "detection_frame_width": 100,
            "detection_frame_height": 100,
            "temporal_consensus": True,
            "temporal_track_observations": 4,
            "temporal_center_displacement_ratio": 0.001,
            "temporal_center_path_ratio": 0.003,
        }
        attributor = ObjectActivityAttributor("off")
        handler = MotionDecisionHandler(
            camera_id="front-door",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (frame, [detected], "recording.mp4"),
            snapshot_writer=lambda _frame, _event_at: "snapshot.webp",
            object_serializer=json.dumps,
            activity_attributor=attributor,
        )

        outcome = handler.handle(
            "onvif/motion",
            "motion",
            datetime(2026, 8, 8, 5, 0, tzinfo=timezone.utc),
            {},
        )

        self.assertIsNone(outcome.object_activity)
        self.assertEqual(attributor.status()["evaluated"], 0)
        self.assertEqual(attributor.status()["scene_context_memory_entries"], 0)
        stored = json.loads(events.payload["objects_json"])
        self.assertNotIn("activity_role", stored[0])

    def test_object_activity_context_is_persisted_but_not_incident_eligible(self) -> None:
        events = RecordingEventStore()
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        detected = {
            "label": "car",
            "confidence": 0.91,
            "incident_eligible": True,
            "box": {"x1": 10, "y1": 10, "x2": 40, "y2": 40},
            "detection_frame_width": 100,
            "detection_frame_height": 100,
            "temporal_consensus": True,
            "temporal_track_observations": 4,
            "temporal_pretrigger_observations": 2,
            "temporal_posttrigger_observations": 2,
            "temporal_center_displacement_ratio": 0.001,
            "temporal_center_path_ratio": 0.003,
        }
        attributor = ObjectActivityAttributor("enforce")
        event_at = datetime(2026, 8, 8, 5, 0, tzinfo=timezone.utc)
        for index in range(2):
            attributor.admit(
                [detected],
                {},
                event_key=f"prior-{index}",
                # Known for the minimum known time by the event.
                observed_at_epoch=event_at.timestamp() - SCENE_MEMORY_MIN_KNOWN_SECONDS_BALANCED + index * 60,
            )
        handler = MotionDecisionHandler(
            camera_id="front-door",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (frame, [detected], "recording.mp4"),
            snapshot_writer=lambda _frame, _event_at: "snapshot.webp",
            object_serializer=json.dumps,
            activity_attributor=attributor,
        )

        outcome = handler.handle(
            "onvif/motion",
            "motion",
            event_at,
            {},
        )

        assert outcome.event_id == 42
        assert outcome.object_detected is True
        assert outcome.object_activity is not None
        assert outcome.object_activity["scene_context"] == 1
        stored = json.loads(events.payload["objects_json"])
        assert stored[0]["activity_role"] == "scene_context"
        assert stored[0]["incident_eligible"] is False
        assert detected["incident_eligible"] is True

    def test_handler_dispatches_detection_persists_event_and_publishes_outputs(self) -> None:
        events = RecordingEventStore()
        published = []
        frame = np.zeros((20, 30, 3), dtype=np.uint8)
        qualification = {"borderline_candidate": True, "would_suppress": True}
        snapshot_times = []
        handler = MotionDecisionHandler(
            camera_id="gate",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (
                frame,
                [{"label": "car", "confidence": 0.8, "incident_eligible": True}],
                "recording.mp4",
            ),
            snapshot_writer=lambda value, event_at: (
                snapshot_times.append(event_at) or ("snapshot.jpg" if value is frame else "")
            ),
            object_serializer=lambda objects: json.dumps(objects, separators=(",", ":")),
            event_callback=lambda event_type, payload: published.append((event_type, payload)),
        )

        outcome = handler.handle(
            "onvif/motion",
            "motion",
            datetime(2026, 7, 25, 18, 0, tzinfo=timezone.utc),
            qualification,
        )

        self.assertEqual(outcome.event_id, 42)
        self.assertEqual(outcome.snapshot_path, "snapshot.jpg")
        self.assertTrue(outcome.object_detected)
        self.assertTrue(qualification["rescued_by_object"])
        self.assertTrue(qualification["effective_accepted"])
        self.assertFalse(qualification["would_suppress"])
        self.assertEqual(events.payload["camera_id"], "gate")
        self.assertEqual(events.payload["recording_path"], "recording.mp4")
        self.assertEqual(snapshot_times, [datetime(2026, 7, 25, 18, 0, tzinfo=timezone.utc)])
        self.assertIn("processed_at", qualification)
        self.assertIn("object_detection_workflow_ms", qualification)
        self.assertNotIn("object_detection_duration_ms", qualification)
        self.assertIn("event_processing_delay_seconds", qualification)
        stored_objects = json.loads(events.payload["objects_json"])
        self.assertEqual(stored_objects[0]["label"], "car")
        self.assertEqual(stored_objects[-1]["status"], "motion_qualification")
        self.assertEqual([event_type for event_type, _payload in published], ["incident", "object"])

    def test_handler_records_missing_frame_without_publishing_object(self) -> None:
        events = RecordingEventStore()
        published = []
        handler = MotionDecisionHandler(
            camera_id="foyer",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (None, [{"label": "stale"}], ""),
            snapshot_writer=lambda _frame, _event_at: self.fail("snapshot writer should not run"),
            object_serializer=json.dumps,
            event_callback=lambda event_type, payload: published.append((event_type, payload)),
        )

        outcome = handler.handle(
            "onvif/motion",
            "motion",
            datetime(2026, 7, 25, 18, 0, tzinfo=timezone.utc),
            {},
        )

        self.assertIsNone(outcome.object_detected)
        self.assertEqual(json.loads(events.payload["objects_json"])[0]["status"], "no_recorded_frame")
        self.assertEqual([event_type for event_type, _payload in published], ["incident"])

    def test_verification_without_eligible_object_does_not_create_incident(self) -> None:
        events = RecordingEventStore()
        published = []
        frame = np.zeros((20, 30, 3), dtype=np.uint8)
        qualification = {
            "suppression_verification_candidate": True,
            "effective_accepted": True,
            "would_suppress": True,
        }
        handler = MotionDecisionHandler(
            camera_id="gate",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (frame, [], "recording.mp4"),
            snapshot_writer=lambda _frame, _event_at: "verification.jpg",
            object_serializer=json.dumps,
            event_callback=lambda event_type, payload: published.append((event_type, payload)),
        )

        outcome = handler.handle(
            "onvif/motion",
            "motion",
            datetime(2026, 7, 25, 18, 0, tzinfo=timezone.utc),
            qualification,
            require_eligible_object=True,
        )

        self.assertIsNone(outcome.event_id)
        self.assertEqual(outcome.snapshot_path, "verification.jpg")
        self.assertFalse(outcome.object_detected)
        self.assertFalse(qualification["suppression_verification_rescued"])
        self.assertFalse(qualification["effective_accepted"])
        self.assertTrue(qualification["would_suppress"])
        self.assertIsNone(events.payload)
        self.assertEqual(published, [])

    def test_handler_reports_detector_failure_as_not_run(self) -> None:
        events = RecordingEventStore()
        frame = np.zeros((20, 30, 3), dtype=np.uint8)
        handler = MotionDecisionHandler(
            camera_id="gate",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (
                frame,
                [{"status": "detector_unavailable", "error": "worker timed out"}],
                "recording.mp4",
            ),
            snapshot_writer=lambda _frame, _event_at: "snapshot.jpg",
            object_serializer=json.dumps,
        )

        outcome = handler.handle(
            "onvif/motion",
            "motion",
            datetime(2026, 7, 25, 18, 0, tzinfo=timezone.utc),
            {},
        )

        self.assertIsNone(outcome.object_detected)
        self.assertEqual(json.loads(events.payload["objects_json"])[0]["status"], "detector_unavailable")

    def test_ema_rescue_rejects_stationary_object_unrelated_to_motion(self) -> None:
        events = RecordingEventStore()
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        handler = MotionDecisionHandler(
            camera_id="front-door",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (
                frame,
                [{
                    "label": "car",
                    "confidence": 0.9,
                    "incident_eligible": True,
                    "box": {"x1": 70, "y1": 70, "x2": 90, "y2": 90},
                    "temporal_center_displacement_ratio": 0.001,
                    "temporal_center_path_ratio": 0.002,
                }],
                "recording.mp4",
            ),
            snapshot_writer=lambda _frame, _event_at: "snapshot.jpg",
            object_serializer=json.dumps,
        )
        qualification = {"features": {"motion_regions": [[0.1, 0.1, 0.3, 0.3]]}}

        outcome = handler.handle(
            "adaptive/visual_backup",
            "backup",
            datetime(2026, 7, 25, 18, 0, tzinfo=timezone.utc),
            qualification,
            require_eligible_object=True,
            require_motion_correlation=True,
        )

        self.assertEqual(outcome.event_id, 42)
        self.assertFalse(outcome.detected_objects[0]["alert_eligible"])
        self.assertTrue(outcome.object_detected)
        self.assertEqual(outcome.rejection_reason, "")
        self.assertEqual(outcome.motion_correlation["eligible_object_count"], 1)
        self.assertEqual(outcome.motion_correlation["correlated_object_count"], 0)
        self.assertIsNotNone(events.payload)

    def test_ema_rescue_accepts_spatially_correlated_object(self) -> None:
        events = RecordingEventStore()
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        handler = MotionDecisionHandler(
            camera_id="gate",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (
                frame,
                [{
                    "label": "car",
                    "confidence": 0.9,
                    "incident_eligible": True,
                    "box": {"x1": 25, "y1": 20, "x2": 50, "y2": 50},
                }],
                "recording.mp4",
            ),
            snapshot_writer=lambda _frame, _event_at: "snapshot.jpg",
            object_serializer=json.dumps,
        )
        qualification = {"features": {"motion_regions": [[0.1, 0.1, 0.3, 0.3]]}}

        outcome = handler.handle(
            "adaptive/visual_backup",
            "backup",
            datetime(2026, 7, 25, 18, 0, tzinfo=timezone.utc),
            qualification,
            require_eligible_object=True,
            require_motion_correlation=True,
        )

        self.assertEqual(outcome.event_id, 42)
        self.assertTrue(outcome.object_detected)
        self.assertEqual(outcome.detected_objects[0]["motion_correlation"], "spatial")

    def test_untrusted_main_sub_alignment_fails_open_without_temporal_evidence(self) -> None:
        events = RecordingEventStore()
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        handler = MotionDecisionHandler(
            camera_id="gate",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (
                frame,
                [{
                    "label": "person",
                    "confidence": 0.9,
                    "incident_eligible": True,
                    "box": {"x1": 70, "y1": 70, "x2": 90, "y2": 95},
                }],
                "recording.mp4",
            ),
            snapshot_writer=lambda _frame, _event_at: "snapshot.jpg",
            object_serializer=json.dumps,
            spatial_alignment={
                "mode": "auto",
                "reliable": False,
                "confidence": 0.0,
            },
        )

        outcome = handler.handle(
            "adaptive/visual_backup",
            "backup",
            datetime(2026, 8, 10, 12, 0, tzinfo=timezone.utc),
            {"features": {"motion_regions": [[0.1, 0.1, 0.3, 0.3]]}},
            require_eligible_object=True,
            require_motion_correlation=True,
        )

        self.assertEqual(outcome.event_id, 42)
        self.assertEqual(
            outcome.detected_objects[0]["motion_correlation"],
            "alignment_unverified",
        )
        self.assertFalse(outcome.motion_correlation["alignment_reliable"])

    def test_untrusted_alignment_still_rejects_temporally_stationary_object(self) -> None:
        events = RecordingEventStore()
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        handler = MotionDecisionHandler(
            camera_id="gate",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (
                frame,
                [{
                    "label": "car",
                    "confidence": 0.96,
                    "incident_eligible": True,
                    "box": {"x1": 60, "y1": 50, "x2": 90, "y2": 85},
                    "temporal_track_observations": 3,
                    "temporal_center_displacement_ratio": 0.001,
                    "temporal_center_path_ratio": 0.002,
                    "temporal_newly_appeared": False,
                }],
                "recording.mp4",
            ),
            snapshot_writer=lambda _frame, _event_at: "snapshot.jpg",
            object_serializer=json.dumps,
            spatial_alignment={"mode": "untrusted", "reliable": False},
        )

        outcome = handler.handle(
            "adaptive/visual_backup",
            "backup",
            datetime(2026, 8, 10, 12, 0, tzinfo=timezone.utc),
            {"features": {"motion_regions": [[0.6, 0.5, 0.9, 0.85]]}},
            require_eligible_object=True,
            require_motion_correlation=True,
        )

        self.assertEqual(outcome.event_id, 42)
        self.assertFalse(outcome.detected_objects[0]["alert_eligible"])
        self.assertEqual(outcome.rejection_reason, "")

    def test_ema_rescue_rejects_spatially_overlapping_stationary_object(self) -> None:
        events = RecordingEventStore()
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        handler = MotionDecisionHandler(
            camera_id="lower-garage",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (
                frame,
                [{
                    "label": "car",
                    "confidence": 0.96,
                    "incident_eligible": True,
                    "box": {"x1": 60, "y1": 47, "x2": 92, "y2": 82},
                    "temporal_track_observations": 2,
                    "temporal_center_displacement_ratio": 0.0012,
                    "temporal_center_path_ratio": 0.0012,
                    "temporal_newly_appeared": False,
                }],
                "recording.mp4",
            ),
            snapshot_writer=lambda _frame, _event_at: "snapshot.jpg",
            object_serializer=json.dumps,
        )

        outcome = handler.handle(
            "adaptive/visual_backup",
            "backup",
            datetime(2026, 8, 1, 22, 10, tzinfo=timezone.utc),
            {"features": {"motion_regions": [[0.60, 0.47, 0.78, 0.82]]}},
            require_eligible_object=True,
            require_motion_correlation=True,
        )

        self.assertEqual(outcome.event_id, 42)
        self.assertFalse(outcome.detected_objects[0]["alert_eligible"])
        self.assertEqual(outcome.rejection_reason, "")
        self.assertEqual(outcome.motion_correlation["stationary_spatial_rejection_count"], 1)

    def test_ema_rescue_accepts_spatial_object_with_substantial_reversal_path(self) -> None:
        """A person can turn around during a short sample window."""
        events = RecordingEventStore()
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        handler = MotionDecisionHandler(
            camera_id="gate",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (
                frame,
                [{
                    "label": "person",
                    "confidence": 0.91,
                    "incident_eligible": True,
                    "box": {"x1": 35, "y1": 30, "x2": 60, "y2": 90},
                    "temporal_track_observations": 3,
                    "temporal_center_displacement_ratio": 0.002,
                    "temporal_center_path_ratio": 0.08,
                    "temporal_newly_appeared": False,
                }],
                "recording.mp4",
            ),
            snapshot_writer=lambda _frame, _event_at: "snapshot.jpg",
            object_serializer=json.dumps,
        )

        outcome = handler.handle(
            "adaptive/visual_backup",
            "backup",
            datetime(2026, 8, 5, 20, 44, tzinfo=timezone.utc),
            {"features": {"motion_regions": [[0.30, 0.25, 0.65, 0.95]]}},
            require_eligible_object=True,
            require_motion_correlation=True,
        )

        self.assertEqual(outcome.event_id, 42)
        self.assertEqual(outcome.detected_objects[0]["motion_correlation"], "spatial_path")
        self.assertEqual(outcome.motion_correlation["temporal_path_match_count"], 1)

    def test_ema_rescue_accepts_robust_appearance_inside_reliably_aligned_region(self) -> None:
        events = RecordingEventStore()
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        handler = MotionDecisionHandler(
            camera_id="gate",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (
                frame,
                [{
                    "label": "car",
                    "confidence": 0.91,
                    "incident_eligible": True,
                    "box": {"x1": 20, "y1": 20, "x2": 55, "y2": 65},
                    "temporal_track_observations": 2,
                    "temporal_center_displacement_ratio": 0.001,
                    "temporal_center_path_ratio": 0.001,
                    "temporal_newly_appeared": True,
                    "temporal_robust_new_appearance": True,
                }],
                "recording.mp4",
            ),
            snapshot_writer=lambda _frame, _event_at: "snapshot.jpg",
            object_serializer=json.dumps,
        )

        outcome = handler.handle(
            "adaptive/visual_backup",
            "backup",
            datetime(2026, 8, 1, 22, 10, tzinfo=timezone.utc),
            {"features": {"motion_regions": [[0.15, 0.15, 0.60, 0.70]]}},
            require_eligible_object=True,
            require_motion_correlation=True,
        )

        self.assertEqual(outcome.event_id, 42)
        self.assertEqual(outcome.detected_objects[0]["motion_correlation"], "appearance")
        self.assertEqual(outcome.motion_correlation["new_appearance_match_count"], 1)

    def test_ema_rescue_rejects_new_appearance_without_robust_evidence(self) -> None:
        events = RecordingEventStore()
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        handler = MotionDecisionHandler(
            camera_id="gate",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (
                frame,
                [{
                    "label": "car",
                    "confidence": 0.91,
                    "incident_eligible": True,
                    "box": {"x1": 20, "y1": 20, "x2": 55, "y2": 65},
                    "temporal_track_observations": 2,
                    "temporal_center_displacement_ratio": 0.001,
                    "temporal_center_path_ratio": 0.001,
                    "temporal_newly_appeared": True,
                }],
                "recording.mp4",
            ),
            snapshot_writer=lambda _frame, _event_at: "snapshot.jpg",
            object_serializer=json.dumps,
        )

        outcome = handler.handle(
            "adaptive/visual_backup",
            "backup",
            datetime(2026, 8, 1, 22, 10, tzinfo=timezone.utc),
            {"features": {"motion_regions": [[0.15, 0.15, 0.60, 0.70]]}},
            require_eligible_object=True,
            require_motion_correlation=True,
        )

        self.assertEqual(outcome.event_id, 42)
        self.assertFalse(outcome.detected_objects[0]["alert_eligible"])
        self.assertEqual(outcome.rejection_reason, "")

    def test_ema_rescue_accepts_temporally_moving_object_outside_latest_region(self) -> None:
        events = RecordingEventStore()
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        handler = MotionDecisionHandler(
            camera_id="gate",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (
                frame,
                [{
                    "label": "person",
                    "confidence": 0.9,
                    "incident_eligible": True,
                    "box": {"x1": 70, "y1": 70, "x2": 90, "y2": 95},
                    "temporal_center_displacement_ratio": 0.02,
                    "temporal_center_path_ratio": 0.025,
                }],
                "recording.mp4",
            ),
            snapshot_writer=lambda _frame, _event_at: "snapshot.jpg",
            object_serializer=json.dumps,
        )
        qualification = {"features": {"motion_regions": [[0.1, 0.1, 0.3, 0.3]]}}

        outcome = handler.handle(
            "adaptive/visual_backup",
            "backup",
            datetime(2026, 7, 25, 18, 0, tzinfo=timezone.utc),
            qualification,
            require_eligible_object=True,
            require_motion_correlation=True,
        )

        self.assertEqual(outcome.event_id, 42)
        self.assertTrue(outcome.object_detected)
        self.assertEqual(outcome.detected_objects[0]["motion_correlation"], "temporal")

    def test_low_confidence_causal_movement_cannot_override_threshold(self) -> None:
        events = RecordingEventStore()
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        handler = MotionDecisionHandler(
            camera_id="front-door",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (
                frame,
                [{
                    "label": "person",
                    "confidence": 0.55,
                    "incident_eligible": False,
                    "spatial_zone_eligible": True,
                    "semantic_tier": "rescue_candidate",
                    "temporal_rescue_candidate": True,
                    "box": {"x1": 20, "y1": 20, "x2": 40, "y2": 70},
                    "temporal_track_observations": 3,
                    "temporal_center_displacement_ratio": 0.025,
                    "temporal_center_path_ratio": 0.03,
                }],
                "recording.mp4",
            ),
            snapshot_writer=lambda _frame, _event_at: "snapshot.jpg",
            object_serializer=json.dumps,
            spatial_alignment={"reliable": False, "mode": "untrusted"},
        )

        outcome = handler.handle(
            "adaptive/visual_backup",
            "backup",
            datetime(2026, 8, 11, 12, 0, tzinfo=timezone.utc),
            {"features": {"motion_regions": []}},
            require_eligible_object=True,
            require_motion_correlation=True,
        )

        self.assertEqual(outcome.event_id, 42)
        self.assertFalse(outcome.detected_objects[0]["alert_eligible"])
        self.assertTrue(outcome.object_detected)
        self.assertEqual(len(outcome.detected_objects), 1)

    def test_rescue_does_not_count_an_auxiliary_zone_hit_as_an_ordinary_vote(self):
        from survng.app.motion_pipeline import decision_handler

        candidate = {
            "label": "parcel_robot", "confidence_eligible": True, "spatial_zone_eligible": True,
            "semantic_tier": "rescue_candidate", "temporal_incident_observations": 2,
            "temporal_confirming_observations": 1, "temporal_required_observations": 2,
        }
        with patch.object(decision_handler, "motion_correlated_objects", return_value=([candidate], {})):
            decision_handler._admit_semantic_rescues(object(), [candidate], {}, {})
        self.assertFalse(candidate["incident_eligible"])
        self.assertEqual(candidate["incident_admission_reason"], "insufficient_qualifying_confirmations")

    def test_semantic_rescue_cannot_override_missing_qualifying_confirmation(self) -> None:
        events = RecordingEventStore()
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        handler = MotionDecisionHandler(
            camera_id="front-door",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (
                frame,
                [{
                    "label": "person",
                    "confidence": 0.9,
                    "confidence_eligible": True,
                    "incident_eligible": False,
                    "spatial_zone_eligible": True,
                    "semantic_tier": "rescue_candidate",
                    "temporal_rescue_candidate": True,
                    "temporal_incident_observations": 1,
                    "temporal_required_observations": 2,
                    "box": {"x1": 20, "y1": 20, "x2": 40, "y2": 70},
                    "temporal_track_observations": 3,
                    "temporal_center_displacement_ratio": 0.025,
                    "temporal_center_path_ratio": 0.03,
                }],
                "recording.mp4",
            ),
            snapshot_writer=lambda _frame, _event_at: "snapshot.jpg",
            object_serializer=json.dumps,
            spatial_alignment={"reliable": False, "mode": "untrusted"},
        )

        outcome = handler.handle(
            "adaptive/visual_backup",
            "backup",
            datetime(2026, 8, 11, 12, 0, tzinfo=timezone.utc),
            {"features": {"motion_regions": [[0.1, 0.1, 0.3, 0.3]]}},
            require_eligible_object=True,
            require_motion_correlation=True,
        )

        self.assertEqual(outcome.event_id, 42)
        self.assertFalse(outcome.detected_objects[0]["alert_eligible"])
        self.assertTrue(outcome.object_detected)
        self.assertEqual(outcome.rejection_reason, "")

    def test_low_confidence_stable_appearance_is_not_rescued_when_alignment_is_untrusted(self) -> None:
        events = RecordingEventStore()
        frame = np.zeros((2560, 1920, 3), dtype=np.uint8)
        handler = MotionDecisionHandler(
            camera_id="front-door",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (
                frame,
                [{
                    "label": "person",
                    "confidence": 0.55,
                    "incident_eligible": False,
                    "spatial_zone_eligible": True,
                    "semantic_tier": "rescue_candidate",
                    "temporal_rescue_candidate": True,
                    "box": {"x1": 982, "y1": 1322, "x2": 1015, "y2": 1409},
                    "temporal_track_observations": 4,
                    "temporal_pretrigger_observations": 0,
                    "temporal_posttrigger_observations": 4,
                    "temporal_robust_new_appearance": True,
                    "temporal_center_displacement_ratio": 0.0013,
                    "temporal_center_path_ratio": 0.00266,
                }],
                "recording.mp4",
            ),
            snapshot_writer=lambda _frame, _event_at: "snapshot.jpg",
            object_serializer=json.dumps,
            spatial_alignment={"reliable": False, "mode": "untrusted"},
        )

        outcome = handler.handle(
            "adaptive/visual_backup",
            "backup",
            datetime(2026, 8, 11, 12, 0, tzinfo=timezone.utc),
            {"features": {"motion_regions": [[0.45, 0.45, 0.60, 0.65]]}},
            require_eligible_object=True,
            require_motion_correlation=True,
        )

        self.assertEqual(outcome.event_id, 42)
        self.assertFalse(outcome.detected_objects[0]["alert_eligible"])
        self.assertEqual(outcome.rejection_reason, "")

    def test_ema_rescue_scales_temporal_movement_for_distant_object(self) -> None:
        events = RecordingEventStore()
        frame = np.zeros((1000, 1000, 3), dtype=np.uint8)
        handler = MotionDecisionHandler(
            camera_id="back-right",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (
                frame,
                [{
                    "label": "person",
                    "confidence": 0.86,
                    "incident_eligible": True,
                    "box": {"x1": 800, "y1": 150, "x2": 830, "y2": 210},
                    "temporal_track_observations": 2,
                    "temporal_center_displacement_ratio": 0.004,
                    "temporal_center_path_ratio": 0.004,
                }],
                "recording.mp4",
            ),
            snapshot_writer=lambda _frame, _event_at: "snapshot.jpg",
            object_serializer=json.dumps,
        )

        outcome = handler.handle(
            "adaptive/visual_backup",
            "backup",
            datetime(2026, 8, 1, 22, 10, tzinfo=timezone.utc),
            {"features": {"motion_regions": [[0.1, 0.1, 0.2, 0.2]]}},
            require_eligible_object=True,
            require_motion_correlation=True,
        )

        self.assertEqual(outcome.event_id, 42)
        self.assertEqual(outcome.detected_objects[0]["motion_correlation"], "temporal")
        self.assertLess(outcome.detected_objects[0]["motion_correlation_threshold"], 0.004)

    def test_handler_owns_motion_audit_persistence_and_notification(self) -> None:
        events = RecordingEventStore()
        published = []
        handler = MotionDecisionHandler(
            camera_id="gate",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (None, [], ""),
            snapshot_writer=lambda _frame, _event_at: "",
            object_serializer=json.dumps,
            event_callback=lambda event_type, payload: published.append((event_type, payload)),
        )

        audit = handler.record_audit(
            related_event_id=42,
            event_at=datetime(2026, 7, 25, 18, 0, tzinfo=timezone.utc),
            snapshot_path="snapshot.jpg",
            mode="audit",
            sensitivity="balanced",
            score=0.4,
            threshold=0.48,
            reason="edge_motion",
            object_detected=False,
            trigger_count=2,
            features={"persistence": 0.5},
        )

        self.assertEqual(audit["id"], 7)
        self.assertEqual(events.audit_payload["camera_id"], "gate")
        self.assertIsNone(events.audit_payload["event_id"])
        self.assertEqual(events.audit_payload["related_event_id"], 42)
        self.assertEqual(published, [("motion_audit", audit)])

    def test_post_commit_notification_failure_does_not_replay_incident(self) -> None:
        events = RecordingEventStore()
        frame = np.zeros((20, 30, 3), dtype=np.uint8)
        handler = MotionDecisionHandler(
            camera_id="gate",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (frame, [], ""),
            snapshot_writer=lambda _frame, _event_at: "snapshot.jpg",
            object_serializer=json.dumps,
            event_callback=lambda _event_type, _payload: (_ for _ in ()).throw(
                RuntimeError("broker unavailable")
            ),
        )

        with self.assertLogs(
            "survng.app.motion_pipeline.decision_handler",
            level="ERROR",
        ):
            outcome = handler.handle(
                "onvif/motion",
                "motion",
                datetime(2026, 7, 25, 18, 0, tzinfo=timezone.utc),
                {},
            )

        self.assertEqual(outcome.event_id, 42)
        self.assertIsNotNone(events.payload)

    def test_post_commit_audit_notification_failure_is_nonfatal(self) -> None:
        events = RecordingEventStore()
        handler = MotionDecisionHandler(
            camera_id="gate",
            events=events,
            detection_provider=lambda _event_at, _qualification=None: (None, [], ""),
            snapshot_writer=lambda _frame, _event_at: "",
            object_serializer=json.dumps,
            event_callback=lambda _event_type, _payload: (_ for _ in ()).throw(
                RuntimeError("broker unavailable")
            ),
        )

        with self.assertLogs(
            "survng.app.motion_pipeline.decision_handler",
            level="ERROR",
        ):
            audit = handler.record_audit(
                event_at=datetime(2026, 7, 25, 18, 0, tzinfo=timezone.utc),
                snapshot_path="",
                mode="audit",
                sensitivity="balanced",
                score=0.4,
                threshold=0.48,
                reason="edge_motion",
                object_detected=False,
                trigger_count=1,
                features={},
            )

        self.assertEqual(audit["id"], 7)



# A closed garage: the parked car sits inside an ignore zone limited to cars.
_GARAGE = CameraConfig(
    id="garage",
    name="Garage",
    stream_url="rtsp://example.invalid/main",
    zones=[DetectionZone(
        name="Parked car",
        behavior="ignore",
        object_classes=["car"],
        points=[
            {"x": 0.0, "y": 0.5},
            {"x": 1.0, "y": 0.5},
            {"x": 1.0, "y": 1.0},
            {"x": 0.0, "y": 1.0},
        ],
    )],
)
# Motion at the top-left of the frame (an insect at the lens), away from the car.
_LENS_MOTION = [[0.1, 0.1, 0.3, 0.3]]


def _garage_zoned(detected: dict) -> dict:
    apply_detection_zones(_GARAGE, [detected], 100, 100, 0.35)
    return detected


def _parked_car() -> dict:
    return _garage_zoned({
        "label": "car",
        "confidence": 0.9,
        "box": {"x1": 20, "y1": 60, "x2": 80, "y2": 95},
        "temporal_center_displacement_ratio": 0.001,
        "temporal_center_path_ratio": 0.002,
    })


class EligibleObjectRequirementTest(unittest.TestCase):
    """A trigger that needs an eligible object is not opened by excluded ones."""

    # (topic, qualification extras, require_motion_correlation) as set by
    # MotionDecisionOrchestrator._process_accepted for each lower-trust trigger.
    REQUIRING_TRIGGERS = (
        ("adaptive/visual_backup", {}, True),
        ("adaptive/active_followup", {"active_event_followup": True}, True),
        ("onvif/motion", {"borderline_candidate": True}, False),
        ("onvif/motion", {"suppression_verification_candidate": True}, False),
    )

    def _handler(self, objects, events=None, published=None, frame=...):
        image = np.zeros((100, 100, 3), dtype=np.uint8) if frame is ... else frame
        return MotionDecisionHandler(
            camera_id="garage",
            events=events if events is not None else RecordingEventStore(),
            detection_provider=lambda _at, _qualification=None: (
                image, [dict(item) for item in objects], "recording.mp4",
            ),
            snapshot_writer=lambda _frame, _at: "garage.webp",
            object_serializer=json.dumps,
            event_callback=(
                (lambda kind, payload: published.append((kind, payload)))
                if published is not None else None
            ),
        )

    def _qualification(self, extras: dict) -> dict:
        return {"features": {"motion_regions": _LENS_MOTION}, **extras}

    def _stationary_vehicle(self, **changes):
        return {
            "label": "car", "confidence": 0.94,
            "box": {"x1": 20, "y1": 60, "x2": 80, "y2": 95},
            "detection_frame_width": 100, "detection_frame_height": 100,
            "incident_eligible": False, "activity_role": "scene_context",
            "activity_admission_reason": "stationary_scene_context",
            **changes,
        }

    def test_distant_stationary_vehicle_cannot_open_adaptive_event(self):
        for source in ("visual_backup", "active_followup"):
            with self.subTest(source=source):
                events = RecordingEventStore()
                car = self._stationary_vehicle()
                sample = dict(car, incident_eligible=True)
                del sample["activity_admission_reason"]
                handler = self._handler([car, {"status": "scene_observations", "observations": [sample]}], events)
                qualification = self._qualification({"trigger_source": source})
                outcome = handler.handle(
                    f"adaptive/{source}", "motion", datetime.now(timezone.utc), qualification,
                    require_eligible_object=True, require_motion_correlation=True,
                )
                self.assertIsNone(outcome.event_id)
                self.assertIsNone(events.payload)
                self.assertTrue(qualification["scene_evidence_present"])
                self.assertFalse(qualification["object_requirement_evidence_present"])
                self.assertEqual(outcome.snapshot_path, "garage.webp")

    def test_dominant_motion_cannot_rule_out_nearby_secondary_motion(self):
        # Only the dominant track's regions survive qualification. A second
        # track could be beside the parked car, even with reliable alignment.
        for counts, expected in (({"track_count": 1}, None), ({"track_count": 2}, 42), ({}, 42)):
            with self.subTest(counts=counts):
                handler = self._handler([self._stationary_vehicle()])
                outcome = handler.handle(
                    "adaptive/visual_backup", "motion", datetime.now(timezone.utc),
                    {"trigger_source": "visual_backup", "features": {
                        "motion_regions": _LENS_MOTION, "ema_v2": True, "motion_region_track_id": 1, **counts,
                    }},
                    require_eligible_object=True, require_motion_correlation=True,
                )
                self.assertEqual(outcome.event_id, expected)

    def test_parked_vehicle_preserves_nearby_or_uncertain_evidence(self):
        car = self._stationary_vehicle()
        cases = {
            "near": (car, [[0.3, 0.5, 0.4, 0.58]], {}, []),
            "aligned_overlap": (car, _LENS_MOTION, {"offset_y": 0.5}, []),
            "live_overlap": (dict(car, frame_source="live_fast_path", frame_geometry_trusted=True),
                             [[0.3, 0.65, 0.4, 0.7]], {"offset_y": -0.4}, []),
            "uncertain_alignment": (car, _LENS_MOTION, {"reliable": False}, []),
            "missing_motion": (car, [], {}, []),
            "invalid_region": (car, [*_LENS_MOTION, [0, 0, float("nan"), 1]], {}, []),
            "untrusted": (dict(car, frame_geometry_trusted=False), _LENS_MOTION, {}, []),
            "missing_box": (dict(car, box=None), _LENS_MOTION, {}, []),
            "shadow": (dict(car, activity_admission_reason="shadow_scene_context"), _LENS_MOTION, {}, []),
            "person": (dict(car, label="person"), _LENS_MOTION, {}, []),
            "departing": (dict(car, temporal_center_displacement_ratio=0.1), _LENS_MOTION, {}, []),
            "other_sample": (car, _LENS_MOTION, {}, [dict(car, activity_role="indeterminate")]),
            "near_sample": (car, _LENS_MOTION, {}, [dict(car, box=dict(x1=20, y1=20, x2=40, y2=40))]),
            "weak_person": (car, _LENS_MOTION, {}, [dict(car, label="person", confidence=0.3)]),
        }
        for case, (item, regions, alignment, observations) in cases.items():
            with self.subTest(case=case):
                handler = self._handler([item, {"status": "scene_observations", "observations": observations}])
                handler.spatial_alignment.update(alignment)
                outcome = handler.handle(
                    "adaptive/visual_backup", "motion", datetime.now(timezone.utc),
                    {"trigger_source": "visual_backup", "features": {"motion_regions": regions}},
                    require_eligible_object=True, require_motion_correlation=True,
                )
                self.assertEqual(outcome.event_id, 42)

    def test_camera_notice_with_a_parked_vehicle_still_opens_an_event(self):
        handler = self._handler([self._stationary_vehicle()])
        outcome = handler.handle(
            "onvif/motion", "motion", datetime.now(timezone.utc),
            self._qualification({"trigger_source": "camera", "borderline_candidate": True}),
            require_eligible_object=True, require_motion_correlation=False,
        )
        self.assertEqual(outcome.event_id, 42)

    def test_stationary_live_copy_does_not_bypass_gate_or_cancel_refinement(self):
        car = self._stationary_vehicle(frame_source="live_fast_path", frame_captured_at_epoch=100.0,
                                       frame_geometry_trusted=True)
        sample = dict(car, incident_eligible=True)
        del sample["activity_role"], sample["activity_admission_reason"]
        handler = self._handler([self._stationary_vehicle()])
        handler.initial_detection_provider = lambda *_: RecordedDetectionResult(
            np.zeros((100, 100, 3), dtype=np.uint8),
            [car, {"status": "scene_observations", "observations": [sample]}], "", {},
            refinement_pending=True, frame_source="live_fast_path", frame_captured_at_epoch=100.0,
        )
        args = ("adaptive/visual_backup", "motion", datetime.now(timezone.utc),
                self._qualification({"trigger_source": "visual_backup"}))
        flags = dict(require_eligible_object=True, require_motion_correlation=True)
        live = handler.handle(*args, **flags)
        self.assertIsNone(live.event_id)
        self.assertTrue(live.refinement_pending)
        self.assertIsNone(handler.refine(*args, existing_event_id=None, **flags).event_id)
        handler.events.refine_event_evidence = Mock(return_value={"id": 18})
        self.assertEqual(handler.refine(*args, existing_event_id=18, **flags).event_id, 18)
        handler.events.refine_event_evidence.assert_called_once()
        sample["frame_captured_at_epoch"] = 101.0
        self.assertEqual(handler.handle(*args, **flags).event_id, 42)

    def test_fixture_is_categorically_ignored_by_zone_evaluation(self) -> None:
        car = _parked_car()
        self.assertEqual(car["zone_admission_reason"], "ignored_zone")
        self.assertIs(car["incident_eligible"], False)
        self.assertIs(car["spatial_zone_eligible"], False)

    def test_requiring_trigger_with_only_ignored_car_creates_no_event(self) -> None:
        for topic, extras, correlation in self.REQUIRING_TRIGGERS:
            with self.subTest(topic=topic, extras=extras):
                events = RecordingEventStore()
                published: list = []
                handler = self._handler([_parked_car()], events, published)
                qualification = self._qualification(extras)

                outcome = handler.handle(
                    topic, "motion", datetime(2026, 11, 20, 3, 0, tzinfo=timezone.utc),
                    qualification,
                    require_eligible_object=True,
                    require_motion_correlation=correlation,
                )

                self.assertIsNone(outcome.event_id)
                self.assertIsNone(events.payload)
                self.assertEqual(published, [])
                self.assertIs(outcome.object_detected, False)
                self.assertEqual(outcome.rejection_reason, "no_eligible_object")
                self.assertEqual(outcome.detected_objects, ())
                self.assertEqual(outcome.snapshot_path, "garage.webp")
                # The labelled car is still scene evidence; it just cannot
                # satisfy the requirement.
                self.assertIs(qualification["scene_evidence_present"], True)
                self.assertIs(qualification["object_requirement_evidence_present"], False)
                self.assertIs(qualification["alert_eligible"], False)

    def test_recorded_retry_with_weak_observation_in_class_ignore_zone(self) -> None:
        camera = CameraConfig(
            id="garage", name="Garage", stream_url="rtsp://example.invalid/main",
            zones=[DetectionZone(
                name="NoPets", behavior="ignore", object_classes=["cat", "dog"],
                points=[{"x": 0.0, "y": 0.5}, {"x": 1.0, "y": 0.5},
                        {"x": 1.0, "y": 1.0}, {"x": 0.0, "y": 1.0}],
            )],
        )

        def cat(confidence: float, bottom: int) -> dict:
            detected = {
                "label": "cat", "confidence": confidence,
                "box": {"x1": 40, "y1": bottom - 20, "x2": 60, "y2": bottom},
            }
            apply_detection_zones(camera, [detected], 100, 100, 0.7)
            return detected

        for case, weak, expected in (
            ("inside", cat(0.59, 80), None),
            ("outside", cat(0.59, 40), 42),
            ("untrusted", {**cat(0.59, 80), "frame_geometry_trusted": False}, 42),
        ):
            with self.subTest(case=case):
                strong = cat(0.94, 80)
                objects = [strong, {
                    "status": "scene_observations",
                    "observations": [weak, dict(strong)],
                }]
                events = RecordingEventStore()
                qualification = self._qualification({})
                outcome = self._handler(objects, events).refine(
                    "adaptive/visual_backup", "backup",
                    datetime(2026, 11, 20, 3, 0, tzinfo=timezone.utc),
                    qualification, existing_event_id=None,
                    require_eligible_object=True, require_motion_correlation=True,
                )
                self.assertEqual(outcome.event_id, expected)
                self.assertIs(qualification["object_requirement_evidence_present"], expected is not None)
                if expected is None:
                    self.assertEqual(outcome.rejection_reason, "no_eligible_object")
                    self.assertIsNone(events.payload)

    def test_requiring_trigger_with_only_depth_ignored_person_creates_no_event(self) -> None:
        camera = CameraConfig(
            id="yard", name="Yard", stream_url="rtsp://example.invalid/main",
            zones=[DetectionZone(
                name="Far street", behavior="ignore", min_depth_m=20.0,
                points=[{"x": 0.0, "y": 0.5}, {"x": 1.0, "y": 0.5},
                        {"x": 1.0, "y": 1.0}, {"x": 0.0, "y": 1.0}],
            )],
        )

        def zoned(detected: dict) -> dict:
            apply_detection_zones(camera, [detected], 100, 100, 0.35)
            apply_depth_zone_filters(camera, [detected])
            return detected

        excluded = zoned({
            "label": "person", "confidence": 0.9,
            "box": {"x1": 40, "y1": 60, "x2": 50, "y2": 90},
            "depth_stats": {"median_m": 35.0},
        })
        self.assertEqual(excluded["zone_admission_reason"], "depth_ignore_zone")
        eligible = zoned({
            "label": "person", "confidence": 0.9,
            "box": {"x1": 12, "y1": 12, "x2": 28, "y2": 30},
            "depth_stats": {"median_m": 5.0},
        })
        self.assertIs(eligible["incident_eligible"], True)
        for objects, expected_event in (([excluded], None), ([excluded, eligible], 42)):
            with self.subTest(expected_event=expected_event):
                events = RecordingEventStore()
                outcome = self._handler(objects, events).handle(
                    "adaptive/visual_backup", "backup",
                    datetime(2026, 11, 20, 3, 0, tzinfo=timezone.utc),
                    self._qualification({}),
                    require_eligible_object=True,
                    require_motion_correlation=True,
                )
                self.assertEqual(outcome.event_id, expected_event)
                if expected_event is None:
                    self.assertEqual(outcome.rejection_reason, "no_eligible_object")
                    self.assertIsNone(events.payload)

    def test_requiring_trigger_with_eligible_person_creates_event(self) -> None:
        person = _garage_zoned({
            "label": "person",
            "confidence": 0.9,
            "box": {"x1": 12, "y1": 12, "x2": 28, "y2": 30},
        })
        self.assertIs(person["incident_eligible"], True)
        for topic, extras, correlation in self.REQUIRING_TRIGGERS:
            with self.subTest(topic=topic, extras=extras):
                events = RecordingEventStore()
                qualification = self._qualification(extras)
                outcome = self._handler([_parked_car(), person], events).handle(
                    topic, "motion", datetime(2026, 11, 20, 3, 0, tzinfo=timezone.utc),
                    qualification,
                    require_eligible_object=True,
                    require_motion_correlation=correlation,
                )

                self.assertEqual(outcome.event_id, 42)
                self.assertIs(outcome.object_detected, True)
                self.assertEqual(outcome.rejection_reason, "")
                self.assertIs(qualification["alert_eligible"], True)
                self.assertIs(qualification["object_requirement_evidence_present"], True)
                stored = json.loads(events.payload["objects_json"])
                self.assertEqual(
                    sorted(item["label"] for item in stored if item.get("label")),
                    ["car", "person"],
                )

    def _provisional_objects(self) -> dict[str, dict]:
        base_box = {"x1": 12, "y1": 12, "x2": 28, "y2": 30}
        return {
            "below_confidence": _garage_zoned({
                "label": "person", "confidence": 0.2, "box": dict(base_box),
            }),
            "outside_incident_zone": {
                "label": "person", "confidence": 0.9, "box": dict(base_box),
                "incident_eligible": False, "zone_eligible": False,
                "spatial_zone_eligible": False, "confidence_eligible": True,
                "zone_admission_reason": "outside_incident_zone",
            },
            "temporal_unconfirmed": {
                "label": "person", "confidence": 0.9, "box": dict(base_box),
                "incident_eligible": False, "temporal_eligible": False,
                "zone_eligible": True, "spatial_zone_eligible": True,
                "confidence_eligible": True, "zone_admission_reason": "full_frame",
                "incident_ineligible_reasons": ["temporal_unconfirmed"],
            },
            "pending_causal_confirmation": {
                "label": "person", "confidence": 0.3, "box": dict(base_box),
                "incident_eligible": False, "temporal_eligible": False,
                "zone_eligible": True, "spatial_zone_eligible": True,
                "confidence_eligible": False, "zone_admission_reason": "below_confidence",
                "semantic_tier": "rescue_candidate",
                "temporal_rescue_candidate": True,
                "incident_ineligible_reasons": ["pending_causal_confirmation"],
            },
            "auxiliary_detection": {
                "label": "face", "confidence": 0.8, "box": dict(base_box),
                "incident_eligible": False, "auxiliary_detection": True,
                "zone_admission_reason": "full_frame",
                "incident_ineligible_reasons": ["auxiliary_detection"],
            },
            "stationary_scene_context": {
                "label": "car", "confidence": 0.9,
                "box": {"x1": 10, "y1": 10, "x2": 40, "y2": 40},
                "incident_eligible": False, "detector_incident_eligible": True,
                "zone_eligible": True, "spatial_zone_eligible": True,
                "confidence_eligible": True, "zone_admission_reason": "full_frame",
                "activity_role": "scene_context",
                "incident_ineligible_reasons": ["stationary_scene_context"],
            },
            "depth_distance_veto": {
                "label": "person", "confidence": 0.9, "box": dict(base_box),
                "incident_eligible": False, "depth_filtered": True,
                "zone_eligible": True, "spatial_zone_eligible": True,
                "confidence_eligible": True, "zone_admission_reason": "full_frame",
            },
            # Zones were drawn on the main image; a substream box cannot prove
            # the subject is inside the ignore zone until the main refinement.
            "untrusted_fast_geometry_in_ignore_zone": {
                **_parked_car(),
                "frame_source": "live_fast_path",
                "frame_geometry_trusted": False,
                "fast_geometry_untrusted": True,
                "provisional_zone_eligible": False,
            },
            "unknown_ineligible_state": {
                "label": "person", "confidence": 0.9, "box": dict(base_box),
                "incident_eligible": False,
            },
            # Eligible but not explained by the motion: the incident is kept.
            "object_not_motion_correlated": _garage_zoned({
                "label": "person", "confidence": 0.9,
                "box": {"x1": 60, "y1": 5, "x2": 80, "y2": 40},
                "temporal_center_displacement_ratio": 0.001,
                "temporal_center_path_ratio": 0.002,
            }),
        }

    def test_provisionally_ineligible_object_still_opens_requirement(self) -> None:
        for state, provisional in self._provisional_objects().items():
            for topic, extras, correlation in self.REQUIRING_TRIGGERS:
                with self.subTest(state=state, topic=topic, extras=extras):
                    events = RecordingEventStore()
                    qualification = self._qualification(extras)
                    outcome = self._handler([_parked_car(), provisional], events).handle(
                        topic, "motion", datetime(2026, 11, 20, 3, 0, tzinfo=timezone.utc),
                        qualification,
                        require_eligible_object=True,
                        require_motion_correlation=correlation,
                    )

                    self.assertEqual(outcome.event_id, 42)
                    self.assertIsNotNone(events.payload)
                    self.assertEqual(outcome.rejection_reason, "")
                    self.assertIs(outcome.object_detected, True)
                    self.assertIs(qualification["object_requirement_evidence_present"], True)

    def test_observation_only_evidence_follows_the_same_classification(self) -> None:
        weak_person = _garage_zoned({
            "label": "person", "confidence": 0.2,
            "box": {"x1": 12, "y1": 12, "x2": 28, "y2": 30},
        })
        cases = (
            ("ignored_car_only", [_parked_car()], None),
            ("weak_person", [weak_person], 42),
            ("ignored_car_and_weak_person", [_parked_car(), weak_person], 42),
        )
        for name, observed, expected_event in cases:
            for frame in (np.zeros((100, 100, 3), dtype=np.uint8), None):
                with self.subTest(case=name, frame=frame is not None):
                    events = RecordingEventStore()
                    # Presented objects were dropped; only the scene ledger remains.
                    objects = [{"status": "scene_observations", "observations": [
                        {**item, "observation_key": f"k{index}"}
                        for index, item in enumerate(observed)
                    ]}]
                    outcome = self._handler(objects, events, frame=frame).handle(
                        "adaptive/visual_backup", "backup",
                        datetime(2026, 11, 20, 3, 0, tzinfo=timezone.utc),
                        self._qualification({}),
                        require_eligible_object=True,
                        require_motion_correlation=True,
                    )
                    self.assertEqual(outcome.event_id, expected_event)
                    if expected_event is None:
                        self.assertEqual(outcome.rejection_reason, "no_eligible_object")
                        self.assertIsNone(events.payload)

    def test_camera_alarm_with_only_ignored_car_is_unchanged(self) -> None:
        # Triggers that do not require an object keep their 4dc8fe3 behaviour.
        for topic, extras in (
            ("onvif/motion", {}),
            ("RuleEngine/VehicleDetect", {"camera_semantics": {"reports": [{"category": "vehicle"}]}}),
            ("speech/detected", {}),
            ("doorbell/press", {}),
        ):
            with self.subTest(topic=topic):
                events = RecordingEventStore()
                published: list = []
                qualification = self._qualification(extras)
                outcome = self._handler([_parked_car()], events, published).handle(
                    topic, "motion", datetime(2026, 11, 20, 3, 0, tzinfo=timezone.utc),
                    qualification,
                )

                self.assertEqual(outcome.event_id, 42)
                self.assertIs(outcome.object_detected, True)
                self.assertEqual(outcome.rejection_reason, "")
                self.assertEqual([item["label"] for item in outcome.detected_objects], ["car"])
                self.assertIs(qualification["scene_evidence_present"], True)
                self.assertIs(qualification["alert_eligible"], False)
                stored = json.loads(events.payload["objects_json"])
                self.assertEqual(stored[0]["zone_admission_reason"], "ignored_zone")
                self.assertEqual(
                    [kind for kind, _payload in published], ["incident", "object"],
                )

    def test_refinement_of_existing_event_keeps_ignored_only_evidence(self) -> None:
        # The event already exists, so the requirement no longer decides
        # admission. Its refinement keeps replacing evidence exactly as before.
        events = Mock()
        events.get.return_value = {"id": 42, "evidence_revision": 3}
        events.refine_event_evidence.return_value = {"id": 42}
        outcome = self._handler([_parked_car()], events).refine(
            "adaptive/visual_backup", "backup",
            datetime(2026, 11, 20, 3, 0, tzinfo=timezone.utc),
            self._qualification({}),
            existing_event_id=42,
            require_eligible_object=True,
            require_motion_correlation=True,
        )

        self.assertEqual(outcome.event_id, 42)
        self.assertIs(outcome.object_detected, True)
        self.assertEqual(outcome.rejection_reason, "")
        events.refine_event_evidence.assert_called_once()
        self.assertEqual(events.refine_event_evidence.call_args.kwargs["expected_revision"], 3)
        stored = json.loads(events.refine_event_evidence.call_args.kwargs["objects_json"])
        self.assertEqual(stored[0]["zone_admission_reason"], "ignored_zone")
        events.record_evidence_attempt.assert_not_called()

    def test_refinement_that_would_create_an_event_applies_the_requirement(self) -> None:
        # A rejected live check queues a recorded refinement without an event.
        events = RecordingEventStore()
        outcome = self._handler([_parked_car()], events).refine(
            "adaptive/visual_backup", "backup",
            datetime(2026, 11, 20, 3, 0, tzinfo=timezone.utc),
            self._qualification({}),
            existing_event_id=None,
            require_eligible_object=True,
            require_motion_correlation=True,
        )

        self.assertIsNone(outcome.event_id)
        self.assertIsNone(events.payload)
        self.assertEqual(outcome.rejection_reason, "no_eligible_object")

    def test_cover_only_rejection_reasons_are_unchanged(self) -> None:
        uncorrelated_person = _garage_zoned({
            "label": "person", "confidence": 0.9,
            "box": {"x1": 60, "y1": 5, "x2": 80, "y2": 40},
            "temporal_center_displacement_ratio": 0.001,
            "temporal_center_path_ratio": 0.002,
        })
        for objects, expected in (
            ([_parked_car()], "no_eligible_object"),
            ([_parked_car(), uncorrelated_person], "object_not_motion_correlated"),
        ):
            with self.subTest(expected=expected):
                events = Mock()
                events.get.return_value = {"id": 42, "evidence_revision": 1}
                outcome = self._handler(objects, events).refine(
                    "adaptive/visual_backup", "backup",
                    datetime(2026, 11, 20, 3, 0, tzinfo=timezone.utc),
                    {**self._qualification({}), "cover_only": True},
                    existing_event_id=42,
                    require_eligible_object=True,
                    require_motion_correlation=True,
                )
                self.assertEqual(outcome.event_id, 42)
                self.assertIs(outcome.object_detected, False)
                self.assertEqual(outcome.rejection_reason, expected)
                events.refine_event_evidence.assert_not_called()
                attempt = events.record_evidence_attempt.call_args.args[1]
                self.assertEqual(attempt["security_rejection"], expected)

    def test_uncorrelated_eligible_object_still_creates_event_on_backup_check(self) -> None:
        # Motion that explains no object does not erase an eligible one.
        uncorrelated_person = _garage_zoned({
            "label": "person", "confidence": 0.9,
            "box": {"x1": 60, "y1": 5, "x2": 80, "y2": 40},
            "temporal_center_displacement_ratio": 0.001,
            "temporal_center_path_ratio": 0.002,
        })
        events = RecordingEventStore()
        outcome = self._handler([_parked_car(), uncorrelated_person], events).handle(
            "adaptive/visual_backup", "backup",
            datetime(2026, 11, 20, 3, 0, tzinfo=timezone.utc),
            self._qualification({}),
            require_eligible_object=True,
            require_motion_correlation=True,
        )
        self.assertEqual(outcome.event_id, 42)
        self.assertEqual(outcome.motion_correlation["eligible_object_count"], 1)
        self.assertEqual(outcome.motion_correlation["correlated_object_count"], 0)
        stored = json.loads(events.payload["objects_json"])
        person = next(item for item in stored if item.get("label") == "person")
        self.assertEqual(person["incident_ineligible_reasons"], ["object_not_motion_correlated"])


if __name__ == "__main__":
    unittest.main()
