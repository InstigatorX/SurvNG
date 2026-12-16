#!/usr/bin/env python3
"""Synthetic object classification replay. Run with PYTHONPATH=. from the revision under test.

No input paths. Each invocation builds an isolated fixture using the classifier
regression tests' fake image reader, model and listener. Per-stage wall times
are inclusive. The first pass is fresh-process, not cold filesystem cache.
Use --profile separately for VM progress, fetch cost and Python allocations.
"""
from __future__ import annotations

import argparse
import json
import time
import tracemalloc
from collections import Counter, defaultdict
from contextlib import ExitStack
from unittest.mock import patch

import numpy as np

from survng.app import main_database
from tests.test_object_classes_service import (
    IDENTITY, ObjectClassServiceTest, SemanticEvidence, car,
)


def measure(fixture: ObjectClassServiceTest, profile: bool) -> dict:
    worker = fixture.service
    times = defaultdict(float)
    counts = Counter()
    maximum = {}
    probes = {}
    scored, published = worker.scored, len(fixture.published)
    transaction = main_database._record_transaction_safely

    def observe(domain, started, error, site=None, timings_ms=None, slowest_site=""):
        if domain == "main" and started is not None:
            counts["transactions"] += 1
            counts["errors"] += int(error is not None)
            metrics = {"transaction": (time.perf_counter() - started) * 1000, **(timings_ms or {})}
            for key in ("transaction", "statements_ms", "commit_ms", "write_lock_ms", "write_lock_wait_ms"):
                if key in metrics and metrics[key] > 0:
                    times[key] += metrics[key]
                    maximum[key] = max(maximum.get(key, 0.0), metrics[key])
        transaction(domain, started, error, site, timings_ms, slowest_site)

    def wrap(method, name):
        def timed(*args, **kwargs):
            counts[name] += 1
            if name == "_score":
                maximum["score_rows"] = max(maximum.get("score_rows", 0), len(args[1]))
            start = time.perf_counter()
            result = method(*args, **kwargs)
            times[name] += (time.perf_counter() - start) * 1000
            return result
        return timed

    def tick():
        counts["vm_steps_lower_bound"] += 100
        return 0

    class ProfileCursor(main_database._MainCursor):
        def execute(self, sql, parameters=(), /):
            if sql.startswith("select * from object_crop_classes where observation_id"):
                probes.setdefault("prior", (sql, parameters))
            elif "from semantic_embeddings e where e.source_kind='object_crop'" in sql:
                probes.setdefault("wake" if "e.event_id in" in sql else "tail", (sql, parameters))
            elif "from object_crop_classes r join scene_observations" in sql:
                probes.setdefault("prior_by_event", (sql, parameters))
            return super().execute(sql, parameters)

        def __next__(self):
            started = time.perf_counter()
            row = super().__next__()
            times["fetch"] += (time.perf_counter() - started) * 1000
            counts["fetched_rows"] += 1
            return row

        def fetchall(self):
            started = time.perf_counter()
            rows = super().fetchall()
            times["fetch"] += (time.perf_counter() - started) * 1000
            counts["fetched_rows"] += len(rows)
            return rows

        def fetchone(self):
            started = time.perf_counter()
            row = super().fetchone()
            times["fetch"] += (time.perf_counter() - started) * 1000
            counts["fetched_rows"] += int(row is not None)
            return row

    cursor = main_database.MainDatabaseConnection.cursor

    def measured_cursor(conn, factory=None):
        conn.set_progress_handler(tick, 100)
        return cursor(conn, ProfileCursor if factory is None else factory)

    with ExitStack() as stack:
        stack.enter_context(patch.object(main_database, "_record_transaction_safely", observe))
        for owner, methods in (
                (worker, ("_score", "_read_frame", "_write")),
                (fixture.store, ("object_classifier_crops", "object_classifier_crop_page",
                                 "object_crop_results", "object_crop_results_for_events",
                                 "write_object_crop_results"))):
            for name in methods:
                if hasattr(owner, name):
                    stack.enter_context(patch.object(owner, name, wrap(getattr(owner, name), name)))
        if profile:
            connection = main_database.MainDatabaseConnection
            stack.enter_context(patch.object(connection, "cursor", measured_cursor))
            stack.enter_context(patch.object(connection, "close", wrap(connection.close, "close")))
            tracemalloc.start()
            stack.callback(tracemalloc.stop)
        cpu = time.process_time()
        start = time.perf_counter()
        worker.run_once()
        times["wall"] = (time.perf_counter() - start) * 1000
        times["cpu"] = (time.process_time() - cpu) * 1000
        if profile:
            maximum["python_bytes"] = tracemalloc.get_traced_memory()[1]
    counts["scored"] = worker.scored - scored
    counts["published"] = len(fixture.published) - published
    plans = {}
    if probes:
        with fixture.store._connect() as conn:
            for label, (query, params) in probes.items():
                plans[label] = [row[3] for row in conn.execute("explain query plan " + query, params)]
    return {"counts": dict(counts), "plans": plans, "times_ms": {k: round(v, 4) for k, v in times.items()},
            "maxima": {k: round(v, 4) for k, v in maximum.items()}}


