"""Behavioral contract for complete, durable scene histories."""
import json
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime, timezone
from pathlib import Path

from survng.app.events import EventStore
from survng.app.event_store.scenes import SceneConflict


def person(x=10, **extra):
    return {"label":"person", "confidence":.751, "temporal_observations":5,
            "box":{"x1":x,"y1":10,"x2":x+10,"y2":40}, **extra}


class SceneIncidentTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.store=EventStore(self.root)

    def add(self,seconds=0,camera="upper-garage",objects=None,**kwargs):
        return self.store.add_event(camera,"motion",created_at=datetime.fromtimestamp(1780000000+seconds,timezone.utc).isoformat(),
                                    objects_json=json.dumps(objects if objects is not None else [person()]),**kwargs)

    def test_notification_cache_preserves_roster_and_refreshes_changed_revisions(self):
        event = self.add(objects=[person(), person(50)])
        with patch.object(self.store, "_scene_payload", wraps=self.store._scene_payload) as build:
            first = self.store.list_scene_incident_notifications()[0]
            first["scene_objects"].clear()
            second = self.store.list_scene_incident_notifications()[0]
            self.assertEqual(len(second["scene_objects"]), 2)
            self.assertEqual(build.call_count, 1)
            self.store.update_objects(event["id"], json.dumps([person(70, label="car")]))
            third = self.store.list_scene_incident_notifications()[0]
            self.assertGreater(third["revision"], second["revision"])
            self.assertIn("car", third["labels"])
            self.assertEqual(build.call_count, 2)

    def test_rolled_back_notification_cannot_poison_a_later_revision(self):
        self.add()
        before = self.store.list_scene_incident_notifications()[0]
        with self.assertRaises(RuntimeError):
            with self.store._lock, self.store._connect() as conn:
                conn.execute("begin immediate")
                conn.execute("update scene_incidents set state='complete' where id=?", (before["id"],))
                self.store._scene_changed(conn, before["id"], notify=False)
                uncommitted = self.store._scene_notification_payload(conn, before["id"])
                self.assertEqual(uncommitted["state"], "complete")
                raise RuntimeError("rollback")
        with self.store._lock, self.store._connect() as conn:
            conn.execute("begin immediate")
            self.store._scene_changed(conn, before["id"], notify=False)
        after = self.store.list_scene_incident_notifications()[0]
        self.assertEqual(after["revision"], uncommitted["revision"])
        self.assertEqual(after["state"], before["state"])

    def test_notification_cache_tracks_media_without_a_scene_revision_change(self):
        event = self.add()
        before = self.store.list_scene_incident_notifications()[0]
        with self.store._lock, self.store._connect() as conn:
            conn.execute("update events set scene_media_revision=scene_media_revision+1 where id=?", (event["id"],))
        after = self.store.list_scene_incident_notifications()[0]
        self.assertEqual(before["revision"], after["revision"])
        self.assertEqual(after["events"][0]["scene_media_revision"], before["events"][0]["scene_media_revision"] + 1)

    def test_large_notification_keeps_its_roster_without_overfilling_cache(self):
        self.add(objects=[person(), person(50)])
        with patch("survng.app.event_store.scenes.SCENE_NOTIFICATION_CACHE_MAX_BYTES", 1):
            payload = self.store.list_scene_incident_notifications()[0]
        self.assertEqual(len(payload["scene_objects"]), 2)
        self.assertEqual(self.store._scene_notification_cache_bytes, 0)
        self.assertFalse(self.store._scene_notification_cache)

    def test_notification_snapshot_avoids_discarded_gallery_reads(self):
        event = self.add(objects=[person(), person(50)])
        detail = self.store.scene_incident(event_id=event["id"])
        self.assertIn("evidence_images", detail)
        with patch.object(self.store, "_scene_gallery_payload", wraps=self.store._scene_gallery_payload) as gallery:
            payload, = self.store.list_scene_incident_notifications()
            gallery.assert_not_called()
        detail.pop("evidence_images")
        detail.pop("priority_candidates")
        self.assertEqual(payload, detail)

    def test_notification_snapshot_reads_signature_and_roster_together(self):
        event = self.add()
        before = self.store.scene_incident(event_id=event["id"])["events"][0]["scene_media_revision"]
        original = self.store._scene_payload

        def advance_media(*args, **kwargs):
            # Commit a media change after signature lookup but before the
            # roster is materialized. Both reads must share a snapshot.
            with self.store._connect() as writer:
                writer.execute("update events set scene_media_revision=scene_media_revision+1 where id=?",
                               (event["id"],))
            return original(*args, **kwargs)

        with patch.object(self.store, "_scene_payload", side_effect=advance_media):
            old, = self.store.list_scene_incident_notifications()
        self.assertEqual(old["events"][0]["scene_media_revision"], before)
        new, = self.store.list_scene_incident_notifications()
        self.assertEqual(new["events"][0]["scene_media_revision"], before + 1)

    def test_notification_snapshot_bounds_each_read_without_losing_order(self):
        events = [self.add(seconds=i, camera=f"camera-{i}") for i in range(18)]
        connect = self.store._connect
        reads = []

        def tracked():
            conn = connect()
            statements = []
            reads.append(statements)
            conn.set_trace_callback(lambda sql: statements.append(sql.lower()))
            return conn

        with patch.object(self.store, "_connect", side_effect=tracked):
            payloads = self.store.list_scene_incident_notifications(limit=17)
        self.assertEqual([p["event_ids"] for p in payloads], [[e["id"]] for e in events[:0:-1]])
        signatures = [sum("sum(e.evidence_revision)" in sql for sql in statements) for statements in reads]
        self.assertEqual(sum(signatures), len(payloads))
        self.assertLessEqual(max(signatures), 8)

    def test_notification_snapshot_coalesces_merge_between_batches(self):
        self._verify_notification_merge(retain_newest=True)

    def test_notification_reconnect_releases_each_cold_roster_and_batches_cache_hits(self):
        for number in range(8):
            self.add(camera=f"entry-{number}", objects=[person(), person(60)])
        build = self.store._scene_payload
        readers = []

        def remember(reader, *args, **kwargs):
            readers.append(reader)
            return build(reader, *args, **kwargs)

        with patch.object(self.store, "_scene_payload", side_effect=remember):
            first = self.store.list_scene_incident_notifications()
            with patch.object(self.store, "_connect", wraps=self.store._connect) as connect:
                second = self.store.list_scene_incident_notifications()
        self.assertEqual(len(first), 8)
        self.assertEqual(second, first)
        self.assertEqual(len(readers), len(first))
        self.assertEqual(len(set(readers)), len(first))
        self.assertLess(connect.call_count, len(first))
        second[0]["scene_objects"][0]["observations"].clear()
        self.assertEqual(self.store.list_scene_incident_notifications(), first)

    def test_notification_snapshot_coalesces_already_emitted_merge_source(self):
        self._verify_notification_merge(retain_newest=False)

    def _verify_notification_merge(self, *, retain_newest):
        first = self.add()
        second = self.add(seconds=30, camera="gate")
        older = self.store.scene_incident(event_id=first["id"])
        newer = self.store.scene_incident(event_id=second["id"])
        target, source = (newer, older) if retain_newest else (older, newer)
        original = self.store._scene_payload
        merged = []

        def merge_after_first_read(*args, **kwargs):
            payload = original(*args, **kwargs)
            if not merged:
                merged.append(True)
                self.store.correct_scene_incident(target["id"], target["revision"], {
                    "operation": "merge", "incident_ids": [source["id"]],
                    "expected_revisions": {source["id"]: source["revision"]},
                })
            return payload

        with patch("survng.app.event_store.scenes._NOTIFICATION_READ_BATCH", 1), \
                patch.object(self.store, "_scene_payload", side_effect=merge_after_first_read):
            result = self.store.list_scene_incident_notifications()
        self.assertEqual([item["id"] for item in result], [target["id"]])
        self.assertEqual(set(result[0]["event_ids"]), {first["id"], second["id"]})

    def test_80913_two_people_in_roster_and_alert_separate(self):
        event=self.add(objects=[person(confidence=.941,incident_eligible=True),person(50,incident_eligible=False,incident_ineligible_reasons=["outside_incident_zone"])])
        incident=self.store.scene_incident(event_id=event["id"])
        self.assertEqual(incident["summary"],"Person observed")
        self.assertEqual(len(incident["scene_objects"]),2)
        self.assertEqual(incident["labels"],["person"])
        self.assertFalse(incident["alert_decisions"][0]["objects"][1]["eligible"])
        self.assertEqual(self.store.scene_pending_notifications()[0]["payload"]["scene_objects"],incident["scene_objects"])

    def _store_event_picture(self, event_id, path, content=b"frame"):
        """Give an event the row written before refinement kept its subject's picture:
        the later frame, and none of the detections drawn on the earlier one."""
        path.write_bytes(content)
        with self.store._connect() as conn:
            objects = json.loads(conn.execute("select objects_json from events where id=?", (event_id,)).fetchone()[0])
            objects = [item for item in objects if not item.get("label") or item.get("snapshot_visible") is False]
            conn.execute("update events set snapshot_path=?,objects_json=? where id=?",
                         (f"snapshots/{path.name}", json.dumps(objects), event_id))

    def test_refinement_that_shows_nothing_keeps_the_picture_of_the_subject(self):
        snapshots = self.root / "snapshots"
        snapshots.mkdir()
        first = snapshots / "first.webp"
        first.write_bytes(b"shows the car")
        for name, replacement in (
            ("empty", []),
            ("faint", [person(confidence=.31, confidence_threshold=.5, confidence_eligible=False)]),
        ):
            with self.subTest(name):
                event = self.add(12 * len(name), camera=name, snapshot_path=str(first), objects=[person(label="car")])
                later = snapshots / f"{name}.webp"
                later.write_bytes(b"later frame")
                refined = self.store.refine_event_evidence(
                    event["id"], snapshot_path=str(later), recording_path="", objects_json=json.dumps(replacement))
                self.assertTrue(refined["cover_kept"])
                self.assertEqual(self.store.get(event["id"])["snapshot_path"], "snapshots/first.webp")
                self.assertFalse(later.exists())
                stored = json.loads(self.store.get(event["id"])["objects_json"])
                # Nothing from the frame that was not kept is placed on the picture
                # that was, and that picture keeps the detection drawn on it.
                self.assertEqual(
                    [(item["label"], item.get("snapshot_visible", True)) for item in stored if item.get("label")],
                    [(item["label"], False) for item in replacement] + [("car", True)])
                incident = self.store.scene_incident(event_id=event["id"])
                self.assertEqual([item["label"] for item in incident["objects"]], ["car"])
                # A further empty frame is not installed over it either.
                again = snapshots / f"{name}-again.webp"
                again.write_bytes(b"another later frame")
                refined = self.store.refine_event_evidence(
                    event["id"], snapshot_path=str(again), recording_path="", objects_json="[]")
                self.assertTrue(refined["cover_kept"])
                self.assertEqual(self.store.get(event["id"])["snapshot_path"], "snapshots/first.webp")
                self.assertFalse(again.exists())
        self.assertTrue(first.exists())

    def test_kept_promoted_cover_does_not_create_a_new_sighting(self):
        at = 1780000000
        live = person(provisional_detection=True, incident_eligible=True,
                      frame_source="live_fast_path", frame_captured_at_epoch=at,
                      detection_frame_width=640, detection_frame_height=360)
        event = self.add(snapshot_path="snapshots/live.webp", objects=[
            live, {"status": "scene_observations", "observations": [{**live, "captured_at_epoch": at}]},
        ])
        main = person(temporal_consensus=True, box={"x1": 32, "y1": 32, "x2": 70, "y2": 132})
        self.store.record_scene_observations(event["id"], [{
            **main, "frame_source": "recorded_main", "captured_at_epoch": at + 2,
            "detection_frame_width": 1920, "detection_frame_height": 1080,
            "snapshot_path": "snapshots/main.webp",
        }])
        promoted = self.store.promote_refinement_cover(
            event["id"], snapshot_path="snapshots/main.webp", recording_path="main.mp4",
            captured_at=at + 2, frame_width=1920, frame_height=1080,
            cover_objects=[main], source="recorded_main", timestamp_exact=True)
        self.assertIsNotNone(promoted)

        def observation_ids():
            acquired = self.store.scene_acquired_observations("upper-garage", at, at + 5)
            incident = self.store.scene_incident(event_id=event["id"])
            return ({o["id"] for o in acquired},
                    {o["id"] for subject in incident["scene_objects"] for o in subject["observations"]})

        before = observation_ids()
        self.assertEqual([len(ids) for ids in before], [2, 2])
        refined = self.store.refine_event_evidence(
            event["id"], snapshot_path="snapshots/empty.webp", recording_path="main.mp4",
            objects_json=json.dumps([{"status": "scene_observations", "observations": []}]))
        self.assertTrue(refined["cover_kept"])
        self.assertEqual(observation_ids(), before)
        self.assertEqual(self._cover_files(event["id"]), ["snapshots/main.webp"] * 2)
        self.assertEqual(self.store.scene_incident(event_id=event["id"])["objects"][0]["box"], main["box"])

    def _add_live_parked_car(self, mode):
        import numpy as np
        from survng.app.motion_pipeline.decision_handler import MotionDecisionHandler
        from survng.app.object_activity import ObjectActivityAttributor
        from survng.app.stationary_policy import SCENE_MEMORY_MIN_KNOWN_SECONDS_BALANCED

        at = 1780000012
        car = person(label="car", incident_eligible=True, frame_source="live_fast_path",
                     frame_captured_at_epoch=at, detection_frame_width=1920, detection_frame_height=1080,
                     box={"x1": 100, "y1": 100, "x2": 400, "y2": 400}, temporal_consensus=True,
                     temporal_track_observations=4, temporal_pretrigger_observations=2,
                     temporal_posttrigger_observations=2, temporal_center_displacement_ratio=.001,
                     temporal_center_path_ratio=.003)
        activity = ObjectActivityAttributor(mode)
        for index in range(2):
            activity.admit([car], {}, event_key=f"prior-{index}",
                           observed_at_epoch=at - SCENE_MEMORY_MIN_KNOWN_SECONDS_BALANCED + index * 60)
        handler = MotionDecisionHandler(
            camera_id="upper-garage", events=self.store, activity_attributor=activity,
            detection_provider=lambda *_: (np.zeros((1080, 1920, 3), dtype=np.uint8), [car], ""),
            snapshot_writer=lambda *_: "snapshots/car.webp", object_serializer=json.dumps)
        result = handler.handle("onvif/motion", "motion", datetime.fromtimestamp(at, timezone.utc), {})
        self.assertEqual(result.object_activity["scene_context"], 1)
        self.assertEqual(result.object_activity["final_admitted"], int(mode == "shadow"))
        self.assertTrue(car["incident_eligible"])
        return result.event_id

    def test_live_stationary_decision_controls_retained_cover_ranking(self):
        first = self.add(snapshot_path="snapshots/person.webp", objects=[person(
            incident_eligible=True, snapshot_primary_subject=True,
            detection_frame_width=640, detection_frame_height=360)])
        car_id = self._add_live_parked_car("enforce")
        # Existing incidents have the final decision but no cover hint.
        with self.store._connect() as conn:
            conn.execute("update scene_observations set payload_json=json_remove(payload_json,'$.cover_scene_context') "
                         "where event_id=?", (car_id,))
        self.assertEqual(self._cover_files(first["id"]), ["snapshots/person.webp"] * 2)

        # The card query must rank before limiting to one image. A later
        # Python check alone would discard the car but miss this better view.
        self.store.record_scene_observations(first["id"], [person(
            captured_at_epoch=1780000010, frame_source="recorded_main", snapshot_path="snapshots/better.webp",
            alert_eligible=False, alert_reasons=["object_not_motion_correlated"],
            detection_frame_width=1280, detection_frame_height=720)])
        self.assertEqual(self._cover_files(first["id"]), ["snapshots/better.webp"] * 2)

    def test_shadow_attribution_ranks_the_car_as_context_without_suppressing_it(self):
        first = self.add(snapshot_path="snapshots/person.webp", objects=[person(
            detection_frame_width=640, detection_frame_height=360)])
        self._add_live_parked_car("shadow")
        self.assertEqual(self._cover_files(first["id"]), ["snapshots/person.webp"] * 2)

    def test_event_subject_without_a_matching_retained_row_beats_larger_context(self):
        first = self.add(snapshot_path="snapshots/person.webp", objects=[
            person(detection_frame_width=640, detection_frame_height=360),
            {"status": "scene_observations", "observations": [person(snapshot_visible=False)]},
        ])
        self._add_live_parked_car("enforce")
        self.assertEqual(self._cover_files(first["id"]), ["snapshots/person.webp"] * 2)

    def test_retained_image_of_the_subject_outranks_a_larger_one_of_a_bystander(self):
        snapshots = self.root / "snapshots"
        snapshots.mkdir()
        subject = snapshots / "subject.webp"
        subject.write_bytes(b"person, small")
        bystander = snapshots / "bystander.webp"
        bystander.write_bytes(b"parked car, large")
        first = self.add(snapshot_path=str(subject), objects=[person(
            detection_frame_width=640, detection_frame_height=360)])
        second = self.add(12, snapshot_path=str(bystander), objects=[person(
            60, label="car", confidence=.95, activity_role="scene_context",
            detection_frame_width=2560, detection_frame_height=1440)])
        for event in (first, second):
            self._store_event_picture(event["id"], snapshots / f"empty-{event['id']}.webp")
            with self.store._connect() as conn:
                conn.execute("update events set objects_json='[]' where id=?", (event["id"],))
        self.assertEqual(self._cover_files(first["id"]), ["snapshots/subject.webp"] * 2)

    def test_kept_picture_yields_to_a_larger_retained_image_of_the_subject(self):
        snapshots = self.root / "snapshots"
        snapshots.mkdir()
        kept = snapshots / "kept.webp"
        kept.write_bytes(b"person, small")
        larger = snapshots / "larger.webp"
        larger.write_bytes(b"person, larger")
        empty = snapshots / "empty.webp"
        empty.write_bytes(b"main stream, nothing drawn")
        first = self.add(snapshot_path=str(kept), objects=[person(
            detection_frame_width=640, detection_frame_height=360)])
        second = self.add(12, snapshot_path=str(larger), objects=[person(
            detection_frame_width=1280, detection_frame_height=720)])
        # Only the retained image of the second trigger still shows the person.
        self._store_event_picture(second["id"], snapshots / "second-later.webp")
        elsewhere = person(confidence=.9, frame_source="recorded_main", snapshot_visible=False,
                           detection_frame_width=1920, detection_frame_height=1080)
        refined = self.store.refine_event_evidence(first["id"], snapshot_path=str(empty), recording_path="",
                                                   objects_json=json.dumps([
                                                       elsewhere, {"status": "scene_observations", "observations": [elsewhere]}]))
        self.assertTrue(refined["cover_kept"])
        self.assertEqual(self._cover_files(first["id"]), ["snapshots/larger.webp"] * 2)

    def test_selected_main_cover_keeps_its_event_revision_across_all_views(self):
        first = self.add(snapshot_path="snapshots/live.webp", objects=[person(
            box={"x1": 90, "y1": 51, "x2": 179, "y2": 205},
            frame_source="live_fast_path", confidence=.98, detection_frame_width=896, detection_frame_height=512)])
        second = self.add(2, snapshot_path="snapshots/main.webp", objects=[person(
            box={"x1": 256, "y1": 144, "x2": 512, "y2": 576},
            frame_source="recorded_main", confidence=.85, detection_frame_width=2560, detection_frame_height=1440)])
        with self.store._connect() as db:
            db.execute("update events set evidence_revision=case when id=? then 3 else 7 end", (first["id"],))
        detail = self.store.scene_incident(event_id=first["id"])
        card = self.store.list_scene_incident_cards()[0]
        notice = self.store.list_scene_incident_notifications()[0]
        for item in (detail, card, notice):
            self.assertEqual(item["representative_event_id"], second["id"])
            self.assertEqual(item["snapshot_observation_id"], detail["snapshot_observation_id"])
            self.assertEqual(item["evidence_revision"], 7)
            self.assertEqual(item["objects"][0]["detection_frame_width"], 2560)
        self.assertEqual(len(notice["scene_objects"]), 1)
        self.assertEqual(notice["scene_objects"][0]["observations"][0]["frame_source"], "recorded_main")

    def test_retained_image_is_the_cover_when_the_representative_has_no_picture(self):
        snapshots = self.root / "snapshots"
        snapshots.mkdir()
        retained = snapshots / "retained.webp"
        retained.write_bytes(b"person")
        event = self.add(snapshot_path=str(retained), objects=[person(
            detection_frame_width=640, detection_frame_height=360)])
        with self.store._connect() as conn:
            # Its detections were made on a larger frame, none of which was stored.
            conn.execute("update events set snapshot_path='',objects_json=? where id=?", (json.dumps([person(
                detection_frame_width=1280, detection_frame_height=720)]), event["id"]))
        self.assertEqual(self._cover_files(event["id"]), ["snapshots/retained.webp"] * 2)

    def test_cover_refinement_preserves_previous_object_and_source_image(self):
        snapshots=self.root/"snapshots";snapshots.mkdir()
        first=snapshots/"first.webp";first.write_bytes(b"evidence")
        second=snapshots/"second.webp";second.write_bytes(b"later evidence")
        event=self.add(snapshot_path=str(first))
        self.store.refine_event_evidence(event["id"],snapshot_path=str(second),recording_path="",
                                        objects_json=json.dumps([person(60,label="car")]))
        incident=self.store.scene_incident(event_id=event["id"])
        self.assertEqual(incident["labels"],["car","person"])
        self.assertNotIn("snapshot_observation_id", incident)
        self.assertTrue(first.exists())
        observed=next(s for s in incident["scene_objects"] if s["label"]=="person")
        self.assertEqual(self.store.scene_observation(observed["observations"][0]["id"])["snapshot_path"],"snapshots/first.webp")

    def test_empty_stored_cover_uses_retained_observation_image(self):
        from survng.app.incident_presenter import _incident_list_payload, _recording_grid_incident_payload

        snapshots = self.root / "snapshots"
        snapshots.mkdir()
        first = snapshots / "first.webp"
        first.write_bytes(b"original evidence")
        empty = snapshots / "empty.webp"
        empty.write_bytes(b"empty later frame")
        event = self.add(snapshot_path=str(first), objects=[person(
            label="car", detection_frame_width=640, detection_frame_height=366)])
        self.store.refine_event_evidence(event["id"], snapshot_path=str(empty),
                                        recording_path="", objects_json="[]")
        self._store_event_picture(event["id"], empty)
        incident = self.store.scene_incident(event_id=event["id"])
        observation_id = incident["scene_objects"][0]["observations"][0]["id"]
        self.assertEqual(incident["snapshot_observation_id"], observation_id)
        self.assertEqual(incident["snapshot_url"], f"/api/incidents/observations/{observation_id}/snapshot")
        self.assertEqual(incident["objects"][0]["detection_frame_width"], 640)
        self.assertTrue(incident["objects"][0]["snapshot_visible"])
        self.assertNotIn("image", incident["objects"][0])
        self.assertIsNot(incident["objects"][0]["box"],
                         incident["scene_objects"][0]["observations"][0]["box"])
        with self.store._connect() as conn:
            stored_path = conn.execute("select snapshot_path from events where id=?", (event["id"],)).fetchone()[0]
        self.assertEqual(stored_path, "snapshots/empty.webp")
        self.assertNotIn("snapshot_url", incident["events"][0])
        for projection in (self.store.list_scene_incidents()[0], _incident_list_payload(incident),
                           _recording_grid_incident_payload(incident)):
            self.assertEqual(projection["snapshot_url"], incident["snapshot_url"])
        card = self.store.list_scene_incident_cards()[0]
        self.assertEqual(card["snapshot_observation_id"], observation_id)
        self.assertEqual(card["snapshot_url"], incident["snapshot_url"])
        self.assertEqual(card["representative_event_id"], event["id"])
        self.assertEqual(card["objects"][0]["label"], "car")
        self.assertEqual(card["events"][0]["objects"], card["objects"])
        self.assertTrue(first.exists())
        self.assertTrue(empty.exists())

    def test_promoted_main_cover_is_not_replaced_by_a_smaller_discovery_image(self):
        snapshots = self.root / "snapshots"
        snapshots.mkdir()
        discovery = snapshots / "discovery.webp"
        discovery.write_bytes(b"low resolution")
        main = snapshots / "main.webp"
        main.write_bytes(b"high resolution")
        event = self.add(snapshot_path=str(discovery), objects=[person(
            frame_source="live_discovery", detection_frame_width=1280, detection_frame_height=720)])
        self.store.refine_event_evidence(event["id"], snapshot_path=str(main), recording_path="", objects_json=json.dumps([
            person(frame_source="recorded_main", detection_frame_width=2560, detection_frame_height=1440),
            {"status": "scene_observations", "observations": [person(
                60, frame_source="recorded_main", detection_frame_width=2560, detection_frame_height=1440,
                snapshot_visible=False)]},
        ]))
        incident = self.store.scene_incident(event_id=event["id"])
        self.assertNotIn("snapshot_observation_id", incident)
        self.assertNotIn("/observations/", incident.get("snapshot_url") or "")
        self.assertIsNone(self.store.list_scene_incident_cards()[0]["snapshot_observation_id"])

        # Older event rows have no dimensions for the promoted picture.
        # A recorded observation with no saved image still establishes its size.
        with self.store._connect() as conn:
            conn.execute("update events set objects_json=? where id=?", (json.dumps([person()]), event["id"]))
            conn.execute("update scene_observations set snapshot_path='' "
                         "where json_extract(payload_json,'$.frame_source')='recorded_main'")
        current = self.store.scene_incident(event_id=event["id"])
        self.assertNotIn("snapshot_observation_id", current)
        marker, = self.store.timeline_incidents("2026-01-01", "2027-01-01")
        self.assertNotIn("snapshot_observation_id", marker)

    def _cover_files(self, event_id):
        """The file the incident page and the incident card each show."""
        files = []
        for item in (self.store.scene_incident(event_id=event_id), self.store.list_scene_incident_cards()[0]):
            observation_id = item.get("snapshot_observation_id")
            source = (self.store.scene_observation(observation_id) if observation_id
                      else self.store.get(item["representative_event_id"]))
            files.append(source["snapshot_path"] if item["snapshot_path"] else "")
        return files

    def test_main_frame_without_a_detection_yields_to_a_retained_image_of_the_subject(self):
        # Refinement can keep a main-stream frame on which nothing was detected,
        # with its detections on other frames. Their size must not hold the cover.
        snapshots = self.root / "snapshots"
        snapshots.mkdir()
        discovery = snapshots / "discovery.webp"
        discovery.write_bytes(b"shows the person")
        main = snapshots / "main.webp"
        main.write_bytes(b"empty scene")
        event = self.add(snapshot_path=str(discovery), objects=[person(
            frame_source="live_discovery", detection_frame_width=1280, detection_frame_height=720)])
        elsewhere = person(frame_source="recorded_main", detection_frame_width=2560, detection_frame_height=1440,
                           snapshot_visible=False, snapshot_primary_subject=True)
        self.store.refine_event_evidence(event["id"], snapshot_path=str(main), recording_path="", objects_json=json.dumps([
            elsewhere, {"status": "scene_observations", "observations": [elsewhere]},
        ]))
        self._store_event_picture(event["id"], main)
        self.assertEqual(self._cover_files(event["id"]), ["snapshots/discovery.webp"] * 2)
        card = self.store.list_scene_incident_cards()[0]
        self.assertEqual([item["label"] for item in card["objects"]], ["person"])

    def test_cover_ignores_a_trigger_whose_detection_is_below_the_display_threshold(self):
        # The later trigger scores higher on stored framing, on a picture that draws nothing.
        snapshots = self.root / "snapshots"
        snapshots.mkdir()
        shown = snapshots / "shown.webp"
        shown.write_bytes(b"shows the person")
        faint = snapshots / "faint.webp"
        faint.write_bytes(b"nothing drawn")
        seen = dict(confidence_threshold=.5, detection_frame_width=2560, detection_frame_height=1440,
                    snapshot_primary_subject=True, snapshot_edge_clearance_ratio=.2, snapshot_quality_score=.8)
        first = self.add(snapshot_path=str(shown), objects=[person(snapshot_subject_area_ratio=.01, **seen)])
        self.add(12, snapshot_path=str(faint), objects=[person(
            confidence=.31, confidence_eligible=False, snapshot_subject_area_ratio=.25, **seen)])
        detail = self.store.scene_incident(event_id=first["id"])
        self.assertEqual(detail["event_count"], 2)
        self.assertEqual(self._cover_files(first["id"]), ["snapshots/shown.webp"] * 2)
        # The event's own picture, not a retained image standing in for a worse choice.
        for item in (detail, self.store.list_scene_incident_cards()[0]):
            self.assertEqual(item["representative_event_id"], first["id"])
            self.assertIsNone(item.get("snapshot_observation_id"))

    def test_bystander_on_one_cover_does_not_take_the_cover_from_the_subject(self):
        snapshots = self.root / "snapshots"
        snapshots.mkdir()
        car = snapshots / "car.webp"
        car.write_bytes(b"parked car only")
        subject = snapshots / "person.webp"
        subject.write_bytes(b"shows the person")
        later = snapshots / "later.webp"
        later.write_bytes(b"person has left")
        frame = dict(detection_frame_width=1280, detection_frame_height=720)
        self.add(snapshot_path=str(car), objects=[person(60, label="car", incident_eligible=False, **frame)])
        second = self.add(12, snapshot_path=str(subject), objects=[person(confidence=.9, **frame)])
        self.store.refine_event_evidence(second["id"], snapshot_path=str(later), recording_path="", objects_json=json.dumps([
            person(snapshot_visible=False, snapshot_primary_subject=True, **frame)]))
        self._store_event_picture(second["id"], later)
        self.assertEqual(self._cover_files(second["id"]), ["snapshots/person.webp"] * 2)

    def test_card_and_detail_agree_when_a_hidden_recorded_detection_is_the_largest(self):
        snapshots = self.root / "snapshots"
        snapshots.mkdir()
        small = snapshots / "small.webp"
        small.write_bytes(b"small view")
        large = snapshots / "large.webp"
        large.write_bytes(b"larger view")
        first = self.add(snapshot_path=str(small), objects=[person(
            snapshot_primary_subject=True, detection_frame_width=640, detection_frame_height=360)])
        self.add(12, snapshot_path=str(large), objects=[
            person(detection_frame_width=1280, detection_frame_height=720),
            person(60, confidence=.31, confidence_threshold=.5, confidence_eligible=False, snapshot_visible=False,
                   frame_source="recorded_main", detection_frame_width=2560, detection_frame_height=1440),
        ])
        detail, card = self._cover_files(first["id"])
        self.assertEqual(card, detail)

    def test_card_and_detail_agree_when_the_largest_retained_image_shows_nothing(self):
        snapshots = self.root / "snapshots"
        snapshots.mkdir()
        shown = snapshots / "shown.webp"
        shown.write_bytes(b"shows the person")
        refined = snapshots / "refined.webp"
        refined.write_bytes(b"empty refined frame")
        faint = snapshots / "faint.webp"
        faint.write_bytes(b"larger, below threshold")
        first = self.add(snapshot_path=str(shown), objects=[person(
            confidence_threshold=.5, detection_frame_width=640, detection_frame_height=360)])
        self.store.refine_event_evidence(first["id"], snapshot_path=str(refined), recording_path="", objects_json="[]")
        self._store_event_picture(first["id"], refined)
        self.add(12, snapshot_path=str(faint), objects=[person(
            confidence=.31, confidence_threshold=.5, confidence_eligible=False,
            detection_frame_width=2560, detection_frame_height=1440)])
        self.assertEqual(self._cover_files(first["id"]), ["snapshots/shown.webp"] * 2)

    def test_card_and_detail_choose_the_same_multi_event_cover(self):
        snapshots = self.root / "snapshots"
        snapshots.mkdir()
        first_path = snapshots / "first.webp"
        second_path = snapshots / "second.webp"
        first_path.write_bytes(b"first")
        second_path.write_bytes(b"second")
        first = self.add(snapshot_path=str(first_path), objects=[person(
            confidence=.7, detection_frame_width=640, detection_frame_height=360,
        )])
        second = self.add(10, camera="gate", snapshot_path=str(second_path), objects=[person(
            confidence=.95, detection_frame_width=1920, detection_frame_height=1080,
        )])
        a = self.store.scene_incident(event_id=first["id"])
        b = self.store.scene_incident(event_id=second["id"])
        self.store.correct_scene_incident(
            a["id"], a["revision"],
            {"operation": "merge", "incident_ids": [b["id"]],
             "expected_revisions": {b["id"]: b["revision"]}},
        )

        detail = self.store.scene_incident(event_id=first["id"])
        card = self.store.list_scene_incident_cards()[0]

        self.assertEqual(card["representative_event_id"], detail["representative_event_id"])
        self.assertEqual(card.get("snapshot_observation_id"), detail.get("snapshot_observation_id"))
        self.assertEqual(card.get("snapshot_url"), detail.get("snapshot_url"))
        self.assertEqual(card["camera_id"], detail["camera_id"])
        self.assertEqual(card["camera_id"], "gate")

    def test_bounded_facets_include_whole_overlapping_incident(self):
        first = self.add(objects=[person(zones=["front"])])
        self.add(20, objects=[person(70, label="dog", zones=["side"])])
        self.add(100, camera="gate", objects=[person(label="car", zones=["road"])])
        incident = self.store.scene_incident(event_id=first["id"])
        subject = next(s for s in incident["scene_objects"] if s["label"] == "person")
        self.store.correct_scene_incident(incident["id"], incident["revision"],
            {"operation":"label", "object_id":subject["id"], "label":"cat"})
        self.assertEqual(self.store.scene_incident_facets(start_epoch=1780000010, end_epoch=1780000030),
                         {"camera_ids":["upper-garage"], "labels":["cat", "dog"], "zones":["front", "side"], "object_classes":[]})
        self.assertEqual(self.store.scene_incident_facets(start_epoch=1780000200),
                         {"camera_ids":[], "labels":[], "zones":[], "object_classes":[]})
        self.assertEqual(self.store.scene_incident_facets(),
                         {"camera_ids":["gate", "upper-garage"], "labels":["car", "cat", "dog"], "zones":["front", "road", "side"], "object_classes":[]})

    def test_incident_cards_keep_zones_that_are_not_on_the_cover(self):
        driveway = self.add(objects=[person(label="car", zones=["Driveway"], confidence=.9, temporal_observations=2)])
        self.add(15, objects=[person(80, label="car", zones=["Road"], confidence=.9, temporal_observations=2)])
        self.add(30, objects=[person(
            120, label="car", zones=["Yard"], confidence=.2,
            confidence_threshold=.7, confidence_eligible=False,
        )])
        detail = self.store.scene_incident(event_id=driveway["id"])
        card = self.store.list_scene_incident_cards()[0]
        self.assertEqual(detail["zones"], ["Driveway", "Road"])
        self.assertEqual(card["zones"], detail["zones"])
        self.assertNotIn("Yard", card["zones"])
        self.assertNotIn("scene_objects", card)

    def test_card_zones_stay_indexed_when_observation_payloads_change(self):
        self.add(objects=[person(label="car", zones=["Driveway"], confidence=.9, temporal_observations=2)])
        self.add(15, objects=[person(
            80, label="car", zones=["Yard"], confidence=.2,
            confidence_threshold=.7, confidence_eligible=False,
        )])
        card = self.store.list_scene_incident_cards()[0]
        self.assertEqual(card["zones"], ["Driveway"])
        day = self.store.scene_incident_facets(start_epoch=1780000000, end_epoch=1780000100)
        self.assertEqual(day["zones"], ["Driveway", "Yard"])
        with self.store._connect() as conn:
            conn.execute("update scene_observations set payload_json='{}'")
        self.assertEqual(self.store.list_scene_incident_cards()[0]["zones"], ["Driveway"])
        self.store._scene_facet_cache = {}
        self.assertEqual(
            self.store.scene_incident_facets(start_epoch=1780000000, end_epoch=1780000100)["zones"],
            ["Driveway", "Yard"],
        )

    def test_incident_cards_skip_observation_history(self):
        event = self.add(snapshot_path="snapshots/cover.webp", objects=[person(zones=["front"])])
        incident = self.store.scene_incident(event_id=event["id"])
        card = self.store.list_scene_incident_cards()[0]
        self.assertEqual(card["id"], incident["id"])
        self.assertEqual(card["labels"], ["person"])
        self.assertEqual(card["revision"], incident["revision"])
        self.assertNotIn("scene_objects", card)
        self.assertEqual(card["events"][0]["id"], event["id"])
        self.assertEqual(card["snapshot_path"], "available")
        self.assertEqual(card["objects"], [{
            "label": "person",
            "box": {"x1": 10.0, "y1": 10.0, "x2": 20.0, "y2": 40.0},
            "confidence": 0.751,
            "zones": ["front"],
        }])
        self.assertEqual(card["events"][0]["objects"], card["objects"])
        again = self.store.scene_incident_facets(start_epoch=1780000000, end_epoch=1780000100)
        self.assertEqual(again["labels"], ["person"])
        self.assertEqual(again["zones"], ["front"])

    def test_temporal_batch_keeps_objects_absent_from_cover(self):
        event=self.add(objects=[person(),{"status":"scene_observations","observations":[person(),person(80,label="dog",offset_seconds=3,scene_track_key="t2"),person(82,label="dog",offset_seconds=4,scene_track_key="t2")]}])
        incident=self.store.scene_incident(event_id=event["id"])
        self.assertEqual(incident["labels"],["dog","person"])
        dog=next(s for s in incident["scene_objects"] if s["label"]=="dog")
        self.assertEqual(len(dog["observations"]),2)
        self.assertFalse(dog["observations"][0]["snapshot_available"])

    def test_replay_is_idempotent_and_restart_keeps_identity(self):
        event=self.add()
        before=self.store.scene_incident(event_id=event["id"])
        self.store.update_objects(event["id"],event["objects_json"])
        after=self.store.scene_incident(event_id=event["id"])
        self.assertEqual(before,after)
        restarted=EventStore(self.root)
        self.assertEqual(restarted.scene_incident(event_id=event["id"]),after)

    def test_legacy_event_links_resolve_whole_persistent_episode(self):
        first=self.add();second=self.add(20,objects=[person(60,label="dog")])
        incident=self.store.scene_incident(event_id=first["id"])
        self.assertEqual(incident["event_ids"],[first["id"],second["id"]])
        self.assertEqual(self.store.scene_incident(f"incident-upper-garage-{first['id']}")["id"],incident["id"])
        self.assertEqual(self.store.list_scene_incidents(start_epoch=1780000010)[0]["event_ids"],incident["event_ids"])

    def test_incident_metadata_batches_canonical_search_fields(self):
        first=self.add();second=self.add(20,objects=[person(60,label="dog")])
        incident=self.store.scene_incident(event_id=first["id"])

        metadata=self.store.scene_incident_metadata([second["id"],first["id"],999999])

        self.assertEqual(set(metadata),{first["id"],second["id"]})
        self.assertEqual(metadata[first["id"]]["incident_id"],incident["id"])
        self.assertEqual(metadata[second["id"]]["incident_id"],incident["id"])
        self.assertEqual(metadata[first["id"]]["establishment"],incident["establishment"])

    def test_merge_split_conflicts_and_history(self):
        first=self.add();second=self.add(20,camera="gate")
        a=self.store.scene_incident(event_id=first["id"]);b=self.store.scene_incident(event_id=second["id"])
        merged=self.store.correct_scene_incident(a["id"],a["revision"],{"operation":"merge","incident_ids":[b["id"]],"expected_revisions":{b["id"]:b["revision"]}})
        self.assertEqual(len(merged["camera_ids"]),2)
        self.assertEqual(self.store.scene_incident(b["id"])["id"],a["id"])
        with self.assertRaises(SceneConflict):
            self.store.correct_scene_incident(a["id"],a["revision"],{"operation":"split","episode_ids":[merged["episodes"][0]["id"]]})
        split=self.store.correct_scene_incident(a["id"],merged["revision"],{"operation":"split","episode_ids":[merged["episodes"][1]["id"]]})
        self.assertEqual(len(split["episodes"]),1)
        self.assertNotEqual(self.store.scene_incident(event_id=second["id"])["id"],a["id"])

    def test_label_correction_preserves_original_model_result(self):
        event=self.add();incident=self.store.scene_incident(event_id=event["id"])
        result=self.store.correct_scene_incident(incident["id"],incident["revision"],{"operation":"label","object_id":incident["scene_objects"][0]["id"],"label":"dog"})
        self.assertEqual(result["labels"],["dog"])
        self.assertEqual(result["scene_objects"][0]["observations"][0]["label"],"person")

    def test_unconfirmed_discovery_does_not_create_incident(self):
        event=self.add(objects=[person(), {"status":"motion_qualification", "motion_qualification":{"scene_discovery":True}}])
        self.assertIsNone(self.store.scene_incident(event_id=event["id"]))
        self.assertEqual(self.store.scene_pending_notifications(), [])
        restarted=EventStore(self.root)
        self.assertIsNone(restarted.scene_incident(event_id=event["id"]))


    def test_uncertain_single_frame_is_not_asserted_as_confirmed(self):
        event=self.add(objects=[person(confidence=.3,temporal_observations=1)])
        incident=self.store.scene_incident(event_id=event["id"])
        self.assertEqual(incident["scene_objects"][0]["certainty"],"possible")
        self.assertIn("possible person",incident["summary"].lower())

    def test_association_split_owns_independent_corrections(self):
        first=self.add();second=self.add(10,camera="gate")
        a=self.store.scene_incident(event_id=first["id"]);b=self.store.scene_incident(event_id=second["id"])
        merged=self.store.correct_scene_incident(a["id"],a["revision"],{"operation":"merge","incident_ids":[b["id"]],"expected_revisions":{b["id"]:b["revision"]}})
        associated=self.store.correct_scene_incident(merged["id"],merged["revision"],{"operation":"associate","object_ids":[s["id"] for s in merged["scene_objects"]]})
        split=self.store.correct_scene_incident(associated["id"],associated["revision"],{"operation":"split","episode_ids":[associated["episodes"][1]["id"]]})
        other=self.store.scene_incident(event_id=second["id"])
        self.assertNotEqual(split["scene_objects"][0]["id"],other["scene_objects"][0]["id"])
        self.store.correct_scene_incident(other["id"],other["revision"],{"operation":"label","object_id":other["scene_objects"][0]["id"],"label":"dog"})
        unchanged=self.store.scene_incident(split["id"])
        self.assertEqual(unchanged["labels"],["person"])
        self.assertEqual(unchanged["revision"],split["revision"])

    def test_notification_outbox_coalesces_to_latest_revision(self):
        event=self.add()
        incident=self.store.scene_incident(event_id=event["id"])
        self.store.scene_pending_notifications()
        with self.store._lock,self.store._connect() as conn:
            for _ in range(3):
                self.store._scene_changed(conn,incident["id"])
            rows=conn.execute("select revision,payload_json from scene_notification_outbox where incident_id=?",(incident["id"],)).fetchall()
        self.assertEqual([(r["revision"],r["payload_json"]) for r in rows],[(incident["revision"]+3,"")])
        pending=self.store.scene_pending_notifications()
        self.assertEqual([(p["incident_id"],p["revision"]) for p in pending],[(incident["id"],incident["revision"]+3)])
        self.assertEqual(pending[0]["payload"]["revision"],incident["revision"]+3)
        with self.store._lock,self.store._connect() as conn:
            self.store._scene_changed(conn,incident["id"])
        # Acknowledging the older snapshot keeps the change made after it.
        self.store.acknowledge_scene_notification(incident["id"],pending[0]["revision"])
        self.assertEqual([p["revision"] for p in self.store.scene_pending_notifications()],[incident["revision"]+4])
        self.store.acknowledge_scene_notification(incident["id"],incident["revision"]+4)
        self.assertEqual(self.store.scene_pending_notifications(),[])


    def test_merged_alias_never_publishes_mismatched_revision(self):
        first=self.add();second=self.add(10,camera="gate")
        a=self.store.scene_incident(event_id=first["id"]);b=self.store.scene_incident(event_id=second["id"])
        self.store.correct_scene_incident(a["id"],a["revision"],{"operation":"merge","incident_ids":[b["id"]],"expected_revisions":{b["id"]:b["revision"]}})
        self.store.settle_scene_incidents(1780000100)
        for entry in self.store.scene_pending_notifications():
            self.assertEqual(entry["incident_id"],entry["payload"]["id"])
            self.assertEqual(entry["revision"],entry["payload"]["revision"])

    def test_confirmed_moving_identity_connects_cameras_but_stationary_does_not(self):
        first=self.add(objects=[person(temporal_center_displacement_ratio=.1)])
        second=self.add(15,camera="gate",objects=[person(temporal_center_displacement_ratio=.1)])
        from tests.scene_activity_helpers import record_person_motion
        record_person_motion(self.store,first['id'])
        record_person_motion(self.store,second['id'])
        identity=[{"identity_id":7,"status":"confirmed","name":"Resident"}]
        self.store.update_scene_identities(first["id"],identity)
        self.store.update_scene_identities(second["id"],identity)
        linked=self.store.scene_incident(event_id=first["id"])
        self.assertEqual(set(linked["camera_ids"]),{"upper-garage","gate"})
        stationary=self.add(30,camera="foyer")
        self.store.update_scene_identities(stationary["id"],identity)
        self.assertNotEqual(self.store.scene_incident(event_id=stationary["id"])["id"],linked["id"])

    def moving_pair(self, offset=0):
        from tests.scene_activity_helpers import record_person_motion

        pair = [self.add(offset, camera="entry"), self.add(offset + 30, camera="drive")]
        for event in pair:
            record_person_motion(self.store, event["id"])
        return [event["id"] for event in pair]

    def test_face_arrival_order_preserves_earliest_link_and_current_activity(self):
        identity = [{"identity_id": 7, "status": "automatic"}]
        for index, reverse in enumerate((False, True)):
            with self.subTest(reverse=reverse):
                base = index * 200
                first, second = self.moving_pair(base)
                now = 1780000050 + base
                self.store.settle_scene_incidents(now)
                a, b = [self.store.scene_incident(event_id=i) for i in (first, second)]
                self.assertEqual((a["state"], b["state"]), ("complete", "active"))
                with patch("survng.app.event_store.scenes.time.time", return_value=now):
                    for event in ((second, first) if reverse else (first, second)):
                        self.store.update_scene_identities(event, identity)
                self.store.settle_scene_incidents(now)
                merged = self.store.scene_incident(b["id"])
                self.assertEqual(merged["id"], a["id"])
                self.assertEqual(merged["state"], "active")
                self.assertEqual(merged["scene_objects"][0]["id"], a["scene_objects"][0]["id"])
                self.store.settle_scene_incidents(now + 60)
                self.assertEqual(self.store.scene_incident(a["id"])["state"], "complete")

    def test_owner_edits_settle_both_clocks_and_preserve_event_links(self):
        first, second = self.moving_pair()
        now = 1780000050
        self.store.settle_scene_incidents(now)
        a, b = [self.store.scene_incident(event_id=event) for event in (first, second)]
        self.assertEqual([a["state"], b["state"]], ["complete", "active"])
        with patch("time.time", return_value=now):
            joined = self.store.correct_scene_incident(a["id"], a["revision"], {
                "operation": "merge", "incident_ids": [b["id"]], "expected_revisions": {b["id"]: b["revision"]},
            })
            self.assertEqual(joined["state"], "active")
            selected = [e["id"] for e in joined["episodes"] if second in e["event_ids"]]
            self.store.correct_scene_incident(a["id"], joined["revision"], {
                "operation": "split", "episode_ids": selected,
            })
        for store in (self.store, EventStore(self.root)):
            older, current = [store.scene_incident(event_id=event) for event in (first, second)]
            self.assertEqual([older["state"], current["state"]], ["complete", "active"])
            self.assertEqual(store.scene_incident(f"incident-drive-{second}")["id"], current["id"])
            # A canonical bookmark keeps pointing at the survivor.
            self.assertEqual(store.scene_incident(b["id"])["id"], a["id"])

    def test_late_intervening_identity_flags_existing_route_until_witness_is_revoked(self):
        from tests.scene_activity_helpers import record_person_motion

        first, last = self.moving_pair()
        middle = self.add(20, camera="path")["id"]
        later = self.add(40, camera="door")["id"]
        for event in (middle, later):
            record_person_motion(self.store, event)
        identity = [{"identity_id": 1, "status": "confirmed"}]
        routes = [dict(from_camera="path", to_camera="drive", min_seconds=15, max_seconds=30)]
        for event in (last, first):
            self.store.update_scene_identities(event, identity, routes=routes)
        joined = self.store.scene_incident(event_id=first)
        self.store.set_incident_review(joined["id"], "reviewed")
        for row in self.store.scene_pending_notifications():
            self.store.acknowledge_scene_notification(row["incident_id"], row["revision"])
        for accepted, review in [(identity, True), ([], False), (identity, True)]:
            self.store.update_scene_identities(middle, accepted, routes=routes, notify=False)
            self.store = EventStore(self.root)
            linked = self.store.scene_incident(joined["id"])
            self.assertEqual(linked["identity_review_required"], review)
            self.assertEqual(linked["continuity_uncertain"], review)
            self.assertEqual(linked["route_review_required"], review)
            self.assertEqual(set(linked["event_ids"]), {first, last})
            self.assertTrue(self.store.incident_review(joined["id"])["changed_since_review"])
            self.assertEqual(self.store.scene_pending_notifications(), [])
            self.store.update_scene_identities(middle, accepted, routes=routes, notify=False)
            self.assertEqual(self.store.scene_incident(joined["id"])["revision"], linked["revision"])
        self.store.update_scene_identities(later, identity, routes=routes, notify=False)
        self.assertNotIn(later, self.store.scene_incident(joined["id"])["event_ids"])
        self.store.correct_scene_incident(joined["id"], linked["revision"], {
            "operation": "split", "episode_ids": [linked["episodes"][1]["id"]],
        })
        for event in (first, last):
            self.assertFalse(self.store.scene_incident(event_id=event)["identity_review_required"])

    def test_route_disputes_are_scoped_to_each_intervening_sighting(self):
        from tests.scene_activity_helpers import record_person_motion

        entry, drive = self.moving_pair()
        earlier, later = [self.add(i, camera=cam)["id"] for i, cam in ((10, "path"), (20, "yard"))]
        for event in (earlier, later):
            record_person_motion(self.store, event)
        identity = [{"identity_id": 7, "status": "confirmed"}]
        routes = [dict(from_camera=cam, to_camera="drive", min_seconds=25, max_seconds=30)
                  for cam in ("path", "yard")]
        for event in (entry, drive, earlier, later):
            self.store.update_scene_identities(event, identity, routes=routes, notify=False)
        self.assertTrue(self.store.scene_incident(event_id=entry)["route_review_required"])
        self.store.update_scene_identities(earlier, [], routes=routes, notify=False)
        self.assertTrue(self.store.scene_incident(event_id=entry)["route_review_required"])
        # A manual merge locks the moved witness. It cannot continue
        # to impose an automatic travel constraint on another incident.
        target, moved = [self.store.scene_incident(event_id=i) for i in (earlier, later)]
        self.store.correct_scene_incident(target["id"], target["revision"], {
            "operation": "merge", "incident_ids": [moved["id"]],
            "expected_revisions": {moved["id"]: moved["revision"]},
        })
        self.assertFalse(self.store.scene_incident(event_id=entry)["route_review_required"])
        self.store.update_scene_identities(later, identity, routes=routes, notify=False)
        self.assertFalse(self.store.scene_incident(event_id=entry)["route_review_required"])

    def test_deleting_a_witness_clears_a_cached_route_dispute(self):
        from tests.scene_activity_helpers import record_person_motion

        entry, drive = self.moving_pair()
        witness = self.add(20, camera="path")["id"]
        record_person_motion(self.store, witness)
        routes = [dict(from_camera="path", to_camera="drive", min_seconds=15, max_seconds=30)]
        for event in (entry, drive, witness):
            self.store.update_scene_identities(event, [{"identity_id": 7, "status": "confirmed"}],
                                               routes=routes, notify=False)
        def cached():
            return next(row for row in self.store.list_scene_incident_notifications() if entry in row["event_ids"])
        before = cached()
        self.assertTrue(before["route_review_required"])
        with self.store._connect() as conn:
            conn.execute("delete from events where id=?", (witness,))
        after = cached()
        self.assertFalse(after["identity_review_required"])
        self.assertGreater(after["revision"], before["revision"])

    def test_later_occupants_cannot_erase_an_existing_route_dispute(self):
        from tests.scene_activity_helpers import record_person_motion
        from tests.test_scene_zone_admission import box, commit, policy, zone

        entry, drive = self.moving_pair()
        witness = self.add(20, camera="path")["id"]
        record_person_motion(self.store, witness)
        routes = [dict(from_camera="path", to_camera="drive", min_seconds=15, max_seconds=30)]
        identity = [{"identity_id": 7, "status": "confirmed"}]
        for event in (entry, drive, witness):
            self.store.update_scene_identities(event, identity, routes=routes, notify=False)
        self.assertTrue(self.store.scene_incident(event_id=entry)["route_review_required"])
        frames = [[("person", box(x, 40)), ("person", box(x + 70, 40))] for x in (20, 50)]
        arrival, _ = commit(self.store, "drive", 1780000040, frames, policy(zone("A", "incident", 0, 1)))
        self.assertIn(arrival["id"], self.store.scene_incident(event_id=entry)["event_ids"])
        self.store.update_scene_identities(arrival["id"], [], routes=routes, notify=False)
        self.assertTrue(self.store.scene_incident(event_id=entry)["route_review_required"])
        self.store.update_scene_identities(witness, [], routes=routes, notify=False)
        self.assertFalse(self.store.scene_incident(event_id=entry)["route_review_required"])

    def test_existing_join_rechecks_routes_when_identity_payload_is_unchanged(self):
        first, second = self.moving_pair()
        identity = [{"identity_id": 7, "status": "automatic"}]
        for event in (first, second):
            self.store.update_scene_identities(event, identity)
        routes = [dict(from_camera="entry", to_camera="drive", min_seconds=0, max_seconds=5)]
        self.store.update_scene_identities(first, identity, routes=routes)
        self.assertTrue(self.store.scene_incident(event_id=second)["identity_review_required"])
        self.store.update_scene_identities(second, identity, routes=[])
        self.assertFalse(self.store.scene_incident(event_id=first)["identity_review_required"])

    def test_revoked_face_flags_contradiction_without_rewriting_history(self):
        first, second = self.moving_pair()
        identity = [{"identity_id": 7, "status": "confirmed"}]
        for event in (first, second):
            self.store.update_scene_identities(event, identity)
        joined = self.store.scene_incident(event_id=first)
        self.assertFalse(joined["continuity_uncertain"])
        self.store.set_incident_review(joined["id"], "reviewed")
        self.store.update_scene_identities(first, [], notify=False)
        after = self.store.scene_incident(event_id=second)
        self.assertEqual(after["id"], joined["id"])
        self.assertEqual(after["event_ids"], joined["event_ids"])
        self.assertTrue(after["continuity_uncertain"])
        self.assertTrue(after["identity_review_required"])
        self.assertTrue(self.store.incident_review(joined["id"])["changed_since_review"])
        self.store.update_scene_identities(first, identity, notify=False)
        restored = self.store.scene_incident(event_id=second)
        self.assertFalse(restored["identity_review_required"])
        self.assertFalse(restored["continuity_uncertain"])

    def test_cross_camera_identity_cannot_bridge_simultaneous_sightings(self):
        from itertools import permutations
        from tests.scene_activity_helpers import record_person_motion

        identity = [{"identity_id": 7, "status": "automatic"}]
        for index, order in enumerate(permutations(range(3))):
            with self.subTest(order=order):
                first, second = self.moving_pair(index * 200)
                third = self.add(index * 200, camera="garage")["id"]
                record_person_motion(self.store, third)
                for position in order:
                    self.store.update_scene_identities((first, second, third)[position], identity)
                self.assertNotEqual(self.store.scene_incident(event_id=first)["id"],
                                    self.store.scene_incident(event_id=third)["id"])

    def test_reassigned_face_can_be_split_and_stays_split_when_identity_returns(self):
        first, second = self.moving_pair()
        identity = [{"identity_id": 7, "status": "confirmed"}]
        for event in (first, second):
            self.store.update_scene_identities(event, identity)
        self.store.update_scene_identities(first, [{"identity_id": 8, "status": "confirmed"}], notify=False)
        scene = self.store.scene_incident(event_id=second)
        self.assertTrue(scene["identity_review_required"])
        self.assertTrue(scene["scene_objects"][0]["continuity_uncertain"])
        self.store.correct_scene_incident(scene["id"], scene["revision"], {
            "operation": "split", "episode_ids": [scene["episodes"][1]["id"]],
        })
        for event in (first, second):
            self.store.update_scene_identities(event, identity, notify=False)
            split = self.store.scene_incident(event_id=event)
            self.assertEqual(split["event_ids"], [event])
            self.assertFalse(split["identity_review_required"])

    def test_revoked_link_from_hidden_sighting_still_needs_review(self):
        from tests.scene_activity_helpers import record_person_motion

        first = self.add(objects=[person(confidence_eligible=False)])["id"]
        second = self.add(30, camera="drive")["id"]
        for event in (first, second):
            record_person_motion(self.store, event)
            self.store.update_scene_identities(event, [{"identity_id": 7, "status": "confirmed"}])
        self.store.update_scene_identities(first, [], notify=False)
        scene = self.store.scene_incident(event_id=second)
        self.assertEqual(set(scene["event_ids"]), {first, second})
        self.assertTrue(scene["identity_review_required"])
        self.assertTrue(scene["continuity_uncertain"])

    def test_removed_identity_cannot_bridge_another_camera_through_remaining_match(self):
        from tests.scene_activity_helpers import record_person_motion

        first, second = self.moving_pair()
        identity = [{"identity_id": 7, "status": "automatic"}]
        for event in (first, second):
            self.store.update_scene_identities(event, identity)
        self.store.update_scene_identities(first, [], notify=False)
        third = self.add(60, camera="porch")["id"]
        record_person_motion(self.store, third)
        self.store.update_scene_identities(third, identity)
        self.assertEqual(self.store.scene_incident(event_id=third)["event_ids"], [third])

    def test_mixed_subject_incident_cannot_be_merged_by_one_event_face(self):
        first, second = self.moving_pair()
        self.add(3, camera="entry", objects=[person(95)])
        original = self.store.scene_incident(event_id=first)
        self.assertEqual(len(original["scene_objects"]), 2)
        for event in (first, second):
            self.store.update_scene_identities(event, [{"identity_id": 7, "status": "confirmed"}])
        self.assertEqual(self.store.scene_incident(event_id=second)["event_ids"], [second])

    def test_silent_identity_merge_transfers_pending_alert_without_resending(self):
        first, second = self.moving_pair()
        identity = [{"identity_id": 7, "status": "confirmed"}]
        survivor = self.store.scene_incident(event_id=first)
        self.store.acknowledge_scene_notification(survivor["id"], survivor["revision"])
        for event in (first, second):
            self.store.update_scene_identities(event, identity, notify=False)
        [pending] = self.store.scene_pending_notifications()
        self.assertEqual(pending["incident_id"], survivor["id"])
        self.assertEqual(set(pending["payload"]["event_ids"]), {first, second})
        self.store.acknowledge_scene_notification(survivor["id"], pending["revision"])
        self.store.update_scene_identities(first, [], notify=False)
        self.assertEqual(self.store.scene_pending_notifications(), [])

    def test_backfill_face_capture_does_not_republish_old_nonhistorical_incident(self):
        from survng.app.manager import AppManager
        from survng.app.config import AppConfig

        manager = object.__new__(AppManager)
        manager.config = AppConfig()
        manager.events = self.store
        manager._event_identity_faces = lambda _: [{"identity_id": 7, "person_id": 7, "status": "confirmed"}]
        row = self.add()
        self.store.settle_scene_incidents(1780000100)
        [pending] = self.store.scene_pending_notifications()
        self.store.acknowledge_scene_notification(pending["incident_id"], pending["revision"])
        manager._face_capture_identities(row["id"], "upper-garage", 1.0)
        self.assertEqual(self.store.scene_identities_of(row["id"])[0]["identity_id"], 7)
        self.assertEqual(self.store.scene_pending_notifications(), [])

    def test_stationary_discovery_keeps_one_object_and_inactivity_boundary(self):
        event=self.add();initial=self.store.scene_incident(event_id=event["id"])
        self.store.record_scene_observations(event["id"],[person(captured_at_epoch=1780000010)],activity=False)
        after=self.store.scene_incident(event_id=event["id"])
        self.assertEqual(len(after["scene_objects"]),1)
        self.assertEqual(after["episodes"][0]["last_activity_at"],initial["episodes"][0]["last_activity_at"])



if __name__=="__main__":
    unittest.main()
