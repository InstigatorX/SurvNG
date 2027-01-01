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
        "events": [{"id": event_id, "kind": "motion", "objects": [], "faces": faces or []}],
    }


class CrossCameraTraceTests(unittest.TestCase):
    def test_anchor_camera_follows_requested_event_when_another_camera_has_the_cover(self):
        when = "2026-08-01T12:00:00+00:00"
        face = {"identity_id": 7, "name": "Visitor", "status": "confirmed"}
        anchor = _incident(42, "drive", when, faces=[face])
        anchor["event_count"] = 2
        anchor["episodes"] = [{"camera_id": "entry", "event_ids": [41]},
                              {"camera_id": "drive", "event_ids": [42]}]
        rows = [anchor, _incident(43, "entry", when), _incident(44, "drive", when),
                _incident(45, "road", when, label="visitor", faces=[face])]
        manager = SimpleNamespace(events=SimpleNamespace(list_scene_incidents=lambda **kw: rows))
        payload = build_cross_camera_trace(
            manager, resolve_event=lambda *_: anchor, hydrate=lambda _, items: items,
            with_faces=lambda _, items: items, event_id=41,
        )
        self.assertEqual(payload["anchor_camera_id"], "entry")
        self.assertEqual([m["event_id"] for m in payload["matches"]], [44])

    def test_trace_centers_on_requested_event_and_matches_a_face_across_label_changes(self):
        face = {"identity_id": 7, "name": "Visitor", "status": "confirmed"}
        anchor = _incident(42, "drive", "2026-08-01T12:00:00+00:00", faces=[face])
        requested = "2026-08-01T12:20:00+00:00"
        anchor["events"].append({"id": 41, "camera_id": "entry", "created_at": requested, "faces": [face]})
        peer = _incident(43, "gate", "2026-08-01T12:20:05+00:00", faces=[face], label="pedestrian")

        def search(**kwargs):
            self.assertLess(kwargs["start_at"], peer["start_at"])
            self.assertGreater(kwargs["end_at"], peer["start_at"])
            return [peer]

        manager = SimpleNamespace(events=SimpleNamespace(list_scene_incidents=search))
        query = dict(resolve_event=lambda *_: anchor, hydrate=lambda _, items: items,
                     with_faces=lambda _, items: items, event_id=41)
        trace = build_cross_camera_trace(manager, **query)
        self.assertEqual(trace["anchor_camera_id"], "entry")
        self.assertEqual(trace["matches"][0]["seconds_from_anchor"], 5)
        self.assertEqual(trace["matches"][0]["match_strength"], "confirmed_identity")
        self.assertEqual(build_cross_camera_trace(manager, **query, object_label="person")["matches"], [])

    def test_trace_ignores_faces_from_other_events_after_a_manual_merge(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from survng.app.events import EventStore
        from survng.app.incident_queries import IncidentQueryService
        from tests.test_scene_zone_admission import box, commit, two_lanes

        with TemporaryDirectory() as folder:
            store = EventStore(Path(folder))

            def add(camera, at, label):
                event, _ = commit(store, camera, at, [[(label, box(x, 40))] for x in (6, 36)],
                                  two_lanes(), confidence=.95, alert=True, named=["Lane"])
                return event["id"]

            earlier = add("road", 10000, "porter")
            requested = add("entry", 11200, "pedestrian")
            match = add("gate", 11205, "visitor")
            other = add("dock", 11210, "worker")
            a, b = [store.scene_incident(event_id=e) for e in (earlier, requested)]
            store.correct_scene_incident(a["id"], a["revision"], {
                "operation": "merge", "incident_ids": [b["id"]], "expected_revisions": {b["id"]: b["revision"]},
            })
            people = {requested: 7, match: 7, earlier: 8, other: 8}

            def observations(ids):
                return [dict(observation_id=e, event_id=e, person_id=people[e], person_name=f"Visitor {people[e]}")
                        for e in ids if e in people]

            manager = SimpleNamespace(events=EventStore(Path(folder)), face_identity_observations=observations)
            query = IncidentQueryService()
            trace = query.cross_camera_trace(manager, requested)
            self.assertEqual(trace["anchor_camera_id"], "entry")
            self.assertEqual([(m["event_id"], m["seconds_from_anchor"], m["match_strength"])
                              for m in trace["matches"]], [(match, 5, "confirmed_identity")])
            del people[requested]
            self.assertEqual(query.cross_camera_trace(manager, requested)["matches"], [])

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
