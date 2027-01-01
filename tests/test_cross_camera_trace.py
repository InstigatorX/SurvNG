from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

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
    def test_anchor_camera_follows_requested_event_when_another_camera_has_the_cover(self):
        when = "2026-08-01T12:00:00+00:00"
        anchor = _incident(42, "drive", when)
        anchor["episodes"] = [{"camera_id": "entry", "event_ids": [41]},
                              {"camera_id": "drive", "event_ids": [42]}]
        rows = [anchor, _incident(43, "entry", when), _incident(44, "drive", when)]
        manager = SimpleNamespace(events=SimpleNamespace(list_scene_incidents=lambda **kw: rows))
        payload = build_cross_camera_trace(
            manager, resolve_event=lambda *_: anchor, hydrate=lambda _, items: items,
            with_faces=lambda _, items: items, event_id=41,
        )
        self.assertEqual(payload["anchor_camera_id"], "entry")
        self.assertEqual([m["event_id"] for m in payload["matches"]], [44])

    def test_other_camera_only_and_automatic_matches_reconcile(self):
        face = {"identity_id": 7, "name": "Visitor", "status": "automatic"}
        when = "2026-08-01T12:00:00+00:00"
        anchor = _incident(42, "gate", when, faces=[face])
        rows = [_incident(43, "gate", when, faces=[face]),
                _incident(44, "front-door", when, faces=[face])]
        manager = SimpleNamespace(events=SimpleNamespace(list_scene_incidents=lambda **kw: rows))
        payload = build_cross_camera_trace(
            manager, resolve_event=lambda *_: anchor, hydrate=lambda _, items: items,
            with_faces=lambda _, items: items, event_id=42, limit=1,
        )
        self.assertEqual([m["event_id"] for m in payload["matches"]], [44])
        self.assertEqual(payload["counts"]["automatic_identity"], 1)
        self.assertEqual(sum(payload["counts"].values()), len(payload["matches"]))
        self.assertIn("1 automatic", payload["summary"])
        self.assertFalse(payload["scan_truncated"])

    def test_busy_window_discloses_partial_scan_without_excluding_unanchored_search(self):
        rows = [_incident(i, "gate", "2026-08-01T12:00:00+00:00") for i in range(1, 502)]
        manager = SimpleNamespace(events=SimpleNamespace(
            list_scene_incidents=lambda **kw: rows[:kw["limit"]],
        ))
        payload = build_cross_camera_trace(
            manager, resolve_event=lambda *_: None, hydrate=lambda _, items: items,
            with_faces=lambda _, items: items, object_label="person",
        )
        self.assertTrue(payload["scan_truncated"])
        self.assertIn("500", payload["summary"])
        self.assertEqual(len(payload["matches"]), 12)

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

    def test_missing_anchor_raises_lookup_error(self) -> None:
        with self.assertRaises(LookupError):
            build_cross_camera_trace(
                SimpleNamespace(events=SimpleNamespace()),
                resolve_event=lambda *_args: None,
                hydrate=lambda *_args: [],
                with_faces=lambda _manager, summaries: summaries,
                event_id=99,
            )


if __name__ == "__main__":
    unittest.main()
