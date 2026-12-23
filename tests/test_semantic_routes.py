from __future__ import annotations

import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

import cv2
import numpy as np
from fastapi import HTTPException
from pydantic import ValidationError

from survng.app.semantic_routes import (
    SemanticRouteDependencies,
    SemanticSearchRequest,
    SemanticVisualSearchRequest,
    SemanticVisualFrameSearchRequest,
    create_semantic_router,
    normalized_crop_bounds,
)


class SemanticVisualFrameRouteTests(TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.preview_path = Path(self.temporary.name) / "preview.jpg"
        image = np.zeros((100, 200, 3), dtype=np.uint8)
        image[:, :100] = (0, 0, 255)
        image[:, 100:] = (0, 255, 0)
        self.assertTrue(cv2.imwrite(str(self.preview_path), image))

        self.search_image = Mock(return_value=[
            SimpleNamespace(
                event_id=9,
                score=0.82,
                rank_score=0.81,
                match_strength="strong_match",
                component_scores={"full": 0.82},
                source_kind="object_crop",
                source_key="person:0",
                object_label="person",
                bbox=[1, 2, 3, 4],
            )
        ])
        self.search_event_object = Mock(return_value=[])
        self.search_text = Mock(return_value=self.search_image.return_value)
        self.preview = Mock(return_value=self.preview_path)
        self.scene_incident = Mock()
        self.scene_incident_metadata = Mock(return_value={
            9: {
                "incident_id": "incident-yard-9",
                "establishment": {"status": "established"},
            }
        })
        self.manager = SimpleNamespace(
            camera=lambda camera_id: object() if camera_id == "gate" else None,
            recorder=SimpleNamespace(
                recording_rows_between=Mock(return_value=[{
                    "start_epoch": 100.0,
                    "end_epoch": 110.0,
                    "path": "gate.mp4",
                }])
            ),
            semantic_search=SimpleNamespace(
                search_image=self.search_image,
                search_event_object=self.search_event_object,
                search_text=self.search_text,
            ),
            events=SimpleNamespace(
                get=Mock(return_value={
                    "id": 8,
                    "camera_id": "gate",
                    "kind": "object",
                    "created_at": "2026-08-27T15:59:00+00:00",
                    "objects_json": '[{"label":"person","bbox":[1,2,3,4]}]',
                }),
                get_many=Mock(return_value=[{
                    "id": 9,
                    "camera_id": "yard",
                    "kind": "object",
                    "created_at": "2026-08-27T16:00:00+00:00",
                }]),
                scene_incident=self.scene_incident,
                scene_incident_metadata=self.scene_incident_metadata,
            ),
            faces=None,
            config=SimpleNamespace(
                base_path="/survng",
                semantic_search=SimpleNamespace(max_results=50),
            ),
        )
        dependencies = SemanticRouteDependencies(
            get_manager=lambda: self.manager,
            manager_lock=threading.RLock(),
            recording_preview_path=self.preview,
        )
        self.handler = create_semantic_router(dependencies).handlers[
            "semantic_visual_frame_search"
        ]
        self.event_handler = create_semantic_router(dependencies).handlers[
            "semantic_visual_search"
        ]
        self.text_handler = create_semantic_router(dependencies).handlers[
            "semantic_search"
        ]

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_text_search_passes_priority_to_ranking(self) -> None:
        for priority in ("high", "low,high"):
            self.text_handler(SemanticSearchRequest(query="car", priority=priority))
            self.assertEqual(self.search_text.call_args.kwargs["priority"], priority)
        with self.assertRaises(ValidationError):
            SemanticSearchRequest(query="car", priority="urgent")

    def test_classifier_search_uses_an_eligible_hit_before_collapsing_the_incident(self):
        # Several vehicles share an incident. Each result must keep the image,
        # event and score of the actual hit that could be tagged.
        def hit(event, observation, box, score):
            return SimpleNamespace(**{**vars(self.search_image.return_value[0]), "event_id": event,
                "object_label": "car", "observation_id": observation, "bbox": box, "score": score})

        self.search_text.return_value = [
            hit(9, "", [0, 0, 600, 400], .99),
            hit(9, "hidden", [0, 0, 400, 300], .95),
            hit(9, "live", [0, 0, 81, 32], .93),
            hit(10, "only-small", [0, 0, 80, 40], .91),
            hit(11, "main", [10, 20, 258, 115], .89),
            hit(11, "another", [0, 0, 460, 205], .85),
        ]
        self.scene_incident_metadata.return_value.update({
            10: {"incident_id": "other-visit"}, 11: {"incident_id": "incident-yard-9"},
        })
        self.manager.events.get_many.return_value.extend([{"id": 10}, {"id": 11}])
        picked = self.manager.events.classifier_search_observations = Mock(return_value={"main": True, "only-small": False})

        plain = self.text_handler(SemanticSearchRequest(query="truck"))
        self.assertIsNone(plain["results"][0]["evidence"]["observation_id"])
        self.assertNotIn("alternate_match", plain["results"][0]["evidence"])
        self.manager.events.classifier_search_observations.assert_not_called()
        result = self.text_handler(SemanticSearchRequest(query="truck", classifier_key="delivery_vehicle"))
        self.assertEqual([r["evidence"]["observation_id"] for r in result["results"]], ["only-small", "main"])
        main = result["results"][1]
        self.assertTrue(main["evidence"]["alternate_match"])
        self.assertFalse(result["results"][0]["evidence"]["alternate_match"])
        self.assertEqual((main["event"]["id"], main["score"]), (11, .89))
        self.assertEqual(main["snapshot_url"], "/survng/api/object-classifiers/crops/main")
        self.assertTrue(self.search_text.call_args.kwargs["classifier_crops"])
        picked.assert_called_once_with("delivery_vehicle", ["hidden", "live", "only-small", "main", "another"],
                                       generation=None)
        picked.return_value = None
        with self.assertRaises(HTTPException) as error:
            self.text_handler(SemanticSearchRequest(query="truck", classifier_key="missing"))
        self.assertEqual(error.exception.status_code, 404)

    def test_crop_math_clamps_epsilon_at_image_edge(self) -> None:
        self.assertEqual(
            normalized_crop_bounds(
                200,
                100,
                x=0.75,
                y=0.5,
                width=0.2500005,
                height=0.5000005,
            ),
            (150, 50, 200, 100),
        )

    def test_visual_frame_request_rejects_crop_outside_preview(self) -> None:
        with self.assertRaises(ValidationError):
            SemanticVisualFrameSearchRequest.model_validate({
                "camera_id": "gate",
                "epoch": 105.0,
                "x": 0.8,
                "y": 0.1,
                "width": 0.3,
                "height": 0.5,
            })
        self.assertEqual(self.preview.call_count, 0)

    def test_visual_frame_search_crops_exact_preview_and_hydrates_hits(self) -> None:
        payload = self.handler(SemanticVisualFrameSearchRequest.model_validate({
            "camera_id": "gate",
            "epoch": 105.25,
            "source": "main",
            "x": 0.5,
            "y": 0.25,
            "width": 0.25,
            "height": 0.5,
            "camera_ids": ["yard"],
            "source_kinds": ["object_crop"],
            "exclude_event_id": 8,
        }))

        self.assertEqual(payload["query_mode"], "visual")
        self.assertEqual(payload["crop"], {
            "x": 0.5,
            "y": 0.25,
            "width": 0.25,
            "height": 0.5,
        })
        self.assertEqual(payload["results"][0]["event"]["id"], 9)
        self.assertEqual(
            payload["results"][0]["thumbnail_url"],
            "/survng/api/events/9/thumbnail.jpg?width=320&quality=82&focus_bbox=1,2,3,4&aspect_w=16&aspect_h=11",
        )
        self.assertEqual(
            payload["results"][0]["snapshot_url"],
            "/survng/api/events/9/snapshot.jpg",
        )
        preview_args, preview_kwargs = self.preview.call_args
        self.assertIs(preview_args[0], self.manager)
        self.assertEqual(preview_args[2], 105.25)
        self.assertEqual(preview_kwargs, {"width": 1280, "exact": True})
        crop = self.search_image.call_args.args[0]
        self.assertEqual(crop.shape, (50, 50, 3))
        self.assertTrue(np.all(crop[:, :, 1] > 200))
        self.assertEqual(
            self.search_image.call_args.kwargs["source_kinds"],
            ["object_crop"],
        )
        self.assertEqual(self.search_image.call_args.kwargs["limit"], 50)
        self.assertEqual(
            self.search_image.call_args.kwargs["exclude_event_ids"],
            [8],
        )
        self.assertTrue(self.search_image.call_args.kwargs["unique_events"])

    def test_visual_event_search_excludes_anchor_before_unique_result_limit(self) -> None:
        self.search_event_object.return_value = [
            SimpleNamespace(
                event_id=8,
                score=0.99,
                rank_score=0.99,
                match_strength="visual_similarity",
                component_scores={"full": 0.99},
                source_kind="object_crop",
                source_key="person:1",
                object_label="person",
                bbox=[2, 3, 4, 5],
            ),
            self.search_image.return_value[0],
            SimpleNamespace(
                event_id=9,
                score=0.80,
                rank_score=0.80,
                match_strength="visual_similarity",
                component_scores={"full": 0.80},
                source_kind="full_frame",
                source_key="frame",
                object_label="",
                bbox=None,
            ),
        ]

        payload = self.event_handler(SemanticVisualSearchRequest.model_validate({
            "event_id": 8,
            "object_index": 0,
            "limit": 1,
        }))

        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["results"][0]["event"]["id"], 9)
        call = self.search_event_object.call_args
        self.assertEqual(call.kwargs["limit"], 1)
        self.assertEqual(call.kwargs["exclude_event_ids"], [8])
        self.assertTrue(call.kwargs["unique_events"])

    def test_text_search_batches_incident_metadata_without_expanding_scenes(self) -> None:
        payload = self.text_handler(SemanticSearchRequest(
            query="person wearing red shirt",
            limit=10,
        ))

        self.assertEqual(payload["results"][0]["incident_id"], "incident-yard-9")
        self.assertEqual(
            payload["results"][0]["establishment"],
            {"status": "established"},
        )
        self.scene_incident_metadata.assert_called_once_with([9])
        self.scene_incident.assert_not_called()

    def test_preview_http_error_is_preserved(self) -> None:
        self.preview.side_effect = HTTPException(
            status_code=429,
            detail="preview capacity is busy",
        )

        with self.assertRaises(HTTPException) as raised:
            self.handler(SemanticVisualFrameSearchRequest.model_validate({
                "camera_id": "gate",
                "epoch": 105.0,
                "x": 0,
                "y": 0,
                "width": 1,
                "height": 1,
            }))

        self.assertEqual(raised.exception.status_code, 429)
        self.assertEqual(raised.exception.detail, "preview capacity is busy")
