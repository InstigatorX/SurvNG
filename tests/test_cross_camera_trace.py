from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from survng.app.cross_camera_trace import build_cross_camera_trace


def _incident(
    event_id: int,
    camera_id: str,
    started: str,
    *,
    label: str = "person",
    faces: list | None = None,
) -> dict:
    return {
        "id": f"incident-{camera_id}-{event_id}",
        "representative_event_id": event_id,
        "camera_id": camera_id,
        "start_at": started,
        "end_at": started,
        "duration_seconds": 1,
        "event_count": 1,
        "trigger_source": "camera",
        "labels": [label],
        "zones": [],
        "motion_observations": [],
        "faces": faces or [],
        "events": [{"id": event_id, "kind": "motion", "objects": [], "faces": []}],
    }


class CrossCameraTraceTests(unittest.TestCase):
    def test_confirmed_face_match_is_ranked_first(self) -> None:
        anchor = _incident(
            42,
            "gate",
            "2026-08-01T12:00:00+00:00",
            faces=[{
                "identity_id": 7,
                "name": "Steve",
                "status": "confirmed",
                "confidence": 0.95,
            }],
        )
        match = _incident(
            43,
            "front-door",
            "2026-08-01T12:03:00+00:00",
            faces=[{
                "identity_id": 7,
                "name": "Steve",
                "status": "confirmed",
                "confidence": 0.95,
            }],
        )
        manager = SimpleNamespace(
            events=SimpleNamespace(
                list_scene_incidents=lambda **_kwargs: [match],
            ),
            appearance_index=None,
        )

        def resolve_event(_manager, event_id: int):
            return anchor if event_id == 42 else match

        with patch.object(manager.events, "list_scene_incidents", return_value=[match]):
            payload = build_cross_camera_trace(
                manager,
                resolve_event=resolve_event,
                hydrate=lambda _manager, summaries: summaries,
                with_faces=lambda _manager, summaries: summaries,
                event_id=42,
                start_at="2026-08-01T11:45:00+00:00",
                end_at="2026-08-01T12:15:00+00:00",
            )

        self.assertEqual(payload["matches"][0]["match_strength"], "confirmed_identity")
        self.assertEqual(payload["matches"][0]["event_id"], 43)
        self.assertIn("confirmed identity", payload["summary"])

    def test_subject_trace_follows_one_subject_of_the_anchor_event(self) -> None:
        face = {"identity_id": 7, "name": "Steve", "status": "confirmed", "confidence": 0.95}
        anchor = _incident(42, "gate", "2026-08-01T12:00:00+00:00", faces=[face])
        anchor["labels"] = ["person", "car"]
        walker = _incident(43, "front-door", "2026-08-01T12:03:00+00:00", faces=[face])
        parked = _incident(44, "driveway", "2026-08-01T12:04:00+00:00", label="car")
        appearance = Mock(return_value=[])
        manager = SimpleNamespace(
            events=SimpleNamespace(list_scene_incidents=lambda **_kwargs: [walker, parked]),
            appearance_index=SimpleNamespace(matches=appearance),
            config=SimpleNamespace(detector=SimpleNamespace(tracking=SimpleNamespace(vehicle_reid_labels=["car"]))),
        )

        def trace(**subject):
            return build_cross_camera_trace(
                manager,
                resolve_event=lambda _manager, _event_id: anchor,
                hydrate=lambda _manager, summaries: summaries,
                with_faces=lambda _manager, summaries: summaries,
                event_id=42,
                start_at="2026-08-01T11:45:00+00:00",
                end_at="2026-08-01T12:15:00+00:00",
                **subject,
            )

        car = trace(object_label="car", scene_object_id="subject-car", track_id=4)
        # The incident's face belongs to its person, not to the car.
        self.assertEqual([(item["event_id"], item["match_strength"]) for item in car["matches"]], [(44, "context_candidate")])
        self.assertEqual(appearance.call_args.kwargs["scene_object_id"], "subject-car")
        self.assertEqual(appearance.call_args.kwargs["model_kind"], "vehicle")
        self.assertEqual(appearance.call_args.kwargs["subject_track_id"], 4)

        person = trace(object_label="person", scene_object_id="subject-person")
        self.assertEqual([(item["event_id"], item["match_strength"]) for item in person["matches"]], [(43, "confirmed_identity")])
        self.assertEqual(appearance.call_args.kwargs["model_kind"], "person")

        trace()
        self.assertEqual(appearance.call_args.kwargs["scene_object_id"], "")
        self.assertEqual(appearance.call_args.kwargs["model_kind"], "")

    def test_shared_object_label_without_matching_face_is_context_only(self) -> None:
        anchor = _incident(
            42,
            "gate",
            "2026-08-01T12:00:00+00:00",
            faces=[{
                "identity_id": 7,
                "name": "Steve",
                "status": "confirmed",
                "confidence": 0.95,
            }],
        )
        match = _incident(43, "front-door", "2026-08-01T12:03:00+00:00")
        manager = SimpleNamespace(
            events=SimpleNamespace(list_scene_incidents=lambda **_kwargs: [match]),
            appearance_index=None,
        )

        with patch.object(manager.events, "list_scene_incidents", return_value=[match]):
            payload = build_cross_camera_trace(
                manager,
                resolve_event=lambda _manager, event_id: anchor if event_id == 42 else match,
                hydrate=lambda _manager, summaries: summaries,
                with_faces=lambda _manager, summaries: summaries,
                event_id=42,
                start_at="2026-08-01T11:45:00+00:00",
                end_at="2026-08-01T12:15:00+00:00",
            )

        self.assertEqual(payload["matches"][0]["match_strength"], "context_candidate")

    def test_vehicle_appearance_similarity_is_included(self) -> None:
        anchor = _incident(42, "gate", "2026-08-01T12:00:00+00:00", label="car")
        match = _incident(43, "upper-garage", "2026-08-01T12:04:00+00:00", label="truck")
        manager = SimpleNamespace(
            events=SimpleNamespace(list_scene_incidents=lambda **_kwargs: [match]),
            appearance_index=SimpleNamespace(
                matches=lambda *_args, **_kwargs: [{
                    "event_id": 43,
                    "camera_id": "upper-garage",
                    "created_at": "2026-08-01T12:04:00+00:00",
                    "model_kind": "vehicle",
                    "similarity": 0.91,
                    "threshold": 0.8,
                    "visually_similar": True,
                }]
            ),
        )

        with patch.object(manager.events, "list_scene_incidents", return_value=[match]):
            payload = build_cross_camera_trace(
                manager,
                resolve_event=lambda _manager, event_id: anchor if event_id == 42 else match,
                hydrate=lambda _manager, summaries: summaries,
                with_faces=lambda _manager, summaries: summaries,
                event_id=42,
                start_at="2026-08-01T11:45:00+00:00",
                end_at="2026-08-01T12:15:00+00:00",
            )

        self.assertEqual(payload["matches"][0]["match_strength"], "appearance_similarity")
        self.assertAlmostEqual(payload["matches"][0]["appearance_similarity"], 0.91)

    def test_missing_anchor_raises_lookup_error(self) -> None:
        with self.assertRaises(LookupError):
            build_cross_camera_trace(
                SimpleNamespace(events=SimpleNamespace(), appearance_index=None),
                resolve_event=lambda *_args: None,
                hydrate=lambda *_args: [],
                with_faces=lambda _manager, summaries: summaries,
                event_id=99,
            )


if __name__ == "__main__":
    unittest.main()
