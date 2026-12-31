"""Object classes in the event store: read-time rule, payload, filter, publishing."""
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import numpy as np

from survng.app.event_store.object_classes import LIVE_SECONDS
from survng.app.events import EventStore
from survng.app.incident_titles import incident_title_facts
from survng.app.object_classes.model import DELIVERY_CLASSES, OTHER, SIGLIP2_GENERATION
from survng.app.semantic_search import SemanticEvidence, SemanticIndex, SemanticModelIdentity

BASE = 1780000000
IDENTITY = SemanticModelIdentity("siglip2", *SIGLIP2_GENERATION, 8)


def car(x=10, **extra):
    return {"label": "car", "confidence": .9, "temporal_observations": 5,
            "box": {"x1": x, "y1": 10, "x2": x + 200, "y2": 210}, **extra}


class ObjectClassStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = EventStore(self.root)
        self.index = SemanticIndex(self.store.db_path)
        self.delivery = self.classifier_id("delivery_vehicle")

    def classifier_id(self, key):
        return next(row["id"] for row, _ in self.store.object_classifier_rows() if row["key"] == key)

    def add(self, seconds=0, objects=None, camera="drive"):
        return self.store.add_event(
            camera, "motion", created_at=datetime.fromtimestamp(BASE + seconds, timezone.utc).isoformat(),
            objects_json=json.dumps(objects if objects is not None else [car()]))

    def incident(self, event):
        return self.store.scene_incident(event_id=event["id"])

    def observations(self, event):
        with sqlite3.connect(self.store.db_path) as conn:
            return [row[0] for row in conn.execute(
                "select id from scene_observations where event_id=? order by id", (event["id"],))]

    def result(self, observation_id, class_key, classifier_id=None, *, created="t1", now=None, silent=False):
        return self.store.write_object_crop_results([{
            "observation_id": observation_id, "classifier_id": classifier_id or self.delivery, "class_key": class_key,
            "embedding_created_at": created, "model_fingerprint": SIGLIP2_GENERATION[0],
            "preprocessing_fingerprint": SIGLIP2_GENERATION[1], "classifier_revision": 0,
        }], now_epoch=BASE + 10 * 86400 if now is None else now, silent=silent)

    def index_crops(self, event, label="car", side=200):
        """Store a crop vector per observation of the event, as Smart Search does."""
        observations = self.observations(event)
        records = [SemanticEvidence(event["id"], "drive", event["created_at"], "object_crop", f"scene:{oid}",
                                    "snap.jpg", label, (0, 0, side, side), observation_id=oid)
                   for oid in observations]
        self.index.upsert(records, np.eye(8, dtype=np.float32)[:len(records)], IDENTITY)
        return observations

    def tag(self, incident, object_id, class_key, observation_ids):
        samples = [{"observation_id": oid, "camera_id": "drive", "captured_epoch": BASE, "embedding_blob": b"\0\0"}
                   for oid in observation_ids]
        return self.store.tag_scene_object_class(
            incident["id"], incident["revision"], object_id, "delivery_vehicle", class_key, samples, SIGLIP2_GENERATION)

    # Seeding ---------------------------------------------------------------

    def test_delivery_classifier_is_seeded_once_and_a_deleted_one_stays_deleted(self):
        rows = self.store.object_classifier_rows()
        self.assertEqual([row["key"] for row, _ in rows], ["delivery_vehicle"])
        classes = rows[0][1]
        self.assertEqual([c["key"] for c in classes], [key for key, _, _ in DELIVERY_CLASSES])
        self.assertTrue(all(c["measured_fingerprint"] for c in classes))
        self.assertTrue(self.store.delete_object_classifier("delivery_vehicle"))
        self.assertEqual(EventStore(self.root).object_classifier_rows(), [])

    def test_no_classifier_is_created_for_other_labels(self):
        self.add(objects=[{"label": "cat", "confidence": .9, "temporal_observations": 5,
                           "box": {"x1": 1, "y1": 1, "x2": 90, "y2": 90}}])
        self.assertEqual([row["key"] for row, _ in self.store.object_classifier_rows()], ["delivery_vehicle"])

    # Read-time rule ----------------------------------------------------------

    def test_crop_result_names_the_object_in_payload_summary_filter_and_facets(self):
        event = self.add()
        observation = self.observations(event)[0]
        changes = self.result(observation, "fedex")
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["after"], {"delivery_vehicle": ("fedex", "automatic")})
        incident = self.incident(event)
        subject = incident["scene_objects"][0]
        self.assertEqual(subject["label"], "car")
        self.assertEqual(subject["classifications"], [{
            "classifier": "delivery_vehicle", "classifier_name": "Delivery vehicle", "class": "fedex",
            "label": "FedEx", "noun": "vehicle", "status": "automatic", "value": "delivery_vehicle:fedex",
        }])
        self.assertNotIn("score", json.dumps(subject["classifications"]))
        self.assertEqual(incident["object_classes"], ["delivery_vehicle:fedex"])
        card = self.store.list_scene_incident_cards()[0]
        self.assertEqual(card["incident_classifications"], subject["classifications"])
        self.assertEqual(card["object_classes"], incident["object_classes"])
        self.assertNotIn("scene_objects", card)
        self.assertEqual(incident["summary"], "FedEx vehicle observed")
        self.assertEqual(incident["labels"], ["car"])
        self.assertEqual(self.store.count_scene_incidents(object_class="delivery_vehicle:fedex"), 1)
        self.assertEqual(self.store.count_scene_incidents(object_class="delivery_vehicle:ups"), 0)
        self.assertEqual(self.store.count_scene_incidents(object_class="delivery_vehicle:ups,delivery_vehicle:fedex"), 1)
        self.assertEqual(self.store.count_scene_incidents(object_label="car"), 1)
        self.assertEqual([i["id"] for i in self.store.list_scene_incident_cards(object_class="delivery_vehicle:fedex")],
                         [incident["id"]])
        self.assertEqual(self.store.scene_incident_facets()["object_classes"], ["delivery_vehicle:fedex"])

    def test_card_names_are_scoped_to_the_incident_and_follow_corrections(self):
        event = self.add(objects=[car(), car(400)])
        later = self.add(3600)
        first, second = self.observations(event)
        self.result(first, "ups")
        self.result(second, "ups")
        self.result(self.observations(later)[0], "amazon")
        incident = self.incident(event)
        owner = {o["id"]: obj["id"] for obj in incident["scene_objects"] for o in obj["observations"]}
        self.assertEqual(self.tag(incident, owner[second], "ups", [second])[0], "ok")
        newest, older = self.store.list_scene_incident_cards()
        self.assertEqual(newest["object_classes"], ["delivery_vehicle:amazon"])
        self.assertEqual(older["object_classes"], ["delivery_vehicle:ups"])
        [tag] = older["incident_classifications"]
        self.assertEqual((tag["label"], tag["status"]), ("UPS", "confirmed"))
        self.assertEqual(older["labels"], ["car"])
        self.assertTrue(all("classifications" not in obj for obj in older["objects"]))
        self.assertEqual(self.tag(self.incident(event), owner[second], OTHER, [second])[0], "ok")
        [name] = self.store.list_scene_incident_cards()[1]["incident_classifications"]
        self.assertEqual(name["status"], "automatic")
        with sqlite3.connect(self.store.db_path) as conn:
            conn.execute("update scene_observations set payload_json=json_set(payload_json,'$.confidence_eligible',0)"
                         " where id=?", (first,))
        self.assertEqual(self.store.list_scene_incident_cards()[1]["incident_classifications"], [])
        self.assertTrue(self.store.update_object_classifier_class("delivery_vehicle", "amazon", {}, archive=True))
        self.assertEqual(self.store.list_scene_incident_cards()[0]["incident_classifications"], [])

    def test_card_filter_revision_and_name_share_one_read_snapshot(self):
        event = self.add()
        [oid] = self.observations(event)
        self.result(oid, "ups")
        original = self.incident(event)
        name_cards = self.store.incident_card_classifications

        def correct_during_read(conn, rows):
            self.assertEqual(self.tag(original, original["scene_objects"][0]["id"], "fedex", [oid])[0], "ok")
            return name_cards(conn, rows)

        with patch.object(self.store, "incident_card_classifications", side_effect=correct_during_read):
            [card] = self.store.list_scene_incident_cards(object_class="delivery_vehicle:ups")
        self.assertEqual(card["revision"], original["revision"])
        self.assertEqual(card["object_classes"], ["delivery_vehicle:ups"])
        [current] = self.store.list_scene_incident_cards()
        self.assertGreater(current["revision"], card["revision"])
        self.assertEqual(current["object_classes"], ["delivery_vehicle:fedex"])

    def test_zones_and_people_offered_follow_a_chosen_class(self):
        from types import SimpleNamespace
        from survng.app.incident_queries import IncidentQueryService
        fedex = self.add(objects=[car(zones=["Curb"])])
        other = self.add(600, objects=[car(400, zones=["Driveway"])])
        self.result(self.observations(fedex)[0], "fedex")
        window = {"start_epoch": BASE - 10, "end_epoch": BASE + 3600}
        self.assertEqual(self.store.scene_incident_facets(**window)["zones"], ["Curb", "Driveway"])
        chosen = self.store.scene_incident_facets(**window, object_class="delivery_vehicle:fedex")
        self.assertEqual(chosen["zones"], ["Curb"])
        # Classes stay whole, so a choice never hides its alternatives.
        self.assertEqual(chosen["object_classes"], ["delivery_vehicle:fedex"])
        named = {fedex["id"]: 7, other["id"]: 9}
        manager = SimpleNamespace(events=self.store, face_identity_observations=lambda ids: [
            {"event_id": event_id, "person_id": named[event_id]} for event_id in ids if event_id in named])
        day = datetime.fromtimestamp(BASE, timezone.utc).date().isoformat()
        people = lambda **chosen: IncidentQueryService.people_facet(manager, day=day, time_zone="UTC", **chosen)["person_ids"]
        self.assertEqual(people(), [7, 9])
        self.assertEqual(people(object_class="delivery_vehicle:fedex"), [7])

    def test_bounded_facets_list_only_classes_in_the_window(self):
        early, late = self.add(), self.add(86400)
        self.result(self.observations(early)[0], "fedex")
        self.result(self.observations(late)[0], "ups")
        self.assertEqual(self.store.scene_incident_facets(start_epoch=BASE - 10, end_epoch=BASE + 3600)["object_classes"],
                         ["delivery_vehicle:fedex"])
        self.assertEqual(self.store.scene_incident_facets(start_epoch=BASE + 80000)["object_classes"],
                         ["delivery_vehicle:ups"])
        self.assertEqual(self.store.scene_incident_facets()["object_classes"],
                         ["delivery_vehicle:fedex", "delivery_vehicle:ups"])

    def test_cached_facets_survive_unrelated_days_and_follow_late_tags(self):
        early = self.add(objects=[car(zones=["Curb"])])
        window = dict(start_epoch=BASE, end_epoch=BASE + 86400, object_class="delivery_vehicle:ups")
        facets = self.store.scene_incident_facets
        self.assertEqual(facets(**window)["zones"], [])
        self.add(86400)
        with patch.object(self.store, "_query_scene_incident_facets", side_effect=AssertionError), \
             patch.object(self.store, "_query_scene_incident_zones", side_effect=AssertionError):
            self.assertEqual(facets(**window)["object_classes"], [])
        incident = self.incident(early)
        self.tag(incident, incident["scene_objects"][0]["id"], "ups", self.observations(early))
        self.assertEqual(facets(**window)["zones"], ["Curb"])
        self.assertEqual(facets(**window)["object_classes"], ["delivery_vehicle:ups"])
        # An automatic hint is still offered even if the manual tag wins.
        self.result(self.observations(early)[0], "fedex")
        self.assertEqual(facets(**window)["object_classes"], ["delivery_vehicle:fedex", "delivery_vehicle:ups"])

    def test_split_invalidates_the_gap_between_the_new_incidents(self):
        first = self.incident(self.add())
        last = self.incident(self.add(86400, camera="gate"))
        window = dict(start_epoch=BASE + 300, end_epoch=BASE + 600)
        facets = self.store.scene_incident_facets
        self.assertEqual(facets(**window)["camera_ids"], [])
        merged = self.store.correct_scene_incident(first["id"], first["revision"], {
            "operation": "merge", "incident_ids": [last["id"]], "expected_revisions": {last["id"]: last["revision"]}})
        self.assertEqual(facets(**window)["camera_ids"], ["drive", "gate"])
        self.store.correct_scene_incident(first["id"], merged["revision"], {
            "operation": "split", "episode_ids": [last["episodes"][0]["id"]]})
        self.assertEqual(facets(**window)["camera_ids"], [])

    def test_facet_miss_during_an_uncommitted_change_is_not_cached(self):
        event = self.add()
        incident = self.incident(event)
        facets = self.store.scene_incident_facets
        with self.store._connect() as conn:
            conn.execute("update scene_objects set label_override='truck'")
            self.store._scene_changed(conn, incident["id"], notify=False)
            with ThreadPoolExecutor(1) as readers:
                self.assertEqual(readers.submit(facets, start_epoch=BASE).result()["labels"], ["car"])
        self.assertEqual(facets(start_epoch=BASE)["labels"], ["truck"])

    def test_bounded_class_facets_use_indexes_for_both_tags_and_crops(self):
        event = self.add()
        observation = self.observations(event)[0]
        self.result(observation, "fedex")
        incident = self.incident(event)
        self.tag(incident, incident["scene_objects"][0]["id"], "ups", [observation])
        # Facets offer both hints, even when the manual tag wins on the object.
        self.assertEqual(self.store.scene_incident_facets(start_epoch=BASE - 1)["object_classes"],
                         ["delivery_vehicle:fedex", "delivery_vehicle:ups"])

        with sqlite3.connect(self.store.db_path) as conn:
            class Explain:
                def execute(self, query, args):
                    self.plan = " | ".join(row[3] for row in conn.execute("explain query plan " + query, args))
                    return []

            explain = Explain()
            self.store.object_class_facet_values(explain, "with episodes as materialized (select id from scene_episodes) ")
            # Loading the observation table here reads the payload of every sighting in the window.
            self.assertIn("COVERING INDEX scene_observation_episode", explain.plan)
            self.assertIn("object_crop_classes_class (classifier_id=? AND class_key=?)", explain.plan)
            self.assertIn("object_classifier_samples_class (classifier_id=? AND class_key=?)", explain.plan)

    def test_unclassified_objects_read_as_before(self):
        incident = self.incident(self.add())
        self.assertNotIn("classifications", incident["scene_objects"][0])
        self.assertEqual(incident["object_classes"], [])
        self.assertEqual(incident["summary"], "Car observed")

    def test_conflicting_crop_results_name_nothing(self):
        event = self.add(objects=[car()])
        second = self.add(1, objects=[car()])
        incident = self.incident(event)
        self.assertEqual(self.incident(second)["id"], incident["id"])
        self.assertEqual(len(incident["scene_objects"]), 1)
        first_obs, second_obs = self.observations(event)[0], self.observations(second)[0]
        self.result(first_obs, "fedex")
        self.result(second_obs, "ups")
        incident = self.incident(event)
        self.assertNotIn("classifications", incident["scene_objects"][0])
        self.assertEqual(self.store.count_scene_incidents(object_class="delivery_vehicle:fedex"), 0)
        self.assertEqual(self.store.count_scene_incidents(object_class="delivery_vehicle:ups"), 0)
        # An empty ("none of these") result is not a conflict.
        self.result(second_obs, OTHER)
        self.assertEqual(self.incident(event)["object_classes"], ["delivery_vehicle:fedex"])

    def test_recorded_label_supersedes_live_until_cleared_and_manual_tag_wins(self):
        event = self.add(objects=[car(frame_source="live_fast_path")])
        refined = self.add(1, objects=[car(frame_source="recorded_main")])
        live, main = self.observations(event)[0], self.observations(refined)[0]
        self.result(live, "ups")
        self.assertEqual(self.result(main, OTHER), [])
        self.assertEqual(self.incident(event)["object_classes"], ["delivery_vehicle:ups"])

        [change] = self.result(main, "fedex", now=BASE + 2)
        self.assertTrue(change["live"])
        self.assertEqual(change["before"]["delivery_vehicle"], ("ups", "automatic"))
        self.assertEqual(change["after"]["delivery_vehicle"], ("fedex", "automatic"))
        incident = self.incident(event)
        self.assertEqual(incident["object_classes"], ["delivery_vehicle:fedex"])
        self.assertEqual(self.store.count_scene_incidents(object_class="delivery_vehicle:fedex"), 1)
        self.assertEqual(self.store.count_scene_incidents(object_class="delivery_vehicle:ups"), 0)
        self.assertEqual(self.result(live, "amazon"), [])

        object_id = incident["scene_objects"][0]["id"]
        self.assertEqual(self.tag(incident, object_id, "ups", [live])[0], "ok")
        self.assertEqual(self.incident(event)["object_classes"], ["delivery_vehicle:ups"])
        self.assertEqual(self.store.count_scene_incidents(object_class="delivery_vehicle:ups"), 1)
        self.assertEqual(self.store.count_scene_incidents(object_class="delivery_vehicle:fedex"), 0)
        self.assertEqual(self.tag(self.incident(event), object_id, None, [])[0], "ok")
        self.result(main, OTHER)
        self.assertEqual(self.incident(event)["object_classes"], ["delivery_vehicle:amazon"])
        self.assertEqual(self.store.count_scene_incidents(object_class="delivery_vehicle:amazon"), 1)

    def test_disagreeing_main_labels_cannot_be_decided_by_live_or_legacy_crops(self):
        event = self.add()
        main = self.add(1, objects=[car(frame_source="recorded_main")])
        other = self.add(2, objects=[car(frame_source="recorded_main")])
        self.result(self.observations(event)[0], "ups")
        self.result(self.observations(main)[0], "fedex")
        self.assertEqual(self.incident(event)["object_classes"], ["delivery_vehicle:fedex"])
        self.assertEqual(self.store.count_scene_incidents(object_class="delivery_vehicle:ups"), 0)
        self.result(self.observations(other)[0], "ups")
        self.assertEqual(self.incident(event)["object_classes"], [])
        for key in ("ups", "fedex"):
            self.assertEqual(self.store.count_scene_incidents(object_class=f"delivery_vehicle:{key}"), 0)

    def test_named_counts_use_one_automatic_class_per_object(self):
        live = self.add(objects=[car(frame_source="live_fast_path")])
        main = self.add(1, objects=[car(frame_source="recorded_main")])
        later = self.add(2, objects=[car(frame_source="recorded_main")])
        separate = self.add(3600)
        self.result(self.observations(live)[0], "ups")
        self.result(self.observations(separate)[0], "ups")
        main_id, later_id = self.observations(main)[0], self.observations(later)[0]
        self.result(main_id, "fedex")
        self.assertEqual(self.store.object_class_named_counts(self.delivery), {"fedex": 1, "ups": 1})
        self.result(later_id, "amazon")
        self.assertEqual(self.store.object_class_named_counts(self.delivery), {"ups": 1})
        self.result(main_id, OTHER)
        self.result(later_id, OTHER)
        self.assertEqual(self.store.object_class_named_counts(self.delivery), {"ups": 2})
        incident = self.incident(live)
        self.assertEqual(self.tag(incident, incident["scene_objects"][0]["id"], "amazon", [main_id])[0], "ok")
        self.assertEqual(self.store.object_class_named_counts(self.delivery), {"ups": 2})

    def test_associate_and_separate_change_the_class_with_no_extra_writes(self):
        event = self.add(objects=[car(10), car(600)])
        incident = self.incident(event)
        self.assertEqual(len(incident["scene_objects"]), 2)
        by_object = {}
        with sqlite3.connect(self.store.db_path) as conn:
            for oid, object_id in conn.execute("select id, object_id from scene_observations where event_id=?", (event["id"],)):
                by_object[object_id] = oid
        first, second = (by_object[s["id"]] for s in incident["scene_objects"])
        self.result(first, "fedex")
        self.result(second, "ups")
        self.assertEqual(self.incident(event)["object_classes"], ["delivery_vehicle:fedex", "delivery_vehicle:ups"])
        incident = self.incident(event)
        joined = self.store.correct_scene_incident(incident["id"], incident["revision"], {
            "operation": "associate", "object_ids": [s["id"] for s in incident["scene_objects"]]})
        # One object whose crops disagree: no class, and the filter agrees.
        self.assertEqual(joined["object_classes"], [])
        self.assertEqual(self.store.count_scene_incidents(object_class="delivery_vehicle:fedex"), 0)
        separated = self.store.correct_scene_incident(joined["id"], joined["revision"], {
            "operation": "separate", "observation_ids": [second]})
        self.assertEqual(separated["object_classes"], ["delivery_vehicle:fedex", "delivery_vehicle:ups"])
        self.assertEqual(self.store.count_scene_incidents(object_class="delivery_vehicle:ups"), 1)

    def test_tags_win_and_not_any_of_these_and_clear(self):
        event = self.add()
        observation = self.observations(event)[0]
        self.result(observation, "fedex")
        incident = self.incident(event)
        object_id = incident["scene_objects"][0]["id"]
        outcome, revision = self.tag(incident, object_id, "ups", [observation])
        self.assertEqual(outcome, "ok")
        self.assertGreater(revision, incident["revision"])
        incident = self.incident(event)
        self.assertEqual(incident["scene_objects"][0]["classifications"][0]["class"], "ups")
        self.assertEqual(incident["scene_objects"][0]["classifications"][0]["status"], "confirmed")
        self.assertEqual(self.store.count_scene_incidents(object_class="delivery_vehicle:ups"), 1)
        self.assertEqual(self.store.count_scene_incidents(object_class="delivery_vehicle:fedex"), 0)

        self.assertEqual(self.tag(incident, object_id, OTHER, [observation])[0], "ok")
        incident = self.incident(event)
        self.assertNotIn("classifications", incident["scene_objects"][0])
        self.assertEqual(self.store.count_scene_incidents(object_class="delivery_vehicle:fedex"), 0)
        self.assertEqual(self.store.count_scene_incidents(object_class="delivery_vehicle:ups"), 0)

        self.assertEqual(self.tag(incident, object_id, None, [])[0], "ok")
        incident = self.incident(event)
        self.assertEqual(incident["scene_objects"][0]["classifications"][0]["status"], "automatic")
        self.assertEqual(self.store.count_scene_incidents(object_class="delivery_vehicle:fedex"), 1)

    def test_tag_needs_the_current_revision_and_an_object_of_the_incident(self):
        event = self.add()
        observation = self.observations(event)[0]
        incident = self.incident(event)
        object_id = incident["scene_objects"][0]["id"]
        stale = {**incident, "revision": incident["revision"] - 1}
        self.assertEqual(self.tag(stale, object_id, "ups", [observation])[0], "conflict")
        self.assertEqual(self.tag(incident, "not-an-object", "ups", [observation])[0], "missing")
        self.assertEqual(self.tag(incident, object_id, "dhl", [observation])[0], "missing")
        self.assertEqual(self.store.object_classifier_samples(self.delivery, SIGLIP2_GENERATION), [])

    def test_effective_label_decides_whether_a_classifier_applies(self):
        event = self.add()
        self.result(self.observations(event)[0], "fedex")
        incident = self.incident(event)
        corrected = self.store.correct_scene_incident(incident["id"], incident["revision"], {
            "operation": "label", "object_id": incident["scene_objects"][0]["id"], "label": "dog"})
        self.assertNotIn("classifications", corrected["scene_objects"][0])
        self.assertEqual(self.store.count_scene_incidents(object_class="delivery_vehicle:fedex"), 0)
        self.assertEqual(self.store.object_class_named_counts(self.delivery), {})

    def test_archived_class_and_disabled_classifier_name_nothing(self):
        event = self.add()
        self.result(self.observations(event)[0], "fedex")
        before = self.incident(event)["revision"]
        self.assertTrue(self.store.update_object_classifier_class("delivery_vehicle", "fedex", {}, archive=True))
        incident = self.incident(event)
        self.assertGreater(incident["revision"], before)
        self.assertEqual(incident["object_classes"], [])
        self.assertEqual(self.store.count_scene_incidents(object_class="delivery_vehicle:fedex"), 0)
        self.assertEqual(self.store.scene_incident_facets()["object_classes"], [])
        self.assertEqual(self.store.object_class_named_counts(self.delivery), {})
        fedex = next(prompts for key, _label, prompts in DELIVERY_CLASSES if key == "fedex")
        self.assertTrue(self.store.add_object_classifier_class(
            "delivery_vehicle", {"key": "fedex", "label": "FedEx", "prompts": list(fedex)}))
        self.assertEqual(self.incident(event)["object_classes"], ["delivery_vehicle:fedex"])
        # Restoring an archived built-in class keeps it measured.
        restored = next(c for c in dict((row["key"], cls) for row, cls in self.store.object_classifier_rows())[
            "delivery_vehicle"] if c["key"] == "fedex")
        self.assertTrue(restored["measured_fingerprint"])
        self.assertTrue(self.store.update_object_classifier("delivery_vehicle", {"enabled": False}))
        self.assertEqual(self.incident(event)["object_classes"], [])
        self.assertEqual(self.store.count_scene_incidents(object_class="delivery_vehicle:fedex"), 0)

    def test_new_class_on_an_existing_classifier_is_not_measured(self):
        self.assertTrue(self.store.add_object_classifier_class(
            "delivery_vehicle", {"key": "dhl", "label": "DHL", "prompts": ["a DHL van"]}))
        classes = {c["key"]: c for c in dict(
            (row["key"], cls) for row, cls in self.store.object_classifier_rows())["delivery_vehicle"]}
        self.assertEqual(classes["dhl"]["measured_fingerprint"], "")
        with self.assertRaises(ValueError):
            self.store.add_object_classifier_class("delivery_vehicle", {"key": "dhl", "label": "DHL"})

    def test_generic_classifier_for_another_label(self):
        cats = self.store.create_object_classifier({
            "key": "cats", "name": "Cats", "labels": ["cat"], "noun": "", "background": "tagged",
            "classes": [{"key": "tom", "label": "Tom"}]})
        event = self.add(objects=[{"label": "cat", "confidence": .9, "temporal_observations": 5,
                                   "box": {"x1": 1, "y1": 1, "x2": 90, "y2": 90}}])
        observation = self.observations(event)[0]
        # A delivery result on a cat is ignored: that classifier is for cars.
        self.result(observation, "fedex")
        self.assertEqual(self.incident(event)["object_classes"], [])
        self.result(observation, "tom", cats)
        incident = self.incident(event)
        self.assertEqual(incident["object_classes"], ["cats:tom"])
        self.assertEqual(incident["summary"], "Tom cat observed")

    # Publishing --------------------------------------------------------------

    def test_live_change_publishes_and_older_or_silent_change_does_not(self):
        event = self.add()
        observation = self.observations(event)[0]
        incident = self.incident(event)
        end = datetime.fromisoformat(incident["end_at"]).timestamp()
        for item in self.store.scene_pending_notifications():
            self.store.acknowledge_scene_notification(item["incident_id"], item["revision"])
        pending = lambda: {item["incident_id"] for item in self.store.scene_pending_notifications()}  # noqa: E731
        published = pending()
        self.assertEqual(published, set())

        changes = self.result(observation, "fedex", now=end + LIVE_SECONDS + 60)
        self.assertFalse(changes[0]["live"])
        self.assertEqual(pending(), published)

        changes = self.result(observation, "ups", now=end + 60, silent=True)
        self.assertFalse(changes[0]["live"])
        self.assertEqual(pending(), published)

        changes = self.result(observation, "usps", now=end + 60)
        self.assertTrue(changes[0]["live"])
        self.assertIn(incident["id"], pending())
        # The same class again changes nothing and bumps nothing.
        revision = self.incident(event)["revision"]
        self.assertEqual(self.result(observation, "usps", now=end + 60, created="t2"), [])
        self.assertEqual(self.incident(event)["revision"], revision)

    def test_unconfirmed_incident_is_never_live(self):
        event = self.add()
        incident = self.incident(event)
        end = datetime.fromisoformat(incident["end_at"]).timestamp()
        with sqlite3.connect(self.store.db_path) as conn:
            conn.execute("update scene_incidents set state='unconfirmed' where id=?", (incident["id"],))
        changes = self.result(self.observations(event)[0], "fedex", now=end + 60)
        self.assertEqual(len(changes), 1)
        self.assertFalse(changes[0]["live"])

    def test_tag_needs_a_classifier_for_the_objects_label(self):
        event = self.add(objects=[{"label": "person", "confidence": .9, "temporal_observations": 5,
                                   "box": {"x1": 1, "y1": 1, "x2": 90, "y2": 190}}])
        observation = self.observations(event)[0]
        incident = self.incident(event)
        object_id = incident["scene_objects"][0]["id"]
        self.assertEqual(self.tag(incident, object_id, "fedex", [observation])[0], "not_applicable")
        self.assertEqual(self.store.object_classifier_samples(self.delivery, SIGLIP2_GENERATION), [])

    def test_filter_is_fast_to_plan_on_candidates(self):
        from survng.app.event_store.object_classes import object_class_filter_sql
        clause, args = object_class_filter_sql(["delivery_vehicle:fedex"])
        with sqlite3.connect(self.store.db_path) as conn:
            plan = " | ".join(row[3] for row in conn.execute(
                "explain query plan select count(*) from scene_incidents i where " + clause, args))
        # Candidates come from the class index, not a walk of every result.
        self.assertIn("object_crop_classes_class (classifier_id=? AND class_key=?)", plan)

    def test_filter_tag_lookups_stay_on_the_objects_observations(self):
        from survng.app.event_store.object_classes import object_class_filter_sql
        clause, args = object_class_filter_sql(["delivery_vehicle:fedex"])
        with sqlite3.connect(self.store.db_path) as conn:
            plan = " | ".join(row[3] for row in conn.execute(
                "explain query plan select count(*) from scene_incidents i where " + clause, args))
        # Tags are never evicted: a lookup per candidate must not walk every sample of the classifier.
        self.assertNotIn("object_classifier_samples_class (classifier_id=?)", plan)
        self.assertIn("object_classifier_samples_observation (observation_id=?)", plan)

    def test_review_total_counts_only_objects_the_classifier_applies_to(self):
        event = self.add()
        self.index_crops(event)
        self.hinted(self.observations(event)[0], "ups", 0.5)
        self.assertEqual(self.store.object_class_review("delivery_vehicle", 10, 0)["total"], 1)
        incident = self.incident(event)
        self.store.correct_scene_incident(incident["id"], incident["revision"], {
            "operation": "label", "object_id": incident["scene_objects"][0]["id"], "label": "van"})
        review = self.store.object_class_review("delivery_vehicle", 10, 0)
        self.assertEqual((review["total"], review["visits"]), (0, []))

    def test_empty_results_skip_the_class_work(self):
        event = self.add()
        observation = self.observations(event)[0]
        calls = []
        original = self.store._object_classes
        self.store._object_classes = lambda conn, objects: calls.append(list(objects)) or original(conn, objects)
        self.assertEqual(self.result(observation, OTHER), [])
        self.assertEqual(calls, [[], []])
        self.assertEqual(len(self.result(observation, "fedex")), 1)
        self.assertEqual(len(self.result(observation, OTHER)), 1)  # replacing a named result counts

    def test_title_facts_follow_the_resolved_class_without_internal_keys(self):
        event = self.add()
        observation = self.observations(event)[0]
        self.result(observation, "fedex")
        incident = self.incident(event)
        object_id = incident["scene_objects"][0]["id"]
        names = {"drive": "Drive"}

        facts = incident_title_facts(incident, names)
        self.assertEqual(facts["objects"][0]["classifications"], [
            {"classifier": "Delivery vehicle", "label": "FedEx", "status": "automatic"},
        ])
        encoded = json.dumps(facts)
        self.assertNotIn("delivery_vehicle", encoded)
        self.assertNotIn("fedex", encoded)

        self.assertEqual(self.tag(incident, object_id, "ups", [observation])[0], "ok")
        incident = self.incident(event)
        facts = incident_title_facts(incident, names)
        self.assertEqual(facts["objects"][0]["classifications"], [
            {"classifier": "Delivery vehicle", "label": "UPS", "status": "confirmed"},
        ])

        self.assertEqual(self.tag(incident, object_id, OTHER, [observation])[0], "ok")
        facts = incident_title_facts(self.incident(event), names)
        self.assertNotIn("classifications", facts["objects"][0])

    # Crops -------------------------------------------------------------------

    def test_crops_for_tagging_and_orphaned_results(self):
        event = self.add()
        observations = self.index_crops(event)
        incident = self.incident(event)
        object_id = incident["scene_objects"][0]["id"]
        crops = self.store.object_crops_for_tagging(object_id, ["car"], SIGLIP2_GENERATION)
        self.assertEqual([crop["observation_id"] for crop in crops], observations)
        self.assertEqual(crops[0]["min_side"], 200)
        self.assertEqual(len(self.store.object_classifier_crops(SIGLIP2_GENERATION, ["car"], event_ids=[event["id"]])), 1)
        self.assertEqual(self.store.object_classifier_crops(SIGLIP2_GENERATION, ["cat"], event_ids=[event["id"]]), [])
        self.result(observations[0], "fedex")
        self.assertEqual(self.store.orphaned_object_crop_results(), [])
        self.index.delete_event(event["id"])
        self.assertEqual(self.store.orphaned_object_crop_results(), [(observations[0], self.delivery)])

    def test_classifier_checkpoints_and_pending_events_are_generation_specific(self):
        other = ("different", "preprocessing")
        self.store.set_object_classifier_cursor(SIGLIP2_GENERATION, 8, eligible=2, archive=12)
        self.store.set_object_classifier_cursor(other, 9, eligible=4)
        self.store.defer_object_classifier_wakes(other, [5, 5])
        self.store.defer_object_classifier_wakes(SIGLIP2_GENERATION, [6])
        page = self.store.object_classifier_wake_page(SIGLIP2_GENERATION, limit=10)
        self.assertEqual([item[0] for item in page], [6])
        self.store.acknowledge_object_classifier_wakes(page)
        self.assertEqual([item[0] for item in self.store.object_classifier_wake_page(other, limit=10)], [5])
        with sqlite3.connect(self.store.db_path) as conn:
            conn.execute("create trigger fail_checkpoint before update on object_classifier_meta "
                         "begin select raise(abort, 'stop'); end")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.set_object_classifier_cursor(SIGLIP2_GENERATION, 12, eligible=11)
        self.assertEqual(self.store.object_classifier_progress(SIGLIP2_GENERATION), (8, 2, 12))
        self.assertEqual(self.store.object_classifier_progress(other), (9, 4, None))

    def test_rescore_lookup_limits_classifiers_without_hiding_event_removals(self):
        event = self.add()
        [oid] = self.index_crops(event)
        other = self.store.create_object_classifier({
            "key": "trucks", "name": "Trucks", "labels": ["car"], "classes": [{"key": "dhl", "label": "DHL"}]})
        self.result(oid, "ups")
        self.result(oid, "dhl", other)
        all_rows = self.store.object_crop_results([oid])
        self.assertEqual(set(all_rows), {(oid, self.delivery), (oid, other)})
        selected = self.store.object_crop_results([oid], classifier_ids=[self.delivery])
        self.assertEqual(selected, {(oid, self.delivery): all_rows[(oid, self.delivery)]})
        self.assertEqual(self.store.object_crop_results([oid], classifier_ids=[]), {})
        self.index.delete_event(event["id"])
        self.assertCountEqual(self.store.object_crop_results_for_events([event["id"]]), list(all_rows.values()))

    def test_sparse_embedding_pages_bound_work_before_filtering_and_cross_id_gaps(self):
        event = self.add()
        model, prep = SIGLIP2_GENERATION
        with sqlite3.connect(self.store.db_path) as conn:
            conn.executemany(
                "insert into semantic_embeddings(id,event_id,camera_id,captured_at,source_kind,source_key,"
                "implementation,model_fingerprint,preprocessing_fingerprint,embedding_size,embedding_blob,"
                "created_at,observation_id,object_label) values (?,?, 'drive', 'time', 'object_crop', ?, 'test', "
                "?, ?, 2, x'00', 'time', ?, ?)",
                [(row_id, event["id"], str(n), model, prep, str(n), "car" if n == 5 else "dog")
                 for n, row_id in enumerate((19999, 20000, 39999, 40000, 59999, 60000), 1)])
        page = self.store.object_classifier_crop_page
        crops, last, end = page(SIGLIP2_GENERATION, ["car"], after_id=0, limit=2)
        self.assertEqual((crops, last, end), ([], 20000, 60000))
        # Indexing continues. A finite walk must stop at the original end.
        self.index_crops(event)
        crops, last, end = page(SIGLIP2_GENERATION, ["car"], after_id=last, limit=2, through_id=end)
        self.assertEqual((crops, last, end), ([], 40000, 60000))
        crops, last, end = page(SIGLIP2_GENERATION, ["car"], after_id=last, limit=2, through_id=end)
        self.assertEqual([crop["id"] for crop in crops], [59999])
        self.assertEqual((last, end), (60000, 60000))
        crops, last, end = page(SIGLIP2_GENERATION, ["car"], after_id=last, limit=2)
        self.assertEqual([crop["id"] for crop in crops], [60001])
        self.assertEqual(last, end)
        self.assertEqual(page(SIGLIP2_GENERATION, ["car"], after_id=last, limit=2), ([], last, end))
        with self.assertRaises(ValueError):
            page(SIGLIP2_GENERATION, ["car"], after_id=0, limit=0)

    def test_crop_orphan_pages_match_exact_generation_kind_and_result_order(self):
        event = self.add()
        other = self.store.create_object_classifier({
            "key": "trucks", "name": "Trucks", "labels": ["car"], "classes": [{"key": "dhl", "label": "DHL"}]})
        for oid in ("z", "x", "a", "m", "q"):
            self.result(oid, OTHER)
        self.result("x", OTHER, other)
        model, prep = SIGLIP2_GENERATION
        with sqlite3.connect(self.store.db_path) as conn:
            conn.execute("update object_crop_classes set rowid=-7 where observation_id='z'")
            conn.executemany(
                "insert into semantic_embeddings(event_id,camera_id,captured_at,source_kind,source_key,"
                "implementation,model_fingerprint,preprocessing_fingerprint,embedding_size,embedding_blob,"
                "created_at,observation_id) values (?, 'gate', 'time', ?, ?, 'test', ?, ?, 2, x'00', 'time', ?)",
                [(event["id"], kind, str(n), m, p, oid) for n, (oid, kind, m, p) in enumerate([
                    ("z", "scene", model, prep), ("z", "object_crop", "old", prep),
                    ("x", "object_crop", model, "other"), ("m", "object_crop", model, prep),
                    ("m", "object_crop", model, prep), ("q", "object_crop", model, prep),
                ])])
        expected = [("z", self.delivery), ("x", self.delivery), ("a", self.delivery), ("x", other)]
        self.assertEqual(self.store.orphaned_object_crop_results(0), [])
        self.assertEqual(self.store.orphaned_object_crop_results(2), expected[:2])
        self.assertEqual(self.store.orphaned_object_crop_results(-1), expected)
        first, cursor = self.store.orphaned_object_crop_page(None, limit=2)
        self.assertIsNotNone(cursor)
        self.result("later", OTHER)
        second, cursor = self.store.orphaned_object_crop_page(cursor, limit=2)
        self.assertIsNotNone(cursor)
        last, cursor = self.store.orphaned_object_crop_page(cursor, limit=2)
        self.assertIsNone(cursor)
        self.assertEqual(first + second + last, expected)
        self.assertEqual(self.store.orphaned_object_crop_results(), expected + [("later", self.delivery)])
        with self.assertRaises(ValueError):
            self.store.orphaned_object_crop_page(None, limit=0)

    def test_crop_orphan_page_limits_sql_work_even_when_every_result_is_live(self):
        event = self.add()
        with sqlite3.connect(self.store.db_path) as conn:
            conn.executemany(
                "insert into semantic_embeddings(event_id,camera_id,captured_at,source_kind,source_key,"
                "implementation,model_fingerprint,preprocessing_fingerprint,embedding_size,embedding_blob,"
                "created_at,observation_id) values (?, 'gate', 'time', 'object_crop', ?, 'test', 'm', 'p', "
                "2, x'00', 'time', ?)", [(event["id"], str(n), str(n)) for n in range(400)])
            conn.execute(
                "insert into object_crop_classes(observation_id,classifier_id,class_key,embedding_created_at,"
                "model_fingerprint,preprocessing_fingerprint,classifier_revision,scored_at) "
                "select observation_id, ?, '', 'time', 'm', 'p', 0, 'time' from semantic_embeddings", (self.delivery,))
        ticks = 0
        original = self.store._connect

        def count():
            nonlocal ticks
            ticks += 1
            return 0

        def measured():
            conn = original()
            # SQLite lazily loads all table and index definitions on the first
            # query. Exclude that fixed cost on both connections so unrelated
            # schema growth doesn't swamp the work of a four-result page.
            conn.execute("select 1 from sqlite_schema limit 0").fetchall()
            conn.set_progress_handler(count, 100)
            return conn

        self.store._connect = measured
        self.assertEqual(self.store.orphaned_object_crop_results(4), [])
        full_ticks = ticks
        ticks = 0
        orphans, cursor = self.store.orphaned_object_crop_page(None, limit=4)
        self.assertEqual(orphans, [])
        self.assertIsNotNone(cursor)
        self.assertLess(ticks, full_ticks / 10)

    def test_classifier_delete_removes_its_rows(self):
        event = self.add()
        observation = self.observations(event)[0]
        self.result(observation, "fedex")
        self.assertTrue(self.store.delete_object_classifier("delivery_vehicle"))
        self.assertEqual(self.store.object_crop_results([observation]), {})
        self.assertEqual(self.incident(event)["object_classes"], [])
        self.assertEqual(self.store.count_scene_incidents(object_class="delivery_vehicle:fedex"), 0)

    def test_a_deleted_classifiers_id_is_never_handed_out_again(self):
        definition = {"key": "trucks", "name": "Trucks", "labels": ["truck"], "classes": [{"key": "dhl", "label": "DHL"}]}
        first = self.store.create_object_classifier(definition)
        self.store.set_object_classifier_meta(f"rescore:{first}", '{"key": "k", "after": 9, "done": true}')
        self.assertTrue(self.store.delete_object_classifier("trucks"))
        self.assertIsNone(self.store.object_classifier_meta(f"rescore:{first}"))
        second = self.store.create_object_classifier(definition)
        self.assertGreater(second, first)  # SQLite alone would reuse the deleted highest id

    # Regressions: label edits, tag samples, one effective label, ignored counts.

    def test_label_edit_drops_results_on_crops_of_a_removed_label(self):
        event = self.add()
        observation = self.index_crops(event)[0]
        self.hinted(observation, "ups", 0.5, class_key="ups")
        self.assertEqual(self.store.object_class_named_counts(self.delivery), {"ups": 1})
        self.assertTrue(self.store.update_object_classifier("delivery_vehicle", {"labels": ["truck"]}))
        self.assertEqual(self.store.object_crop_results([observation]), {})
        self.assertEqual(self.store.object_class_named_counts(self.delivery), {})
        self.assertEqual(self.store.object_class_review("delivery_vehicle", 10, 0)["total"], 0)
        self.assertEqual(self.store.object_class_facet_values(), [])

    def test_a_result_scored_before_an_edit_is_kept_unless_its_label_was_dropped(self):
        event = self.add(objects=[car(), car(x=400)])
        first, second = self.observations(event)
        row = {"classifier_id": self.delivery, "class_key": "fedex", "embedding_created_at": "t1",
               "model_fingerprint": SIGLIP2_GENERATION[0], "preprocessing_fingerprint": SIGLIP2_GENERATION[1],
               "classifier_revision": 0, "object_label": "car"}
        self.assertTrue(self.store.update_object_classifier("delivery_vehicle", {"name": "Deliveries"}))  # revision 1
        # Live news under the old revision: kept, and the edit's rescore replaces it.
        self.store.write_object_crop_results([{**row, "observation_id": first}], now_epoch=BASE)
        self.assertEqual(set(self.store.object_crop_results([first])), {(first, self.delivery)})
        self.assertTrue(self.store.update_object_classifier("delivery_vehicle", {"labels": ["truck"]}))
        # Scored before the label edit on a crop it no longer covers: never revisited, so not written.
        self.store.write_object_crop_results([{**row, "observation_id": second}], now_epoch=BASE)
        self.assertEqual(self.store.object_crop_results([second]), {})

    def test_rescore_state_of_classifiers_deleted_by_earlier_builds_is_dropped(self):
        definition = {"key": "trucks", "name": "Trucks", "labels": ["truck"], "classes": [{"key": "dhl", "label": "DHL"}]}
        old = self.store.create_object_classifier(definition)
        with sqlite3.connect(self.store.db_path) as conn:  # what an earlier build left behind
            conn.execute("pragma foreign_keys=on")
            conn.execute("delete from object_classifiers where id=?", (old,))
            conn.execute("delete from object_classifier_meta where key='last_classifier_id'")
            conn.execute("insert into object_classifier_meta values(?, ?)", (f"rescore:{old}", '{"key": "k", "done": true}'))
        reopened = EventStore(self.root)
        self.assertIsNone(reopened.object_classifier_meta(f"rescore:{old}"))
        self.assertGreater(reopened.create_object_classifier(definition), old)

    def test_tag_samples_are_crops_under_the_classifiers_labels(self):
        event = self.add(objects=[car(), car(x=400)])
        car_crop, truck_crop = self.observations(event)
        records = [SemanticEvidence(event["id"], "drive", event["created_at"], "object_crop", f"scene:{oid}",
                                    "snap.jpg", label, (0, 0, 200, 200), observation_id=oid)
                   for oid, label in ((car_crop, "car"), (truck_crop, "truck"))]
        self.index.upsert(records, np.eye(8, dtype=np.float32)[:2], IDENTITY)
        with sqlite3.connect(self.store.db_path) as conn:  # one object, one crop the detector called a truck
            object_id = conn.execute("select object_id from scene_observations where id=?", (car_crop,)).fetchone()[0]
            conn.execute("update scene_observations set object_id=? where id=?", (object_id, truck_crop))
        crops = self.store.object_crops_for_tagging(object_id, ["car"], SIGLIP2_GENERATION)
        self.assertEqual([crop["observation_id"] for crop in crops], [car_crop])
        # Relabelled by hand with no crop of the label: the operator's word stands.
        self.assertEqual(len(self.store.object_crops_for_tagging(object_id, ["van"], SIGLIP2_GENERATION)), 2)

    def test_card_filter_and_tagging_agree_on_an_objects_label(self):
        event = self.add(objects=[car(), car(x=400)])
        hidden, shown = self.observations(event)
        with sqlite3.connect(self.store.db_path) as conn:
            object_id = conn.execute("select object_id from scene_observations where id=?", (shown,)).fetchone()[0]
            # The object's first observation was never shown and was called a truck.
            conn.execute("update scene_observations set object_id=?, captured_epoch=captured_epoch-1, "
                         "payload_json=json_set(payload_json,'$.label','truck','$.confidence',0.3,'$.confidence_threshold',0.7) "
                         "where id=?", (object_id, hidden))
        self.result(shown, "fedex")
        incident = self.incident(event)
        [subject] = [item for item in incident["scene_objects"] if item["id"] == object_id]
        self.assertEqual(subject["label"], "car")  # what the page calls it
        self.assertEqual([c["value"] for c in subject.get("classifications", [])], ["delivery_vehicle:fedex"])
        self.assertEqual(self.store.count_scene_incidents(object_class="delivery_vehicle:fedex"), 1)
        with sqlite3.connect(self.store.db_path) as conn:
            self.assertTrue(self.store._classifier_applies(conn, self.delivery, object_id))

    def test_expired_pictures_do_not_prevent_undoing_answers(self):
        event = self.add(objects=[car(), car(400)])
        first, second = self.index_crops(event)
        ignored, tagged = self.owner(first), self.owner(second)
        key = "delivery_vehicle"
        self.assertTrue(self.store.set_object_class_ignored(key, ignored, True))
        self.assertEqual(self.tag(self.incident(event), tagged, "ups", [second])[0], "ok")
        with self.store._connect() as conn:
            conn.execute("update scene_observations set snapshot_path='snap.jpg' where event_id=?", (event["id"],))
            self.store._clear_snapshot_references(conn, ["snap.jpg"])

        for listing, object_id in ((self.store.object_class_ignored(key, 10, 0), ignored),
                                   (self.store.object_class_tagged(key, "ups", 10, 0), tagged)):
            with self.subTest(object_id=object_id):
                self.assertEqual(listing["total"], 1)
                self.assertEqual(len(listing["visits"]), 1)
                item, = listing["visits"][0]["objects"]
                self.assertEqual(item["object_id"], object_id)
                self.assertEqual(item["crops"], [])

        self.assertTrue(self.store.set_object_class_ignored(key, ignored, False))
        self.assertEqual(self.tag(self.incident(event), tagged, None, [])[0], "ok")
        self.assertEqual(self.store.object_class_ignored(key, 10, 0)["total"], 0)
        self.assertEqual(self.store.object_class_tagged(key, "ups", 10, 0)["total"], 0)

    def test_ignored_chip_counts_what_the_ignored_list_shows(self):
        shown, unconfirmed = self.add(), self.add(seconds=86400)
        for event in (shown, unconfirmed):
            self.index_crops(event)
            self.assertTrue(self.store.set_object_class_ignored(
                "delivery_vehicle", self.incident(event)["scene_objects"][0]["id"], True))
        with sqlite3.connect(self.store.db_path) as conn:
            conn.execute("update scene_incidents set state='unconfirmed' where id=?", (self.incident(unconfirmed)["id"],))
        listed = self.store.object_class_ignored("delivery_vehicle", 10, 0)
        self.assertEqual(listed["total"], 1)
        self.assertEqual(self.store.object_class_ignored_visits(), {self.delivery: 1})

    # Classifier page -------------------------------------------------------

    def hinted(self, observation_id, hint, score, class_key=OTHER):
        return self.store.write_object_crop_results([{
            "observation_id": observation_id, "classifier_id": self.delivery, "class_key": class_key,
            "embedding_created_at": "t1", "model_fingerprint": SIGLIP2_GENERATION[0],
            "preprocessing_fingerprint": SIGLIP2_GENERATION[1], "classifier_revision": 0,
            "hint_class": hint, "hint_score": score}], now_epoch=BASE + 10 * 86400)

    def test_hint_columns_are_added_to_an_existing_results_table(self):
        with sqlite3.connect(self.store.db_path) as conn:
            conn.execute("drop table object_crop_classes")
            conn.execute("create table object_crop_classes (observation_id text not null, classifier_id integer not null, "
                         "class_key text not null, embedding_created_at text not null, model_fingerprint text not null, "
                         "preprocessing_fingerprint text not null, classifier_revision integer not null, "
                         "scored_at text not null, primary key (observation_id, classifier_id))")
            conn.execute("insert into object_crop_classes values('o1',1,'fedex','t','m','p',0,'s')")
        store = EventStore(self.root)
        with sqlite3.connect(store.db_path) as conn:
            row = conn.execute("select class_key, hint_class, hint_score from object_crop_classes").fetchone()
            indexes = {r[1] for r in conn.execute("pragma index_list(object_crop_classes)")}
        self.assertEqual(row, ("fedex", "", 0.0))
        self.assertIn("object_crop_classes_hint", indexes)

    def test_review_lists_almost_named_visits_most_likely_first(self):
        weak, strong, named, tagged, unconfirmed = (self.add(i * 3600) for i in range(5))
        for event in (weak, strong, named, tagged, unconfirmed):
            self.index_crops(event)
        self.hinted(self.observations(weak)[0], "ups", 0.3)
        self.hinted(self.observations(strong)[0], "fedex", 0.9)
        self.hinted(self.observations(named)[0], "ups", 0.8)
        self.result(self.observations(named)[0], "ups")
        self.hinted(self.observations(tagged)[0], "ups", 0.8)
        incident = self.incident(tagged)
        self.tag(incident, incident["scene_objects"][0]["id"], OTHER, self.observations(tagged))
        self.hinted(self.observations(unconfirmed)[0], "ups", 0.8)
        with sqlite3.connect(self.store.db_path) as conn:
            conn.execute("update scene_incidents set state='unconfirmed' where id=?", (self.incident(unconfirmed)["id"],))

        review = self.store.object_class_review("delivery_vehicle", 10, 0)
        self.assertEqual(review["total"], 2)
        self.assertEqual([v["incident_id"] for v in review["visits"]],
                         [self.incident(strong)["id"], self.incident(weak)["id"]])
        first = review["visits"][0]
        self.assertEqual((first["hint"], first["hint_score"]), ("fedex", 0.9))
        [obj] = first["objects"]
        self.assertEqual((obj["tag"], obj["class"], obj["hint"]), (None, None, "fedex"))
        self.assertEqual([c["observation_id"] for c in obj["crops"]], self.observations(strong))
        self.assertEqual(self.store.object_class_review("delivery_vehicle", 1, 1)["visits"][0]["incident_id"],
                         self.incident(weak)["id"])
        self.assertTrue(self.store.object_class_review("delivery_vehicle", 1, 0)["has_more"])
        self.assertFalse(review["has_more"])
        self.assertIsNone(self.store.object_class_review("nope", 10, 0))
        # An archived class is no longer offered.
        self.assertTrue(self.store.update_object_classifier_class("delivery_vehicle", "fedex", {}, archive=True))
        self.assertEqual(self.store.object_class_review("delivery_vehicle", 10, 0)["total"], 1)

    def test_review_and_training_prefer_main_crops_and_rank_visits_by_preferred_hint(self):
        event = self.add(objects=[car(frame_source="live_discovery")])
        refined = self.add(1, objects=[car(frame_source="recorded_main")])
        separate = self.add(3600)
        live = self.index_crops(event, side=300)[0]
        main = self.index_crops(refined, side=150)[0]
        self.hinted(live, "ups", 0.9)
        self.hinted(main, "fedex", 0.3)
        self.hinted(self.index_crops(separate)[0], "amazon", 0.6)

        first, second = self.store.object_class_review("delivery_vehicle", 10, 0)["visits"]
        self.assertEqual(first["incident_id"], self.incident(separate)["id"])
        self.assertEqual((second["hint"], second["hint_score"]), ("fedex", 0.3))
        [obj] = second["objects"]
        self.assertEqual([crop["observation_id"] for crop in obj["crops"]], [main, live])
        crops = self.store.object_crops_for_tagging(obj["object_id"], ["car"], SIGLIP2_GENERATION)
        self.assertEqual([crop["observation_id"] for crop in crops], [main, live])
        self.result(main, OTHER)
        self.assertEqual(self.store.object_class_review("delivery_vehicle", 1, 0)["visits"][0]["hint"], "ups")

    def test_class_visits_read_the_page_in_batches(self):
        ids = [self.index_crops(self.add(n * 3600))[0] for n in range(100)]
        traces = []
        original = self.store._connect

        def traced():
            conn = original()
            conn.set_trace_callback(traces.append)
            return conn

        counts = []
        with patch.object(self.store, "_connect", traced):
            for size in (1, 10, 100):
                traces.clear()
                visits = self.store.object_class_search("delivery_vehicle", ids[:size], generation=SIGLIP2_GENERATION)["visits"]
                self.assertEqual(len(visits), size)
                reads = [s for s in traces if s.lstrip().lower().startswith(("select", "with"))]
                counts.append(len(reads))
        # The same bounded page reads for one hit and for a full page.
        self.assertEqual(counts, [counts[0]] * 3)
        self.assertLess(counts[0], 20)

    def test_expired_crop_cannot_take_the_last_search_slot(self):
        first, other = self.index_crops(self.add(objects=[car(), car(400)]))
        [next_hit] = self.index_crops(self.add(3600))
        with sqlite3.connect(self.store.db_path) as conn:
            conn.execute("delete from semantic_embeddings where observation_id=?", (first,))
        self.assertEqual(self.search(first, next_hit, other, limit=1, generation=SIGLIP2_GENERATION),
                         ([[self.owner(next_hit)]], 0))
        self.assertEqual(self.search(first, other, next_hit, limit=1), ([[self.owner(other)]], 0))

    def test_ranked_search_and_hydration_share_the_same_snapshot(self):
        event = self.add()
        [hit] = self.index_crops(event)
        obj = self.owner(hit)
        with self.store._connect() as conn:
            conn.execute("update scene_observations set snapshot_path='snap.jpg' where id=?", (hit,))
        loaded = []

        def read_ranked(connection, generation, ids):
            self.assertEqual(generation, SIGLIP2_GENERATION)
            self.assertTrue(self.store.set_object_class_ignored("delivery_vehicle", obj, True))
            result = self.store.object_class_search("delivery_vehicle", ids, 1, generation=generation, connection=connection)
            loaded.extend(result["visits"])

        self.index.search(np.eye(8)[0], IDENTITY, classifier_crops=True, ranked_observations=read_ranked)
        self.assertEqual([v["incident_id"] for v in loaded], [self.incident(event)["id"]])
        self.assertEqual(self.search(hit, limit=1), ([], 1))

    def test_ranked_walk_counts_mixed_visits_once_and_stops_when_full(self):
        top, weak = self.index_crops(self.add(objects=[car(), car(400)]))
        [better] = self.index_crops(self.add(3600))
        self.assertTrue(self.store.set_object_class_ignored("delivery_vehicle", self.owner(top), True))
        # The answered crop and the eligible one beside it span several
        # validation batches. A different visit has the best pending hit.
        consumed = []

        def stream():
            for hit in [top] * 550 + [better, weak] + [better] * 10_000:
                consumed.append(hit)
                yield hit

        with self.store._connect() as conn:
            conn.execute("begin")
            result = self.store.object_class_search(
                "delivery_vehicle", stream(), 2, generation=SIGLIP2_GENERATION, connection=conn)
        visits = result["visits"]
        self.assertEqual([v["objects"][0]["object_id"] for v in visits], [self.owner(better), self.owner(weak)])
        self.assertEqual([v["answered"] for v in visits], [False, True])
        self.assertEqual(result["hidden"], 0)
        self.assertLess(len(consumed), 1100)

    def test_search_ranks_visits_by_the_best_unanswered_hit(self):
        top, weak = self.index_crops(self.add(objects=[car(), car(400)]))
        [better] = self.index_crops(self.add(3600))
        self.assertTrue(self.store.set_object_class_ignored("delivery_vehicle", self.owner(top), True))
        self.assertEqual(self.search(top, better, weak, limit=1), ([[self.owner(better)]], 0))
        self.assertEqual(self.search(top, better, weak), ([[self.owner(better)], [self.owner(weak)]], 0))
        # Missing hits and a repeated observation across a batch boundary
        # do not change which vehicle has the strongest eligible hit.
        missing = [f"missing-{n}" for n in range(500)]
        self.assertEqual(self.search(top, *missing, top, better, weak, limit=1), ([[self.owner(better)]], 0))
        # Fully answered visits count as hidden regardless of their rank.
        self.assertEqual(self.search(better, top, limit=1), ([[self.owner(better)]], 1))

    def test_search_filters_unconfirmed_hidden_and_relabelled_hits_before_deduplication(self):
        events = [self.add(n * 3600) for n in range(4)]
        shown, faint, unconfirmed, changed = [self.index_crops(event)[0] for event in events]
        with sqlite3.connect(self.store.db_path) as conn:
            conn.execute("update scene_observations set payload_json=json_set(payload_json,'$.confidence',0.3,"
                         "'$.confidence_threshold',0.7,'$.confidence_eligible',0) where id=?", (faint,))
            conn.execute("update scene_incidents set state='unconfirmed' where id=?",
                         (self.incident(events[2])["id"],))
            conn.execute("update scene_objects set label_override='cat' where id="
                         "(select object_id from scene_observations where id=?)", (changed,))
            conn.execute("update object_classifiers set min_side=88 where id=?", (self.delivery,))
        self.assertEqual(self.search(shown, faint, unconfirmed, changed, "missing"), ([[self.owner(shown)]], 0))
        self.assertIsNone(self.store.object_class_search("missing", [shown]))

    def search(self, *observation_ids, limit=100, generation=None):
        """The object each found visit shows, and the number hidden."""
        found = self.store.object_class_search("delivery_vehicle", observation_ids, limit, generation=generation)
        return [[item["object_id"] for item in visit["objects"]] for visit in found["visits"]], found["hidden"]

    def owner(self, observation_id):
        with sqlite3.connect(self.store.db_path) as conn:
            return conn.execute("select object_id from scene_observations where id=?", (observation_id,)).fetchone()[0]

    def test_search_shows_the_best_hit_even_when_a_larger_vehicle_is_beside_it(self):
        best = self.index_crops(self.add(objects=[car(frame_source="live_fast_path")]), side=32)[0]
        beside = self.index_crops(self.add(1, objects=[car(400, frame_source="recorded_main")]), side=80)[0]
        self.assertNotEqual(self.owner(best), self.owner(beside))
        self.assertEqual(self.search(best, beside), ([[self.owner(best)]], 0))
        self.assertEqual(self.search(beside, best), ([[self.owner(beside)]], 0))
        # The best hit's own larger picture is still the one shown.
        own = self.index_crops(self.add(2, objects=[car(frame_source="recorded_main")]), side=100)[0]
        [visit] = self.store.object_class_search("delivery_vehicle", [best, beside], generation=SIGLIP2_GENERATION)["visits"]
        self.assertEqual([crop["observation_id"] for crop in visit["objects"][0]["crops"]], [own])

    def test_search_leaves_out_answered_objects_and_keeps_an_unanswered_one_beside_them(self):
        event = self.add(objects=[car(frame_source="live_fast_path")])
        [a] = self.index_crops(event, side=32)
        [b] = self.index_crops(self.add(1, objects=[car(400, frame_source="recorded_main")]), side=120)
        [other] = self.index_crops(self.add(3600))
        first, second, third = self.owner(a), self.owner(b), self.owner(other)
        self.assertTrue(self.store.set_object_class_ignored("delivery_vehicle", second, True))
        self.assertEqual(self.search(b, a, other), ([[first], [third]], 0))
        [visit, _] = self.store.object_class_search("delivery_vehicle", [b, a, other])["visits"]
        self.assertTrue(visit["answered"])  # so the page does not tick it for a bulk tag
        self.assertTrue(self.store.set_object_class_ignored("delivery_vehicle", second, False))
        self.assertEqual(self.tag(self.incident(event), second, OTHER, [b])[0], "ok")
        self.assertEqual(self.search(b, other), ([[third]], 1))
        # An answered visit does not use up the limit.
        self.assertEqual(self.search(b, other, limit=1), ([[third]], 1))
        self.assertEqual(self.search(a, other, limit=1), ([[first]], 0))

    def test_review_shows_the_same_usable_images_as_training(self):
        events = [self.add(n, objects=[car(frame_source="live_fast_path" if n == 0 else "recorded_main")])
                  for n in range(6)]
        live, main, tiny, faint, stale, other = [
            self.index_crops(event, label="dog" if n == 5 else "car", side=side)[0]
            for n, (event, side) in enumerate(zip(events, [200, 150, 32, 300, 400, 500]))]
        with sqlite3.connect(self.store.db_path) as conn:
            conn.execute("update scene_observations set payload_json=json_set(payload_json,'$.confidence',0.3,"
                         "'$.confidence_threshold',0.7,'$.confidence_eligible',0) where id=?", (faint,))
            conn.execute("update semantic_embeddings set model_fingerprint='old' where observation_id=?", (stale,))
        self.hinted(main, "ups", 0.8)
        [visit] = self.store.object_class_review("delivery_vehicle", 10, 0, generation=SIGLIP2_GENERATION)["visits"]
        [obj] = visit["objects"]
        self.assertEqual([c["observation_id"] for c in obj["crops"]], [main, live])
        self.assertEqual([(c["frame_source"], c["width"], c["height"]) for c in obj["crops"]],
                         [("recorded_main", 150, 150), ("live_fast_path", 200, 200)])
        [searched] = self.store.object_class_search("delivery_vehicle", [live], generation=SIGLIP2_GENERATION)["visits"]
        self.assertEqual(searched["objects"][0]["crops"], obj["crops"])
        eligible = [c for c in self.store.object_crops_for_tagging(obj["object_id"], ["car"], SIGLIP2_GENERATION)
                    if c["min_side"] >= 64]
        self.assertEqual([c["observation_id"] for c in eligible], [main, live])

    def test_review_counts_and_ranks_only_hints_with_current_crops(self):
        live = self.index_crops(self.add(objects=[car(frame_source="live_fast_path")]))[0]
        stale = self.index_crops(self.add(1, objects=[car(frame_source="recorded_main")]))[0]
        missing = self.index_crops(self.add(3600))[0]
        self.hinted(live, "ups", 0.7)
        self.hinted(stale, "fedex", 0.9)
        self.hinted(missing, "fedex", 0.99)
        with sqlite3.connect(self.store.db_path) as conn:
            conn.execute("update object_crop_classes set model_fingerprint='old' where observation_id=?", (stale,))
            conn.execute("delete from semantic_embeddings where observation_id=?", (missing,))
        review = self.store.object_class_review("delivery_vehicle", 1, 0, generation=SIGLIP2_GENERATION)
        self.assertEqual(review["total"], 1)
        self.assertFalse(review["has_more"])
        self.assertEqual(review["visits"][0]["hint"], "ups")

    def test_class_selector_prefers_a_retained_main_picture_to_more_jpeg_bytes(self):
        event = self.add(objects=[car(frame_source="live_discovery")])
        refined = self.add(1, objects=[car(frame_source="recorded_main")])
        live, main = self.observations(event)[0], self.observations(refined)[0]
        incident = self.incident(event)
        [obj] = incident["scene_objects"]
        samples = [{"observation_id": oid, "camera_id": "drive", "captured_epoch": BASE,
                    "embedding_blob": b"vec", "crop_jpeg": content}
                   for oid, content in [(main, b"main"), (live, b"large live jpeg")]]
        self.assertEqual(self.store.tag_scene_object_class(incident["id"], None, obj["id"], "delivery_vehicle",
                                                         "ups", samples, SIGLIP2_GENERATION)[0], "ok")
        self.assertEqual(self.store.object_class_examples()[self.delivery]["ups"], main)
        with sqlite3.connect(self.store.db_path) as conn:
            conn.execute("update object_classifier_samples set crop_jpeg=null where observation_id=?", (main,))
        self.assertEqual(self.store.object_class_examples()[self.delivery]["ups"], live)
        [tagged] = self.store.object_class_tagged("delivery_vehicle", "ups", 10, 0)["visits"]
        [saved] = tagged["objects"][0]["crops"]
        self.assertEqual(saved["observation_id"], live)
        self.assertEqual(self.store.object_crop_image_source(live)["crop_jpeg"], b"large live jpeg")
        self.assertEqual(self.store.object_class_search("delivery_vehicle", [live])["visits"], [])

    def test_tiny_or_hidden_main_crop_does_not_displace_live_review_evidence(self):
        event = self.add(objects=[car(frame_source="live_fast_path")])
        refined = self.add(1, objects=[car(frame_source="recorded_main")])
        live = self.index_crops(event)[0]
        main = self.index_crops(refined, side=32)[0]
        self.hinted(live, "ups", 0.7)
        self.result(main, OTHER)
        [visit] = self.store.object_class_review("delivery_vehicle", 10, 0)["visits"]
        self.assertEqual(visit["objects"][0]["crops"][0]["observation_id"], live)

        with sqlite3.connect(self.store.db_path) as conn:
            conn.execute("update scene_observations set payload_json=json_set(payload_json,'$.confidence',0.3,"
                         "'$.confidence_threshold',0.7,'$.confidence_eligible',0) where id=?", (main,))
        self.hinted(main, "fedex", 0.9)
        [visit] = self.store.object_class_review("delivery_vehicle", 10, 0)["visits"]
        self.assertEqual(visit["hint"], "ups")
        self.result(main, "fedex")
        self.assertEqual(self.store.object_class_review("delivery_vehicle", 10, 0)["total"], 1)
        self.result(live, "ups")
        self.assertEqual(self.incident(event)["object_classes"], ["delivery_vehicle:ups"])
        self.assertEqual(self.store.count_scene_incidents(object_class="delivery_vehicle:ups"), 1)
        self.assertEqual(self.store.object_class_named_counts(self.delivery), {"ups": 1})

    def test_search_groups_hits_by_incident_and_reports_names(self):
        first, second = self.add(), self.add(3600, objects=[car(), car(400)])
        self.index_crops(first)
        hits = self.index_crops(second)
        self.result(self.observations(first)[0], "ups")
        visits = self.store.object_class_search(
            "delivery_vehicle", [hits[1], self.observations(first)[0], hits[0], "nope"])["visits"]
        self.assertEqual([v["incident_id"] for v in visits], [self.incident(second)["id"], self.incident(first)["id"]])
        self.assertEqual([item["object_id"] for item in visits[0]["objects"]], [self.owner(hits[1])])  # the best hit's
        self.assertEqual((visits[1]["objects"][0]["class"], visits[1]["objects"][0]["status"]), ("ups", "automatic"))

        incident = self.incident(first)
        object_id = incident["scene_objects"][0]["id"]
        # The Classifier page tags without an expected revision.
        samples = [{"observation_id": self.observations(first)[0], "camera_id": "drive", "captured_epoch": BASE,
                    "embedding_blob": b"\0\0", "crop_jpeg": b"jpeg"}]
        self.assertEqual(self.store.tag_scene_object_class(incident["id"], None, object_id, "delivery_vehicle",
                                                           "fedex", samples, SIGLIP2_GENERATION)[0], "ok")
        self.assertEqual(self.store.scene_object_incident(object_id), (incident["id"], "active"))
        tagged = self.store.object_class_tagged("delivery_vehicle", "fedex", 10, 0)
        self.assertEqual((tagged["total"], tagged["visits"][0]["objects"][0]["tag"]), (1, "fedex"))
        self.assertEqual(self.store.object_class_tagged("delivery_vehicle", OTHER, 10, 0)["total"], 0)
        self.assertEqual(self.store.object_crop_image_source(self.observations(first)[0]), {"crop_jpeg": b"jpeg"})
        self.assertEqual(json.loads(self.store.object_crop_image_source(hits[0])["bbox_json"]), [0, 0, 200, 200])

    def test_review_and_search_skip_objects_whose_crops_are_never_shown(self):
        shown, faint = self.add(), self.add(3600)
        for event in (shown, faint):
            self.index_crops(event)
            self.hinted(self.observations(event)[0], "ups", 0.5)
        with sqlite3.connect(self.store.db_path) as conn:
            # Below the camera's confidence threshold: never shown, so never tagged or named.
            conn.execute("update scene_observations set payload_json=json_set(payload_json,'$.confidence',0.3,"
                         "'$.confidence_threshold',0.7,'$.confidence_eligible',0) where event_id=?", (faint["id"],))
        review = self.store.object_class_review("delivery_vehicle", 10, 0)
        self.assertEqual([v["incident_id"] for v in review["visits"]], [self.incident(shown)["id"]])
        self.assertEqual(review["total"], 1)
        visits = self.store.object_class_search("delivery_vehicle", self.observations(faint) + self.observations(shown))["visits"]
        self.assertEqual([v["incident_id"] for v in visits], [self.incident(shown)["id"]])

    def test_ignore_cannot_overwrite_a_tag_added_after_the_last_read(self):
        event = self.add()
        [hit] = self.index_crops(event)
        incident = self.incident(event)
        obj = incident["scene_objects"][0]["id"]
        self.assertIsNone(self.store.object_class_tag("delivery_vehicle", obj))
        self.assertEqual(self.tag(incident, obj, "ups", [hit])[0], "ok")
        self.assertFalse(self.store.set_object_class_ignored("delivery_vehicle", obj, True))
        self.assertFalse(self.store.set_object_class_ignored("delivery_vehicle", "gone", True))
        self.assertEqual(self.store.object_class_tag("delivery_vehicle", obj), "ups")
        self.assertEqual(self.store.object_class_ignored_visits(), {})

    def test_ignored_objects_leave_the_review_queue_and_go_with_their_classifier(self):
        event = self.add()
        self.index_crops(event)
        self.hinted(self.observations(event)[0], "ups", 0.5)
        object_id = self.incident(event)["scene_objects"][0]["id"]
        self.assertTrue(self.store.set_object_class_ignored("delivery_vehicle", object_id, True))
        self.assertTrue(self.store.set_object_class_ignored("delivery_vehicle", object_id, True))  # once only
        self.assertFalse(self.store.set_object_class_ignored("nope", object_id, True))
        self.assertEqual(self.store.object_class_review("delivery_vehicle", 10, 0)["total"], 0)
        self.assertEqual(self.store.object_class_ignored_visits(), {self.delivery: 1})
        [visit] = self.store.object_class_ignored("delivery_vehicle", 10, 0)["visits"]
        self.assertTrue(visit["objects"][0]["ignored"])
        self.assertTrue(self.store.set_object_class_logo("delivery_vehicle", "ups", "image/png", b"png"))
        self.assertEqual(self.store.object_class_logo("delivery_vehicle", "ups")[:2], ("image/png", b"png"))
        self.assertTrue(self.store.delete_object_classifier("delivery_vehicle"))
        with sqlite3.connect(self.store.db_path) as conn:
            self.assertEqual(conn.execute("select count(*) from object_classifier_ignored").fetchone()[0], 0)
            self.assertEqual(conn.execute("select count(*) from object_classifier_logos").fetchone()[0], 0)

    def test_a_visit_is_answered_when_any_of_its_objects_is_tagged_or_ignored(self):
        event = self.add(objects=[car(), car(400)])
        self.index_crops(event)
        first, second = self.observations(event)
        incident = self.incident(event)
        with sqlite3.connect(self.store.db_path) as conn:
            owner = dict(conn.execute("select id, object_id from scene_observations where event_id=?", (event["id"],)))
        tagged_object, hit_object = owner[first], owner[second]
        self.assertNotEqual(tagged_object, hit_object)
        [visit] = self.store.object_class_search("delivery_vehicle", [second])["visits"]
        self.assertFalse(visit["answered"])
        # The other object of the visit is tagged: the hit's own object is not, but the visit is answered.
        self.assertEqual(self.tag(incident, tagged_object, "ups", [first])[0], "ok")
        [visit] = self.store.object_class_search("delivery_vehicle", [second])["visits"]
        self.assertEqual([(o["object_id"], o["tag"]) for o in visit["objects"]], [(hit_object, None)])
        self.assertTrue(visit["answered"])
        self.store.tag_scene_object_class(incident["id"], None, tagged_object, "delivery_vehicle", None, [], SIGLIP2_GENERATION)
        self.assertFalse(self.store.object_class_search("delivery_vehicle", [second])["visits"][0]["answered"])
        # Ignoring the other object counts too.
        self.store.set_object_class_ignored("delivery_vehicle", tagged_object, True)
        self.assertTrue(self.store.object_class_search("delivery_vehicle", [second])["visits"][0]["answered"])

    def test_review_statements_stay_on_the_objects_rows(self):
        event = self.add()
        self.index_crops(event)
        self.hinted(self.observations(event)[0], "ups", 0.5)
        statements = []
        original = self.store._connect

        def recording():
            conn = original()
            conn.set_trace_callback(statements.append)
            return conn
        self.store._connect = recording
        self.assertEqual(self.store.object_class_review("delivery_vehicle", 10, 0)["total"], 1)
        self.store._connect = original
        with sqlite3.connect(self.store.db_path) as conn:
            for statement in statements:
                if not statement.lstrip().lower().startswith(("select", "with")):
                    continue
                plan = " | ".join(row[3] for row in conn.execute("explain query plan " + statement))
                # Never a walk of every result or sample of the classifier.
                self.assertNotIn("object_crop_classes_class", plan, statement)
                self.assertNotIn("object_classifier_samples_class", plan, statement)

    def test_tagged_lists_relabelled_objects_but_not_unconfirmed_incidents(self):
        relabelled, unconfirmed = self.add(), self.add(3600)
        for event in (relabelled, unconfirmed):
            self.index_crops(event)
            incident = self.incident(event)
            self.assertEqual(self.tag(incident, incident["scene_objects"][0]["id"], "ups", self.observations(event))[0], "ok")
        with sqlite3.connect(self.store.db_path) as conn:
            conn.execute("update scene_objects set label_override='truck' where id=?",
                         (self.incident(relabelled)["scene_objects"][0]["id"],))
            conn.execute("update scene_incidents set state='unconfirmed' where id=?", (self.incident(unconfirmed)["id"],))
        tagged = self.store.object_class_tagged("delivery_vehicle", "ups", 10, 0)
        self.assertEqual([v["incident_id"] for v in tagged["visits"]], [self.incident(relabelled)["id"]])
        self.assertEqual(self.store.scene_object_incident(self.incident(unconfirmed)["scene_objects"][0]["id"])[1],
                         "unconfirmed")

    def test_review_query_uses_the_hint_index(self):
        with sqlite3.connect(self.store.db_path) as conn:
            plan = " | ".join(row[3] for row in conn.execute(
                "explain query plan select observation_id from object_crop_classes r "
                "where r.classifier_id=? and r.hint_class!=''", (self.delivery,)))
        self.assertIn("object_crop_classes_hint", plan)


if __name__ == "__main__":
    unittest.main()
