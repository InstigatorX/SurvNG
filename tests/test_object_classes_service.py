"""Background object classification over stored Smart Search crop vectors."""
import json
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import numpy as np

from survng.app.events import EventStore
from survng.app.object_classes import service as service_module
from survng.app.object_classes.model import DELIVERY_CLASSES, DELIVERY_OTHER_PROMPTS, OTHER, SIGLIP2_GENERATION
from survng.app.object_classes.service import ObjectClassificationService
from survng.app.semantic_search import SemanticEvidence, SemanticIndex, SemanticModelIdentity

BASE = 1780000000
D = 8
E = np.eye(D, dtype=np.float32)
IDENTITY = SemanticModelIdentity("siglip2", *SIGLIP2_GENERATION, D)
AXIS = {"fedex": 0, "ups": 1, "usps": 2, "amazon": 3, "dhl": 4}


def unit(vector):
    return vector / np.linalg.norm(vector)


class FakeSearch:
    def __init__(self, identity=IDENTITY):
        self.identity = identity
        self.prompts = {prompt: E[AXIS[key]] for key, _label, prompts in DELIVERY_CLASSES for prompt in prompts}
        self.prompts.update({prompt: E[7] for prompt in DELIVERY_OTHER_PROMPTS})
        self.prompts["a DHL van"] = E[4]
        self.encoded = 0

    def current_identity(self):
        return self.identity

    def encode_text_vectors(self, texts):
        self.encoded += len(texts)
        return self.identity, np.stack([self.prompts[text] for text in texts])


def car(x=10, side=200):
    return {"label": "car", "confidence": .9, "temporal_observations": 5,
            "box": {"x1": x, "y1": 10, "x2": x + side, "y2": 10 + side}}


class ObjectClassServiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = EventStore(self.root)
        self.index = SemanticIndex(self.store.db_path)
        self.search = FakeSearch()
        self.enabled = True
        self.frames = {}
        self.published = []
        self.now = BASE + 60
        self.service = self.make_service()

    def make_service(self):
        service = ObjectClassificationService(
            events=self.store, semantic_index=self.index, semantic_search=lambda: self.search,
            enabled=lambda: self.enabled, storage_dir=self.root,
            on_changes=self.published.extend, read_frame=self.frames.get, clock=lambda: self.now)
        # What start() does, without the thread: passes run when the test says.
        self.index.add_write_listener(service._on_index_write, crop_upserts_only=True)
        self.addCleanup(self.index.remove_write_listener, service._on_index_write)
        service.request_refresh(delay=0.0)
        return service

    def add(self, seconds=0, objects=None):
        return self.store.add_event(
            "drive", "motion", created_at=datetime.fromtimestamp(BASE + seconds, timezone.utc).isoformat(),
            objects_json=json.dumps(objects or [car()]))

    def observations(self, event):
        with sqlite3.connect(self.store.db_path) as conn:
            return [row[0] for row in conn.execute(
                "select id from scene_observations where event_id=? order by id", (event["id"],))]

    def index_event(self, event, vector, *, side=200, image="snap.jpg"):
        records = [SemanticEvidence(event["id"], "drive", event["created_at"], "object_crop", f"scene:{oid}",
                                    image, "car", (0, 0, side, side), observation_id=oid)
                   for oid in self.observations(event)]
        self.index.upsert(records, np.stack([vector] * len(records)), IDENTITY)

    def classes(self, event):
        return self.store.scene_incident(event_id=event["id"])["object_classes"]

    def pending(self):
        return {item["incident_id"] for item in self.store.scene_pending_notifications()}

    def acknowledge(self):
        for item in self.store.scene_pending_notifications():
            self.store.acknowledge_scene_notification(item["incident_id"], item["revision"])

    def fedex(self):
        return unit(E[0] + 0.3 * E[7])

    def test_first_enable_classifies_the_archive_silently(self):
        event = self.add()
        self.index_event(event, self.fedex())
        self.acknowledge()
        self.service.run_once()
        self.assertEqual(self.classes(event), ["delivery_vehicle:fedex"])
        self.assertEqual(self.published, [])
        self.assertEqual(self.pending(), set())
        self.assertIsNotNone(self.store.object_classifier_cursor(SIGLIP2_GENERATION))

    def test_training_cap_keeps_newer_tags_then_preferred_crop_of_partial_tag(self):
        live = self.add(objects=[dict(car(), frame_source="live_discovery")])
        main = self.add(1, objects=[dict(car(), frame_source="recorded_main")])
        newer = self.add(3600)
        self.index_event(live, E[0], side=300)
        self.index_event(main, E[1], side=150)
        self.index_event(newer, E[2])
        for event in (live, newer):
            incident = self.store.scene_incident(event_id=event["id"])
            object_id = incident["scene_objects"][0]["id"]
            crops = self.store.object_crops_for_tagging(object_id, ["car"], SIGLIP2_GENERATION)
            self.assertEqual(self.store.tag_scene_object_class(
                incident["id"], incident["revision"], object_id, "delivery_vehicle", "ups", crops,
                SIGLIP2_GENERATION)[0], "ok")
        with patch.object(service_module, "MAX_TRAINING_SAMPLES_PER_CLASS", 2), \
                patch.object(service_module, "probe_classes", return_value=()) as probe:
            self.service.run_once()
            samples = probe.call_args.args[1]
            self.assertCountEqual([int(np.argmax(sample.vector)) for sample in samples], [1, 2])
            self.service.request_refresh(delay=0.0)
            self.service.run_once()
            probe.assert_called_once()

    def test_new_crops_wake_the_job_and_publish_a_live_change(self):
        self.service.run_once()  # archive walk (empty)
        event = self.add()
        self.acknowledge()
        self.index_event(event, self.fedex())
        self.service.run_once()
        self.assertEqual(self.classes(event), ["delivery_vehicle:fedex"])
        self.assertEqual([(p["action"], p["class"], p["label"], p["status"]) for p in self.published],
                         [("assigned", "fedex", "FedEx", "automatic")])
        self.assertEqual(self.published[0]["event_id"], event["id"])
        incident = self.store.scene_incident(event_id=event["id"])
        self.assertEqual(self.pending(), {incident["id"]})
        self.assertEqual(self.published[0]["incident_id"], incident["id"])

    def test_live_wake_and_tail_score_the_same_new_crop_once(self):
        self.service.run_once()
        event = self.add()
        self.acknowledge()
        self.index_event(event, self.fedex())
        self.service._on_index_write(IDENTITY, [event["id"], event["id"]])
        self.service.run_once()
        self.assertEqual(self.classes(event), ["delivery_vehicle:fedex"])
        self.assertEqual([item["class"] for item in self.published], ["fedex"])
        self.assertIsNotNone(self.store.object_classifier_cursor(SIGLIP2_GENERATION))
        self.assertEqual(self.service.scored, 1)

    def test_wake_burst_keeps_inference_batches_bounded(self):
        self.small_batches()
        self.service.run_once()
        sizes = []
        score = self.service._score

        def record_size(generation, crops, prepared):
            sizes.append(len(crops))
            return score(generation, crops, prepared)
        self.service._score = record_size
        events = [self.add(seconds) for seconds in (0, 600, 1200)]
        for event in events:
            self.index_event(event, self.fedex())
        self.service.run_once()
        self.assertCountEqual([item["event_id"] for item in self.published], [event["id"] for event in events])
        self.assertLessEqual(max(sizes), service_module.BATCH_ROWS)

    def test_overflow_recovers_an_in_place_rewrite_older_than_the_rewind(self):
        self.addCleanup(setattr, service_module, "REWIND_ROWS", service_module.REWIND_ROWS)
        self.addCleanup(setattr, service_module, "MAX_WAKE_EVENTS", service_module.MAX_WAKE_EVENTS)
        service_module.REWIND_ROWS = service_module.MAX_WAKE_EVENTS = 1
        first, second = self.add(), self.add(600)
        for event in (first, second):
            self.index_event(event, self.fedex())
        worker = self.make_service()
        worker.run_once()  # silent archive, cursor is on the second crop
        self.acknowledge()
        worker._on_index_write(IDENTITY, [second["id"], second["id"]])
        self.index_event(first, unit(E[1] + 0.3 * E[7]))
        for _ in range(4):
            worker.run_once()
        self.assertEqual(self.classes(first), ["delivery_vehicle:ups"])
        self.assertEqual(self.classes(second), ["delivery_vehicle:fedex"])
        self.assertEqual([(item["event_id"], item["class"]) for item in self.published],
                         [(first["id"], "ups")])
        self.assertEqual(self.pending(), {self.store.scene_incident(event_id=first["id"])["id"]})

    def test_idle_tail_advances_across_unrelated_labels_and_reconciles_a_rewrite(self):
        self.service.run_once()
        event = self.add()
        [oid] = self.observations(event)
        record = SemanticEvidence(event["id"], "drive", event["created_at"], "object_crop", f"scene:{oid}",
                                  "snap.jpg", "dog", (0, 0, 200, 200), observation_id=oid)
        self.index.upsert([record], np.stack([self.fedex()]), IDENTITY)
        self.service.run_once()
        with sqlite3.connect(self.store.db_path) as conn:
            last = conn.execute("select max(id) from semantic_embeddings").fetchone()[0]
        self.assertEqual(self.store.object_classifier_cursor(SIGLIP2_GENERATION), last)
        self.assertEqual(self.service.scored, 0)
        self.index_event(event, self.fedex())
        self.service.run_once()
        self.assertEqual(self.classes(event), ["delivery_vehicle:fedex"])
        self.assertEqual([item["class"] for item in self.published], ["fedex"])

    def test_empty_tail_window_saves_progress_before_stop_and_resumes(self):
        self.addCleanup(setattr, service_module, "SCAN_ROWS", service_module.SCAN_ROWS)
        service_module.SCAN_ROWS = 2
        self.service.run_once()
        event = self.add()
        records = [SemanticEvidence(event["id"], "drive", event["created_at"], "full_frame", f"frame:{n}",
                                    "snap.jpg") for n in range(4)]
        self.index.upsert(records, np.stack([self.fedex()] * len(records)), IDENTITY)
        self.index_event(event, self.fedex())
        self.service._drain_woken()  # exercise tail recovery without a wake
        read = self.store.object_classifier_crop_page

        def stop_after_read(*args, **kwargs):
            self.store.object_classifier_crop_page = read
            page = read(*args, **kwargs)
            self.service._stop.set()
            return page

        self.store.object_classifier_crop_page = stop_after_read
        self.service.run_once()
        self.assertEqual(self.store.object_classifier_cursor(SIGLIP2_GENERATION), 2)
        self.assertEqual(self.published, [])
        self.service._stop.clear()
        self.service.run_once()
        self.assertEqual(self.store.object_classifier_cursor(SIGLIP2_GENERATION), 5)
        self.assertEqual([item["class"] for item in self.published], ["fedex"])

    def test_unrelated_suffix_cannot_move_restart_past_last_eligible_crop(self):
        self.addCleanup(setattr, service_module, "REWIND_ROWS", service_module.REWIND_ROWS)
        service_module.REWIND_ROWS = 1
        event = self.add()
        self.index_event(event, self.fedex())
        self.service.run_once()
        self.assertEqual(self.classes(event), ["delivery_vehicle:fedex"])
        frames = [SemanticEvidence(event["id"], "drive", event["created_at"], "full_frame", f"frame:{n}",
                                   "snap.jpg") for n in range(2)]
        self.index.upsert(frames, np.stack([self.fedex()] * len(frames)), IDENTITY)
        self.service.run_once()
        self.service.run_once()  # idle
        self.service.stop()
        self.index_event(event, unit(E[1] + 0.3 * E[7]))
        restarted = self.make_service()
        restarted.run_once()
        self.assertEqual(self.classes(event), ["delivery_vehicle:ups"])
        self.assertEqual([item["class"] for item in self.published], ["ups"])

    def test_interrupted_first_archive_keeps_its_original_silent_boundary(self):
        self.addCleanup(setattr, service_module, "SCAN_ROWS", service_module.SCAN_ROWS)
        service_module.SCAN_ROWS = 2
        archived, live = self.add(), self.add(600)
        self.now = BASE + 660
        frames = [SemanticEvidence(archived["id"], "drive", archived["created_at"], "full_frame", f"frame:{n}",
                                   "snap.jpg") for n in range(2)]
        self.index.upsert(frames, np.stack([self.fedex()] * len(frames)), IDENTITY)
        self.index_event(archived, self.fedex())
        self.acknowledge()
        read = self.store.object_classifier_crop_page

        def interrupt(*args, **kwargs):
            self.store.object_classifier_crop_page = read
            page = read(*args, **kwargs)
            self.service._stop.set()
            return page

        self.store.object_classifier_crop_page = interrupt
        self.service.run_once()
        self.assertEqual(self.store.object_classifier_cursor(SIGLIP2_GENERATION), 2)
        self.service.stop()
        self.index_event(live, self.fedex())
        restarted = self.make_service()
        restarted.run_once()
        restarted.run_once()
        self.assertEqual(self.classes(archived), ["delivery_vehicle:fedex"])
        self.assertEqual(self.classes(live), ["delivery_vehicle:fedex"])
        self.assertEqual([item["event_id"] for item in self.published], [live["id"]])
        self.assertEqual(self.pending(), {self.store.scene_incident(event_id=live["id"])["id"]})

    def test_overflow_reconciles_a_crop_rewritten_to_an_unrelated_label(self):
        self.check_overflow_removal(delete=False)

    def test_overflow_publishes_a_live_delete_before_silent_pruning(self):
        self.check_overflow_removal(delete=True)

    def check_overflow_removal(self, *, delete):
        self.addCleanup(setattr, service_module, "MAX_WAKE_EVENTS", service_module.MAX_WAKE_EVENTS)
        service_module.MAX_WAKE_EVENTS = 1
        first, second = self.add(), self.add(600)
        self.now = BASE + 660
        for event in (first, second):
            self.index_event(event, self.fedex())
        worker = self.make_service()
        worker.run_once()
        self.acknowledge()
        worker._on_index_write(IDENTITY, [second["id"]])
        if delete:
            self.index.delete_event(first["id"])
        else:
            [oid] = self.observations(first)
            record = SemanticEvidence(first["id"], "drive", first["created_at"], "object_crop", f"scene:{oid}",
                                      "snap.jpg", "dog", (0, 0, 200, 200), observation_id=oid)
            self.index.upsert([record], np.stack([self.fedex()]), IDENTITY)
        for _ in range(4):
            worker.run_once()
        self.assertEqual(self.classes(first), [])
        self.assertEqual(self.classes(second), ["delivery_vehicle:fedex"])
        self.assertEqual([(item["event_id"], item["action"], item["class"]) for item in self.published],
                         [(first["id"], "cleared", "fedex")])
        self.assertEqual(self.pending(), {self.store.scene_incident(event_id=first["id"])["id"]})

    def test_real_queue_limit_retries_overflow_and_acknowledges_after_restart(self):
        self.service.run_once()
        event = self.add()
        self.index_event(event, self.fedex())
        self.service.run_once()
        self.published.clear()
        defer = self.store.defer_object_classifier_wakes
        lock_free = []

        def transient(generation, ids):
            acquired = self.service._wake_lock.acquire(blocking=False)
            lock_free.append(acquired)
            if acquired:
                self.service._wake_lock.release()
            if len(lock_free) == 1:
                raise sqlite3.OperationalError("locked")
            defer(generation, ids)

        self.store.defer_object_classifier_wakes = transient
        self.service._on_index_write(IDENTITY, range(10000, 10000 + service_module.MAX_WAKE_EVENTS))
        self.assertEqual(lock_free, [])  # the ordinary wake path never opens the database
        self.index.delete_event(event["id"])
        self.assertEqual(lock_free, [True, True])
        self.service.stop()
        worker = self.make_service()
        acknowledge = self.store.acknowledge_object_classifier_wakes

        def fail_once(page):
            self.store.acknowledge_object_classifier_wakes = acknowledge
            raise sqlite3.OperationalError("locked")

        self.store.acknowledge_object_classifier_wakes = fail_once
        with self.assertRaises(sqlite3.OperationalError):
            worker.run_once()
        self.assertTrue(self.store.object_classifier_wake_page(SIGLIP2_GENERATION, limit=1))
        worker.run_once()
        self.assertEqual(self.store.object_classifier_wake_page(SIGLIP2_GENERATION, limit=1), [])
        self.assertEqual([item["action"] for item in self.published], ["cleared"])

    def test_concurrent_overflow_rewrite_survives_acknowledgement_and_restart(self):
        first, second = self.add(), self.add(600)
        for event in (first, second):
            self.index_event(event, self.fedex())
        self.service.run_once()
        self.addCleanup(setattr, service_module, "MAX_WAKE_EVENTS", service_module.MAX_WAKE_EVENTS)
        self.addCleanup(setattr, service_module, "REWIND_ROWS", service_module.REWIND_ROWS)
        service_module.MAX_WAKE_EVENTS = service_module.REWIND_ROWS = 1
        self.service._on_index_write(IDENTITY, [second["id"]])
        self.index_event(first, unit(E[1] + 0.3 * E[7]))
        acknowledge = self.store.acknowledge_object_classifier_wakes

        def rewrite():
            self.service._on_index_write(IDENTITY, [second["id"]])
            self.index_event(first, self.fedex())

        def concurrent(page):
            self.store.acknowledge_object_classifier_wakes = acknowledge
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(rewrite).result(timeout=5)
            acknowledge(page)

        self.store.acknowledge_object_classifier_wakes = concurrent
        self.service.run_once()
        self.assertEqual(self.classes(first), ["delivery_vehicle:ups"])
        self.service.stop()
        self.make_service().run_once()
        self.assertEqual(self.classes(first), ["delivery_vehicle:fedex"])
        self.assertEqual([item["class"] for item in self.published], ["ups", "fedex"])
        self.assertEqual(self.store.object_classifier_wake_page(SIGLIP2_GENERATION, limit=1), [])

    def test_later_deferred_delete_is_not_pruned_silently_on_restart(self):
        events = [self.add(), self.add(600)]
        for event in events:
            self.index_event(event, self.fedex())
        self.service.run_once()
        self.small_batches()
        self.addCleanup(setattr, service_module, "MAX_WAKE_EVENTS", service_module.MAX_WAKE_EVENTS)
        service_module.MAX_WAKE_EVENTS = 1
        self.service._on_index_write(IDENTITY, [10000])
        for event in events:
            self.index.delete_event(event["id"])
        self.service.stop()
        worker = self.make_service()
        worker.run_once()
        self.assertEqual(len(self.published), 1)
        self.assertTrue(worker._has_woken())
        worker.run_once()
        worker.run_once()
        self.assertCountEqual([(item["event_id"], item["action"]) for item in self.published],
                              [(event["id"], "cleared") for event in events])
        self.assertFalse(worker._has_woken())

    def test_restart_recovers_ineligible_crop_rewritten_in_the_middle_of_a_suffix(self):
        self.addCleanup(setattr, service_module, "REWIND_ROWS", service_module.REWIND_ROWS)
        service_module.REWIND_ROWS = 1
        first, second = self.add(), self.add(600)
        self.now = BASE + 660
        self.index_event(first, self.fedex())
        self.index_dog(second)
        frames = [SemanticEvidence(first["id"], "drive", first["created_at"], "full_frame", f"frame:{n}",
                                   "snap.jpg") for n in range(2)]
        self.index.upsert(frames, np.stack([self.fedex()] * len(frames)), IDENTITY)
        self.service.run_once()
        self.assertEqual(self.classes(second), [])
        self.service.stop()
        self.index_event(second, unit(E[1] + 0.3 * E[7]))
        self.make_service().run_once()
        self.assertEqual(self.classes(second), ["delivery_vehicle:ups"])
        self.assertEqual([item["event_id"] for item in self.published], [second["id"]])

    def index_dog(self, event):
        [oid] = self.observations(event)
        record = SemanticEvidence(event["id"], "drive", event["created_at"], "object_crop", f"scene:{oid}",
                                  "snap.jpg", "dog", (0, 0, 200, 200), observation_id=oid)
        self.index.upsert([record], np.stack([self.fedex()]), IDENTITY)

    def test_disabled_backlog_does_not_spill_and_reconciles_changed_labels_when_enabled(self):
        first, second = self.add(), self.add(600)
        for event in (first, second):
            self.index_event(event, self.fedex())
        self.service.run_once()
        self.addCleanup(setattr, service_module, "MAX_WAKE_EVENTS", service_module.MAX_WAKE_EVENTS)
        service_module.MAX_WAKE_EVENTS = 1
        self.enabled = False
        self.service.run_once()
        defer = self.store.defer_object_classifier_wakes
        persisted = []

        def track(generation, ids):
            persisted.extend(ids)
            defer(generation, ids)

        self.store.defer_object_classifier_wakes = track
        for n in range(4):
            event = self.add(1200 + n * 600)
            frame = SemanticEvidence(event["id"], "drive", event["created_at"], "full_frame", "frame", "snap.jpg")
            self.index.upsert([frame], np.stack([self.fedex()]), IDENTITY)
            self.index_dog(event)  # genuine crop wakes also exceed the disabled queue limit
        self.index_dog(first)
        self.service.run_once()
        self.assertEqual(self.classes(first), ["delivery_vehicle:fedex"])
        self.assertEqual(persisted, [])
        self.enabled = True
        for _ in range(4):
            self.service.run_once()
        self.assertEqual(self.classes(first), [])
        self.assertEqual(self.classes(second), ["delivery_vehicle:fedex"])

    def test_paused_crop_replay_after_model_change_preserves_old_generation_scores(self):
        events = [self.add(n * 600) for n in range(3)]
        self.now = BASE + 1260
        for event in events:
            self.index_event(event, self.fedex())
        self.service.run_once()
        self.acknowledge()
        self.enabled = False
        self.service.run_once()
        # Real crop upserts on either side of an untouched event form the
        # recovery range. All three existing scores still have old-model vectors.
        for event in events[::2]:
            self.index_event(event, self.fedex())
        self.search.identity = SemanticModelIdentity("siglip2", "new-model", "new-preprocess", D)
        self.enabled = True
        self.service.run_once()
        self.service.run_once()
        for event in events:
            self.assertEqual(self.classes(event), ["delivery_vehicle:fedex"])
        self.assertEqual(self.published, [])
        self.assertEqual(self.pending(), set())

    def test_paused_relabel_survives_a_model_switch(self):
        first, second = self.add(), self.add(600)
        self.now = BASE + 660
        for event in (first, second):
            self.index_event(event, self.fedex())
        self.service.run_once()
        self.acknowledge()
        self.enabled = False
        self.service.run_once()
        self.index_dog(first)
        self.index_event(second, self.fedex())
        self.search.identity = SemanticModelIdentity("siglip2", "new-model", "new-preprocess", D)
        self.enabled = True
        self.service.run_once()
        self.service.run_once()
        self.assertEqual(self.classes(first), [])
        self.assertEqual(self.classes(second), ["delivery_vehicle:fedex"])
        self.assertEqual([(item["event_id"], item["action"]) for item in self.published],
                         [(first["id"], "cleared")])

    def test_paused_replay_preserves_unprepared_classifier_results(self):
        event = self.add()
        self.index_event(event, self.fedex())
        self.service.run_once()
        [oid] = self.observations(event)
        [row] = self.store.object_crop_results([oid]).values()
        other = self.store.create_object_classifier({
            "key": "trucks", "name": "Trucks", "labels": ["car"], "enabled": False,
            "classes": [{"key": "dhl", "label": "DHL"}]})
        self.store.write_object_crop_results([{**row, "classifier_id": other, "class_key": "dhl"}], silent=True)
        self.enabled = False
        self.service.run_once()
        self.index_event(event, unit(E[1] + 0.3 * E[7]))
        self.enabled = True
        self.service.run_once()
        self.assertEqual(self.classes(event), ["delivery_vehicle:ups"])
        self.assertEqual(self.store.object_crop_results([oid])[(oid, other)]["class_key"], "dhl")

    def test_live_model_change_replaces_only_the_observation_actually_scored(self):
        event = self.add(objects=[car(), car(400)])
        self.index_event(event, self.fedex())
        self.service.run_once()
        first, second = self.observations(event)
        [row] = self.store.object_crop_results([first]).values()
        classifier = row["classifier_id"]
        other = self.store.create_object_classifier({
            "key": "trucks", "name": "Trucks", "labels": ["car"], "enabled": False,
            "classes": [{"key": "dhl", "label": "DHL"}]})
        self.store.write_object_crop_results([{**row, "classifier_id": other, "class_key": "dhl"}], silent=True)
        self.acknowledge()
        # An ordinary wake for the active classifier must leave the other one intact.
        self.index_event(event, self.fedex())
        self.service.run_once()
        self.assertEqual(self.store.object_crop_results([first])[first, other]["class_key"], "dhl")
        self.search.identity = SemanticModelIdentity("siglip2", "new-model", "new-preprocess", D)
        self.service.run_once()
        # A cover and the linked observation crops may commit separately.
        cover = SemanticEvidence(event["id"], "drive", event["created_at"], "object_crop", "cover",
                                 "snap.jpg", "car", (0, 0, 200, 200))
        self.index.upsert([cover], np.stack([self.fedex()]), self.search.identity)
        self.service.run_once()
        self.assertEqual(self.published, [])
        self.assertEqual(self.pending(), set())
        self.assertEqual(len(self.store.object_crop_results([first, second])), 3)

        # Unmeasured prompts under the new model produce an actual OTHER
        # result for one observation. Neither of the other scores was replaced.
        crop = SemanticEvidence(event["id"], "drive", event["created_at"], "object_crop", f"scene:{first}",
                                "snap.jpg", "car", (0, 0, 200, 200), observation_id=first)
        self.index.upsert([crop], np.stack([self.fedex()]), self.search.identity)
        self.service.run_once()
        self.service.run_once()
        results = self.store.object_crop_results([first, second])
        self.assertEqual(results[first, classifier]["class_key"], OTHER)
        self.assertEqual(results[first, classifier]["model_fingerprint"], "new-model")
        self.assertEqual(results[first, other]["class_key"], "dhl")
        self.assertEqual(results[second, classifier]["class_key"], "fedex")
        self.assertEqual(self.classes(event), ["delivery_vehicle:fedex"])
        self.assertEqual([item["action"] for item in self.published], ["cleared"])

    def test_live_model_change_still_clears_lost_or_ineligible_old_crops(self):
        events = [self.add(i * 500) for i in range(4)]
        self.now = BASE + 1560
        for event in events:
            self.index_event(event, self.fedex())
        self.service.run_once()
        self.acknowledge()
        self.search.identity = SemanticModelIdentity("siglip2", "new-model", "new-preprocess", D)
        self.service.run_once()
        deleted, retired, unlinked, relabelled = events
        self.assertEqual(self.index.delete_event(deleted["id"]), 1)
        self.assertEqual(self.index.reconcile_observation_keys(self.store.get(retired["id"]), IDENTITY, set()), 1)
        [oid] = self.observations(unlinked)
        cover = SemanticEvidence(unlinked["id"], "drive", unlinked["created_at"], "object_crop", f"scene:{oid}",
                                 "snap.jpg", "car", (0, 0, 200, 200))
        self.index.upsert([cover], np.stack([self.fedex()]), IDENTITY)
        self.index_dog(relabelled)
        self.service.run_once()
        self.service.run_once()
        for event in events:
            self.assertEqual(self.store.object_crop_results(self.observations(event)), {})
        self.assertCountEqual([(item["event_id"], item["action"]) for item in self.published],
                              [(event["id"], "cleared") for event in events])

    def test_enabled_frame_writes_after_purge_preserve_only_real_live_deletes(self):
        first, deleted, last = self.add(), self.add(600), self.add(1200)
        self.now = BASE + 1260
        for event in (first, deleted, last):
            self.index_event(event, self.fedex())
        self.service.run_once()
        self.acknowledge()
        self.index.delete_event(deleted["id"])
        self.assertEqual(self.index.delete_generation_source(IDENTITY, "object_crop"), 2)
        for event in (first, last):
            frame = SemanticEvidence(event["id"], "drive", event["created_at"], "full_frame", "frame", "snap.jpg")
            self.index.upsert([frame], np.stack([self.fedex()]), IDENTITY)
        # This guarded delete can only remove the unlinked frame. Generic
        # consumers must still hear it without turning the purge into a clear.
        calls = []

        def listener(identity, ids):
            calls.append((identity, ids))

        self.index.add_write_listener(listener)
        self.addCleanup(self.index.remove_write_listener, listener)
        self.assertEqual(self.index.delete_event(first["id"], expected_event=self.store.get(first["id"])), 1)
        self.assertEqual(calls, [(None, frozenset({first["id"]}))])
        self.service.run_once()
        self.service.run_once()
        for event in (first, deleted, last):
            self.assertEqual(self.classes(event), [])
        self.assertEqual([(item["event_id"], item["action"]) for item in self.published],
                         [(deleted["id"], "cleared")])
        self.assertEqual(self.pending(), {self.store.scene_incident(event_id=deleted["id"])["id"]})

    def test_mixed_upsert_filters_only_crop_worker_and_keeps_unlink_wakes(self):
        first, second = self.add(), self.add(600)
        self.index_event(first, self.fedex())
        self.service.run_once()
        before = self.service.scored
        calls = []

        def listener(identity, ids):
            calls.append((identity, ids))

        self.index.add_write_listener(listener)
        self.addCleanup(self.index.remove_write_listener, listener)
        [old] = self.observations(first)
        [new] = self.observations(second)
        # Same key under a different source kind cannot replace the linked crop.
        frame = SemanticEvidence(first["id"], "drive", first["created_at"], "full_frame", f"scene:{old}", "a.jpg")
        crop = SemanticEvidence(second["id"], "drive", second["created_at"], "object_crop", f"scene:{new}",
                                "b.jpg", "car", (0, 0, 200, 200), observation_id=new)
        self.index.upsert([frame, crop], np.stack([self.fedex()] * 2), IDENTITY)
        self.service.run_once()
        self.assertEqual(calls, [(IDENTITY, frozenset({first["id"], second["id"]}))])
        self.assertEqual(self.service.scored - before, 1)
        self.assertEqual(self.classes(first), ["delivery_vehicle:fedex"])
        self.assertEqual(self.classes(second), ["delivery_vehicle:fedex"])
        # A crop upsert with no current observation can still remove the prior link.
        unlinked = SemanticEvidence(second["id"], "drive", second["created_at"], "object_crop", f"scene:{new}",
                                    "b.jpg", "car", (0, 0, 200, 200))
        self.index.upsert([unlinked], np.stack([self.fedex()]), IDENTITY)
        self.service.run_once()
        self.assertEqual(self.classes(second), [])
        self.assertEqual([item["action"] for item in self.published], ["assigned", "cleared"])

    def test_disabled_sparse_frame_writes_do_not_publish_a_source_purge(self):
        first, untouched, last = self.add(), self.add(600), self.add(1200)
        self.now = BASE + 1260
        for event in (first, untouched, last):
            self.index_event(event, self.fedex())
        self.service.run_once()
        self.acknowledge()
        self.enabled = False
        self.service.run_once()
        self.assertEqual(self.index.delete_generation_source(IDENTITY, "object_crop"), 3)
        for event in (first, last):
            frame = SemanticEvidence(event["id"], "drive", event["created_at"], "full_frame", "frame", "snap.jpg")
            self.index.upsert([frame], np.stack([self.fedex()]), IDENTITY)
        self.service.run_once()
        self.enabled = True
        self.service.run_once()
        self.service.run_once()
        for event in (first, untouched, last):
            self.assertEqual(self.classes(event), [])
        # Indexing unrelated full frames cannot turn a purge into live clears.
        self.assertEqual(self.published, [])
        self.assertEqual(self.pending(), set())

    def test_disabled_range_does_not_hide_a_queued_live_delete(self):
        first, deleted, last = self.add(), self.add(600), self.add(1200)
        self.now = BASE + 1260
        for event in (first, deleted, last):
            self.index_event(event, self.fedex())
        self.service.run_once()
        self.acknowledge()
        self.index.delete_event(deleted["id"])  # committed and queued while active
        self.enabled = False
        self.service._on_index_write(IDENTITY, [first["id"], last["id"]])
        self.service.run_once()
        self.enabled = True
        self.service.run_once()
        self.service.run_once()
        self.assertEqual([(item["event_id"], item["action"]) for item in self.published],
                         [(deleted["id"], "cleared")])
        self.assertEqual(self.pending(), {self.store.scene_incident(event_id=deleted["id"])["id"]})

    def test_failed_overflow_persistence_recovers_an_ineligible_rewrite(self):
        self.check_failed_overflow(delete=False)

    def test_failed_overflow_persistence_publishes_the_live_deletion(self):
        self.check_failed_overflow(delete=True)

    def check_failed_overflow(self, *, delete):
        first, second = self.add(), self.add(600)
        for event in (first, second):
            self.index_event(event, self.fedex())
        self.service.run_once()
        self.acknowledge()
        self.addCleanup(setattr, service_module, "MAX_WAKE_EVENTS", service_module.MAX_WAKE_EVENTS)
        service_module.MAX_WAKE_EVENTS = 1
        self.service._on_index_write(IDENTITY, [second["id"]])
        defer = self.store.defer_object_classifier_wakes
        attempts = []

        def unavailable(generation, ids):
            attempts.append(1)
            raise sqlite3.OperationalError("locked")

        self.store.defer_object_classifier_wakes = unavailable
        if delete:
            self.index.delete_event(first["id"])
        else:
            self.index_dog(first)
        self.store.defer_object_classifier_wakes = defer
        self.assertEqual(len(attempts), 2)
        self.assertTrue(self.service.last_error)
        for _ in range(4):
            self.service.run_once()
        self.assertEqual(self.classes(first), [])
        self.assertEqual(self.classes(second), ["delivery_vehicle:fedex"])
        self.assertEqual([(item["event_id"], item["action"]) for item in self.published],
                         [(first["id"], "cleared")])
        self.assertEqual(self.pending(), {self.store.scene_incident(event_id=first["id"])["id"]})

    def test_same_timestamp_rewrite_during_scoring_is_seen_by_the_tail(self):
        self.service.run_once()
        event = self.add()
        self.index_event(event, self.fedex())
        score = self.service._score

        def rewrite(stamp):
            self.index_event(event, unit(E[1] + 0.3 * E[7]))
            with sqlite3.connect(self.store.db_path) as conn:
                conn.execute("update semantic_embeddings set created_at=? where event_id=?", (stamp, event["id"]))

        def overlapping(generation, crops, prepared):
            self.service._score = score
            with ThreadPoolExecutor(max_workers=1) as pool:
                writing = pool.submit(rewrite, crops[0]["created_at"])
                rows = score(generation, crops, prepared)
                writing.result(timeout=5)
            return rows

        self.service._score = overlapping
        self.service.run_once()
        self.assertEqual(self.classes(event), ["delivery_vehicle:ups"])
        self.service.run_once()  # delayed wake for that rewrite must not republish
        self.assertEqual([item["class"] for item in self.published], ["fedex", "ups"])

    def test_split_inference_never_publishes_an_intermediate_class(self):
        self.small_batches()
        self.service.run_once()
        first, second = self.add(), self.add(1)
        self.acknowledge()
        self.index_event(first, self.fedex())
        self.index_event(second, unit(E[1] + 0.3 * E[7]))
        self.service.run_once()
        # Two conflicting observations of one object resolve to no name.
        self.assertEqual(self.classes(first), [])
        self.assertEqual(self.pending(), set())
        self.assertEqual(self.published, [])
        self.index.delete_event(second["id"])
        self.service.run_once()
        self.assertEqual([item["class"] for item in self.published], ["fedex"])

    def test_interrupted_wake_retries_before_applying_any_partial_result(self):
        self.small_batches()
        self.service.run_once()
        events = [self.add(), self.add(600)]
        for event in events:
            self.index_event(event, self.fedex())
        score = self.service._score

        def interrupted(generation, crops, prepared):
            self.service._score = score
            self.service._stop.set()
            return score(generation, crops, prepared)

        self.service._score = interrupted
        self.service.run_once()
        self.assertEqual(self.published, [])
        self.assertIsNone(self.store.object_classifier_cursor(SIGLIP2_GENERATION))
        self.service._stop.clear()
        self.service.run_once()
        self.assertCountEqual([item["event_id"] for item in self.published], [event["id"] for event in events])

    def test_old_incident_changes_silently(self):
        self.service.run_once()
        event = self.add()
        self.acknowledge()
        self.now = BASE + 86400
        self.index_event(event, self.fedex())
        self.service.run_once()
        self.assertEqual(self.classes(event), ["delivery_vehicle:fedex"])
        self.assertEqual(self.published, [])
        self.assertEqual(self.pending(), set())

    def test_in_place_rewrite_is_rescored_and_deleted_vectors_drop_the_result(self):
        self.service.run_once()
        event = self.add()
        self.index_event(event, self.fedex())
        self.service.run_once()
        self.published.clear()
        # Smart Search rewrites the same row (same id) with a new vector.
        self.index_event(event, unit(E[1] + 0.3 * E[7]))
        self.service.run_once()
        self.assertEqual(self.classes(event), ["delivery_vehicle:ups"])
        self.assertEqual([(p["action"], p["class"]) for p in self.published], [("assigned", "ups")])
        self.published.clear()
        self.index.delete_event(event["id"])
        self.service.run_once()
        self.assertEqual(self.classes(event), [])
        self.assertEqual([(p["action"], p["class"]) for p in self.published], [("cleared", "ups")])

    def test_ordinary_small_and_infrared_crops_are_not_named(self):
        self.service.run_once()
        plain, small, night = self.add(), self.add(3600), self.add(7200)
        self.frames["night.jpg"] = np.full((480, 640, 3), 90, np.uint8)
        self.frames["day.jpg"] = np.dstack([np.full((480, 640), value, np.uint8) for value in (40, 120, 200)])
        self.index_event(plain, unit(E[7] + 0.1 * E[0]), image="day.jpg")
        self.index_event(small, self.fedex(), side=40, image="day.jpg")
        self.index_event(night, self.fedex(), image="night.jpg")
        self.service.run_once()
        self.assertEqual(self.classes(plain), [])
        self.assertEqual(self.classes(small), [])
        self.assertEqual(self.classes(night), [])
        results = self.store.object_crop_results(self.observations(night))
        self.assertEqual({row["class_key"] for row in results.values()}, {OTHER})

    def test_unnamed_crops_store_a_hint_and_ineligible_ones_do_not(self):
        self.service.run_once()
        near, small = self.add(), self.add(3600)
        self.frames["day.jpg"] = np.dstack([np.full((480, 640), value, np.uint8) for value in (40, 120, 200)])
        leaning = unit(E[0] + 0.985 * E[7])  # FedEx by a margin of ~0.01, below the bar
        self.index_event(near, leaning, image="day.jpg")
        self.index_event(small, leaning, side=40, image="day.jpg")
        self.service.run_once()
        self.assertEqual(self.classes(near), [])
        [row] = self.store.object_crop_results(self.observations(near)).values()
        self.assertEqual(row["hint_class"], "fedex")
        self.assertGreater(row["hint_score"], 0)
        [row] = self.store.object_crop_results(self.observations(small)).values()
        self.assertEqual((row["hint_class"], row["hint_score"]), (OTHER, 0.0))
        self.assertEqual(self.store.object_class_review("delivery_vehicle", 10, 0)["total"], 1)

    def test_kill_switch_and_missing_smart_search_do_nothing(self):
        event = self.add()
        self.index_event(event, self.fedex())
        self.enabled = False
        self.service.run_once()
        self.assertEqual(self.service.state, "disabled")
        self.assertEqual(self.classes(event), [])
        self.enabled = True
        self.search.identity = None
        self.service.run_once()
        self.assertEqual(self.service.state, "waiting_for_smart_search")
        self.assertEqual(self.classes(event), [])

    def test_restart_rewinds_the_cursor(self):
        self.service.run_once()
        event = self.add()
        self.index_event(event, self.fedex())
        # A crop indexed while the job was down, behind the stored cursor.
        with sqlite3.connect(self.store.db_path) as conn:
            last = conn.execute("select max(id) from semantic_embeddings").fetchone()[0]
        self.store.set_object_classifier_cursor(SIGLIP2_GENERATION, last + 5)
        restarted = self.make_service()
        restarted.run_once()
        self.assertEqual(self.classes(event), ["delivery_vehicle:fedex"])

    def test_classifier_edit_rescores_and_a_new_class_waits_for_tags(self):
        self.service.run_once()
        event = self.add()
        dhl = unit(E[4] + 0.3 * E[7])
        self.index_event(event, dhl)
        self.service.run_once()
        self.assertEqual(self.classes(event), [])
        self.assertTrue(self.store.add_object_classifier_class(
            "delivery_vehicle", {"key": "dhl", "label": "DHL", "prompts": ["a DHL van"]}))
        self.service.request_refresh(delay=0.0)
        self.service.run_once()
        self.assertEqual(self.classes(event), [])  # prompted, unmeasured: needs tags
        # Archiving FedEx after a FedEx result: rescored away.
        other = self.add(3600)
        self.index_event(other, self.fedex())
        self.service.run_once()
        self.assertEqual(self.classes(other), ["delivery_vehicle:fedex"])
        self.store.update_object_classifier_class("delivery_vehicle", "fedex", {}, archive=True)
        self.service.request_refresh(delay=0.0)
        self.service.run_once()
        self.assertEqual(self.classes(other), [])
        self.assertEqual({row["class_key"] for row in self.store.object_crop_results(self.observations(other)).values()},
                         {OTHER})

    def test_tags_from_two_visits_teach_a_new_class(self):
        self.store.add_object_classifier_class("delivery_vehicle", {"key": "dhl", "label": "DHL", "prompts": ["a DHL van"]})
        self.service.run_once()
        dhl = unit(E[4] + 0.3 * E[7])
        tagged = []
        for visit in range(2):
            event = self.add(visit * 7200)
            self.index_event(event, dhl)
            incident = self.store.scene_incident(event_id=event["id"])
            object_id = incident["scene_objects"][0]["id"]
            crops = self.store.object_crops_for_tagging(object_id, ["car"], SIGLIP2_GENERATION)
            self.assertEqual(self.store.tag_scene_object_class(
                incident["id"], incident["revision"], object_id, "delivery_vehicle", "dhl", crops,
                SIGLIP2_GENERATION)[0], "ok")
            tagged.append(event)
        background = []
        for n in range(6):
            event = self.add(20000 + n * 3600)
            self.index_event(event, unit(E[7] + 0.05 * E[5 + n % 2]))
            background.append(event)
        self.service.request_refresh(delay=0.0)
        self.service.run_once()
        fresh = self.add(40000)
        self.index_event(fresh, dhl)
        self.service.run_once()
        self.assertEqual(self.classes(fresh), ["delivery_vehicle:dhl"])
        self.assertTrue(all(self.classes(event) == [] for event in background))
        # The probe is stored per set of tags; another refresh reuses it.
        encoded = self.search.encoded
        self.service.request_refresh(delay=0.0)
        self.service.run_once()
        self.assertEqual(self.search.encoded, encoded)

    def test_listener_failure_does_not_fail_indexing(self):
        def broken(identity, event_ids):
            raise RuntimeError("boom")

        self.index.add_write_listener(broken)
        self.addCleanup(self.index.remove_write_listener, broken)
        event = self.add()
        with self.assertLogs("uvicorn.error", level="ERROR"):
            self.index_event(event, self.fedex())
        self.assertEqual(len(self.store.object_classifier_crops(SIGLIP2_GENERATION, ["car"], event_ids=[event["id"]])), 1)

    def test_rescore_publishes_live_changes_and_scores_new_crops_between_batches(self):
        self.service.run_once()
        events = [self.add(n) for n in range(3)]
        for event in events:
            self.index_event(event, self.fedex())
        self.service.run_once()
        self.published.clear()
        self.store.update_object_classifier_class("delivery_vehicle", "fedex", {}, archive=True)
        self.service.request_refresh(delay=0.0)
        original = service_module.BATCH_ROWS
        service_module.BATCH_ROWS = 1
        self.addCleanup(setattr, service_module, "BATCH_ROWS", original)
        state = {"rescoring": False, "live_during_rescore": 0}
        rescore, live = self.service._rescore_pending, self.service._live_work

        def watch_rescore(generation):
            state["rescoring"] = True
            try:
                return rescore(generation)
            finally:
                state["rescoring"] = False

        def watch_live(generation):
            if state["rescoring"]:
                state["live_during_rescore"] += 1
            return live(generation)

        self.service._rescore_pending, self.service._live_work = watch_rescore, watch_live
        arrived = self.add(30)
        self.index_event(arrived, unit(E[2] + 0.3 * E[7]))
        self.service.run_once()
        self.assertGreater(state["live_during_rescore"], 0)
        self.assertEqual(self.classes(arrived), ["delivery_vehicle:usps"])
        actions = [(p["action"], p["class"]) for p in self.published]
        self.assertEqual(actions, [("assigned", "usps")])
        # Archiving hid FedEx on read at once, so the re-walk's own results
        # change no object's class and publish nothing.

    def test_failed_prompt_encoding_is_retried(self):
        event = self.add()
        self.index_event(event, self.fedex())
        encode = self.search.encode_text_vectors

        def reloading(texts):
            raise RuntimeError("semantic search is unavailable")

        self.search.encode_text_vectors = reloading
        with self.assertRaises(RuntimeError):
            self.service.run_once()
        self.assertIsNotNone(self.service._refresh_at)  # another try is due
        self.search.encode_text_vectors = encode
        self.service.request_refresh(delay=0.0)
        self.service.run_once()
        self.assertEqual(self.classes(event), ["delivery_vehicle:fedex"])

    def test_thread_classifies_after_a_write_and_stops(self):
        service = ObjectClassificationService(
            events=self.store, semantic_index=self.index, semantic_search=lambda: self.search,
            enabled=lambda: True, storage_dir=self.root, read_frame=lambda path: None, clock=lambda: self.now)
        service.start()
        self.addCleanup(service.stop)
        event = self.add()
        self.index_event(event, self.fedex())
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not self.classes(event):
            time.sleep(0.05)
        self.assertEqual(self.classes(event), ["delivery_vehicle:fedex"])
        service.stop()
        self.assertIsNone(service._thread)
        self.assertEqual(service.state, "stopped")
        self.assertNotIn(service._on_index_write, self.index._write_listeners)

    def test_stop_mid_rescore_resumes_where_it_stopped(self):
        self.service.run_once()
        events = [self.add(n * 3600) for n in range(3)]
        for event in events:
            self.index_event(event, self.fedex())
        self.service.run_once()
        self.store.update_object_classifier_class("delivery_vehicle", "fedex", {}, archive=True)
        self.service.request_refresh(delay=0.0)
        original = service_module.BATCH_ROWS
        service_module.BATCH_ROWS = 1
        self.addCleanup(setattr, service_module, "BATCH_ROWS", original)
        calls = []
        write = self.store.write_object_crop_results

        def stop_after_first(*args, **kwargs):
            calls.append(1)
            self.service._stop.set()
            return write(*args, **kwargs)

        self.store.write_object_crop_results = stop_after_first
        self.service.run_once()
        self.store.write_object_crop_results = write
        self.assertEqual(len(calls), 1)
        # Archived classes are hidden on read at once; the stored results
        # show how far the rescore got.
        stored = lambda: sorted(  # noqa: E731
            row["class_key"] for event in events
            for row in self.store.object_crop_results(self.observations(event)).values())
        self.assertEqual(stored(), ["", "fedex", "fedex"])
        self.service._stop.clear()
        self.service.run_once()
        self.assertEqual(stored(), ["", "", ""])


    def test_training_status_counts_down_and_reports_rescore_progress(self):
        status = self.service.training_status(1)
        self.assertEqual(status, {"training_in": 0.0, "scoring": None})  # not prepared yet
        events = [self.add(n * 3600) for n in range(3)]
        for event in events:
            self.index_event(event, self.fedex())
        self.service.run_once()
        self.assertEqual(self.service.training_status(1), {"training_in": None, "scoring": {"done": True, "fraction": 1.0}})
        self.service.request_refresh()
        self.assertGreater(self.service.training_status(1)["training_in"], 25)
        # A new scoring key restarts the re-walk; stopped after one batch, it is part way.
        self.store.update_object_classifier_class("delivery_vehicle", "fedex", {}, archive=True)
        self.service.request_refresh(delay=0.0)
        original = service_module.BATCH_ROWS
        service_module.BATCH_ROWS = 1
        self.addCleanup(setattr, service_module, "BATCH_ROWS", original)
        write = self.store.write_object_crop_results

        def stop_after_first(*args, **kwargs):
            self.service._stop.set()
            return write(*args, **kwargs)

        self.store.write_object_crop_results = stop_after_first
        self.service.run_once()
        self.store.write_object_crop_results = write
        status = self.service.training_status(1)
        self.assertIsNone(status["training_in"])
        self.assertFalse(status["scoring"]["done"])
        self.assertTrue(0.0 <= status["scoring"]["fraction"] < 1.0, status)
        self.service._stop.clear()
        self.service.run_once()
        self.assertEqual(self.service.training_status(1)["scoring"], {"done": True, "fraction": 1.0})

    def test_a_due_retrain_interrupts_the_rescore_which_resumes_after(self):
        self.service.run_once()
        events = [self.add(n * 3600) for n in range(3)]
        for event in events:
            self.index_event(event, self.fedex())
        self.service.run_once()
        self.store.update_object_classifier_class("delivery_vehicle", "fedex", {}, archive=True)
        self.service.request_refresh(delay=0.0)
        original = service_module.BATCH_ROWS
        service_module.BATCH_ROWS = 1
        self.addCleanup(setattr, service_module, "BATCH_ROWS", original)
        write = self.store.write_object_crop_results
        calls = []

        def retrain_after_first(*args, **kwargs):
            calls.append(1)
            self.service.request_refresh(delay=0.0)  # "Train now" while the walk runs
            return write(*args, **kwargs)

        self.store.write_object_crop_results = retrain_after_first
        self.service.run_once()
        self.store.write_object_crop_results = write
        self.assertEqual(len(calls), 1)  # it gave way after one batch
        self.assertFalse(self.service.training_status(1)["scoring"]["done"])
        self.service.run_once()  # retrains, then finishes the walk
        self.assertIsNone(self.service.training_status(1)["training_in"])
        self.assertEqual(self.service.training_status(1)["scoring"], {"done": True, "fraction": 1.0})

    # Regressions: deleted classifiers, the loop's waits, per-classifier countdowns.

    def delivery_id(self):
        return next(int(row["id"]) for row, _ in self.store.object_classifier_rows() if row["key"] == "delivery_vehicle")

    def test_a_classifier_deleted_before_the_reload_breaks_no_other_write(self):
        other = self.store.create_object_classifier({
            "key": "trucks", "name": "Trucks", "labels": ["car"], "classes": [{"key": "dhl", "label": "DHL"}]})
        self.service.run_once()  # loads both classifiers
        self.assertTrue(self.store.delete_object_classifier("delivery_vehicle"))
        event = self.add()
        self.index_event(event, self.fedex())
        self.service.run_once()  # still scores with the deleted one: its rows are dropped, not fatal
        self.assertNotEqual(self.service.state, "error")
        observation = self.observations(event)[0]
        self.assertEqual(set(self.store.object_crop_results([observation])), {(observation, other)})

    def test_a_crop_scored_while_an_edit_settles_is_named_and_published_at_once(self):
        self.service.run_once()
        self.acknowledge()
        self.assertTrue(self.store.update_object_classifier("delivery_vehicle", {"name": "Deliveries"}))
        self.service.request_refresh(delay=service_module.EDIT_REFRESH_DELAY_SECONDS)  # what the route does
        event = self.add(seconds=50)
        self.index_event(event, self.fedex())
        self.service.run_once()  # still the old definition: the edit has not settled
        self.assertEqual(self.classes(event), ["delivery_vehicle:fedex"])
        self.assertTrue(self.published)

    def small_batches(self):
        original = service_module.BATCH_ROWS
        service_module.BATCH_ROWS = 1
        self.addCleanup(setattr, service_module, "BATCH_ROWS", original)

    def test_an_unreadable_snapshot_skips_the_check_instead_of_failing_the_pass(self):
        import errno
        from survng.app import incident_utils
        service = ObjectClassificationService(
            events=self.store, semantic_index=self.index, semantic_search=lambda: self.search,
            enabled=lambda: True, storage_dir=self.root, clock=lambda: self.now)  # reads real snapshots
        service.request_refresh(delay=0.0)
        original = incident_utils.event_snapshot_path

        def dropped(*args, **kwargs):  # a media volume whose mount went away
            raise OSError(errno.ENOTCONN, "Transport endpoint is not connected")
        incident_utils.event_snapshot_path = dropped
        self.addCleanup(setattr, incident_utils, "event_snapshot_path", original)
        event = self.add()
        self.index_event(event, self.fedex())
        service.run_once()
        self.assertNotEqual(service.state, "error")
        self.assertEqual(self.classes(event), ["delivery_vehicle:fedex"])

    def test_an_overflow_during_a_rescore_catches_up_before_the_next_batch(self):
        self.small_batches()
        for seconds in (0, 10, 20):
            self.index_event(self.add(seconds=seconds), self.fedex())
        self.service.run_once()  # first enable: archive walked, nothing pending
        self.assertTrue(self.store.update_object_classifier("delivery_vehicle", {"name": "Deliveries"}))
        self.service.request_refresh(delay=0.0)
        self.service._overflow.set()  # woken events were dropped meanwhile
        self.service.run_once()
        self.assertFalse(self.service._caught_up)
        self.assertTrue(self.service._wake.is_set(), "the loop must come straight back to catch up")
        delivery = next(item for item in self.service._prepared.values())
        self.assertFalse(self.service._rescore_state(delivery.spec.id).get("done"))
        self.service.run_once()  # catches up, then finishes the rescore
        self.assertTrue(self.service._caught_up)
        self.assertTrue(self.service._rescore_state(delivery.spec.id).get("done"))

    def test_switching_off_stops_a_walk_already_running(self):
        self.small_batches()
        events = [self.add(seconds=seconds) for seconds in (0, 10, 20)]
        for event in events:
            self.index_event(event, self.fedex())
        real = self.service._write

        def write_then_switch_off(*args, **kwargs):
            real(*args, **kwargs)
            self.enabled = False  # the operator turns object classifiers off mid-walk
        self.service._write = write_then_switch_off
        self.service.run_once()
        observations = [oid for event in events for oid in self.observations(event)]
        scored = self.store.object_crop_results(observations)
        self.assertEqual(len(scored), 1, "the walk went on after the switch-off")

    def test_events_drained_while_switched_off_are_caught_up_when_back_on(self):
        self.service.run_once()
        self.assertTrue(self.service._caught_up)
        self.enabled = False
        self.index_event(self.add(), self.fedex())
        self.service.run_once()
        self.assertFalse(self.service._caught_up)  # back on: rewind and prune

    def test_a_reconcile_failure_keeps_its_woken_events(self):
        self.service.run_once()
        event = self.add()
        self.index_event(event, self.fedex())
        self.service._reconcile_events = lambda *args: (_ for _ in ()).throw(RuntimeError("database is locked"))
        with self.assertRaises(RuntimeError):
            self.service.run_once()
        self.assertIn(event["id"], self.service._drain_woken())

    def test_removing_a_whole_crop_source_rewinds_and_prunes(self):
        self.service.run_once()
        self.index_event(self.add(), self.fedex())
        self.service._drain_woken()
        self.service._overflow.clear()
        self.assertGreater(self.index.delete_generation_source(IDENTITY, "object_crop"), 0)
        self.assertTrue(self.service._overflow.is_set())

    def test_startup_prune_preserves_live_scoring_and_resumes_without_another_write(self):
        old = self.add()
        self.index_event(old, self.fedex())
        self.service.run_once()
        with sqlite3.connect(self.store.db_path) as conn:
            conn.execute("delete from semantic_embeddings")
        worker = self.make_service()
        ready = False
        worker._initial_prune_ready = lambda: ready
        worker.run_once()
        self.assertTrue(self.classes(old))
        live = self.add(seconds=1800)
        self.index_event(live, self.fedex())
        worker._wake.clear()
        worker.run_once()
        self.assertTrue(self.classes(live))
        self.assertTrue(self.classes(old))
        self.assertFalse(worker._wake.is_set())
        ready = True
        worker.run_once()
        self.assertFalse(self.classes(old))
        self.assertTrue(self.classes(live))
        self.assertFalse(worker._prune_requested)
        self.assertIsNone(worker._prune_cursor)

    def test_prune_yields_after_a_healthy_page_then_visits_each_orphan_while_scoring_live(self):
        events = [self.add(seconds=n * 3600) for n in range(3)]
        for event in events:
            self.index_event(event, self.fedex())
        self.service.run_once()
        # Two vectors were removed while the worker was offline. The first
        # result still has its vector. A limit on *orphans* walks past it.
        with sqlite3.connect(self.store.db_path) as conn:
            conn.execute("delete from semantic_embeddings where event_id!=?", (events[0]["id"],))
        worker = self.make_service()
        self.small_batches()
        worker.run_once()
        self.assertTrue(self.classes(events[1]))
        self.assertTrue(self.classes(events[2]))
        live = self.add(seconds=1800)
        self.index_event(live, self.fedex())
        worker._wake.clear()
        worker.run_once()
        self.assertFalse(self.classes(events[1]))
        self.assertTrue(self.classes(events[2]))
        self.assertTrue(self.classes(live))
        self.assertTrue(worker._wake.is_set())
        worker._wake.clear()
        worker.run_once()
        self.assertFalse(self.classes(events[2]))
        self.assertFalse(worker._wake.is_set(), "the sweep chased a newly inserted result")
        self.assertTrue(self.classes(events[0]))
        self.assertTrue(self.classes(live))
        self.assertFalse(any(change["action"] == "cleared" for change in self.published))

    def test_unrelated_wakes_after_drain_do_not_starve_silent_pruning(self):
        orphan, active = self.add(), self.add(600)
        self.now = BASE + 660
        for event in (orphan, active):
            self.index_event(event, self.fedex())
        self.service.run_once()
        self.acknowledge()
        self.service.stop()
        self.index.delete_event(orphan["id"])  # missed while stopped, so prune silently
        worker = self.make_service()
        live_work = worker._live_work

        def sustained_writes(generation):
            live_work(generation)
            # A different event wakes the worker after every drain.
            self.index_event(active, self.fedex())

        worker._live_work = sustained_writes
        for _ in range(3):
            worker.run_once()
        self.assertTrue(worker._has_woken())
        self.assertEqual(self.classes(orphan), [])
        self.assertEqual(self.classes(active), ["delivery_vehicle:fedex"])
        self.assertEqual(self.published, [])
        self.assertEqual(self.pending(), set())

    def test_prune_publishes_live_deletion_queued_before_next_page(self):
        self.check_live_delete_during_sweep(during_read=False)

    def test_prune_publishes_live_deletion_queued_during_next_page_read(self):
        self.check_live_delete_during_sweep(during_read=True)

    def check_live_delete_during_sweep(self, *, during_read):
        first, second = self.add(), self.add(seconds=600)
        self.now = BASE + 660
        for event in (first, second):
            self.index_event(event, self.fedex())
        self.service.run_once()
        self.small_batches()
        worker = self.make_service()
        worker.run_once()
        self.assertTrue(worker._caught_up)
        self.assertTrue(self.classes(second))
        self.published.clear()
        self.acknowledge()
        if during_read:
            read_page = self.store.orphaned_object_crop_page

            def delete_then_read(*args, **kwargs):
                self.store.orphaned_object_crop_page = read_page
                self.index.delete_event(second["id"])
                return read_page(*args, **kwargs)

            self.store.orphaned_object_crop_page = delete_then_read
        else:
            self.index.delete_event(second["id"])
        worker.run_once()
        self.assertTrue(self.classes(first))
        self.assertFalse(self.classes(second))
        self.assertEqual([(p["event_id"], p["action"]) for p in self.published], [(second["id"], "cleared")])
        self.assertEqual(self.pending(), {self.store.scene_incident(event_id=second["id"])["id"]})
        worker.run_once()
        self.assertEqual(len(self.published), 1)

    def test_prune_defers_a_committed_event_deletion_waiting_to_notify(self):
        self.check_unannounced_crop_delete(batch=False)

    def test_prune_defers_committed_observation_retirement_waiting_to_notify(self):
        self.check_unannounced_crop_delete(batch=True)

    def check_unannounced_crop_delete(self, *, batch):
        first, second = self.add(), self.add(seconds=600)
        self.now = BASE + 660
        for event in (first, second):
            self.index_event(event, self.fedex())
        self.service.run_once()
        self.small_batches()
        worker = self.make_service()
        worker.run_once()
        self.published.clear()
        # Independent live work must make progress even while the other
        # event's writer is paused after commit and before listener delivery.
        self.index_event(first, unit(E[1] + 0.3 * E[7]))
        with ThreadPoolExecutor(max_workers=2) as pool:
            with self.index._cache_lock:
                if batch:
                    with sqlite3.connect(self.store.db_path) as conn:
                        conn.row_factory = sqlite3.Row
                        current = dict(conn.execute("select * from events where id=?", (second["id"],)).fetchone())
                    deleted = pool.submit(self.index.reconcile_observation_keys, current, IDENTITY, set())
                else:
                    deleted = pool.submit(self.index.delete_event, second["id"])
                deadline = time.monotonic() + 5
                while self.index.has_event_evidence(second["id"]):
                    self.assertLess(time.monotonic(), deadline, "semantic delete did not commit")
                    time.sleep(0.005)
                self.assertFalse(deleted.done())
                pool.submit(worker.run_once).result(timeout=5)
                self.assertEqual(self.classes(first), ["delivery_vehicle:ups"])
                self.assertEqual(self.classes(second), ["delivery_vehicle:fedex"])
            self.assertEqual(deleted.result(timeout=5), 1)
        self.assertFalse(self.index.crop_delete_pending())
        worker.run_once()
        self.assertFalse(self.classes(second))
        self.assertEqual([(p["event_id"], p["action"]) for p in self.published],
                         [(first["id"], "assigned"), (second["id"], "cleared")])

    def test_prune_retries_the_same_page_after_stop_and_failed_removal(self):
        events = [self.add(seconds=n * 3600) for n in range(2)]
        for event in events:
            self.index_event(event, self.fedex())
        self.service.run_once()
        self.index.delete_generation_source(IDENTITY, "object_crop")
        worker = self.make_service()
        self.small_batches()
        worker.run_once()
        self.assertFalse(self.classes(events[0]))
        self.assertTrue(self.classes(events[1]))
        page = self.store.orphaned_object_crop_page
        write = self.store.write_object_crop_results

        def stop_after_read(*args, **kwargs):
            result = page(*args, **kwargs)
            worker._stop.set()
            return result

        def fail(*args, **kwargs):
            raise sqlite3.OperationalError("locked")

        self.store.orphaned_object_crop_page = stop_after_read
        worker.run_once()
        self.assertTrue(self.classes(events[1]))
        worker._stop.clear()
        self.store.orphaned_object_crop_page = page
        self.store.write_object_crop_results = fail
        with self.assertRaises(sqlite3.OperationalError):
            worker.run_once()
        self.assertTrue(self.classes(events[1]))
        self.store.write_object_crop_results = write
        worker.run_once()
        self.assertFalse(self.classes(events[1]))

    def test_rewind_updates_preprocessing_before_a_later_orphan_page(self):
        first, second = self.add(), self.add(seconds=3600)
        for event in (first, second):
            self.index_event(event, self.fedex())
        self.service.run_once()
        # Same crop, model, timestamp and answer, but a stale preprocessing
        # fingerprint. Catch-up reaches this vector before the orphan sweep.
        with sqlite3.connect(self.store.db_path) as conn:
            conn.execute("update object_crop_classes set preprocessing_fingerprint='old' where observation_id=?",
                         (self.observations(second)[0],))
        worker = self.make_service()
        self.small_batches()
        worker.run_once()
        worker.run_once()
        self.assertTrue(self.classes(second))
        self.assertEqual(self.store.orphaned_object_crop_results(), [])

    def test_prune_revisits_a_purge_behind_its_cursor_and_keeps_a_restored_vector(self):
        events = [self.add(seconds=n * 3600) for n in range(3)]
        for event in events:
            self.index_event(event, self.fedex())
        self.service.run_once()
        worker = self.make_service()
        self.small_batches()
        worker.run_once()  # live first page
        self.index.delete_generation_source(IDENTITY, "object_crop")
        worker.run_once()  # removes the second, receives a source-wide notification
        self.assertTrue(self.classes(events[0]))
        self.assertFalse(self.classes(events[1]))
        write = self.store.write_object_crop_results

        def restore_then_write(*args, **kwargs):
            self.store.write_object_crop_results = write
            self.index_event(events[2], self.fedex())
            changed = write(*args, **kwargs)
            self.assertTrue(self.classes(events[2]), "stale discovery erased a newly backed score")
            return changed

        self.store.write_object_crop_results = restore_then_write
        worker._wake.clear()
        worker.run_once()
        self.assertIs(self.store.write_object_crop_results, write)
        self.assertTrue(worker._wake.is_set())
        worker.run_once()  # follow-up starts at the beginning
        self.assertFalse(self.classes(events[0]))
        self.assertTrue(self.classes(events[2]))

    def test_crops_indexed_during_the_first_walk_still_publish(self):
        archived = self.add(seconds=-7200)
        self.index_event(archived, self.fedex())
        live = self.add(seconds=0)
        self.index_event(live, self.fedex())
        with sqlite3.connect(self.store.db_path) as conn:
            archived_id = conn.execute("select max(id) from semantic_embeddings where event_id=?", (archived["id"],)).fetchone()[0]
        # The walk began when only the archived crop was indexed.
        self.store.semantic_embedding_id_range = lambda generation: (1, archived_id)
        self.service.run_once()
        self.assertEqual(self.classes(live), ["delivery_vehicle:fedex"])
        self.assertEqual({item["event_id"] for item in self.published}, {live["id"]})

    def run_counting(self, service, seconds=0.5, writes=1):
        calls = []
        real = service.run_once

        def counted():
            calls.append(time.monotonic())
            return real()
        service.run_once = counted
        service.start()
        self.addCleanup(service.stop)
        for count in range(writes):  # woken events the pass never drains, each setting _wake
            event = self.add(seconds=count)
            self.index_event(event, self.fedex())
            time.sleep(seconds / writes)
        service.stop()
        return calls

    def test_loop_waits_while_scoring_cannot_run(self):
        self.search.identity = None  # Smart Search not loaded: woken events and a due refresh stay
        service = ObjectClassificationService(
            events=self.store, semantic_index=self.index, semantic_search=lambda: self.search,
            enabled=lambda: True, storage_dir=self.root, read_frame=lambda path: None)
        calls = self.run_counting(service)
        self.assertEqual(service.state, "stopped")
        self.assertLessEqual(len(calls), 3, "the loop spun while Smart Search was not loaded")

    def test_loop_pauses_after_a_failed_pass_despite_woken_events(self):
        service = ObjectClassificationService(
            events=self.store, semantic_index=self.index, semantic_search=lambda: self.search,
            enabled=lambda: True, storage_dir=self.root, read_frame=lambda path: None)
        service._tail_walk = lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("bad blob"))
        calls = self.run_counting(service, writes=10)  # indexing goes on while every pass fails
        self.assertLessEqual(len(calls), 2, "a persistent failure re-ran at once")
        self.assertIn("bad blob", service.last_error)

    def test_only_the_tagged_classifiers_page_counts_down(self):
        self.service.run_once()  # the first load takes the refresh due for every classifier
        self.assertIsNone(self.service.training_status(self.delivery_id())["training_in"])
        self.service.request_refresh(classifier_id=self.delivery_id())
        self.assertGreater(self.service.training_status(self.delivery_id())["training_in"], 100)
        self.assertIsNone(self.service.training_status(self.delivery_id() + 1)["training_in"])
        self.service.request_refresh(delay=service_module.EDIT_REFRESH_DELAY_SECONDS)  # an edit: every page
        self.assertLessEqual(self.service.training_status(self.delivery_id() + 1)["training_in"], 5.0)
        # Tags that follow an edit do not postpone it.
        self.service.request_refresh(classifier_id=self.delivery_id())
        self.assertLessEqual(self.service.training_status(self.delivery_id())["training_in"], 5.0)


if __name__ == "__main__":
    unittest.main()
