from __future__ import annotations

import threading
import tempfile
import json
from pathlib import Path
from survng.app.events import EventStore
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import HTTPException

from survng.app.incident_queries import (
    IncidentQueryDependencies,
    IncidentQueryService,
    create_incident_query_router,
)
from survng.app.identity_projection import identity_summaries
from survng.app.manager_access import ManagerAccessCoordinator


class IncidentQueryRouterTest(unittest.TestCase):
    def test_event_evidence_without_scene_membership(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp))
            event = store.add_event("garage", "motion", objects_json='[{"label":"person","confidence":0.9}]')
            with store._connect() as conn:
                conn.execute("delete from scene_event_membership where event_id=?", (event["id"],))
            self.assertIsNone(store.scene_incident(event_id=event["id"]))
            manager = SimpleNamespace(events=store, face_identity_observations=lambda _ids: [])
            bundle = create_incident_query_router(IncidentQueryDependencies(
                get_manager=lambda: manager, manager_lock=threading.RLock(),
            ), IncidentQueryService())
            result = bundle.handlers["event_evidence"](event["id"])
            self.assertEqual(result["id"], event["id"])
            self.assertEqual(result["camera_id"], "garage")
            self.assertEqual(result["objects"][0]["label"], "person")
            with self.assertRaises(HTTPException) as raised:
                bundle.handlers["event_evidence"](event["id"] + 100)
            self.assertEqual(raised.exception.status_code, 404)
            self.assertIsNone(store.scene_incident(event_id=event["id"]))

    def test_priority_rules_round_trip_and_preview_use_camera_zone_pairs(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from survng.app.config import DetectionZone
        from survng.app.security import required_api_scope

        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp))
            points = [{"x": 0, "y": 0}, {"x": 1, "y": 0}, {"x": 0, "y": 1}]
            manager = SimpleNamespace(events=store, config=SimpleNamespace(cameras=[
                SimpleNamespace(id="gate", name="Gate", zones=[DetectionZone(points=points, name="Driveway"),
                                DetectionZone(points=points, name="Shrubs", behavior="ignore")]),
                SimpleNamespace(id="back", name="Back", zones=[DetectionZone(points=points, name="Road", object_classes=["car"]),
                                DetectionZone(points=points, name="Old", enabled=False)]),
            ]))
            app = FastAPI()
            bundle = create_incident_query_router(IncidentQueryDependencies(
                get_manager=lambda: manager, manager_lock=threading.RLock(),
            ), IncidentQueryService())
            app.include_router(bundle.router)
            root = "/api/incident-priority-rules"
            for verb, path in [("GET", root), ("POST", root + "/preview"), ("POST", root),
                               ("PUT", root + "/1"), ("DELETE", root + "/1")]:
                self.assertEqual(required_api_scope(verb, path), "admin")
            targets = [{"camera_id": "back", "zone": "Road"}, {"camera_id": "gate", "zone": "Driveway"}]
            body = {"label": " Car ", "priority": "high", "targets": targets}
            with TestClient(app) as client:
                options = client.get(root).json()["targets"]
                self.assertEqual({(row["camera_id"], row["zone"]) for row in options},
                                 {("back", "Road"), ("gate", "Driveway")})
                # Preview reads recent evidence without saving the candidate.
                store.preview_incident_priority = Mock(return_value={"matches": [], "scanned": 0, "limit": 100})
                preview = client.post(root + "/preview", json=body)
                self.assertEqual(preview.status_code, 200, preview.text)
                self.assertEqual(preview.json()["matches"], [])
                store.preview_incident_priority.assert_called_once_with({**body, "label": "car"})
                self.assertEqual(client.get(root).json()["rules"], [])
                for invalid in [{**body, "label": "  "}, {**body, "priority": "urgent"}, {**body, "targets": []},
                                {**body, "targets": [targets[0], targets[0]]},
                                {**body, "targets": [{"camera_id": "gate", "zone": "Road"}]},
                                {**body, "label": "dog"}]:
                    with self.subTest(invalid=invalid):
                        self.assertEqual(client.post(root, json=invalid).status_code, 422)
                response = client.post(root, json=body)
                self.assertEqual(response.status_code, 201, response.text)
                rule = response.json()
                self.assertEqual(rule, {**body, "label": "car", "id": rule["id"]})
                # A reopened store must see both targets and the same rule id.
                manager.events = EventStore(Path(tmp))
                self.assertEqual(client.get(root).json()["rules"], [rule])
                item = f"{root}/{rule['id']}"
                update = {**body, "priority": "low", "targets": targets[:1]}
                invalid = {**update, "targets": [{"camera_id": "back", "zone": "Old"}]}
                self.assertEqual(client.put(item, json=invalid).status_code, 422)
                self.assertEqual(client.get(root).json()["rules"], [rule])
                self.assertEqual(client.put(item, json=update).json(),
                                 {**update, "label": "car", "id": rule["id"]})
                self.assertEqual(client.delete(item).status_code, 204)
                self.assertEqual(client.get(root).json()["rules"], [])
                self.assertEqual(client.put(item, json=body).status_code, 404)
                self.assertEqual(client.delete(item).status_code, 404)
                self.assertEqual(client.get("/api/incidents/feed?priority=normal,high").status_code, 200)
                self.assertEqual(client.get("/api/incidents/search?priority=low,typo").status_code, 422)
                self.assertEqual(client.get("/api/incidents/search?priority=typo").status_code, 422)

    def test_recent_feed_pages_canonical_membership(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp))
            first = store.add_event("older", "motion", created_at="2026-07-30T00:00:00+00:00")
            newer = store.add_event("newer", "motion", created_at="2026-07-30T00:00:10+00:00")
            store.add_event("older", "motion", created_at="2026-07-30T00:00:20+00:00")
            manager = SimpleNamespace(events=store)
            page, more, scanned = IncidentQueryService.recent_filtered_summaries(manager, limit=1, offset=0, gap_seconds=5, event_type="all")
            self.assertEqual(page[0]["event_ids"], [newer["id"]])
            self.assertTrue(more)
            self.assertEqual(scanned[0]["camera_ids"], ["newer", "older"])
            self.assertEqual(store.scene_incident(event_id=first["id"])["event_count"], 2)

    def test_search_keeps_full_day_cameras_and_labels_but_narrows_zones(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp))
            for camera, label, zone in (("gate", "person", "front"), ("garage", "vehicle", "drive"), ("gate", "vehicle", "road")):
                store.add_event(camera, "object", created_at="2026-01-01T12:00:00+00:00" if camera == "garage" or label == "person" else "2026-01-01T15:00:00+00:00",
                                objects_json=json.dumps([{"label":label,"confidence":.9,"zones":[zone]}]))
            manager = SimpleNamespace(events=store, face_identity_observations=lambda _ids: [])
            result = IncidentQueryService.search(manager, day="2026-01-01", time_zone="UTC", camera_id="gate", event_type="all")
            self.assertEqual({item["camera_id"] for item in result["items"]}, {"gate"})
            # Cameras and labels stay whole, so a choice never hides its alternatives.
            self.assertEqual(result["facets"]["camera_ids"], ["garage", "gate"])
            self.assertEqual(result["facets"]["labels"], ["person", "vehicle"])
            # Zones follow the chosen cameras, then the chosen objects as well.
            self.assertEqual(result["facets"]["zones"], ["front", "road"])
            narrowed = IncidentQueryService.search(manager, day="2026-01-01", time_zone="UTC", camera_id="gate", object_label="vehicle", event_type="all")
            self.assertEqual(narrowed["facets"]["zones"], ["road"])
            whole = IncidentQueryService.search(manager, day="2026-01-01", time_zone="UTC", event_type="all")
            self.assertEqual(whole["facets"]["zones"], ["drive", "front", "road"])

    def test_gallery_defers_filter_choices_only_when_another_page_follows(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp))
            for camera in ("gate", "yard"):
                store.add_event(camera, "motion", created_at="2026-01-01T12:00:00+00:00")
            manager = SimpleNamespace(events=store)
            search = create_incident_query_router(IncidentQueryDependencies(
                get_manager=lambda: manager, manager_lock=threading.RLock(),
            ), IncidentQueryService()).handlers["incident_search"]
            store.scene_incident_facets = Mock(wraps=store.scene_incident_facets)
            opening = dict(day="2026-01-01", event_type="all", compact=True, defer_facets=True)
            first = search(**opening, limit=1)
            self.assertEqual(len(first["items"]), 1)
            self.assertNotIn("facets", first)
            store.scene_incident_facets.assert_not_called()
            following = search(**opening, limit=1, offset=1)
            self.assertEqual(following["facets"]["camera_ids"], ["gate", "yard"])
            self.assertEqual(search(**opening, limit=2)["facets"], following["facets"])

    def test_search_covers_a_range_of_days_with_counts_per_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp))
            for at in ("2026-01-01T12:00:00+00:00", "2026-01-02T09:00:00+00:00", "2026-01-02T18:00:00+00:00", "2026-01-04T12:00:00+00:00"):
                store.add_event("gate", "object", created_at=at, objects_json=json.dumps([{"label":"person","confidence":.9}]))
            manager = SimpleNamespace(events=store, face_identity_observations=lambda _ids: [])
            day = IncidentQueryService.search(manager, day="2026-01-02", time_zone="UTC", event_type="all")
            self.assertEqual(day["total"], 2)
            self.assertNotIn("day_counts", day)
            self.assertEqual((day["start_day"], day["end_day"]), ("2026-01-02", "2026-01-02"))
            ranged = IncidentQueryService.search(manager, start_day="2026-01-01", end_day="2026-01-03", time_zone="UTC", event_type="all")
            self.assertEqual(ranged["total"], 3)
            self.assertEqual(ranged["day_counts"], {"2026-01-02": 2, "2026-01-01": 1})
            self.assertEqual((ranged["start_day"], ranged["end_day"], ranged["day"]), ("2026-01-01", "2026-01-03", "2026-01-03"))
            self.assertEqual(ranged["end_at"], "2026-01-04T00:00:00+00:00")
            # A range of one day still answers as a range, with its count.
            single = IncidentQueryService.search(manager, start_day="2026-01-02", end_day="2026-01-02", time_zone="UTC", event_type="all")
            self.assertEqual(single["day_counts"], {"2026-01-02": 2})
            # With a person chosen, days are counted by the incidents' own start.
            named = SimpleNamespace(events=store, face_identity_observations=lambda ids: [{"event_id": event_id, "person_id": 7} for event_id in ids])
            by_person = IncidentQueryService.search(named, start_day="2026-01-01", end_day="2026-01-03", time_zone="UTC", event_type="all", person_id="7")
            self.assertEqual((by_person["total"], by_person["day_counts"]), (3, {"2026-01-02": 2, "2026-01-01": 1}))
            later = IncidentQueryService.search(manager, start_day="2026-01-01", end_day="2026-01-03", time_zone="UTC", event_type="all", offset=1)
            self.assertNotIn("day_counts", later, "only the first page carries the counts")
            for start, end in (("2026-01-03", "2026-01-01"), ("2026-01-01", "2026-02-01")):
                with self.assertRaises(HTTPException) as raised:
                    IncidentQueryService.search(manager, start_day=start, end_day=end, time_zone="UTC")
                self.assertEqual(raised.exception.status_code, 422)

    def test_confidence_floor_keeps_motion_only_incidents_when_both_kinds_are_shown(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp))
            store.add_event("gate", "motion", created_at="2026-01-01T08:00:00+00:00")
            store.add_event("gate", "object", created_at="2026-01-01T12:00:00+00:00", objects_json=json.dumps([{"label":"person","confidence":.9}]))
            store.add_event("gate", "object", created_at="2026-01-01T16:00:00+00:00", objects_json=json.dumps([{"label":"person","confidence":.98}]))
            manager = SimpleNamespace(events=store, face_identity_observations=lambda _ids: [])
            search = lambda event_type: IncidentQueryService.search(manager, day="2026-01-01", time_zone="UTC", event_type=event_type, min_confidence=.95)["total"]
            self.assertEqual(search("object"), 1)
            self.assertEqual(search("all"), 2, "the confident detection and the motion-only incident")

    def test_people_facet_names_people_seen_with_the_chosen_cameras(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp))
            gate = store.add_event("gate", "object", created_at="2026-01-01T12:00:00+00:00", objects_json=json.dumps([{"label":"person","confidence":.9}]))
            garage = store.add_event("garage", "object", created_at="2026-01-02T12:00:00+00:00", objects_json=json.dumps([{"label":"person","confidence":.9}]))
            named = {gate["id"]: 7, garage["id"]: 9}
            manager = SimpleNamespace(events=store, face_identity_observations=lambda ids: [
                {"event_id": event_id, "person_id": named[event_id]} for event_id in ids if event_id in named])
            facet = lambda **filters: IncidentQueryService.people_facet(manager, time_zone="UTC", **filters)
            self.assertEqual(facet(day="2026-01-01")["person_ids"], [7])
            self.assertEqual(facet(start_day="2026-01-01", end_day="2026-01-02")["person_ids"], [7, 9])
            self.assertEqual(facet(start_day="2026-01-01", end_day="2026-01-02", camera_id="garage")["person_ids"], [9])
            self.assertEqual(facet(start_day="2026-01-01", end_day="2026-01-02", object_label="vehicle")["person_ids"], [])
            self.assertTrue(facet(day="2026-01-01")["complete"])

    def test_people_filter_reads_memberships_without_loading_event_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp))
            first, second, later = [
                store.add_event("gate", "motion", created_at=f"2026-01-01T{at}+00:00")
                for at in ("12:00:00", "12:00:05", "14:00:00")
            ]
            seen = []
            manager = SimpleNamespace(events=store, face_identity_observations=lambda ids: seen.extend(ids) or [])
            queries = []
            connect = store._connect

            def traced():
                conn = connect()
                conn.set_trace_callback(queries.append)
                return conn

            store._connect = traced
            IncidentQueryService.people_facet(manager, day="2026-01-01", time_zone="UTC")
            self.assertCountEqual(seen, [first["id"], second["id"], later["id"]])
            self.assertNotIn("from events ", " ".join(queries).lower())

    def test_confirmed_identity_wins_over_automatic_duplicate(self) -> None:
        identities = identity_summaries([
            {
                "identity_id": 3,
                "person_id": 3,
                "name": "Steve",
                "status": "automatic",
                "confidence": 0.99,
                "observation_id": 10,
            },
            {
                "identity_id": 3,
                "person_id": 3,
                "name": "Steve",
                "status": "confirmed",
                "confidence": 0.75,
                "observation_id": 11,
            },
        ])

        self.assertEqual(len(identities), 1)
        self.assertEqual(identities[0]["status"], "confirmed")

    def test_face_enrichment_preserves_automatic_identity_provenance(self) -> None:
        manager = SimpleNamespace(
            face_identity_observations=lambda _ids: [
                    {
                        "observation_id": 10,
                        "event_id": 7,
                        "person_id": 3,
                        "person_name": "Steve",
                        "candidate_person_id": None,
                        "match_confidence": 0.88,
                        "review_status": "auto_identified",
                        "auto_identified": 1,
                        "consensus": {},
                    }
                ]
        )

        result = IncidentQueryService.with_faces(
            manager,
            [{"events": [{"id": 7, "objects": []}]}],
        )

        identity = result[0]["primary_identity"]
        self.assertEqual(identity["name"], "Steve")
        self.assertEqual(identity["status"], "automatic")
        self.assertEqual(identity["review_status"], "auto_identified")
        self.assertEqual(identity["source"], "automatic")

    def test_face_enrichment_keeps_distinct_unknown_tracks(self) -> None:
        manager = SimpleNamespace(
            face_identity_observations=lambda _ids: [
                    {
                        "observation_id": 11,
                        "event_id": 7,
                        "person_id": None,
                        "candidate_person_id": None,
                        "confidence": 0.8,
                        "consensus": {"candidate_count": 3},
                    },
                    {
                        "observation_id": 12,
                        "event_id": 7,
                        "person_id": None,
                        "candidate_person_id": None,
                        "confidence": 0.7,
                        "consensus": {"candidate_count": 2},
                    },
                ]
        )
        incidents = [{"events": [{"id": 7}]}]

        result = IncidentQueryService.with_faces(manager, incidents)

        self.assertEqual(len(result[0]["faces"]), 2)
        self.assertEqual(
            {face["candidate_count"] for face in result[0]["faces"]},
            {2, 3},
        )

    def test_feed_resolves_manager_while_generation_lock_is_held(self) -> None:
        class GenerationLock:
            held = False

            def __enter__(self) -> None:
                self.held = True

            def __exit__(self, *_args: object) -> None:
                self.held = False

        lock = GenerationLock()
        active_manager = object()

        def get_manager() -> object:
            self.assertTrue(lock.held)
            return active_manager

        service = Mock(spec=IncidentQueryService)

        def feed(*_args: object, **_kwargs: object) -> dict:
            self.assertFalse(lock.held)
            return {"items": []}

        service.feed.side_effect = feed
        bundle = create_incident_query_router(
            IncidentQueryDependencies(
                get_manager=get_manager,
                manager_lock=lock,
                manager_access=ManagerAccessCoordinator(),
            ),
            service,
        )

        response = bundle.handlers["incident_feed"](
            event_type="object",
            camera_id="gate",
            limit=12,
        )

        self.assertEqual(response, {"items": []})
        service.feed.assert_called_once_with(
            active_manager,
            event_type="object",
            camera_id="gate",
            priority="",
            object_label="",
            zone="",
            limit=12,
            offset=0,
            gap_seconds=45,
        )

    def test_by_event_not_found_is_decided_inside_query_boundary(self) -> None:
        service = Mock(spec=IncidentQueryService)
        service.resolve_event.return_value = None
        bundle = create_incident_query_router(
            IncidentQueryDependencies(
                get_manager=lambda: SimpleNamespace(),
                manager_lock=threading.RLock(),
            ),
            service,
        )

        with self.assertRaises(HTTPException) as raised:
            bundle.handlers["incident_for_event"](99)
        self.assertEqual(raised.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()


class NotificationIncidentTest(unittest.TestCase):
    def test_historical_link_resolves_alias_and_rejects_unknown_camera(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp))
            event = store.add_event("front-door", "motion")
            service = IncidentQueryService()
            manager = SimpleNamespace(events=store, face_identity_observations=lambda _ids: [],
                incidents=SimpleNamespace(get=lambda _key: None),
                config=SimpleNamespace(cameras=[SimpleNamespace(id="front-door", name="Front Door")]))
            result = service.notification_detail(manager, f"incident-front-door-{event['id']}")
            self.assertEqual(result["camera_name"], "Front Door")
            self.assertEqual(result["incident_id"], store.scene_incident(event_id=event["id"])["id"])
            for key in ("invalid", f"incident-garage-{event['id']}", "incident-front-door-0"):
                with self.assertRaises(HTTPException) as error:
                    service.notification_detail(manager, key)
                self.assertEqual(error.exception.status_code, 404)

    def test_membership_survives_partial_event_retention(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp))
            first = store.add_event("gate", "motion", created_at="2026-09-13T01:00:00+00:00")
            second = store.add_event("gate", "motion", created_at="2026-09-13T01:00:10+00:00")
            original = store.scene_incident(event_id=first["id"])["id"]
            with store._connect() as conn:
                conn.execute("delete from events where id=?", (first["id"],))
            result = store.scene_incident(f"incident-gate-{first['id']}")
            self.assertEqual(result["id"], original)
            self.assertEqual(result["event_ids"], [second["id"]])
