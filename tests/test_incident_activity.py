"""Activity dashboard digest: one compact row per incident, matching the incident rail."""

import json
import runpy
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from survng.app.event_store import scenes
from survng.app.events import EventStore
from survng.app.incident_queries import IncidentQueryService
from tests.test_scene_zone_admission import box, restricting

BASE = 1780000000


def detection(label, x=10, zones=None, **extra):
    item = {"label": label, "confidence": .9, "temporal_observations": 5,
            "box": {"x1": x, "y1": 10, "x2": x + 200, "y2": 210}, **extra}
    if zones is not None:
        item["zones"] = zones
    return item


class IncidentActivityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = EventStore(Path(self.tmp.name))

    def add(self, seconds, objects, camera="drive"):
        return self.store.add_event(
            camera, "motion", created_at=datetime.fromtimestamp(BASE + seconds, timezone.utc).isoformat(),
            objects_json=json.dumps(objects))

    def test_digest_matches_the_rail_and_carries_labels_zones_and_reviews(self):
        first = self.add(0, [detection("person", zones=["Porch"]), detection("car", x=400, zones=["Driveway"])])
        # Hours later, on another camera: a separate incident with only a face and a hidden zone.
        second = self.add(4 * 3600, [detection("face"), detection(
            "dog", x=400, zones=["Lawn"], confidence=.2, confidence_threshold=.5)], camera="yard")
        first_incident = self.store.scene_incident(event_id=first["id"])
        self.store.set_incident_review(first_incident["id"], "reviewed")

        window = {"start_epoch": BASE - 3600, "end_epoch": BASE + 5 * 3600}
        digest = self.store.scene_activity_digest(**window)
        self.assertFalse(digest["truncated"])
        self.assertEqual(len(digest["incidents"]), self.store.count_scene_incidents(**window))
        rows = {row["id"]: row for row in digest["incidents"]}
        first_row = rows[first_incident["id"]]
        self.assertEqual(first_row["cameras"], ["drive"])
        self.assertEqual(first_row["labels"], ["car", "person"])
        self.assertEqual(first_row["zones"], ["Driveway", "Porch"])
        self.assertTrue(first_row["reviewed"])
        second_row = rows[self.store.scene_incident(event_id=second["id"])["id"]]
        # Faces and detections below their threshold are not shown on cards, so not counted.
        self.assertEqual((second_row["cameras"], second_row["labels"], second_row["zones"]), (["yard"], [], []))
        self.assertFalse(second_row["reviewed"])
        unreviewed = self.store.count_scene_incidents(review="unreviewed", **window)
        self.assertEqual(sum(not row["reviewed"] for row in digest["incidents"]), unreviewed)

    def test_limit_keeps_the_newest_and_says_so(self):
        for hour in range(3):
            self.add(hour * 3600, [detection("cat")], camera=f"cam{hour}")
        digest = self.store.scene_activity_digest(start_epoch=BASE - 60, end_epoch=BASE + 4 * 3600, limit=2)
        self.assertTrue(digest["truncated"])
        self.assertEqual([row["cameras"] for row in digest["incidents"]], [["cam2"], ["cam1"]])

    def test_only_incidents_that_start_in_the_window(self):
        self.add(0, [detection("cat")], camera="early")
        self.add(2 * 3600, [detection("cat")], camera="late")
        digest = self.store.scene_activity_digest(start_epoch=BASE + 3600, end_epoch=BASE + 3 * 3600)
        self.assertEqual([row["cameras"] for row in digest["incidents"]], [["late"]])

    def test_chart_links_intersect_metric_and_object_and_skip_scenery(self):
        self.add(0, [detection("person"), detection("dog", x=400)])
        self.add(120, [detection("dog")])
        self.add(240, [detection("person"), detection("car", x=400, activity_role="scene_context",
                                                      incident_eligible=False)])
        self.add(360, [detection("car")])
        manager = SimpleNamespace(events=self.store)
        options = dict(day="2026-05-28", time_zone="UTC", event_type="object")
        search = IncidentQueryService.search
        self.assertEqual(search(manager, **options, object_label="car")["total"], 2)
        for filters in [dict(activity_labels="person", object_label="dog"),
                        dict(activity_labels="car,van"), dict(object_label="car")]:
            result = search(manager, **options, activity="day", **filters)
            self.assertEqual((result["total"], len(result["items"])), (1, 1), filters)

    def test_chart_vehicle_group_and_semantic_membership_use_the_same_filter(self):
        truck = self.add(0, [detection("Delivery\u00a0Truck")])
        self.add(120, [detection("car")])
        self.add(240, [detection("dog")])
        self.add(360, [detection("Delivery_Truck")])
        manager = SimpleNamespace(events=self.store)
        options = dict(day="2026-05-28", time_zone="UTC", event_type="object",
                       activity="day", activity_labels="car,deliverytruck")
        search = IncidentQueryService.search
        self.assertEqual(search(manager, **options)["total"], 3)
        truck_id = self.store.scene_incident(event_id=truck["id"])["id"]
        hits = search(manager, **options, incident_ids=f"unknown,{truck_id}")
        self.assertEqual(hits["total"], 1)
        self.assertEqual([item["incident_id"] for item in hits["items"]], [truck_id])

    def test_chart_links_use_local_start_day_and_after_hours(self):
        midnight = int(datetime(2026, 5, 29, tzinfo=timezone.utc).timestamp()) - BASE
        self.add(midnight - .0001, [detection("person")])
        self.add(midnight + 5, [detection("person")])
        self.add(midnight + 120, [detection("person")])
        self.add(midnight + 6 * 3600, [detection("person")])
        self.add(midnight + 22 * 3600, [detection("person")])
        manager = SimpleNamespace(events=self.store)
        chart = IncidentQueryService.activity(manager, days=2, now=BASE + midnight + 86400)
        self.assertLess(chart["rows"][-1][0], BASE + midnight)
        options = dict(day="2026-05-29", time_zone="UTC", event_type="object")
        search = IncidentQueryService.search
        self.assertEqual(search(manager, **options)["total"], 4)
        self.assertEqual(search(manager, **options, activity="day")["total"], 3)
        result = search(manager, **options, activity="night", activity_labels="person")
        self.assertEqual((result["total"], len(result["items"])), (2, 2))

    def test_repeated_label_stops_after_a_visible_observation(self):
        event = self.add(0, [detection("car")])
        with self.store._connect() as db:
            episode = db.execute("select episode_id from scene_event_membership where event_id=?",
                                 (event["id"],)).fetchone()[0]
            db.executemany(
                "insert into scene_objects(id,episode_id,facet_label) values(?,?,'car')",
                [(f"car-{i}", episode) for i in range(256)])
            db.executemany(
                "insert into scene_observations(id,event_id,episode_id,object_id,camera_id,captured_epoch,"
                "track_key,payload_json,snapshot_path,recording_path) values(?,?,?,?,'drive',?,'','{}','','')",
                [(f"seen-{i}", event["id"], episode, f"car-{i}", BASE) for i in range(256)])

        probes = []
        scopes = []
        connect = self.store._connect

        def confidence(payload, key):
            if key == "$.confidence_eligible":
                probes.append(1)
            return json.loads(payload).get(key[2:])

        def instrumented():
            db = connect()
            db.create_function("json_extract", 2, confidence, deterministic=True)
            db.set_trace_callback(lambda sql: scopes.append(1) if "i.end_epoch>=" in sql else None)
            return db

        with patch.object(self.store, "_connect", instrumented):
            result = self.store.scene_activity_digest(start_epoch=BASE, end_epoch=BASE + 1)
        self.assertEqual([item["labels"] for item in result["incidents"]], [["car"]])
        # For the incident's kind, the label, and whether it is only scenery.
        self.assertLessEqual(len(probes), 3)
        self.assertEqual(len(scopes), 1)

        # A car seen throughout an incident may be only scenery. Checking
        # each sighting must not scan the entire incident again.
        with connect() as db:
            parked = json.dumps(detection("car", activity_role="scene_context", incident_eligible=False))
            db.execute("update scene_observations set payload_json=?", (parked,))
            db.execute("update scene_observations set payload_json=? where id='seen-255'",
                       (json.dumps(detection("person")),))
            db.execute("update scene_objects set facet_label='person' where id='car-255'")
        probes.clear()
        with patch.object(self.store, "_connect", instrumented):
            self.assertEqual(self.store.count_scene_incidents(activity_labels=["car"]), 0)
        self.assertLessEqual(len(probes), 3 * 257)

    def test_corrected_labels_merge_only_after_visibility_and_keep_their_own_zones(self):
        self.add(0, [detection("car", zones=["edge"]),
                     detection("dog", x=300, zones=["hidden"], confidence_eligible=False),
                     detection("person", x=600, zones=["door"]),
                     detection("face", x=900, zones=["face-zone"])])
        with self.store._connect() as db:
            # An invisible duplicate must not suppress its visible sibling.
            db.execute("update scene_objects set label_override=case facet_label "
                       "when 'dog' then 'van' when 'person' then 'van' "
                       "when 'car' then 'face' when 'face' then 'visitor' end")
        payload = IncidentQueryService.activity(SimpleNamespace(events=self.store), days=1, now=BASE)
        self.assertEqual(payload["labels"], ["van", "visitor"])
        self.assertEqual(payload["zones"], ["door", "edge", "face-zone"])
        self.assertEqual(payload["rows"], [[BASE, 0, [0], [0, 1], [0, 1, 2], 1, 1]])
        with self.store._connect() as db:
            db.execute("update scene_objects set label_override='hidden' where facet_label='dog'")
        again = IncidentQueryService.activity(SimpleNamespace(events=self.store), days=1, now=BASE)
        self.assertEqual(again, payload)

    def test_activity_zone_index_upgrades_existing_store_and_follows_visibility_changes(self):
        self.add(0, [detection("person", zones=["outside", "entry"]),
                     detection("dog", x=500, zones=["entry"], confidence_eligible=False)])
        # Simulate an existing, populated store without the optional index.
        with self.store._connect() as db:
            db.execute("drop index if exists scene_activity_zones")
        manager = SimpleNamespace(events=self.store)
        original = IncidentQueryService.activity(manager, days=1, now=BASE)
        self.assertEqual(original["zones"], ["entry", "outside"])

        reopened = EventStore(Path(self.tmp.name))
        manager.events = reopened
        self.assertEqual(IncidentQueryService.activity(manager, days=1, now=BASE), original)
        with reopened._connect() as db:
            indexes = {r["name"] for r in db.execute("pragma index_list('scene_observation_zones')")}
            self.assertIn("scene_activity_zones", indexes)
            self.assertIn("scene_observation_zones_episode", indexes)
            db.execute("update scene_observation_zones set displayable=0 where zone='entry'")
            db.execute("update scene_observation_zones set zone='' where zone='outside'")
        self.assertEqual(IncidentQueryService.activity(manager, days=1, now=BASE)["zones"], [])
        with reopened._connect() as db:
            db.execute("update scene_observation_zones set displayable=1 where zone='entry'")
        self.assertEqual(IncidentQueryService.activity(manager, days=1, now=BASE)["zones"], ["entry"])

    def test_activity_uses_the_corrected_object_across_episode_pages_but_keeps_zones_local(self):
        # A linked object can qualify through another episode. The face still
        # contributes its own zone, and the hidden detection contributes none.
        self.add(0, [detection("car", zones=["hidden"], confidence_eligible=False),
                     detection("face", x=400, zones=["entry"])])
        other = self.add(3600, [detection("truck", zones=["lane"])], camera="yard")
        with self.store._connect() as db:
            db.execute("update scene_objects set label_override='van' where facet_label='car'")
            db.execute(
                "update scene_observations set object_id=(select id from scene_objects where facet_label='car') "
                "where event_id=?", (other["id"],))
        now = BASE + 3600
        manager = SimpleNamespace(events=self.store)
        with patch.object(scenes, "_ACTIVITY_PAGE_SIZE", 1):
            result = IncidentQueryService.activity(manager, days=1, now=now)
        self.assertEqual(result, {
            "generated_at": now, "start_epoch": now - 2 * 86400, "end_epoch": now, "days": 1,
            "truncated": False, "cameras": ["yard", "drive"], "labels": ["van"], "zones": ["lane", "entry"],
            "rows": [[now, 0, [0], [], [0], 1, 1], [BASE, 0, [1], [0], [1], 1, 1]],
        })
        self.assertEqual(IncidentQueryService.activity(manager, days=1, now=now), result)

    def test_activity_uses_one_reader_while_a_correction_commits(self):
        event = self.add(0, [detection("cat", zones=["old"])])
        incident = self.store.scene_incident(event_id=event["id"])["id"]
        connect = self.store._connect
        changed = threading.Event()
        errors = []

        def correct():
            try:
                with connect() as writer:
                    writer.execute("update scene_objects set label_override='dog'")
                    writer.execute("update scene_observation_zones set zone='new'")
                self.store.set_incident_review(incident, "nothing_here")
            except BaseException as exc:
                errors.append(exc)
            finally:
                changed.set()

        reader = connect()
        statements = []
        committed_during_read = []

        def trace(sql):
            if not sql.lower().lstrip().startswith(("select", "with")):
                return
            statements.append(1)
            if len(statements) == 2:
                writer.start()
                committed_during_read.append(changed.wait(timeout=5))

        reader.set_trace_callback(trace)
        writer = threading.Thread(target=correct)
        window = {"start_epoch": BASE, "end_epoch": BASE + 1}
        with patch.object(self.store, "_connect", side_effect=lambda: reader if not statements else connect()):
            old, = self.store.scene_activity_digest(**window)["incidents"]
        self.assertEqual(committed_during_read, [True])
        writer.join(timeout=5)
        self.assertFalse(errors)
        self.assertEqual((old["labels"], old["zones"], old["reviewed"]), (["cat"], ["old"], False))
        new, = self.store.scene_activity_digest(**window)["incidents"]
        self.assertEqual((new["labels"], new["zones"], new["reviewed"]), (["dog"], ["new"], True))

    def test_activity_does_not_promote_a_cold_reader_to_writer(self):
        self.add(0, [detection("cat")])
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.store._connect() as writer:
                writer.execute("update scene_objects set label_override='dog'")
                reading = pool.submit(self.store.scene_activity_digest, start_epoch=BASE, end_epoch=BASE + 1)
                self.assertEqual(reading.result(timeout=5)["incidents"][0]["labels"], ["cat"])
        current = self.store.scene_activity_digest(start_epoch=BASE, end_epoch=BASE + 1)
        self.assertEqual(current["incidents"][0]["labels"], ["dog"])

    def test_activity_equal_times_use_id_order_and_an_exclusive_upper_bound(self):
        for i in range(3):
            self.add(0, [detection("car")], camera=f"c{i}")
        self.add(1, [detection("dog")], camera="after")
        window = {"start_epoch": BASE, "end_epoch": BASE + 1}
        items = self.store.scene_activity_digest(**window, limit=3)
        self.assertFalse(items["truncated"])
        ids = [row["id"] for row in items["incidents"]]
        self.assertEqual(len(ids), 3)
        self.assertEqual(ids, sorted(ids))
        with patch.object(scenes, "_ACTIVITY_PAGE_SIZE", 1):
            short = self.store.scene_activity_digest(**window, limit=2)
        self.assertEqual(short, {"incidents": items["incidents"][:2], "truncated": True})
        self.assertEqual(self.store.scene_activity_digest(start_epoch=BASE + 2, end_epoch=BASE + 3),
                         {"incidents": [], "truncated": False})

    def test_synthetic_dashboard_round_trip_across_pages(self):
        replay = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/replay-activity.py"))
        expected = replay["populate"](self.store, 65, 8, 42601, "dense")
        with patch.object(scenes, "_ACTIVITY_PAGE_SIZE", 7):
            for days in (14, 62):
                data = IncidentQueryService.activity(SimpleNamespace(events=self.store), days=days, now=BASE)
                replay["check"](data, expected, days)

    def test_priority_is_the_cards_priority(self):
        ranks = {"low": [0], "normal": [], "high": [0, 2]}
        for hour, (level, saved) in enumerate(ranks.items()):
            event = self.add(hour * 7200, [detection("car")], camera=level)
            with self.store._connect() as db:
                episode, incident = db.execute(
                    "select p.id,p.incident_id from scene_episodes p join scene_event_membership m "
                    "on m.episode_id=p.id where m.event_id=?", (event["id"],)).fetchone()
                for index, rank in enumerate(saved):
                    if index:  # A second camera's episode in the same incident: the highest wins.
                        db.execute("insert into scene_episodes(id,incident_id,camera_id,start_epoch,end_epoch,"
                                   "last_activity_epoch,coverage_json) values('second',?,'second',?,?,?,'{}')",
                                   (incident, BASE, BASE, BASE))
                        episode = "second"
                    db.execute("insert into scene_episode_priorities(episode_id,priority_rank,priority_reason) "
                               "values(?,?,'')", (episode, rank))
        cards = {card["id"]: card["priority"] for card in self.store.list_scene_incident_cards()}
        window = {"start_epoch": BASE - 60, "end_epoch": BASE + 8 * 3600}
        rows = self.store.scene_activity_digest(**window)["incidents"]
        self.assertEqual({row["id"]: row["priority"] for row in rows}, cards)
        self.assertEqual(sorted(cards.values()), ["high", "low", "normal"])
        payload = IncidentQueryService.activity(SimpleNamespace(events=self.store), days=1, now=BASE + 8 * 3600)
        self.assertEqual([row[5] for row in payload["rows"]], [2, 1, 0])

    def add_motion(self, seconds, objects, camera="drive"):
        qualification = {"trigger_source": "camera", "establishment_zone_policy": restricting(),
                         "features": {"motion_regions": [[.3, .6, .5, .9]]}}
        return self.add(seconds, [*objects, {"status": "motion_qualification", "motion_qualification": qualification}], camera)

    def test_only_object_incidents_are_marked_to_count(self):
        # A motion incident can still have seen a person who did not qualify.
        seen = {"label": "person", "confidence": .9, "box": box(20, 40), "detection_frame_width": 160,
                "detection_frame_height": 100, "captured_at_epoch": BASE}
        self.add_motion(0, [], "bare")
        self.add_motion(0, [seen], "seen")
        self.add(0, [detection("person", zones=["Porch"])], "drive")
        window = {"start_epoch": BASE - 60, "end_epoch": BASE + 60}
        rows = {row["cameras"][0]: row for row in self.store.scene_activity_digest(**window)["incidents"]}
        self.assertEqual({camera: (row["object"], row["labels"], row["zones"]) for camera, row in rows.items()}, {
            "bare": (False, [], []), "seen": (False, [], []), "drive": (True, ["person"], ["Porch"])})
        self.assertEqual(sum(row["object"] for row in rows.values()),
                         self.store.count_scene_incidents(event_type="object", **window))
        payload = IncidentQueryService.activity(SimpleNamespace(events=self.store), days=1, now=BASE)
        self.assertEqual(sorted(row[6] for row in payload["rows"]), [0, 0, 1])

    def test_scenery_is_left_out_unless_nothing_else_was_seen(self):
        still = {"activity_role": "scene_context", "incident_eligible": False}
        parked = detection("car", x=400, zones=["Driveway"], **still)
        self.add(0, [detection("person", zones=["Porch"]), parked], "beside")
        self.add(0, [parked], "alone")
        self.add(0, [detection("person", zones=["Porch"], **still), parked], "standing")
        rows = self.store.scene_activity_digest(start_epoch=BASE, end_epoch=BASE + 1)["incidents"]
        self.assertEqual({row["cameras"][0]: (row["labels"], row["zones"]) for row in rows}, {
            "beside": (["person"], ["Porch"]), "alone": (["car"], ["Driveway"]), "standing": (["person"], ["Porch"])})

    def test_overview_counts_incidents_not_their_events(self):
        for index in range(6):
            self.add(index * 10, [detection("person", x=10 + index * 30)])
        self.add_motion(0, [], "bare")
        now = datetime.fromtimestamp(BASE + 120, timezone.utc)
        activity = self.store.telemetry_activity(now=now)
        counts = {key: activity["last_24h"][key] for key in ("events", "object_events", "object_incidents")}
        self.assertEqual(counts, {"events": 7, "object_events": 6, "object_incidents": 1})
        self.assertEqual(sum(hour["object_incidents"] for hour in activity["hourly"]), 1)
        self.assertEqual(activity["last_hour"]["object_incidents"], 1)
        self.assertEqual({camera: item["last_24h"]["object_incidents"] for camera, item in activity["by_camera"].items()},
                         {"drive": 1, "bare": 0})

    def test_service_payload_indexes_names(self):
        self.add(0, [detection("person", zones=["Porch"])])
        payload = IncidentQueryService.activity(SimpleNamespace(events=self.store), days=7, now=BASE + 60)
        self.assertEqual(payload["days"], 7)
        self.assertEqual((payload["cameras"], payload["labels"], payload["zones"]), (["drive"], ["person"], ["Porch"]))
        [row] = payload["rows"]
        self.assertEqual(row[1:], [0, [0], [0], [0], 1, 1])
        self.assertAlmostEqual(row[0], BASE, delta=1)
        self.assertEqual(IncidentQueryService.activity(SimpleNamespace(events=self.store), days=999, now=BASE)["days"], 62)


if __name__ == "__main__":
    unittest.main()
