#!/usr/bin/env python3
"""Replay Activity against an isolated synthetic store. Use PYTHONPATH=. from the tree under test."""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from survng.app.events import EventStore
from survng.app.incident_queries import ACTIVITY_MAX_INCIDENTS, IncidentQueryService


NOW = 1780000000


def populate(store: EventStore, count: int, width: int, seed: int, shape: str) -> list[tuple]:
    """Build the oracle from the generated facts, independently of the read queries."""
    rng = random.Random(seed)
    expected = []
    with store._connect() as db:
        for i in range(count):
            incident = f"i{i:06}"
            episode = f"p{i}"
            camera = f"c{i % 9}"
            start = NOW - (i % 60) * 86400
            reviewed = i % 3 != 0
            verdict = ("keep", "reviewed", "nothing_here")[i % 3]
            stamp = datetime.fromtimestamp(start, timezone.utc).isoformat()
            db.execute("insert into scene_incidents(id,start_epoch,end_epoch) values(?,?,?)",
                       (incident, start, start + 30))
            db.execute("insert into scene_incident_reviews(incident_id,verdict,incident_revision,"
                       "evidence_mark,updated_epoch) values(?,?,0,'',?)", (incident, verdict, NOW))
            db.execute("insert into scene_episodes(id,incident_id,camera_id,start_epoch,end_epoch,"
                       "last_activity_epoch,coverage_json) values(?,?,?,?,?,?,'{}')",
                       (episode, incident, camera, start, start + 30, start))
            db.execute("insert into events(id,camera_id,kind,created_at) values(?,?,'motion',?)",
                       (i + 1, camera, stamp))
            db.execute("insert into scene_event_membership(event_id,episode_id) values(?,?)", (i + 1, episode))
            # Every fourth episode has no saved priority, which reads as normal.
            rank = i % 4
            if rank < 3:
                db.execute("insert into scene_episode_priorities(episode_id,priority_rank,priority_reason) "
                           "values(?,?,'')", (episode, rank))
            labels, zones, seen = set(), set(), False
            for j in range(width if shape != "sparse" or i % 7 == 0 else 0):
                key = f"obj-{i}-{j}"
                facet = f"t-{i}-{j}" if shape == "unique" else ("car", "car", "face", "dog")[j % 4]
                override = rng.choice(("", "car", "face", "truck")) if j % 5 == 1 else ""
                label = override or facet
                visible = rng.randrange(5) > 0
                zone = f"z-{j % 4}"
                payload = json.dumps({"confidence": 0.9 if visible else 0.2, "confidence_threshold": 0.6})
                db.execute("insert into scene_objects(id,episode_id,facet_label,label_override) values(?,?,?,?)",
                           (key, episode, facet, override))
                db.execute("insert into scene_observations(id,event_id,episode_id,object_id,camera_id,"
                           "captured_epoch,track_key,payload_json,snapshot_path,recording_path) "
                           "values(?,?,?,?,?,?,'',?,'','')", (key, i + 1, episode, key, camera, start, payload))
                db.execute("insert into scene_observation_zones(observation_id,episode_id,zone,displayable) "
                           "values(?,?,?,?)", (key, episode, zone, int(visible)))
                if visible:
                    seen = True  # Without decisions, a displayable detection makes an object incident.
                    zones.add(zone)
                    if label != "face":
                        labels.add(label)
            expected.append((-start, incident, int(reviewed), [camera], sorted(labels), sorted(zones),
                             rank if rank < 3 else 1, int(seen)))
    return sorted(expected)


def check(payload: dict, oracle: list[tuple], days: int) -> None:
    first = NOW - (days + 1) * 86400
    included = [entry for entry in oracle if -entry[0] >= first]
    rows = payload["rows"]
    if (payload["days"], payload["generated_at"], payload["start_epoch"], payload["end_epoch"],
        payload["truncated"], len(rows)) != (days, NOW, first, NOW, len(included) > ACTIVITY_MAX_INCIDENTS,
                                              min(len(included), ACTIVITY_MAX_INCIDENTS)):
        raise RuntimeError("dashboard envelope mismatch")
    for entry, row in zip(included[:ACTIVITY_MAX_INCIDENTS], rows, strict=True):
        decoded = []
        for col, name in enumerate(("cameras", "labels", "zones"), 2):
            if any(type(i) is not int or i < 0 or i >= len(payload[name]) for i in row[col]):
                raise RuntimeError("invalid dashboard index")
            decoded.append([payload[name][i] for i in row[col]])
        if [-entry[0], *entry[2:]] != [*row[:2], *decoded, *row[5:]]:
            raise RuntimeError("dashboard content mismatch")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=512)
    parser.add_argument("--width", type=int, default=12)
    parser.add_argument("--seed", type=int, default=42601)
    parser.add_argument("--shape", choices=("dense", "sparse", "unique"), default="dense")
    options = parser.parse_args()
    if not (1 <= options.rows <= 60001 and 1 <= options.width <= 512
            and options.rows * options.width <= 100000):
        parser.error("expected 1–60001 incidents and 1–512 objects each, up to 100000 objects in total")
    results = []
    with tempfile.TemporaryDirectory(prefix="activity-") as directory:
        store = EventStore(Path(directory))
        oracle = populate(store, options.rows, options.width, options.seed, options.shape)
        for days in (14, 62):
            for run in ("first", "repeat"):
                start = time.perf_counter()
                payload = IncidentQueryService.activity(SimpleNamespace(events=store), days=days, now=NOW)
                elapsed = round((time.perf_counter() - start) * 1000, 3)
                check(payload, oracle, days)
                digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
                results.append(dict(days=days, run=run, rows=len(payload["rows"]), checksum=digest, ms=elapsed))
            if results[-1]["checksum"] != results[-2]["checksum"]:
                raise RuntimeError("repeat changed the dashboard")
    print(json.dumps({"case": vars(options), "results": results}, sort_keys=True))


if __name__ == "__main__":
    main()
