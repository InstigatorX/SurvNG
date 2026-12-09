"""Activity dashboard digest: one compact row per incident, matching the incident rail."""

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from survng.app.events import EventStore
from survng.app.incident_queries import IncidentQueryService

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

    def test_service_payload_indexes_names(self):
        self.add(0, [detection("person", zones=["Porch"])])
        payload = IncidentQueryService.activity(SimpleNamespace(events=self.store), days=7, now=BASE + 60)
        self.assertEqual(payload["days"], 7)
        self.assertEqual((payload["cameras"], payload["labels"], payload["zones"]), (["drive"], ["person"], ["Porch"]))
        [row] = payload["rows"]
        self.assertEqual(row[1:], [0, [0], [0], [0]])
        self.assertAlmostEqual(row[0], BASE, delta=1)
        self.assertEqual(IncidentQueryService.activity(SimpleNamespace(events=self.store), days=999, now=BASE)["days"], 62)


if __name__ == "__main__":
    unittest.main()
