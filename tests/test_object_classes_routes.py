"""Object classifier routes and tagging an incident's object."""
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch

import numpy as np
from fastapi import FastAPI
from fastapi.testclient import TestClient

from survng.app.events import EventStore
from survng.app.incident_queries import IncidentQueryDependencies, IncidentQueryService, create_incident_query_router
from survng.app.manager_access import ManagerAccessCoordinator
from survng.app.object_classes.model import SIGLIP2_GENERATION
from survng.app.object_classes.routes import ObjectClassRouteDependencies, create_object_class_router
from survng.app.object_classes.service import ObjectClassificationService
from survng.app.security import required_api_scope
from survng.app.semantic_search import SemanticEvidence, SemanticIndex, SemanticModelIdentity, semantic_query_plan

BASE = 1780000000
IDENTITY = SemanticModelIdentity("siglip2", *SIGLIP2_GENERATION, 8)


class _Queries(IncidentQueryService):
    @staticmethod
    def with_faces(manager, incidents):
        return incidents


class ObjectClassRoutesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.store = EventStore(root)
        self.index = SemanticIndex(self.store.db_path)
        search = SimpleNamespace(current_identity=lambda: IDENTITY)
        self.manager = SimpleNamespace(
            events=self.store, state_events=Mock(),
            config=SimpleNamespace(semantic_search=SimpleNamespace(enabled=True, object_classifiers=True, max_results=100)),
            semantic_search=Mock(),
            object_classes=ObjectClassificationService(
                events=self.store, semantic_index=self.index, semantic_search=lambda: search,
                enabled=lambda: True, storage_dir=root, read_frame=lambda path: None),
        )
        app = FastAPI()
        self.access = ManagerAccessCoordinator()
        self.reload_lock = threading.RLock()
        app.include_router(create_object_class_router(ObjectClassRouteDependencies(
            get_manager=lambda: self.manager, manager_lock=self.reload_lock, manager_access=self.access)))
        app.include_router(create_incident_query_router(
            IncidentQueryDependencies(get_manager=lambda: self.manager, manager_lock=threading.RLock()), _Queries()).router)
        self.client = TestClient(app)

    def add_car(self, seconds=0, crops=True):
        event = self.store.add_event("drive", "motion", created_at=datetime.fromtimestamp(BASE + seconds, timezone.utc).isoformat(),
                                     objects_json=json.dumps([{"label": "car", "confidence": .9, "temporal_observations": 5,
                                                               "box": {"x1": 0, "y1": 0, "x2": 200, "y2": 200}}]))
        with sqlite3.connect(self.store.db_path) as conn:
            observations = [row[0] for row in conn.execute("select id from scene_observations where event_id=?", (event["id"],))]
        if crops:
            records = [SemanticEvidence(event["id"], "drive", event["created_at"], "object_crop", f"scene:{oid}", "snap.jpg",
                                        "car", (0, 0, 200, 200), observation_id=oid) for oid in observations]
            self.index.upsert(records, np.eye(8, dtype=np.float32)[:len(records)], IDENTITY)
        incident = self.store.scene_incident(event_id=event["id"])
        return incident, incident["scene_objects"][0]["id"], observations

    def tag(self, incident, object_id, class_key, revision=None):
        return self.client.post(f"/api/incidents/{incident['id']}/objects/{object_id}/class", json={
            "classifier": "delivery_vehicle", "class": class_key,
            "expected_revision": incident["revision"] if revision is None else revision})

    def test_writes_need_the_admin_scope_and_reads_the_read_scope(self):
        self.assertEqual(required_api_scope("GET", "/api/object-classifiers"), "read")
        for method, path in (("POST", "/api/object-classifiers"), ("PATCH", "/api/object-classifiers/x"),
                             ("DELETE", "/api/object-classifiers/x"), ("POST", "/api/object-classifiers/x/classes"),
                             ("PATCH", "/api/object-classifiers/x/classes/y"),
                             ("DELETE", "/api/object-classifiers/x/classes/y"),
                             ("POST", "/api/incidents/i/objects/o/class"), ("DELETE", "/api/incidents/i/objects/o/class")):
            self.assertEqual(required_api_scope(method, path), "admin", (method, path))

    def test_list_shows_the_measured_delivery_classes(self):
        body = self.client.get("/api/object-classifiers").json()
        [delivery] = body["classifiers"]
        self.assertEqual(delivery["key"], "delivery_vehicle")
        self.assertEqual(delivery["state"], "active")
        self.assertEqual([(c["key"], c["measured"], c["visits"]) for c in delivery["classes"]],
                         [("fedex", True, 0), ("ups", True, 0), ("usps", True, 0), ("amazon", True, 0)])
        self.manager.config.semantic_search.object_classifiers = False
        self.assertEqual(self.client.get("/api/object-classifiers").json()["classifiers"][0]["state"], "smart_search_off")

    def test_create_classifier_and_add_archive_classes(self):
        created = self.client.post("/api/object-classifiers", json={
            "key": "cats", "name": "Cats", "labels": ["Cat"], "classes": [{"key": "tom", "label": "Tom"}]})
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(created.json()["labels"], ["cat"])
        self.assertEqual(created.json()["noun"], "cat")
        self.assertEqual(created.json()["background"], "tagged")
        self.assertEqual(self.client.post("/api/object-classifiers", json={
            "key": "cats", "name": "Cats", "labels": ["cat"]}).status_code, 409)
        self.assertEqual(self.client.post("/api/object-classifiers", json={
            "key": "Bad Key!", "name": "x", "labels": ["cat"]}).status_code, 422)
        added = self.client.post("/api/object-classifiers/delivery_vehicle/classes",
                                 json={"key": "dhl", "label": "DHL", "prompts": ["a DHL van"]})
        self.assertEqual(added.status_code, 201, added.text)
        dhl = next(c for c in added.json()["classes"] if c["key"] == "dhl")
        self.assertFalse(dhl["measured"])
        self.assertEqual(self.client.post("/api/object-classifiers/delivery_vehicle/classes",
                                          json={"key": "dhl", "label": "DHL"}).status_code, 409)
        archived = self.client.delete("/api/object-classifiers/delivery_vehicle/classes/dhl").json()
        self.assertTrue(next(c for c in archived["classes"] if c["key"] == "dhl")["archived"])
        disabled = self.client.patch("/api/object-classifiers/cats", json={"enabled": False}).json()
        self.assertEqual(disabled["state"], "disabled")
        self.assertEqual(self.client.delete("/api/object-classifiers/cats").status_code, 200)
        self.assertEqual(self.client.patch("/api/object-classifiers/cats", json={"name": "x"}).status_code, 404)

    def test_tag_not_any_of_these_and_clear(self):
        incident, object_id, observations = self.add_car()
        self.store.write_object_crop_results([{
            "observation_id": observations[0], "classifier_id": 1, "class_key": "fedex", "embedding_created_at": "t",
            "model_fingerprint": SIGLIP2_GENERATION[0], "preprocessing_fingerprint": SIGLIP2_GENERATION[1],
            "classifier_revision": 0}], now_epoch=BASE + 86400)
        incident = self.store.scene_incident(incident["id"])
        self.assertEqual(self.tag(incident, object_id, "ups", revision=incident["revision"] - 1).status_code, 409)
        response = self.tag(incident, object_id, "ups")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["scene_objects"][0]["classifications"][0]["class"], "ups")
        self.assertEqual(body["scene_objects"][0]["classifications"][0]["status"], "confirmed")
        self.manager.state_events.publish.assert_called()
        samples = self.store.object_classifier_samples(1, SIGLIP2_GENERATION)
        self.assertEqual([(s["class_key"], s["observation_id"]) for s in samples], [("ups", observations[0])])

        body = self.tag(body, object_id, None).json()
        self.assertNotIn("classifications", body["scene_objects"][0])

        cleared = self.client.delete(f"/api/incidents/{incident['id']}/objects/{object_id}/class",
                                     params={"classifier": "delivery_vehicle", "expected_revision": body["revision"]})
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertEqual(cleared.json()["scene_objects"][0]["classifications"][0]["status"], "automatic")

    def test_saved_class_tag_is_published_when_the_incident_cannot_be_read(self):
        incident, object_id, _observations = self.add_car()
        read = self.store.scene_incident
        self.store.scene_incident = Mock(side_effect=sqlite3.OperationalError("disk I/O error"))
        response = self.tag(incident, object_id, "ups")
        self.store.scene_incident = read
        self.assertEqual(response.status_code, 409)
        self.assertIn("the class was saved", response.json()["detail"])
        saved = read(incident["id"])
        self.assertEqual(saved["scene_objects"][0]["classifications"][0]["class"], "ups")
        self.manager.state_events.publish.assert_called_once_with("incident", {
            "incident_id": incident["id"], "revision": saved["revision"], "updated": True, "reason": "operator_correction"})

    def test_failed_face_lookup_does_not_fail_a_saved_change(self):
        incident, object_id, _observations = self.add_car()
        with patch.object(_Queries, "with_faces", side_effect=sqlite3.OperationalError("disk I/O error")):
            tagged = self.tag(incident, object_id, "ups")
            self.assertEqual(tagged.status_code, 200, tagged.text)
            corrected = self.client.post(f"/api/incidents/{incident['id']}/corrections", json={
                "expected_revision": tagged.json()["revision"], "operation": "label", "object_id": object_id, "label": "truck"})
        self.assertEqual(corrected.status_code, 200, corrected.text)
        self.assertEqual(corrected.json()["scene_objects"][0]["label"], "truck")
        self.assertEqual(self.manager.state_events.publish.call_count, 2)

    def test_classifier_page_reads_use_the_read_scope_and_writes_admin(self):
        for path in ("/api/object-classifiers/x/review", "/api/object-classifiers/x/tagged", "/api/object-classifiers/x/status",
                     "/api/object-classifiers/crops/o"):
            self.assertEqual(required_api_scope("GET", path), "read", path)
        self.assertEqual(required_api_scope("GET", "/api/object-classifiers/x/ignored"), "read")
        for path in ("/api/object-classifiers/x/search", "/api/object-classifiers/x/tags", "/api/object-classifiers/x/ignored",
                     "/api/object-classifiers/x/train"):
            self.assertEqual(required_api_scope("POST", path), "admin", path)

    def search(self, *observation_ids, **body):
        self.manager.semantic_search.search_text.return_value = [SimpleNamespace(observation_id=oid) for oid in observation_ids]
        return self.client.post("/api/object-classifiers/delivery_vehicle/search", json={"query": "a brown truck", **body})

    def test_one_search_request_returns_the_visits_still_to_tag(self):
        first, first_object, first_observations = self.add_car()
        second, second_object, second_observations = self.add_car(7200)
        found = self.search(*second_observations, *first_observations, start_at="2026-01-01T00:00:00Z", limit=500).json()
        self.assertEqual([v["incident_id"] for v in found["visits"]], [second["id"], first["id"]])
        self.assertEqual(found["hidden"], 0)
        # Only detected objects of the classifier's own labels, up to Smart Search's limit.
        self.manager.semantic_search.search_text.assert_called_once_with(
            "a brown truck", object_labels=ANY, start_at="2026-01-01T00:00:00Z", limit=100,
            classifier_crops=True, ranked_observations=ANY)
        with self.store._connect() as conn:
            self.assertEqual(self.manager.semantic_search.search_text.call_args.kwargs["object_labels"](conn), ["car"])
        self.client.post("/api/object-classifiers/delivery_vehicle/tags", json={"class": "ups", "objects": [second_object]})
        found = self.search(*second_observations, *first_observations).json()
        self.assertEqual(([v["incident_id"] for v in found["visits"]], found["hidden"]), ([first["id"]], 1))

        self.assertEqual(self.client.post("/api/object-classifiers/missing/search", json={"query": "x"}).status_code, 404)
        self.assertEqual(self.search(query=" ").status_code, 422)
        self.manager.semantic_search.search_text.side_effect = RuntimeError("semantic search is unavailable")
        failed = self.client.post("/api/object-classifiers/delivery_vehicle/search", json={"query": "x"})
        self.assertEqual((failed.status_code, failed.json()["detail"]), (503, "semantic search is unavailable"))

    def test_search_keeps_one_manager_until_visits_are_loaded(self):
        entered, resume = threading.Event(), threading.Event()
        responses = []

        def encode(*args, **kwargs):
            entered.set()
            self.assertTrue(resume.wait(5))
            return []

        def hydrate(*args, **kwargs):
            self.assertEqual(self.access.active_leases(self.manager), 1)
            return {"visits": [], "hidden": 0}

        self.manager.semantic_search.search_text.side_effect = encode
        with patch.object(self.store, "object_class_search", side_effect=hydrate) as lookup:
            thread = threading.Thread(target=lambda: responses.append(self.search()))
            thread.start()
            try:
                self.assertTrue(entered.wait(5))
                # Reload can acquire the lock, but must wait to retire the worker.
                with self.reload_lock:
                    self.assertFalse(self.access.wait_idle(self.manager, 0))
                    resume.set()
                    self.assertTrue(self.access.wait_idle(self.manager, 5))
            finally:
                resume.set()
                thread.join(5)
            self.assertEqual(responses[0].status_code, 200)
            lookup.assert_called_once()
        self.manager.semantic_search.search_text.side_effect = RuntimeError("encoder unavailable")
        self.assertEqual(self.search().status_code, 503)
        self.assertEqual(self.access.active_leases(self.manager), 0)

    def test_search_fills_the_page_past_answered_duplicate_and_expired_hits(self):
        first, tagged, [top] = self.add_car(crops=False)
        second, ignored, [next_hit] = self.add_car(3600, crops=False)
        stale, _, [expired] = self.add_car(7200, crops=False)
        pending, _, [wanted] = self.add_car(10800, crops=False)
        sample = {"observation_id": top, "camera_id": "drive", "captured_epoch": BASE, "embedding_blob": b"tag"}
        self.assertEqual(self.store.tag_scene_object_class(
            first["id"], first["revision"], tagged, "delivery_vehicle", "ups", [sample], SIGLIP2_GENERATION,
        )[0], "ok")
        self.assertTrue(self.store.set_object_class_ignored("delivery_vehicle", ignored, True))
        records, vectors = [], []
        # Many scores for one answered observation must not crowd out a
        # different visit. A crop can also have expired since indexing.
        for incident, hit, score, count in ((first, top, 1, 510), (second, next_hit, .995, 1),
                                            (stale, expired, .99, 1), (pending, wanted, .98, 1)):
            path = f"{hit}.jpg"
            with self.store._connect() as conn:
                conn.execute("update scene_observations set snapshot_path=? where id=?", (path, hit))
                event = conn.execute("select id, created_at from events where id=?", (incident["event_ids"][0],)).fetchone()
            for i in range(count):
                records.append(SemanticEvidence(event["id"], "drive", event["created_at"], "object_crop",
                                                f"crop-{i}", path, "car", (0, 0, 200, 200), observation_id=hit))
                vectors.append([score, (1 - score**2)**.5, 0, 0, 0, 0, 0, 0])
        self.index.upsert(records, np.asarray(vectors, dtype=np.float32), IDENTITY)
        with self.store._connect() as conn:
            conn.execute("insert into scene_expired_snapshots(snapshot_path) values(?)", (f"{expired}.jpg",))

        def ranked(query, **filters):
            plan = semantic_query_plan(query)
            embedding = np.asarray([np.eye(8)[int(k.startswith("not_"))] for k in plan.prompts], dtype=np.float32)
            return self.index.search(embedding, IDENTITY, query_plan=plan, **filters)

        self.manager.semantic_search.search_text.side_effect = ranked
        for query in ("truck", "a brown truck"):
            with self.subTest(query=query):
                result = self.search(query=query, limit=1)
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual([item["incident_id"] for item in result.json()["visits"]], [pending["id"]])
                self.assertEqual(result.json()["hidden"], 2)

    def test_search_reads_classifier_labels_after_encoding_on_the_ranking_snapshot(self):
        self.add_car()
        event = self.store.add_event(
            "drive", "motion", created_at=datetime.fromtimestamp(BASE + 3600, timezone.utc).isoformat(),
            objects_json=json.dumps([{"label": "person", "confidence": .9, "temporal_observations": 5,
                                      "box": {"x1": 0, "y1": 0, "x2": 200, "y2": 200}}]))
        person = self.store.scene_incident(event_id=event["id"])
        hit = person["scene_objects"][0]["observations"][0]["id"]
        self.index.upsert([SemanticEvidence(event["id"], "drive", event["created_at"], "object_crop",
                                            f"scene:{hit}", "snap.jpg", "person", (0, 0, 200, 200), observation_id=hit)],
                          np.eye(8, dtype=np.float32)[:1], IDENTITY)
        with self.store._connect() as conn:
            conn.execute("update scene_observations set snapshot_path='snap.jpg'")

        def edit_before_ranking(query, **filters):
            self.assertTrue(self.store.update_object_classifier("delivery_vehicle", {"labels": ["person"]}))
            return self.index.search(np.eye(8, dtype=np.float32)[0], IDENTITY, **filters)

        self.manager.semantic_search.search_text.side_effect = edit_before_ranking
        # The original filter might have hits or no hits at all.
        for initial in ("car", "cat"):
            with self.subTest(initial=initial):
                self.assertTrue(self.store.update_object_classifier("delivery_vehicle", {"labels": [initial]}))
                result = self.search(query="delivery", limit=1)
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual([item["incident_id"] for item in result.json()["visits"]], [person["id"]])

    def test_search_accepts_mixed_case_corrected_labels(self):
        incident, obj, _ = self.add_car()
        self.store.correct_scene_incident(incident["id"], incident["revision"], {
            "operation": "label", "object_id": obj, "label": "Car"})
        with self.store._connect() as conn:
            conn.execute("update scene_observations set snapshot_path='snap.jpg'")

        def ranked(query, **filters):
            return self.index.search(np.eye(8, dtype=np.float32)[0], IDENTITY, **filters)

        self.manager.semantic_search.search_text.side_effect = ranked
        found = self.search(query="delivery", limit=1)
        self.assertEqual(found.status_code, 200, found.text)
        self.assertEqual([v["incident_id"] for v in found.json()["visits"]], [incident["id"]])

    def test_bulk_tag_visits_from_search_hits_then_list_and_clear(self):
        first, first_object, first_observations = self.add_car()
        second, second_object, second_observations = self.add_car(7200)
        visits = self.search(*second_observations, *first_observations).json()["visits"]
        self.assertEqual([v["incident_id"] for v in visits], [second["id"], first["id"]])

        response = self.client.post("/api/object-classifiers/delivery_vehicle/tags",
                                    json={"class": "ups", "objects": [first_object, second_object, "object-missing"]})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["tagged"], [first_object, second_object])
        self.assertEqual([item["object_id"] for item in body["failed"]], ["object-missing"])
        ups = next(c for c in body["classifier"]["classes"] if c["key"] == "ups")
        self.assertEqual((ups["visits"], ups["samples"]), (2, 2))  # two hours apart: two visits
        published = {call.args[1]["incident_id"] for call in self.manager.state_events.publish.call_args_list}
        self.assertEqual(published, {first["id"], second["id"]})

        tagged = self.client.get("/api/object-classifiers/delivery_vehicle/tagged", params={"class": "ups"}).json()
        self.assertEqual(tagged["total"], 2)
        self.assertEqual({v["objects"][0]["tag"] for v in tagged["visits"]}, {"ups"})
        self.assertEqual(self.client.get("/api/object-classifiers/delivery_vehicle/review").json()["total"], 0)

        cleared = self.client.post("/api/object-classifiers/delivery_vehicle/tags",
                                   json={"clear": True, "objects": [first_object]}).json()
        self.assertEqual(cleared["tagged"], [first_object])
        self.assertEqual(self.client.get("/api/object-classifiers/delivery_vehicle/tagged",
                                         params={"class": "ups"}).json()["total"], 1)

    def test_ignore_takes_visits_out_of_review_and_training_and_can_be_undone(self):
        hinted, hinted_object, hinted_observations = self.add_car()
        tagged, tagged_object, _ = self.add_car(7200)
        self.store.write_object_crop_results([{
            "observation_id": hinted_observations[0], "classifier_id": 1, "class_key": "", "embedding_created_at": "t",
            "model_fingerprint": SIGLIP2_GENERATION[0], "preprocessing_fingerprint": SIGLIP2_GENERATION[1],
            "classifier_revision": 0, "hint_class": "ups", "hint_score": 0.6}], now_epoch=BASE, silent=True)
        self.client.post("/api/object-classifiers/delivery_vehicle/tags", json={"class": "ups", "objects": [tagged_object]})
        self.assertEqual(self.client.get("/api/object-classifiers/delivery_vehicle/review").json()["total"], 1)
        self.manager.state_events.publish.reset_mock()

        body = self.client.post("/api/object-classifiers/delivery_vehicle/ignored",
                                json={"objects": [hinted_object, tagged_object, "object-missing"]}).json()
        self.assertEqual(body["tagged"], [hinted_object, tagged_object])
        self.assertEqual([item["object_id"] for item in body["failed"]], ["object-missing"])
        self.assertEqual(body["classifier"]["ignored"], {"visits": 2})
        # The tag is gone (no longer training), and only that incident changed.
        ups = next(c for c in body["classifier"]["classes"] if c["key"] == "ups")
        self.assertEqual(ups["samples"], 0)
        published = [call.args[1]["incident_id"] for call in self.manager.state_events.publish.call_args_list]
        self.assertEqual(published, [tagged["id"]])
        self.assertEqual(self.client.get("/api/object-classifiers/delivery_vehicle/review").json()["total"], 0)
        listed = self.client.get("/api/object-classifiers/delivery_vehicle/ignored").json()
        self.assertEqual(listed["total"], 2)
        self.assertEqual({v["incident_id"] for v in listed["visits"]}, {hinted["id"], tagged["id"]})
        self.assertTrue(all(o["ignored"] for v in listed["visits"] for o in v["objects"]))

        # A tag answers it: no longer ignored.
        self.client.post("/api/object-classifiers/delivery_vehicle/tags", json={"class": "fedex", "objects": [tagged_object]})
        self.assertEqual(self.client.get("/api/object-classifiers/delivery_vehicle/ignored").json()["total"], 1)
        undone = self.client.post("/api/object-classifiers/delivery_vehicle/ignored",
                                  json={"ignored": False, "objects": [hinted_object]}).json()
        self.assertEqual(undone["classifier"]["ignored"], {"visits": 0})
        self.assertEqual(self.client.get("/api/object-classifiers/delivery_vehicle/review").json()["total"], 1)
        self.assertEqual(self.client.post("/api/object-classifiers/nope/ignored", json={"objects": [hinted_object]}).status_code, 404)
        self.assertEqual(self.client.get("/api/object-classifiers/nope/ignored").status_code, 404)

    def test_train_now_skips_the_pause_and_tagged_crops_become_class_pictures(self):
        incident, object_id, observations = self.add_car()
        self.manager.object_classes.crop_jpeg = lambda path, bbox: b"jpeg"
        job = self.manager.object_classes
        with job._refresh_lock:  # the first load has run (no thread here): nothing else is due
            job._refresh_at, job._refresh_cap = None, None
            job._refresh_for.clear()
        self.client.post("/api/object-classifiers/delivery_vehicle/tags", json={"class": "ups", "objects": [object_id]})
        self.assertGreater(job.training_status(1)["training_in"], 100)  # a tag waits for the pause
        body = self.client.post("/api/object-classifiers/delivery_vehicle/train")
        self.assertEqual(body.status_code, 200, body.text)
        self.assertEqual(body.json()["training_in"], 0.0)
        self.assertEqual(self.client.post("/api/object-classifiers/nope/train").status_code, 404)
        [delivery] = self.client.get("/api/object-classifiers").json()["classifiers"]
        examples = {c["key"]: c["example"] for c in delivery["classes"]}
        self.assertEqual(examples, {"fedex": None, "ups": observations[0], "usps": None, "amazon": None})
        self.assertIsNone(delivery["other_example"])

    def test_class_logo_upload_serve_and_remove(self):
        self.assertEqual(required_api_scope("GET", "/api/object-classifiers/x/classes/y/logo"), "read")
        for method in ("PUT", "DELETE"):
            self.assertEqual(required_api_scope(method, "/api/object-classifiers/x/classes/y/logo"), "admin")
        url = "/api/object-classifiers/delivery_vehicle/classes/ups/logo"
        self.assertEqual(self.client.get(url).status_code, 404)
        svg = b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" height="10"/></svg>'
        body = self.client.put(url, content=svg, headers={"Content-Type": "image/svg+xml"})
        self.assertEqual(body.status_code, 200, body.text)
        ups = next(c for c in body.json()["classes"] if c["key"] == "ups")
        self.assertTrue(ups["logo"])
        served = self.client.get(url)
        self.assertEqual((served.status_code, served.content), (200, svg))
        self.assertEqual(served.headers["content-type"], "image/svg+xml")
        self.assertIn("sandbox", served.headers["content-security-policy"])  # an SVG opened directly runs nothing
        png = b"\x89PNG\r\n\x1a\n" + b"\0" * 32
        self.client.put(url, content=png)
        self.assertEqual(self.client.get(url).headers["content-type"], "image/png")
        # Not an image, too big, or an unknown class.
        self.assertEqual(self.client.put(url, content=b"<html><script>x</script></html>").status_code, 415)
        self.assertEqual(self.client.put(url, content=png + b"\0" * (256 * 1024)).status_code, 413)
        self.assertEqual(self.client.put(url, content=b"").status_code, 422)
        self.assertEqual(self.client.put("/api/object-classifiers/delivery_vehicle/classes/dhl/logo", content=png).status_code, 404)
        removed = self.client.delete(url).json()
        self.assertIsNone(next(c for c in removed["classes"] if c["key"] == "ups")["logo"])
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_train_now_waits_for_a_ready_service_and_edits_apply_soon(self):
        job = self.manager.object_classes
        job._enabled = lambda: False
        body = self.client.post("/api/object-classifiers/delivery_vehicle/train")
        self.assertEqual(body.status_code, 409, body.text)  # a refresh it cannot take would sit due
        job._enabled = lambda: True
        job._search = lambda: SimpleNamespace(current_identity=lambda: None)
        self.assertEqual(self.client.post("/api/object-classifiers/delivery_vehicle/train").status_code, 409)
        # A classifier edit settles for seconds, not the tags' 2-minute pause.
        self.assertEqual(self.client.patch("/api/object-classifiers/delivery_vehicle", json={"name": "Deliveries"}).status_code, 200)
        self.assertLessEqual(job.training_status(1)["training_in"], 5.0)

    def test_class_logo_size_is_counted_as_it_arrives_and_svg_prologs_are_accepted(self):
        url = "/api/object-classifiers/delivery_vehicle/classes/ups/logo"

        def chunks():  # no Content-Length: sent chunked
            for _ in range(80):
                yield b"\0" * 4096
        self.assertEqual(self.client.put(url, content=chunks()).status_code, 413)
        rect = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"><rect width="1" height="1"/></svg>'
        for svg in (b"\xef\xbb\xbf" + rect, b"<!-- Generator: an editor -->\n" + rect,
                    b'<?xml version="1.0"?>\n<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" "x.dtd">\n' + rect,
                    b'<?xml version="1.0"?><!--' + b"m" * 4000 + b"-->" + rect,
                    # Illustrator's classic export: a DOCTYPE with an internal subset.
                    b'<?xml version="1.0" encoding="utf-8"?>\n<!-- Generator: Adobe Illustrator 24.0.0 -->\n'
                    b'<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" "http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd" [\n'
                    b'\t<!ENTITY ns_extend "http://ns.adobe.com/Extensibility/1.0/">\n]>\n' + rect):
            body = self.client.put(url, content=svg)
            self.assertEqual(body.status_code, 200, (svg[:40], body.text))
            self.assertEqual(self.client.get(url).headers["content-type"], "image/svg+xml")
        for not_svg in (b"<html><svg/></html>", b"<?xml version='1.0'?><html/>", b"<!-- <svg"):
            self.assertEqual(self.client.put(url, content=not_svg).status_code, 415, not_svg)
        # Unterminated prologs at the size cap fail fast (one overlapping pattern took minutes).
        from survng.app.object_classes.routes import MAX_LOGO_BYTES, _logo_type
        for hostile in (b"<!doctype" + b" " * MAX_LOGO_BYTES, b"<!doctype svg [" + b"] " * (MAX_LOGO_BYTES // 2),
                        b"<!--" * (MAX_LOGO_BYTES // 4), b"<?" * (MAX_LOGO_BYTES // 2)):
            started = time.perf_counter()
            self.assertIsNone(_logo_type(hostile[:MAX_LOGO_BYTES]))
            self.assertLess(time.perf_counter() - started, 1.0, hostile[:16])

    def test_a_tag_must_send_its_class(self):
        incident, object_id, _ = self.add_car()
        for body in ({"objects": [object_id]}, {"class_key": "fedex", "objects": [object_id]}):
            self.assertEqual(self.client.post("/api/object-classifiers/delivery_vehicle/tags", json=body).status_code, 422, body)
        self.assertIsNone(self.store.object_class_tag("delivery_vehicle", object_id))
        cleared = self.client.post("/api/object-classifiers/delivery_vehicle/tags", json={"clear": True, "objects": [object_id]})
        self.assertEqual(cleared.status_code, 200, cleared.text)
        missing = self.client.post(f"/api/incidents/{incident['id']}/objects/{object_id}/class",
                                   json={"classifier": "delivery_vehicle", "expected_revision": incident["revision"]})
        self.assertEqual(missing.status_code, 422)
        self.assertIsNone(self.store.object_class_tag("delivery_vehicle", object_id))

    def test_names_and_labels_of_spaces_are_refused(self):
        base = "/api/object-classifiers"
        self.assertEqual(self.client.post(f"{base}/delivery_vehicle/classes", json={"key": "blank", "label": "   "}).status_code, 422)
        self.assertEqual(self.client.patch(f"{base}/delivery_vehicle", json={"name": "  "}).status_code, 422)
        self.assertEqual(self.client.post(base, json={"key": "pets", "name": " ", "labels": ["cat"]}).status_code, 422)
        added = self.client.post(f"{base}/delivery_vehicle/classes", json={"key": "dhl", "label": "  DHL  "})
        self.assertEqual(next(c["label"] for c in added.json()["classes"] if c["key"] == "dhl"), "DHL")

    def test_search_bounds_the_object_class_values(self):
        values = ",".join(f"delivery_vehicle:c{i}" for i in range(129))
        self.assertEqual(self.client.get("/api/incidents/search", params={"object_class": values}).status_code, 422)

    def test_bulk_tag_rejects_an_unknown_classifier_or_class_up_front(self):
        _incident, object_id, _ = self.add_car()
        self.assertEqual(self.client.post("/api/object-classifiers/nope/tags",
                                          json={"class": "ups", "objects": [object_id]}).status_code, 404)
        self.assertEqual(self.client.post("/api/object-classifiers/delivery_vehicle/tags",
                                          json={"class": "dhl", "objects": [object_id]}).status_code, 404)
        self.assertEqual(self.client.post("/api/object-classifiers/delivery_vehicle/tags",
                                          json={"class": "ups", "objects": []}).status_code, 422)

    def test_bulk_tag_reports_each_failure_and_still_publishes_the_rest(self):
        good, good_object, _ = self.add_car()
        _bad, bad_object, _ = self.add_car(7200)
        _held, held_object, _ = self.add_car(14400)
        with sqlite3.connect(self.store.db_path) as conn:
            conn.execute("update scene_incidents set state='unconfirmed' where id=?", (_held["id"],))
        original = self.store.object_crops_for_tagging

        def crops(object_id, *args):
            if object_id == bad_object:
                raise sqlite3.OperationalError("database is locked")
            return original(object_id, *args)
        self.store.object_crops_for_tagging = crops
        body = self.client.post("/api/object-classifiers/delivery_vehicle/tags",
                                json={"class": "ups", "objects": [good_object, bad_object, held_object]}).json()
        self.assertEqual(body["tagged"], [good_object])
        self.assertEqual({item["object_id"]: item["detail"] for item in body["failed"]},
                         {bad_object: "could not be tagged", held_object: "the incident is not confirmed"})
        published = [call.args[1]["incident_id"] for call in self.manager.state_events.publish.call_args_list]
        self.assertEqual(published, [good["id"]])

    def test_bulk_tag_keeps_pictures_of_the_largest_crops_only(self):
        incident, object_id, observations = self.add_car()
        # Two more crops of the same observation: three in all.
        records = [SemanticEvidence(incident["event_ids"][0] if incident.get("event_ids") else 1, "drive", "2026-01-01T00:00:00+00:00",
                                    "object_crop", f"scene:{observations[0]}:{k}", "snap.jpg", "car", (0, 0, 150 - k, 150 - k),
                                    observation_id=observations[0]) for k in (1, 2)]
        self.index.upsert(records, np.eye(8, dtype=np.float32)[1:3], IDENTITY)
        decoded = []
        self.manager.object_classes.crop_jpeg = lambda path, bbox: decoded.append(bbox) or b"jpeg"
        self.client.post("/api/object-classifiers/delivery_vehicle/tags", json={"class": "ups", "objects": [object_id]})
        samples = self.store.object_classifier_samples(1, SIGLIP2_GENERATION)
        self.assertEqual(len(decoded), 2)
        self.assertEqual(len(samples), 3)

    def test_status_line_reports_training_and_named_objects_per_class(self):
        incident, object_id, observations = self.add_car()
        self.store.write_object_crop_results([{
            "observation_id": observations[0], "classifier_id": 1, "class_key": "ups", "embedding_created_at": "t",
            "model_fingerprint": SIGLIP2_GENERATION[0], "preprocessing_fingerprint": SIGLIP2_GENERATION[1],
            "classifier_revision": 0, "hint_class": "", "hint_score": 0.0}], now_epoch=BASE, silent=True)
        body = self.client.get("/api/object-classifiers/delivery_vehicle/status")
        self.assertEqual(body.status_code, 200, body.text)
        self.assertEqual(body.json(), {"state": "stopped", "training_in": 0.0, "scoring": None, "training_delay": 120.0,
                                       "trained_at": None, "named": {"ups": 1}})
        self.assertEqual(self.client.get("/api/object-classifiers/nope/status").status_code, 404)

    def test_crops_is_not_a_classifier_key(self):
        self.assertEqual(self.client.post("/api/object-classifiers", json={
            "key": "crops", "name": "x", "labels": ["cat"]}).status_code, 422)

    def test_crop_image_is_cut_from_the_snapshot(self):
        _incident, _object_id, observations = self.add_car()
        self.assertEqual(self.client.get(f"/api/object-classifiers/crops/{observations[0]}").status_code, 404)
        self.manager.object_classes._read_frame = lambda path: np.full((300, 300, 3), 120, np.uint8)
        response = self.client.get(f"/api/object-classifiers/crops/{observations[0]}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "image/jpeg")
        self.assertTrue(response.content.startswith(b"\xff\xd8"))

    def test_tag_needs_crops_a_known_class_and_a_revision(self):
        incident, object_id, _ = self.add_car(crops=False)
        self.assertEqual(self.tag(incident, object_id, "ups").status_code, 422)
        incident, object_id, _ = self.add_car(3600)
        self.assertEqual(self.tag(incident, object_id, "dhl").status_code, 404)
        self.assertEqual(self.client.post(f"/api/incidents/{incident['id']}/objects/{object_id}/class",
                                          json={"classifier": "delivery_vehicle", "class": "ups"}).status_code, 422)
        self.assertEqual(self.client.post(f"/api/incidents/{incident['id']}/objects/{object_id}/class", json={
            "classifier": "nope", "class": "ups", "expected_revision": incident["revision"]}).status_code, 404)


if __name__ == "__main__":
    unittest.main()