def replay(events: int, suffix: int, profile: bool) -> dict:
    fixture = ObjectClassServiceTest()
    try:
        fixture.setUp()
        fixture.service.run_once()
        records = []
        for n in range(events):
            event = fixture.add(n * 600, [car(x=10 + x * 220) for x in range(8)])
            image = f"fake-{n}.jpg"
            fixture.frames[image] = np.full((64, 64, 3), (40, 120, 200), np.uint8)
            for oid in fixture.observations(event):
                records.append(SemanticEvidence(event["id"], "drive", event["created_at"], "object_crop",
                                                f"scene:{oid}", image, "car", (0, 0, 200, 200), observation_id=oid))
        fixture.assertEqual(len(records), 8 * events)
        fixture.index.upsert(records, np.stack([fixture.fedex()] * len(records)), IDENTITY)
        burst = measure(fixture, profile)
        fixture.assertEqual(burst["counts"]["published"], len(records))
        ids = [item.observation_id for item in records]
        results = fixture.store.object_crop_results(ids)
        fixture.assertEqual(len(results), len(records))
        fixture.assertEqual({row["class_key"] for row in results.values()}, {"fedex"})
        fixture.service._on_index_write(IDENTITY, [item.event_id for item in records])
        repeated = measure(fixture, profile)
        fixture.assertEqual(repeated["counts"]["published"], 0)

        # Poll after unrelated semantic writes, even if they did not wake
        # classification. The next idle pass should skip the scanned suffix.
        for i in range(0, suffix, 512):
            unrelated = [SemanticEvidence(event["id"], "drive", event["created_at"], "full_frame",
                                          f"frame:{j}", image) for j in range(i, min(i + 512, suffix))]
            fixture.index.upsert(unrelated, np.stack([fixture.fedex()] * len(unrelated)), IDENTITY)
        first = measure(fixture, profile)
        idle = measure(fixture, profile)
        fixture.assertEqual(len(fixture.published), len(records))
        fixture.assertEqual(idle["counts"]["scored"], 0)
        # A single changed classifier rescoring a page shared with other
        # classifiers must not read or overwrite unrelated results.
        for i in range(3):
            classifier_id = fixture.store.create_object_classifier({
                "key": f"extra_{i}", "name": f"Extra {i}", "labels": ["car"], "enabled": False})
            fixture.store.write_object_crop_results([
                {**row, "classifier_id": classifier_id, "class_key": ""} for row in results.values()], silent=True)
        fixture.store.update_object_classifier("delivery_vehicle", {"name": "Deliveries"})
        fixture.service.request_refresh(delay=0.0)
        rescore = measure(fixture, profile)
        fixture.assertEqual(rescore["counts"]["published"], 0)
        fixture.assertEqual(len(fixture.store.object_crop_results(ids)), 4 * len(records))
        return {"events": events, "crops": len(records), "suffix": suffix, "profile": profile,
                "burst": burst, "repeated": repeated, "suffix_pass": first, "idle": idle, "rescore": rescore}
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", type=int, default=64)
    parser.add_argument("--suffix", type=int, default=4096)
    parser.add_argument("--profile", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.events <= 512 or not 0 <= args.suffix <= 65536:
        parser.error("expected 1 to 512 events and 0 to 65536 unrelated embeddings")
    print(json.dumps(replay(args.events, args.suffix, args.profile), sort_keys=True))
