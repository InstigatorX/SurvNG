from __future__ import annotations

import json
import math
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import numpy as np

from survng.app.config import MediaStorageConfig, MediaStorageLocationConfig
from survng.app.events import EventStore
from survng.app.main_database import forget_startup_recovery
from survng.app.media_storage import MediaStorageRegistry


class EventStoreTest(unittest.TestCase):
    def test_detection_job_survives_store_recreation_and_expired_lease(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = EventStore(root)
            self.assertEqual(
                store.enqueue_detection_job(
                    job_id="job-1",
                    camera_id="gate",
                    dedupe_key="episode:7",
                    payload={"event_at": "2026-08-15T12:00:00+00:00"},
                ),
                "queued",
            )
            self.assertEqual(store.enqueue_detection_job(
                job_id="job-1",
                camera_id="gate",
                dedupe_key="episode:7",
                payload={"event_at": "2026-08-15T12:00:00+00:00"},
            ), "coalesced")
            claimed = store.claim_detection_job("gate", lease_seconds=1.0)
            self.assertEqual(claimed["payload"]["event_at"], "2026-08-15T12:00:00+00:00")

            recreated = EventStore(root)
            with recreated._connect_jobs() as connection:
                connection.execute(
                    "update detection_jobs set lease_expires_at = 0 where id = 'job-1'"
                )
            reclaimed = recreated.claim_detection_job("gate")
            self.assertEqual(reclaimed["id"], "job-1")
            self.assertEqual(reclaimed["attempts"], 2)
            recreated.complete_detection_job("job-1", 42)
            status = recreated.detection_job_status("gate")
            self.assertEqual(status["completed"], 1)
            self.assertEqual(status["oldest_age_ms"], 0.0)

    def test_detection_jobs_prioritize_newest_incident_over_restart_backlog(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            now = datetime.now(timezone.utc)
            older_created_at = (now - timedelta(hours=2)).isoformat()
            newer_created_at = (now - timedelta(hours=1)).isoformat()
            event_at = now.isoformat()
            for job_id in ("older", "newer"):
                self.assertEqual(
                    store.enqueue_detection_job(
                        job_id=job_id,
                        camera_id="gate",
                        dedupe_key=f"episode:{job_id}",
                        payload={"event_at": event_at},
                    ),
                    "queued",
                )
            with store._connect_jobs() as connection:
                connection.execute(
                    "update detection_jobs set created_at = ? where id = 'older'",
                    (older_created_at,),
                )
                connection.execute(
                    "update detection_jobs set created_at = ? where id = 'newer'",
                    (newer_created_at,),
                )

            claimed = store.claim_detection_job(
                "gate",
                maximum_age_seconds=86400.0,
            )

            self.assertEqual(claimed["id"], "newer")

    def test_detection_job_claim_reclaims_fresh_expired_lease_before_newer_queued(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            for job_id in ("zombie", "fresh"):
                self.assertEqual(
                    store.enqueue_detection_job(
                        job_id=job_id,
                        camera_id="gate",
                        dedupe_key=f"episode:{job_id}",
                        payload={"event_at": "2026-08-22T20:00:00+00:00"},
                    ),
                    "queued",
                )
            with store._connect_jobs() as connection:
                connection.execute(
                    "update detection_jobs set state = 'running', "
                    "lease_expires_at = 0, lease_owner = 'dead-worker' "
                    "where id = 'zombie'",
                )

            claimed = store.claim_detection_job("gate", lease_owner="refiner-a")

            self.assertEqual(claimed["id"], "zombie")
            self.assertEqual(claimed["attempts"], 1)

    def test_stale_queued_detection_jobs_become_terminal(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            store.enqueue_detection_job(
                job_id="stale", camera_id="gate", dedupe_key="episode:stale",
                payload={"event_at": "2026-08-22T19:00:00+00:00"},
            )
            with store._connect_jobs() as connection:
                connection.execute(
                    "update detection_jobs set created_at = ? where id = 'stale'",
                    ("2026-08-22T19:00:00+00:00",),
                )

            expired = store.expire_stale_detection_jobs(
                "gate", maximum_age_seconds=1.0,
            )

            self.assertEqual(expired, 1)
            self.assertIsNone(store.claim_detection_job("gate"))
            with store._connect_jobs() as connection:
                row = connection.execute(
                    "select state, last_error from detection_jobs where id = 'stale'"
                ).fetchone()
            self.assertEqual((row["state"], row["last_error"]), ("failed", "stale_refinement"))

    def test_completed_detection_jobs_are_outside_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            store.enqueue_detection_job(
                job_id="done", camera_id="gate", dedupe_key="episode:done",
                payload={"event_at": "2026-08-22T19:00:00+00:00"},
            )
            store.enqueue_detection_job(
                job_id="stale", camera_id="gate", dedupe_key="episode:stale",
                payload={"event_at": "2026-08-22T19:00:00+00:00"},
            )
            with store._connect_jobs() as connection:
                connection.execute(
                    "update detection_jobs set state='completed', created_at=? where id='done'",
                    ("2026-08-22T19:00:00+00:00",),
                )
                connection.execute(
                    "update detection_jobs set created_at=? where id='stale'",
                    ("2026-08-22T19:00:00+00:00",),
                )
                plan = connection.execute(
                    "explain query plan select id from detection_jobs "
                    "where camera_id=? and state in ('queued', 'running')",
                    ("gate",),
                ).fetchall()
            detail = " ".join(str(row[-1]) for row in plan)
            self.assertIn("idx_detection_jobs_claim", detail)
            self.assertIn("state", detail)
            self.assertEqual(store.expire_stale_detection_jobs("gate", maximum_age_seconds=1.0), 1)
            with store._connect_jobs() as connection:
                states = {
                    row["id"]: row["state"]
                    for row in connection.execute("select id, state from detection_jobs")
                }
            self.assertEqual(states, {"done": "completed", "stale": "failed"})

    def test_stale_expired_lease_does_not_block_fresh_detection_job(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            for job_id in ("zombie", "fresh"):
                store.enqueue_detection_job(
                    job_id=job_id,
                    camera_id="gate",
                    dedupe_key=f"episode:{job_id}",
                    payload={"event_at": "2026-08-22T20:00:00+00:00"},
                )
            with store._connect_jobs() as connection:
                connection.execute(
                    "update detection_jobs set state = 'running', "
                    "lease_expires_at = 0, lease_owner = 'dead-worker', "
                    "created_at = ? where id = 'zombie'",
                    ("2026-08-22T19:00:00+00:00",),
                )

            claimed = store.claim_detection_job(
                "gate",
                lease_owner="refiner-a",
                maximum_age_seconds=1.0,
            )

            self.assertEqual(claimed["id"], "fresh")
            with store._connect_jobs() as connection:
                row = connection.execute(
                    "select state, last_error from detection_jobs where id = 'zombie'"
                ).fetchone()
            self.assertEqual((row["state"], row["last_error"]), ("failed", "stale_refinement"))

    def test_security_work_ledger_is_separate_from_general_event_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            blocker = store._connect()
            blocker.execute("begin immediate")
            try:
                self.assertTrue(store.enqueue_motion_trigger(
                    job_id="trigger-1",
                    camera_id="gate",
                    payload={"score": np.float32(0.75)},
                ))
            finally:
                blocker.rollback()
                blocker.close()
            self.assertTrue(store.jobs_db_path.exists())
            with store._connect_jobs() as connection:
                self.assertEqual(connection.execute("pragma synchronous").fetchone()[0], 2)
                self.assertIsNone(connection.execute(
                    "select 1 from sqlite_master where type='table' "
                    "and name='ema_route_candidates'"
                ).fetchone())
            with store._connect() as connection:
                legacy = connection.execute(
                    "select count(*) from sqlite_master where type = 'table' "
                    "and name in ('detection_jobs', 'motion_trigger_jobs')"
                ).fetchone()[0]
            self.assertEqual(legacy, 0)

    def test_nonfinite_durable_job_payload_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            with self.assertRaises(ValueError):
                store.enqueue_motion_trigger(
                    job_id="trigger-1",
                    camera_id="gate",
                    payload={"score": float("nan")},
                )

    def test_motion_trigger_exact_retry_coalesces_but_occurrence_collision_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            payload = {
                "topic": "adaptive/visual_backup",
                "event_at": "2026-08-16T14:44:14+00:00",
                "episode_id": "gate:i1:g1:e3",
                "detection_intent_id": "gate:i1:g1:e3:request:1",
                "lifecycle_generation": 1,
                "retry_count": 0,
            }
            self.assertTrue(store.enqueue_motion_trigger(
                job_id="intent-1", camera_id="gate", payload=payload
            ))
            self.assertFalse(store.enqueue_motion_trigger(
                job_id="intent-1",
                camera_id="gate",
                payload={**payload, "retry_count": 1},
            ))
            with self.assertRaisesRegex(RuntimeError, "different occurrence"):
                store.enqueue_motion_trigger(
                    job_id="intent-1",
                    camera_id="gate",
                    payload={
                        **payload,
                        "event_at": "2026-08-16T14:45:14+00:00",
                    },
                )

    def test_route_motion_trigger_replay_is_idempotent_across_capture_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            route_id = "route:gate:lower-garage:53952"
            payload = {
                "topic": "adaptive/visual_backup",
                "event_at": "2026-08-22T18:10:01+00:00",
                "episode_id": route_id,
                "detection_intent_id": route_id,
                "lifecycle_generation": 4,
            }
            self.assertTrue(
                store.enqueue_motion_trigger(
                    job_id=route_id,
                    camera_id="gate",
                    payload=payload,
                )
            )
            # Same route identity with a later EMA capture time / worker
            # generation must coalesce instead of raising.
            self.assertFalse(
                store.enqueue_motion_trigger(
                    job_id=route_id,
                    camera_id="gate",
                    payload={
                        **payload,
                        "event_at": "2026-08-22T18:10:07+00:00",
                        "lifecycle_generation": 5,
                    },
                )
            )
            self.assertEqual(store.motion_trigger_status("gate"), {"queued": 1})
            with self.assertRaisesRegex(RuntimeError, "different occurrence"):
                store.enqueue_motion_trigger(
                    job_id=route_id,
                    camera_id="porch",
                    payload=payload,
                )
            other_route = "route:gate:lower-garage:53953"
            with self.assertRaisesRegex(RuntimeError, "different occurrence"):
                store.enqueue_motion_trigger(
                    job_id=route_id,
                    camera_id="gate",
                    payload={
                        **payload,
                        "episode_id": other_route,
                        "detection_intent_id": other_route,
                    },
                )
            # route:v2: identities remain distinct from legacy route: keys for
            # the same target/source/event tuple until an explicit migration
            # rewrites persisted jobs.
            migrated = "route:v2:gate:lower-garage:53952"
            self.assertTrue(
                store.enqueue_motion_trigger(
                    job_id=migrated,
                    camera_id="gate",
                    payload={
                        **payload,
                        "episode_id": migrated,
                        "detection_intent_id": migrated,
                    },
                )
            )
            self.assertEqual(store.motion_trigger_status("gate")["queued"], 2)

    def test_motion_trigger_lease_owner_prevents_stale_completion(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            store.enqueue_motion_trigger(
                job_id="trigger-1",
                camera_id="gate",
                payload={"topic": "onvif/motion"},
            )
            self.assertIsNotNone(store.claim_motion_trigger(
                "gate", "trigger-1", lease_owner="generation-a"
            ))
            self.assertIsNone(store.claim_motion_trigger(
                "gate", "trigger-1", lease_owner="generation-b"
            ))
            self.assertIsNone(store.fail_motion_trigger(
                "trigger-1", "stale failure", lease_owner="generation-b"
            ))
            store.complete_motion_trigger("trigger-1", lease_owner="generation-b")
            self.assertEqual(store.motion_trigger_status("gate"), {"running": 1})
            store.complete_motion_trigger("trigger-1", lease_owner="generation-a")
            self.assertEqual(store.motion_trigger_status("gate"), {})

    def test_idle_motion_trigger_poll_does_not_take_the_jobs_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            before = store.lock_wait_status()["jobs"]["acquisitions"]
            holder_ready = threading.Event()
            release_holder = threading.Event()

            def hold_jobs_lock() -> None:
                with store._jobs_lock:
                    holder_ready.set()
                    release_holder.wait(5.0)

            holder = threading.Thread(target=hold_jobs_lock)
            holder.start()
            try:
                self.assertTrue(holder_ready.wait(5.0))
                started = time.monotonic()
                for _ in range(5):
                    self.assertIsNone(store.claim_motion_trigger("gate", lease_owner="worker"))
                self.assertLess(time.monotonic() - started, 1.0)
            finally:
                release_holder.set()
                holder.join(5.0)
            self.assertEqual(
                store.lock_wait_status()["jobs"]["acquisitions"],
                before + 1,
            )
            store.enqueue_motion_trigger(
                job_id="trigger-1", camera_id="gate", payload={"topic": "onvif/motion"},
            )
            claimed = store.claim_motion_trigger("gate", lease_owner="worker")
            self.assertEqual(claimed["id"], "trigger-1")

    def test_motion_trigger_same_owner_cannot_reclaim_running_job(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            store.enqueue_motion_trigger(
                job_id="trigger-1",
                camera_id="gate",
                payload={"topic": "onvif/motion"},
            )
            self.assertIsNotNone(store.claim_motion_trigger(
                "gate", "trigger-1", lease_owner="generation-a"
            ))
            self.assertIsNone(store.claim_motion_trigger(
                "gate", "trigger-1", lease_owner="generation-a"
            ))

    def test_motion_trigger_retry_decision_and_update_are_one_lease_cas(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            first = EventStore(root)
            second = EventStore(root)
            first.enqueue_motion_trigger(
                job_id="trigger-1",
                camera_id="gate",
                payload={"topic": "onvif/motion"},
            )
            self.assertIsNotNone(first.claim_motion_trigger(
                "gate", "trigger-1", lease_owner="generation-a"
            ))
            with first._connect_jobs() as connection:
                connection.execute(
                    "update motion_trigger_jobs set lease_expires_at = 0 "
                    "where id = 'trigger-1'"
                )
            selected = threading.Event()
            release = threading.Event()
            competing_begin = threading.Event()
            original_connect = first._connect_jobs
            competing_connect = second._connect_jobs

            class PausingConnection:
                def __init__(self):
                    self.connection = original_connect()

                def __enter__(self):
                    self.connection.__enter__()
                    return self

                def __exit__(self, *args):
                    return self.connection.__exit__(*args)

                def execute(self, sql, parameters=()):
                    result = self.connection.execute(sql, parameters)
                    if sql.startswith("select attempts from motion_trigger_jobs"):
                        selected.set()
                        assert release.wait(1.0)
                    return result

            first._connect_jobs = PausingConnection  # type: ignore[method-assign]

            class ObservedConnection:
                def __init__(self):
                    self.connection = competing_connect()

                def __enter__(self):
                    self.connection.__enter__()
                    return self

                def __exit__(self, *args):
                    return self.connection.__exit__(*args)

                def execute(self, sql, parameters=()):
                    if sql == "begin immediate":
                        competing_begin.set()
                    return self.connection.execute(sql, parameters)

            second._connect_jobs = ObservedConnection  # type: ignore[method-assign]
            retry_result: list[bool | None] = []
            claim_result: list[dict | None] = []
            retry_thread = threading.Thread(target=lambda: retry_result.append(
                first.fail_motion_trigger(
                    "trigger-1", "detector failed", lease_owner="generation-a"
                )
            ))
            retry_thread.start()
            self.assertTrue(selected.wait(1.0))
            claim_thread = threading.Thread(target=lambda: claim_result.append(
                second.claim_motion_trigger(
                    "gate", "trigger-1", lease_owner="generation-b"
                )
            ))
            claim_thread.start()
            self.assertTrue(competing_begin.wait(1.0))
            release.set()
            retry_thread.join(1.0)
            claim_thread.join(1.0)

            self.assertFalse(retry_thread.is_alive())
            self.assertFalse(claim_thread.is_alive())
            self.assertEqual(retry_result, [True])
            self.assertEqual(claim_result, [None])
            self.assertEqual(first.motion_trigger_status("gate"), {"queued": 1})

    def test_route_watch_consumption_survives_store_recreation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = EventStore(root)

            self.assertFalse(store.route_watch_consumed("back-left", 44720))
            store.mark_route_watch_consumed("back-left", 44720)
            store.mark_route_watch_consumed("back-left", 44720)
            with store._connect_jobs() as connection:
                connection.execute(
                    "update route_watch_consumptions set consumed_at = ? "
                    "where target_camera_id = ? and source_event_id = ?",
                    ("2020-01-01T00:00:00+00:00", "back-left", 44720),
                )
            store.mark_route_watch_consumed("back-right", 44721)

            recreated = EventStore(root)
            self.assertFalse(recreated.route_watch_consumed("back-left", 44720))
            self.assertTrue(recreated.route_watch_consumed("back-right", 44721))

    def test_route_target_admission_is_durable_and_returns_canonical_event(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = EventStore(root)
            first = store.add_event(
                camera_id="upper-garage",
                kind="motion",
                detection_intent_id="route-direct",
                route_origin_camera_id="gate",
                route_origin_event_id=44720,
            )
            duplicate = store.add_event(
                camera_id="upper-garage",
                kind="motion",
                detection_intent_id="route-via-lower",
                route_origin_camera_id="gate",
                route_origin_event_id=44720,
            )

            self.assertTrue(first["created"])
            self.assertFalse(duplicate["created"])
            self.assertEqual(duplicate["id"], first["id"])
            with store._connect() as connection:
                count = connection.execute(
                    "select count(*) from events where camera_id = ?",
                    ("upper-garage",),
                ).fetchone()[0]
            self.assertEqual(count, 1)

            recreated = EventStore(root)
            self.assertTrue(recreated.route_target_admitted(
                "gate", 44720, "upper-garage"
            ))

    def test_route_target_admission_is_atomic_across_store_instances(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            stores = (EventStore(root), EventStore(root))
            barrier = threading.Barrier(2)
            outcomes: list[dict] = []

            def admit(index: int) -> None:
                barrier.wait()
                outcomes.append(stores[index].add_event(
                    camera_id="upper-garage",
                    kind="motion",
                    detection_intent_id=f"alternate-{index}",
                    route_origin_camera_id="gate",
                    route_origin_event_id=44720,
                ))

            threads = [threading.Thread(target=admit, args=(index,)) for index in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5.0)

            self.assertFalse(any(thread.is_alive() for thread in threads))
            self.assertEqual(len(outcomes), 2)
            self.assertEqual(sum(bool(item["created"]) for item in outcomes), 1)
            self.assertEqual(len({int(item["id"]) for item in outcomes}), 1)
            with stores[0]._connect() as connection:
                count = connection.execute(
                    "select count(*) from events where camera_id = ?",
                    ("upper-garage",),
                ).fetchone()[0]
            self.assertEqual(count, 1)

    def test_duplicate_route_admission_removes_unreferenced_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = EventStore(root)
            store.add_event(
                camera_id="upper-garage",
                kind="motion",
                detection_intent_id="route-direct",
                route_origin_camera_id="gate",
                route_origin_event_id=44720,
            )
            snapshot = root / "snapshots" / "upper-garage" / "alternate.webp"
            snapshot.parent.mkdir(parents=True)
            snapshot.write_bytes(b"alternate")

            duplicate = store.add_event(
                camera_id="upper-garage",
                kind="motion",
                snapshot_path=str(snapshot),
                detection_intent_id="route-via-lower",
                route_origin_camera_id="gate",
                route_origin_event_id=44720,
            )

            self.assertFalse(duplicate["created"])
            self.assertEqual(
                duplicate["canonical_detection_intent_id"],
                "route-direct",
            )
            self.assertFalse(snapshot.exists())

    def test_detection_job_lease_owner_prevents_stale_completion(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            store.enqueue_detection_job(
                job_id="job-1",
                camera_id="gate",
                dedupe_key="episode:1",
                payload={},
            )
            claimed = store.claim_detection_job(
                "gate", lease_owner="generation-a"
            )
            self.assertIsNotNone(claimed)
            store.complete_detection_job(
                "job-1", 10, lease_owner="generation-b"
            )
            status = store.detection_job_status("gate")
            self.assertEqual(status["running"], 1)
            self.assertGreaterEqual(status["oldest_age_ms"], 0.0)
            store.complete_detection_job(
                "job-1", 10, lease_owner="generation-a"
            )
            status = store.detection_job_status("gate")
            self.assertEqual(status["completed"], 1)
            self.assertEqual(status["oldest_age_ms"], 0.0)

    def test_detection_job_checkpoint_requires_the_current_lease(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = EventStore(root)
            original = {"event_at": "2026-09-05T12:00:00+00:00"}
            store.enqueue_detection_job(
                job_id="job-1",
                camera_id="gate",
                dedupe_key="episode:1",
                payload=original,
            )
            self.assertIsNotNone(store.claim_detection_job(
                "gate", lease_owner="generation-a"
            ))

            self.assertFalse(store.checkpoint_detection_job(
                "job-1",
                {**original, "refined_outcome": {"event_id": 42}},
                lease_owner="generation-b",
            ))
            with store._connect_jobs() as connection:
                row = connection.execute(
                    "select state, lease_owner, payload_json from detection_jobs "
                    "where id = 'job-1'"
                ).fetchone()
            self.assertEqual(row["state"], "running")
            self.assertEqual(row["lease_owner"], "generation-a")
            self.assertEqual(json.loads(row["payload_json"]), original)

            checkpoint = {**original, "refined_outcome": {"event_id": 42}}
            self.assertTrue(store.checkpoint_detection_job(
                "job-1", checkpoint, lease_owner="generation-a"
            ))
            replacement = EventStore(root)
            with replacement._connect_jobs() as connection:
                payload = json.loads(connection.execute(
                    "select payload_json from detection_jobs where id = 'job-1'"
                ).fetchone()["payload_json"])
            self.assertEqual(payload, checkpoint)

    def test_detection_intent_idempotently_links_one_event(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            created_at = "2026-08-15T12:00:00+00:00"
            first = store.add_event(
                "gate",
                "motion",
                created_at=created_at,
                detection_intent_id="intent-1",
            )
            replay = store.add_event(
                "gate",
                "motion",
                created_at=created_at,
                detection_intent_id="intent-1",
            )
            self.assertTrue(first["created"])
            self.assertFalse(replay["created"])
            self.assertEqual(first["id"], replay["id"])
            with store._connect() as connection:
                count = connection.execute("select count(*) from events").fetchone()[0]
            self.assertEqual(count, 1)

    def test_detection_job_collision_rejects_different_occurrence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            store.enqueue_detection_job(
                job_id="job-1",
                camera_id="gate",
                dedupe_key="intent:first",
                payload={"event_at": "2026-08-15T12:00:00+00:00"},
            )

            with self.assertRaisesRegex(RuntimeError, "different occurrence"):
                store.enqueue_detection_job(
                    job_id="job-1",
                    camera_id="gate",
                    dedupe_key="intent:first",
                    payload={"event_at": "2026-08-16T12:00:00+00:00"},
                )
            with self.assertRaisesRegex(RuntimeError, "different occurrence"):
                store.enqueue_detection_job(
                    job_id="job-2",
                    camera_id="gate",
                    dedupe_key="intent:first",
                    payload={"event_at": "2026-08-15T12:00:00+00:00"},
                )

    def test_detection_job_retry_metadata_does_not_change_occurrence_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            payload = {
                "topic": "adaptive/visual_backup",
                "event_at": "2026-08-16T14:44:14+00:00",
                "qualification": {"detection_intent_id": "intent-1", "retry_count": 0},
                "initial_outcome": {"processing_timing": {"queue_wait_ms": 20}},
                "require_eligible_object": True,
                "require_motion_correlation": True,
            }
            self.assertEqual(store.enqueue_detection_job(
                job_id="job-1",
                camera_id="gate",
                dedupe_key="intent:intent-1",
                payload=payload,
            ), "queued")
            self.assertEqual(store.enqueue_detection_job(
                job_id="job-1",
                camera_id="gate",
                dedupe_key="intent:intent-1",
                payload={
                    **payload,
                    "qualification": {
                        "detection_intent_id": "intent-1",
                        "retry_count": 1,
                    },
                    "initial_outcome": {
                        "processing_timing": {"queue_wait_ms": 45},
                    },
                },
            ), "coalesced")

    def test_route_detection_job_replay_ignores_capture_time_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            route_id = "route:lower-garage:upper-garage:57986"
            payload = {
                "topic": "adaptive/visual_backup",
                "event_at": "2026-08-27T23:40:23.987714+00:00",
                "qualification": {"detection_intent_id": route_id},
                "existing_event_id": None,
                "require_eligible_object": True,
                "require_motion_correlation": True,
            }
            self.assertEqual(store.enqueue_detection_job(
                job_id="job-1",
                camera_id="lower-garage",
                dedupe_key=f"intent:{route_id}",
                payload=payload,
            ), "queued")
            self.assertEqual(store.enqueue_detection_job(
                job_id="job-1",
                camera_id="lower-garage",
                dedupe_key=f"intent:{route_id}",
                payload={
                    **payload,
                    "event_at": "2026-08-27T23:40:26.359163+00:00",
                },
            ), "coalesced")

            with self.assertRaisesRegex(RuntimeError, "different occurrence"):
                store.enqueue_detection_job(
                    job_id="job-1",
                    camera_id="lower-garage",
                    dedupe_key=f"intent:{route_id}",
                    payload={
                        **payload,
                        "event_at": "2026-08-27T23:40:26.359163+00:00",
                        "require_motion_correlation": False,
                    },
                )

    def test_route_detection_job_coalesces_a_later_batch_with_another_topic(self) -> None:
        # Gate 2026-12-21: an active follow-up coalesced with the route trigger
        # and enqueued under the route intent; a second qualification of the
        # same watch, alone in its batch, arrived as a visual backup.
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            route_id = "route:gate:lower-garage:213868"
            first = {
                "topic": "adaptive/active_followup",
                "event_at": "2026-12-22T00:19:02.301675+00:00",
                "qualification": {"detection_intent_id": route_id},
                "existing_event_id": None,
                "require_eligible_object": True,
                "require_motion_correlation": True,
            }
            def enqueue(*, payload):
                return store.enqueue_detection_job(
                    job_id="job-1",
                    camera_id="gate",
                    dedupe_key=f"intent:{route_id}",
                    payload=payload,
                )

            self.assertEqual(enqueue(payload=first), "queued")
            later = {
                **first,
                "topic": "adaptive/visual_backup",
                "event_at": "2026-12-22T00:19:03.094795+00:00",
            }
            self.assertEqual(enqueue(payload=later), "coalesced")
            with self.assertRaisesRegex(RuntimeError, "different occurrence"):
                enqueue(payload={**later, "require_eligible_object": False})
            with self.assertRaisesRegex(RuntimeError, "different occurrence"):
                enqueue(payload={**later, "existing_event_id": 213874})
            # Only adaptive (EMA) topics are presentation; a camera notice is not.
            with self.assertRaisesRegex(RuntimeError, "different occurrence"):
                enqueue(payload={
                    **later, "topic": "tns1:RuleEngine/MyRuleDetector/VehicleDetect",
                })
            # Outside route provenance a topic change remains a collision.
            intent = "gate:episode:g1:e1:request:1"
            other = {**first, "qualification": {"detection_intent_id": intent}}
            self.assertEqual(store.enqueue_detection_job(
                job_id="job-2", camera_id="gate",
                dedupe_key=f"intent:{intent}", payload=other,
            ), "queued")
            with self.assertRaisesRegex(RuntimeError, "different occurrence"):
                store.enqueue_detection_job(
                    job_id="job-2", camera_id="gate",
                    dedupe_key=f"intent:{intent}",
                    payload={**other, "topic": "adaptive/visual_backup"},
                )

    def test_event_refinement_is_prioritized_and_outlives_stale_route_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            now = datetime.now(timezone.utc)
            old_created_at = (now - timedelta(seconds=30)).isoformat()
            route_id = "route:lower-garage:upper-garage:62306"
            probe = {
                "event_at": now.isoformat(),
                "existing_event_id": None,
                "qualification": {"detection_intent_id": route_id},
            }
            event = {**probe, "existing_event_id": 62310}
            store.enqueue_detection_job(
                job_id="probe",
                camera_id="lower-garage",
                dedupe_key=f"intent:{route_id}",
                payload=probe,
            )
            store.enqueue_detection_job(
                job_id="event",
                camera_id="lower-garage",
                dedupe_key="event:62310",
                payload=event,
            )
            with store._connect_jobs() as connection:
                connection.execute(
                    "update detection_jobs set created_at = ?",
                    (old_created_at,),
                )

            expired = store.expire_stale_detection_jobs(
                "lower-garage",
                maximum_age_seconds=20.0,
                event_maximum_age_seconds=60.0,
            )
            claimed = store.claim_detection_job(
                "lower-garage",
                maximum_age_seconds=20.0,
                event_maximum_age_seconds=60.0,
            )

            self.assertEqual(expired, 1)
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed["id"], "event")
            with store._connect_jobs() as connection:
                probe_state = connection.execute(
                    "select state, last_error from detection_jobs where id = 'probe'"
                ).fetchone()
            self.assertEqual(
                (probe_state["state"], probe_state["last_error"]),
                ("failed", "stale_refinement"),
            )

    def test_fresh_security_probe_claims_before_event_and_legacy_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            event_at = datetime.now(timezone.utc).isoformat()
            payloads = {
                "probe": {"event_at": event_at, "existing_event_id": None, "qualification": {}},
                "event": {"event_at": event_at, "existing_event_id": 7, "qualification": {}},
                "discovery": {"event_at": event_at, "existing_event_id": None,
                              "qualification": {"scene_discovery": True}},
            }
            # Newest first would otherwise win: enqueue the probe earliest.
            for job_id in ("probe", "event", "discovery"):
                store.enqueue_detection_job(
                    job_id=job_id, camera_id="gate", dedupe_key=f"intent:{job_id}",
                    payload=payloads[job_id],
                )
            order = []
            for _ in range(3):
                claimed = store.claim_detection_job(
                    "gate", maximum_age_seconds=20.0, event_maximum_age_seconds=60.0,
                    lease_owner="worker",
                )
                order.append(claimed["id"])
                store.complete_detection_job(claimed["id"], None, lease_owner="worker")
            self.assertEqual(order, ["probe", "event", "discovery"])

    def test_busy_worker_claims_competing_jobs_before_their_deadlines(self) -> None:
        # Slots are times the same worker becomes free. The 20 s probe and
        # 60 s event windows limit when a claim can start, not when it ends.
        with tempfile.TemporaryDirectory() as tmpdir, patch("survng.app.event_store.jobs.time") as clock:
            store = EventStore(Path(tmpdir))
            start = 1_800_000_000
            for camera, events, watches, slots in (
                # Both independent watches expire before the third turn.
                ("watches-first", (0,), (31, 34), (40, 48, 56)),
                # The watch has waited 11 s but the linked event expires first.
                ("event-first", (0,), (46,), (57, 61)),
                # No probes are waiting. Both older events need a turn.
                ("events-only", (0, 1, 50), (), (54, 58, 62)),
            ):
                with self.subTest(camera=camera):
                    for tick in (*events, *watches):
                        clock.time.return_value = start + tick
                        job = f"{camera}-{tick}"
                        payload = (
                            {"existing_event_id": tick + 1} if tick in events
                            else {"qualification": {"detection_intent_id": f"route:{tick}"}}
                        )
                        store.enqueue_detection_job(job_id=job, camera_id=camera, dedupe_key=job, payload=payload)
                    for tick in slots:
                        clock.time.return_value = start + tick
                        claim = store.claim_detection_job(camera, lease_owner="worker", event_maximum_age_seconds=60)
                        self.assertIsNotNone(claim)
                        self.assertTrue(store.complete_detection_job(
                            claim["id"], claim["payload"].get("existing_event_id"), lease_owner="worker",
                        ))
                    self.assertEqual(store.detection_job_status(camera)["completed"], len(slots))

    def test_busy_worker_breaks_equal_claim_deadlines_in_favor_of_probes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, patch("survng.app.event_store.jobs.time") as clock:
            store = EventStore(Path(tmpdir))
            start = 1_800_000_000.0006  # SQLite's date functions round this up to 1 ms.
            clock.time.return_value = start
            for job, ready in (("later", 15), ("first", 0), ("second", 1)):
                store.enqueue_detection_job(
                    job_id=job, camera_id="gate", dedupe_key=job,
                    payload={"existing_event_id": 7, "evidence_ready_epoch": start + ready},
                    available_at=start + ready,
                )
            order = []
            for i in (39, 40, 41, 42, 43, 44, 55):
                clock.time.return_value = start + i
                if i in (39, 40, 41, 55):
                    store.enqueue_detection_job(
                        job_id=str(i), camera_id="gate", dedupe_key=str(i), payload={},
                    )
                claim = store.claim_detection_job(
                    "gate", maximum_age_seconds=20, event_maximum_age_seconds=60, lease_owner="worker",
                )
                if claim:
                    order.append(claim["id"])
                    store.complete_detection_job(claim["id"], None, lease_owner="worker")
            # At 40 and 41 the new probes tie the first and second deadlines.
            self.assertEqual(order, ["39", "40", "first", "41", "second", "later", "55"])
            self.assertEqual(store.detection_job_status("gate")["completed"], 7)

    def test_paused_event_gets_its_turn_when_later_frames_are_ready(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, patch("survng.app.event_store.jobs.time") as clock:
            store = EventStore(Path(tmpdir))
            start = 1_800_000_000
            clock.time.return_value = start
            store.enqueue_detection_job(
                job_id="event", camera_id="drive", dedupe_key="event",
                payload={"existing_event_id": 7, "evidence_ready_epoch": start},
            )
            first = store.claim_detection_job("drive", lease_owner="worker", event_maximum_age_seconds=60)
            self.assertEqual(first["id"], "event")
            clock.time.return_value = start + 1.6
            resumed = {**first["payload"], "evidence_ready_epoch": start + 3,
                       "qualification": {"refinement_resume_stage": 1}}
            self.assertTrue(store.reschedule_detection_job(
                "event", resumed, available_at=start + 3, lease_owner="worker",
            ))

            # The worker becomes free in the event's final window with a fresh route due.
            clock.time.return_value = start + 58
            store.enqueue_detection_job(
                job_id="route", camera_id="drive", dedupe_key="route",
                payload={"qualification": {"detection_intent_id": "route:crossing"}},
            )
            order = []
            for tick in (59, 63):
                clock.time.return_value = start + tick
                claim = store.claim_detection_job("drive", lease_owner="worker", event_maximum_age_seconds=60)
                self.assertIsNotNone(claim)
                order.append(claim["id"])
                store.complete_detection_job(claim["id"], claim["payload"].get("existing_event_id"), lease_owner="worker")
            self.assertEqual(order, ["event", "route"])

    def test_expired_zero_attempt_evidence_separates_deferred_from_unclaimed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, patch("survng.app.event_store.jobs.time") as clock:
            store = EventStore(Path(tmpdir))
            start = time.time()
            clock.time.return_value = start
            for job in ("returned", "untouched"):
                store.enqueue_detection_job(
                    job_id=job, camera_id="gate", dedupe_key=job, payload={"existing_event_id": 8},
                )
                if job == "returned":
                    store.claim_detection_job("gate", lease_owner="worker")
                    store.defer_detection_job(job, lease_owner="worker")
            clock.time.return_value = start + 61
            self.assertEqual(store.expire_stale_detection_jobs("gate", maximum_age_seconds=20, event_maximum_age_seconds=60), 2)
            status = store.detection_job_status("gate")
            self.assertEqual(status["stale_event_unclaimed"], 1)
            self.assertEqual(status["stale_event_released"], 1)

    def test_continuous_new_events_cannot_starve_older_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, patch("survng.app.event_store.jobs.time") as clock:
            store = EventStore(Path(tmpdir))
            start = 1_800_000_000.0006  # Must enter the final window without rounding up.
            order = []
            for tick in (0, 39, 40, 45, 50, 55, 60):
                clock.time.return_value = start + tick
                store.enqueue_detection_job(
                    job_id=str(tick), camera_id="gate", dedupe_key=str(tick), payload={"existing_event_id": 7},
                )
                if tick:
                    claim = store.claim_detection_job(
                        "gate", maximum_age_seconds=20, event_maximum_age_seconds=60, lease_owner="worker",
                    )
                    order.append(claim["id"])
                    store.complete_detection_job(claim["id"], None, lease_owner="worker")
            self.assertEqual(order[:2], ["39", "0"])
            self.assertNotIn("failed", store.detection_job_status("gate"))

    def test_reclaim_precedes_queued_work_then_deadlines_apply(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, patch("survng.app.event_store.jobs.time") as clock:
            store = EventStore(Path(tmpdir))
            start = time.time()
            for tick in (0, 1, 42):
                clock.time.return_value = start + tick
                store.enqueue_detection_job(
                    job_id=str(tick), camera_id="gate", dedupe_key=str(tick),
                    payload={"existing_event_id": 7} if tick < 42 else {},
                )
            order = []
            for tick in (42, 44, 46, 48):
                clock.time.return_value = start + tick
                claim = store.claim_detection_job(
                    "gate", maximum_age_seconds=20, event_maximum_age_seconds=60,
                    lease_owner=str(tick), lease_seconds=1,
                )
                order.append(claim["id"])
                if tick != 42:
                    store.complete_detection_job(claim["id"], None, lease_owner=str(tick))
            self.assertEqual(order, ["0", "0", "1", "42"])

    def test_busy_worker_recovers_displaced_probes_before_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, patch("survng.app.event_store.jobs.time") as clock:
            store = EventStore(Path(tmpdir))
            start = time.time()
            clock.time.return_value = start
            store.enqueue_detection_job(job_id="event", camera_id="gate", dedupe_key="event",
                                        payload={"existing_event_id": 7})
            for tick in (1, 11, 21, 31, 41, 51, 61, 65):
                clock.time.return_value = start + tick
                if tick < 65:
                    store.enqueue_detection_job(
                        job_id=str(tick), camera_id="gate", dedupe_key=str(tick), payload={},
                    )
                claim = store.claim_detection_job(
                    "gate", maximum_age_seconds=20, event_maximum_age_seconds=60, lease_owner="worker",
                )
                if claim:
                    store.complete_detection_job(claim["id"], None, lease_owner="worker")
            self.assertEqual(store.detection_job_status("gate")["completed"], 8)

    def test_aging_security_probe_survives_turn_rotation_with_time_for_both(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, patch("survng.app.event_store.jobs.time") as clock:
            store = EventStore(Path(tmpdir))
            start = 1_800_000_000

            def enqueue(name, tick, payload):
                clock.time.return_value = start + tick
                key = f"{camera}-{name}"
                store.enqueue_detection_job(
                    job_id=key, camera_id=camera, dedupe_key=name, payload=payload,
                )

            def claim(tick):
                clock.time.return_value = start + tick
                row = store.claim_detection_job(
                    camera, lease_owner="worker", maximum_age_seconds=20, event_maximum_age_seconds=60,
                )
                if row is None:
                    return None
                self.assertTrue(store.complete_detection_job(row["id"], None, lease_owner="worker"))
                return row["dedupe_key"]

            route = {"qualification": {"detection_intent_id": "route:a"}}
            other = {"qualification": {"detection_intent_id": "route:b"}}
            for name, first, rival, intervening in (
                ("route-after-event", route, {}, {"existing_event_id": 1}),
                ("route-after-checkpoint", route, {}, {"refined_outcome": {}}),
                ("same-watch", route, other, None),
                ("ordinary", {}, route, None),
            ):
                for arrival in (9, 19):
                    camera = f"{name}-{arrival}"
                    with self.subTest(camera=camera):
                        enqueue("initial", 0, first)
                        self.assertEqual(claim(0), "initial")
                        if intervening is not None:
                            enqueue("middle", 0.5, intervening)
                            self.assertEqual(claim(0.5), "middle")
                        enqueue("first", 1, first)
                        enqueue("rival", arrival, rival)
                        # At t=20 the rival is aging or fresh. It can wait
                        # until 22 in either case, but the first expires at 21.
                        self.assertEqual([claim(20), claim(22)], ["first", "rival"])
                        self.assertNotIn("failed", store.detection_job_status(camera))

    def test_rolled_back_claim_preserves_probe_rotation_at_equal_deadlines(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, patch("survng.app.event_store.jobs.time") as clock:
            store = EventStore(Path(tmpdir))
            start = 1_800_000_000
            clock.time.return_value = start
            route = {"qualification": {"detection_intent_id": "route:entry"}}
            for name, payload in (("route", route), ("notice", {})):
                store.enqueue_detection_job(job_id=name, camera_id="gate", dedupe_key=name, payload=payload)
            connect = store._connect_jobs

            def reject_commit():
                connection = connect()
                connection.set_authorizer(
                    lambda opcode, operation, *_: sqlite3.SQLITE_DENY
                    if opcode == sqlite3.SQLITE_TRANSACTION and operation == "COMMIT" else sqlite3.SQLITE_OK
                )
                return connection

            clock.time.return_value = start + 1
            with patch.object(store, "_connect_jobs", reject_commit), self.assertRaises(sqlite3.DatabaseError):
                store.claim_detection_job("gate", event_maximum_age_seconds=60)
            clock.time.return_value = start + 2
            retry = store.claim_detection_job("gate", event_maximum_age_seconds=60)
            self.assertEqual((retry["id"], retry["attempts"]), ("route", 1))

    def test_stale_status_seeks_only_linked_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            statements: list[str] = []
            connect = store._connect_jobs

            def traced():
                connection = connect()
                connection.set_trace_callback(statements.append)
                return connection

            with patch.object(store, "_connect_jobs", traced):
                status = store.detection_job_status("gate")
            self.assertEqual(status["stale_event_unclaimed"], 0)
            sql = next(stmt for stmt in statements if "count(released_at)" in stmt)
            with connect() as connection:
                plan = [row[3] for row in connection.execute("explain query plan " + sql)]
            self.assertTrue(any("SEARCH" in row and "idx_detection_jobs_stale_event" in row
                                for row in plan), plan)

    def test_newer_checkpoint_must_not_take_a_live_probe_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, patch("survng.app.event_store.jobs.time") as clock:
            store = EventStore(Path(tmpdir))
            for tick, payload in [(0, {}), (1, {"refined_outcome": {"event_id": 1}})]:
                clock.time.return_value = 1_800_000_000 + tick
                store.enqueue_detection_job(job_id=str(tick), camera_id="gate",
                                            dedupe_key=str(tick), payload=payload)
            claim = store.claim_detection_job("gate", event_maximum_age_seconds=60)
            self.assertEqual(claim["id"], "0")

    def test_probe_priority_uses_evidence_freshness_not_retry_time(self) -> None:
        for action in ("defer", "retry", "later_evidence"):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as tmpdir, patch(
                "survng.app.event_store.jobs.time",
            ) as clock:
                store = EventStore(Path(tmpdir))
                start = 1_800_000_000
                for tick, payload in [(0, {"existing_event_id": 1}), (24, {})]:
                    clock.time.return_value = start + tick
                    store.enqueue_detection_job(job_id=str(tick), camera_id="gate",
                                                dedupe_key=str(tick), payload=payload)
                clock.time.return_value = start + 39
                probe = store.claim_detection_job("gate", lease_owner="worker", event_maximum_age_seconds=60)
                self.assertEqual(probe["id"], "24")
                clock.time.return_value = start + 40
                if action == "defer":
                    self.assertTrue(store.defer_detection_job("24", lease_owner="worker"))
                elif action == "retry":
                    self.assertTrue(store.retry_detection_job("24", "recording_not_ready", lease_owner="worker"))
                else:
                    self.assertTrue(store.reschedule_detection_job(
                        "24", {"evidence_ready_epoch": start + 41}, available_at=start + 41, lease_owner="worker",
                    ))
                clock.time.return_value = start + 42
                claim = store.claim_detection_job("gate", lease_owner="worker", event_maximum_age_seconds=60)
                self.assertEqual(claim["id"], "0" if action == "later_evidence" else "24")
                store.complete_detection_job(claim["id"], None, lease_owner="worker")
                clock.time.return_value = start + 45
                other = store.claim_detection_job("gate", event_maximum_age_seconds=60)
                self.assertEqual(other["id"], "24" if action == "later_evidence" else "0")

    def test_job_expiring_during_writer_wait_is_not_claimed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, patch("survng.app.event_store.jobs.time") as clock:
            store = EventStore(Path(tmpdir))
            start = 1_800_000_000
            clock.time.return_value = start
            store.enqueue_detection_job(job_id="probe", camera_id="gate", dedupe_key="probe", payload={})
            clock.time.return_value = start + 19.9
            connect = store._connect_jobs

            def after_writer_wait():
                connection = connect()
                connection.set_trace_callback(
                    lambda sql: setattr(clock.time, "return_value", start + 20.1)
                    if sql.lower() == "begin immediate" else None
                )
                return connection

            with patch.object(store, "_connect_jobs", after_writer_wait):
                self.assertIsNone(store.claim_detection_job("gate", event_maximum_age_seconds=60))
            self.assertEqual(store.detection_job_status("gate")["failed"], 1)

    def test_checkpoint_completion_cannot_take_aging_probe_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, patch("survng.app.event_store.jobs.time") as clock:
            store = EventStore(Path(tmpdir))
            start = time.time()
            clock.time.return_value = start
            store.enqueue_detection_job(
                job_id="completion", camera_id="gate", dedupe_key="completion",
                payload={"refined_outcome": {"event_id": 1}},
            )
            clock.time.return_value = start + 42
            store.enqueue_detection_job(job_id="probe", camera_id="gate", dedupe_key="probe", payload={})
            row = store.claim_detection_job("gate", maximum_age_seconds=20, event_maximum_age_seconds=60)
            self.assertEqual(row["id"], "probe")

    def test_job_waits_for_evidence_and_freshness_counts_from_readiness(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            now = time.time()
            event_at = datetime.now(timezone.utc).isoformat()
            store.enqueue_detection_job(
                job_id="pending", camera_id="gate", dedupe_key="intent:pending",
                payload={"event_at": event_at, "qualification": {},
                         "evidence_ready_epoch": now + 30.0},
                available_at=now + 30.0,
            )
            self.assertFalse(store.has_due_detection_job("gate"))
            self.assertIsNone(store.claim_detection_job("gate", maximum_age_seconds=20.0))
            store.enqueue_detection_job(
                job_id="late", camera_id="gate", dedupe_key="intent:late",
                payload={"event_at": event_at, "qualification": {},
                         "evidence_ready_epoch": now - 5.0},
            )
            with store._connect_jobs() as connection:
                connection.execute(
                    "update detection_jobs set created_at = ?, available_at = ?",
                    ((datetime.now(timezone.utc) - timedelta(seconds=25)).isoformat(), now - 1.0),
                )
            # Both were admitted 25s ago; only the one whose evidence has been
            # ready for longer than the 20s window is stale.
            expired = store.expire_stale_detection_jobs("gate", maximum_age_seconds=20.0)
            self.assertEqual(expired, 0)
            with store._connect_jobs() as connection:
                connection.execute(
                    "update detection_jobs set payload_json = json_set(payload_json, "
                    "'$.evidence_ready_epoch', ?) where id = 'late'", (now - 21.0,),
                )
            self.assertEqual(store.expire_stale_detection_jobs("gate", maximum_age_seconds=20.0), 1)
            claimed = store.claim_detection_job("gate", maximum_age_seconds=20.0)
            self.assertEqual(claimed["id"], "pending")

    def test_detection_job_pruning_is_bounded_and_preserves_active_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            for index in range(4):
                store.enqueue_detection_job(
                    job_id=f"job-{index}",
                    camera_id="gate",
                    dedupe_key=f"intent:{index}",
                    payload={"event_at": f"2026-08-0{index + 1}T12:00:00+00:00"},
                )
            with store._connect_jobs() as connection:
                connection.execute(
                    "update detection_jobs set state='completed', "
                    "updated_at='2026-01-01T00:00:00+00:00' where id in ('job-0','job-1')"
                )
                connection.execute(
                    "update detection_jobs set state='failed', "
                    "updated_at='2026-01-01T00:00:00+00:00' where id='job-2'"
                )

            self.assertEqual(store.prune_detection_jobs(limit=2, force=True), 2)
            self.assertEqual(store.prune_detection_jobs(limit=2, force=True), 1)
            status = store.detection_job_status("gate")
            self.assertEqual(status["queued"], 1)
            self.assertGreaterEqual(status["oldest_age_ms"], 0.0)

    def test_discovery_history_prunes_sooner_and_backlogs_drain_quickly(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            seven_hours_ago = (
                datetime.now(timezone.utc) - timedelta(hours=7)
            ).isoformat()
            for index, discovery in enumerate((True, True, True, False)):
                store.enqueue_detection_job(
                    job_id=f"job-{index}",
                    camera_id="gate",
                    dedupe_key=f"intent:{index}",
                    payload={
                        "event_at": f"2026-08-0{index + 1}T12:00:00+00:00",
                        "qualification": {"scene_discovery": discovery},
                    },
                )
            with store._connect_jobs() as connection:
                connection.execute(
                    "update detection_jobs set state='completed', updated_at=?",
                    (seven_hours_ago,),
                )

            self.assertEqual(store.prune_detection_jobs(limit=2), 2)
            # A full batch reschedules after the backlog interval, not the hour.
            self.assertEqual(store.prune_detection_jobs(limit=2), 0)
            store._next_detection_job_prune_monotonic -= 61.0
            self.assertEqual(store.prune_detection_jobs(limit=2), 1)
            store._next_detection_job_prune_monotonic -= 61.0
            self.assertEqual(store.prune_detection_jobs(limit=2), 0)
            with store._connect_jobs() as connection:
                remaining = [row["id"] for row in connection.execute(
                    "select id from detection_jobs"
                )]
            self.assertEqual(remaining, ["job-3"])

    def test_disabled_camera_queue_is_cleared_but_finished_inference_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            for job_id, camera_id, extra in (
                ("gate-new", "gate", {}),
                ("gate-done", "gate", {"refined_outcome": {"event_id": 5}}),
                ("yard-new", "yard", {}),
            ):
                store.enqueue_detection_job(
                    job_id=job_id, camera_id=camera_id, dedupe_key=job_id,
                    payload={"event_at": "2026-08-01T12:00:00+00:00", **extra},
                )
            self.assertEqual(store.cancel_queued_detection_jobs("gate"), 1)
            self.assertEqual(store.detection_job_status("gate")["queued"], 1)
            self.assertEqual(store.detection_job_status("gate")["failed"], 1)
            self.assertEqual(store.detection_job_status("yard")["queued"], 1)

    def test_detection_intent_collision_rejects_different_event_occurrence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            store.add_event(
                "gate",
                "motion",
                created_at="2026-08-15T12:00:00+00:00",
                detection_intent_id="intent-1",
            )

            with self.assertRaisesRegex(RuntimeError, "different occurrence"):
                store.add_event(
                    "gate",
                    "motion",
                    created_at="2026-08-16T12:00:00+00:00",
                    detection_intent_id="intent-1",
                )

    def test_route_admission_resolves_before_intent_occurrence_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            first = store.add_event(
                "gate", "motion",
                created_at="2026-08-28T13:26:50+00:00",
                detection_intent_id="route:gate:back-left:58395",
                route_origin_camera_id="back-left",
                route_origin_event_id=58395,
            )
            replay = store.add_event(
                "gate", "motion",
                created_at="2026-08-28T13:27:04+00:00",
                detection_intent_id="route:gate:back-left:58395",
                route_origin_camera_id="back-left",
                route_origin_event_id=58395,
            )
            self.assertFalse(replay["created"])
            self.assertEqual(replay["id"], first["id"])

    def test_motion_trigger_lease_is_not_stolen_by_store_recreation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = EventStore(root)
            store.enqueue_motion_trigger(
                job_id="trigger-1",
                camera_id="gate",
                payload={"topic": "onvif/motion"},
            )
            self.assertIsNotNone(store.claim_motion_trigger("gate"))
            concurrent = EventStore(root)
            self.assertIsNone(concurrent.claim_motion_trigger("gate"))
            store.release_motion_trigger("trigger-1")
            self.assertIsNotNone(concurrent.claim_motion_trigger("gate"))

    def test_motion_trigger_poison_job_reaches_explicit_terminal_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            store.enqueue_motion_trigger(
                job_id="trigger-1",
                camera_id="gate",
                payload={"topic": "onvif/motion"},
            )
            for attempt in range(1, 6):
                if attempt > 1:
                    with store._connect_jobs() as connection:
                        connection.execute(
                            "update motion_trigger_jobs set available_at = 0 "
                            "where id = 'trigger-1'"
                        )
                self.assertIsNotNone(
                    store.claim_motion_trigger("gate", "trigger-1")
                )
                retrying = store.fail_motion_trigger("trigger-1", "detector failed")
                self.assertEqual(retrying, attempt < 5)
            self.assertEqual(store.motion_trigger_status("gate"), {"failed": 1})
            self.assertIsNone(store.claim_motion_trigger("gate"))

    def test_snapshot_reference_lookup_uses_motion_audit_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            with store._connect() as conn:
                plan = " ".join(
                    str(row[3]) for row in conn.execute(
                        "explain query plan select 1 from motion_audits where snapshot_path = ?",
                        ("snapshots/gate/a.webp",),
                    )
                )
            self.assertIn("idx_motion_audits_snapshot", plan)

    def test_snapshot_size_backfill_yields_writer_between_bounded_batches(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = EventStore(root)
            for index in range(5):
                snapshot = root / "snapshots" / "gate" / f"legacy-{index}.webp"
                snapshot.parent.mkdir(parents=True, exist_ok=True)
                snapshot.write_bytes(f"snapshot-{index}".encode())
                store.add_event(
                    camera_id="gate",
                    kind="object",
                    snapshot_path=str(snapshot),
                )
            with store._connect() as connection:
                connection.execute("update events set snapshot_size_bytes = 0")

            original_connect = store._connect
            connection_count = 0

            def counted_connect():
                nonlocal connection_count
                connection_count += 1
                return original_connect()

            store._connect = counted_connect  # type: ignore[method-assign]
            updated = store.migrate_snapshot_sizes(limit=5, write_batch_size=2)

            self.assertEqual(updated, 5)
            # One read, three independently committed size batches, and one
            # checked-path transaction keep ordinary writers from waiting on
            # the filesystem migration.
            self.assertEqual(connection_count, 5)
            with original_connect() as connection:
                sizes = connection.execute(
                    "select snapshot_size_bytes from events order by id"
                ).fetchall()
            self.assertTrue(all(int(row[0]) > 0 for row in sizes))

    def test_missing_snapshot_cohort_does_not_starve_later_size_backfill(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = EventStore(root)
            snapshots = root / "snapshots" / "gate"
            snapshots.mkdir(parents=True)
            for index in range(3):
                store.add_event(
                    camera_id="gate",
                    kind="object",
                    snapshot_path=str(snapshots / f"missing-{index}.webp"),
                )
            for index in range(2):
                snapshot = snapshots / f"present-{index}.webp"
                snapshot.write_bytes(f"present-{index}".encode())
                store.add_event(
                    camera_id="gate",
                    kind="object",
                    snapshot_path=str(snapshot),
                )
            with store._connect() as connection:
                connection.execute("update events set snapshot_size_bytes = 0")

            self.assertEqual(store.migrate_snapshot_sizes(limit=3), 0)
            self.assertEqual(store.migrate_snapshot_sizes(limit=3), 2)
            with store._connect() as connection:
                rows = connection.execute(
                    "select snapshot_path, snapshot_size_bytes from events order by id"
                ).fetchall()
            self.assertTrue(all(int(row["snapshot_size_bytes"]) == 0 for row in rows[:3]))
            self.assertTrue(all(int(row["snapshot_size_bytes"]) > 0 for row in rows[3:]))

            # Exhausting the cohort resets the cursor; the next empty full
            # pass idles instead of rescanning every maintenance tick.
            self.assertEqual(store.migrate_snapshot_sizes(limit=3), 0)
            self.assertEqual(store.migrate_snapshot_sizes(limit=3), 0)
            late = snapshots / "late.webp"
            late.write_bytes(b"late")
            late_event = store.add_event(camera_id="gate", kind="object", snapshot_path=str(late))
            with store._connect() as connection:
                connection.execute(
                    "update events set snapshot_size_bytes = 0 where id = ?",
                    (late_event["id"],),
                )
            with patch.object(store, "_connect", side_effect=AssertionError("scanned")):
                self.assertEqual(store.migrate_snapshot_sizes(limit=3), 0)
            store._snapshot_size_scan_idle_until = 0.0
            # A tick bounds examined rows, including recently checked files.
            self.assertEqual(store.migrate_snapshot_sizes(limit=3), 0)
            self.assertEqual(store.migrate_snapshot_sizes(limit=3), 1)

    def test_snapshot_size_backfill_pages_checked_rows_with_an_indexed_seek(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = EventStore(root)
            for index in range(6):
                store.add_event("gate", "object", snapshot_path=f"snapshots/missing-{index}.webp")
            present = root / "snapshots" / "present.webp"
            present.parent.mkdir()
            present.write_bytes(b"present")
            event = store.add_event("gate", "object", snapshot_path=str(present))
            with store._connect() as conn:
                conn.execute("update events set snapshot_size_bytes=0")
                conn.execute(
                    "insert into snapshot_size_migration select snapshot_path,? from events where id<?",
                    (datetime.now(timezone.utc).isoformat(), event["id"]),
                )
            statements = []
            original_connect = store._connect

            def traced_connect():
                conn = original_connect()
                conn.set_trace_callback(statements.append)
                return conn

            with patch.object(store, "_connect", side_effect=traced_connect), patch.object(
                store, "_snapshot_file_size", side_effect=AssertionError("checked file was statted"),
            ):
                self.assertEqual(store.migrate_snapshot_sizes(limit=2), 0)
            query = next(sql for sql in statements if "select e.id as cursor_id" in sql)
            with original_connect() as conn:
                plan = " ".join(row[3] for row in conn.execute("explain query plan " + query))
                self.assertEqual(store._metadata_value(conn, store.SNAPSHOT_SIZE_BACKFILL_CURSOR_KEY), "2")
            self.assertIn("SEARCH e USING INDEX idx_events_snapshot_size_pending (id>?)", plan)
            self.assertNotIn("TEMP B-TREE", plan)
            # Continue the checked cohort after reopening; do not idle early
            # or skip the unchecked file beyond those bounded pages.
            store = EventStore(root)
            self.assertEqual(store.migrate_snapshot_sizes(limit=2), 0)
            self.assertEqual(store.migrate_snapshot_sizes(limit=2), 0)
            self.assertEqual(store.migrate_snapshot_sizes(limit=2), 1)
            with store._connect() as conn:
                self.assertEqual(conn.execute("select snapshot_size_bytes from events where id=?", (event["id"],)).fetchone()[0], 7)

    def test_snapshot_retention_plan_is_read_only_and_does_not_stat_legacy_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            snapshot = root / "snapshots" / "gate" / "legacy.webp"
            snapshot.parent.mkdir(parents=True)
            snapshot.write_bytes(b"legacy")
            store = EventStore(root)
            store.add_event(
                camera_id="gate",
                kind="object",
                snapshot_path=str(snapshot),
                created_at="2020-01-01T00:00:00+00:00",
            )
            with store._connect() as connection:
                connection.execute("update events set snapshot_size_bytes = 0")

            with patch.object(
                store,
                "_snapshot_file_size",
                side_effect=AssertionError("retention planning must not stat media"),
            ):
                plan = store.snapshot_retention_plan(
                    datetime(2023, 1, 1, tzinfo=timezone.utc).timestamp()
                )

            self.assertEqual(plan["file_count"], 1)
            self.assertEqual(plan["bytes"], 0)
            self.assertEqual(plan["unindexed_files"], 1)
            self.assertEqual(plan["expired_files"], 1)

    def test_snapshot_retention_plan_does_not_acquire_writer_mutex(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            store._lock.acquire()
            try:
                completed = threading.Event()
                failures: list[BaseException] = []

                def plan() -> None:
                    try:
                        store.snapshot_retention_plan(
                            datetime(2023, 1, 1, tzinfo=timezone.utc).timestamp()
                        )
                    except BaseException as error:
                        failures.append(error)
                    finally:
                        completed.set()

                worker = threading.Thread(target=plan)
                worker.start()
                self.assertTrue(completed.wait(1.0))
                worker.join(timeout=1.0)
                self.assertFalse(failures)
            finally:
                store._lock.release()

    def test_history_reads_do_not_acquire_writer_mutexes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            reads = [
                store.protected_recording_paths,
                store.telemetry_activity,
                lambda: store._snapshot_retention_candidates("2023-01-01T00:00:00+00:00", 100),
            ]
            for read in reads:
                with self.subTest(read=read):
                    completed = threading.Event()
                    failures = []

                    def run():
                        try:
                            read()
                        except BaseException as error:
                            failures.append(error)
                        finally:
                            completed.set()

                    with store._lock, store._database_write_lock:
                        worker = threading.Thread(target=run)
                        worker.start()
                        finished_without_writer = completed.wait(2.0)
                    worker.join(2.0)
                    self.assertTrue(finished_without_writer)
                    self.assertFalse(failures)

    def test_snapshot_cleanup_rechecks_candidates_before_claiming(self) -> None:
        for change in ("event", "asset", "cover", "removed"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                store = EventStore(root)
                snapshot = root / "snapshots" / "gate" / "old.webp"
                snapshot.parent.mkdir(parents=True)
                snapshot.write_bytes(b"old")
                event = store.add_event(
                    camera_id="gate", kind="object", snapshot_path=str(snapshot),
                    created_at="2020-01-01T00:00:00+00:00",
                )
                path = event["snapshot_path"]
                original = store._snapshot_retention_candidates

                def discover_then_change(cutoff, limit):
                    rows = original(cutoff, limit)
                    self.assertEqual(len(rows), 1)
                    with store._connect() as conn:
                        if change == "event":
                            conn.execute("update events set created_at=? where id=?",
                                         ("2024-01-01T00:00:00+00:00", event["id"]))
                        elif change == "asset":
                            conn.execute("insert into scene_snapshot_assets values (?,?,?,?)",
                                         (path, "gate", "2024-01-01T00:00:00+00:00", 3))
                        elif change == "cover":
                            conn.execute(
                                "insert into event_cover_requirements "
                                "(event_id,state,deadline_epoch,available_at_epoch,payload_json,created_at,updated_at) "
                                "values (?,'pending',?,?,?,?,?)",
                                (event["id"], time.time()+60, time.time(), json.dumps({"snapshot_path": path}),
                                 time.time(), time.time()),
                            )
                        else:
                            conn.execute("update events set snapshot_path='' where id=?", (event["id"],))
                    return rows

                with patch.object(store, "_snapshot_retention_candidates", side_effect=discover_then_change):
                    result = store.apply_snapshot_retention(
                        datetime(2023, 1, 1, tzinfo=timezone.utc).timestamp(), 100,
                    )
                self.assertEqual(result["selected_files"], 0)
                self.assertTrue(snapshot.exists())
                with store._connect() as conn:
                    self.assertEqual(conn.execute("select count(*) from media_deletion_claims").fetchone()[0], 0)

    def test_snapshot_cleanup_yields_writer_between_reference_batches(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = EventStore(root)
            for index in range(5):
                snapshot = root / "snapshots" / "gate" / f"old-{index}.webp"
                snapshot.parent.mkdir(parents=True, exist_ok=True)
                snapshot.write_bytes(f"old-{index}".encode())
                store.add_event(
                    camera_id="gate",
                    kind="object",
                    snapshot_path=str(snapshot),
                    created_at="2020-01-01T00:00:00+00:00",
                )

            original_connect = store._connect
            connection_count = 0

            def counted_connect():
                nonlocal connection_count
                connection_count += 1
                return original_connect()

            store.SNAPSHOT_REFERENCE_WRITE_BATCH = 2
            store._connect = counted_connect  # type: ignore[method-assign]
            result = store.apply_snapshot_retention(
                datetime(2023, 1, 1, tzinfo=timezone.utc).timestamp(),
                100,
            )

            self.assertEqual(result["deleted_files"], 5)
            # One read-only discovery, three claim batches, three reference
            # cleanup batches, and one claim release transaction.
            self.assertEqual(connection_count, 8)
            with original_connect() as connection:
                self.assertEqual(
                    connection.execute(
                        "select count(*) from events where snapshot_path != ''"
                    ).fetchone()[0],
                    0,
                )

    def test_snapshot_retention_reports_usage_and_clears_expired_reference(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            snapshot = root / "snapshots" / "gate" / "old.webp"
            snapshot.parent.mkdir(parents=True)
            snapshot.write_bytes(b"snapshot-bytes")
            store = EventStore(root)
            event = store.add_event(
                camera_id="gate",
                kind="object",
                snapshot_path=str(snapshot),
                created_at="2020-01-01T00:00:00+00:00",
            )

            plan = store.snapshot_retention_plan(
                datetime(2023, 1, 1, tzinfo=timezone.utc).timestamp()
            )
            result = store.apply_snapshot_retention(
                datetime(2023, 1, 1, tzinfo=timezone.utc).timestamp(),
                100,
            )

            self.assertEqual(plan["bytes"], len(b"snapshot-bytes"))
            self.assertEqual(plan["expired_files"], 1)
            self.assertEqual(result["deleted_files"], 1)
            self.assertFalse(snapshot.exists())
            with store._connect() as connection:
                row = connection.execute(
                    "select snapshot_path from events where id = ?",
                    (int(event["id"]),),
                ).fetchone()
            self.assertEqual(row["snapshot_path"], "")

    def test_snapshot_retention_dedupes_shared_paths_across_events_and_assets(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            snapshot = root / "snapshots" / "gate" / "shared.webp"
            snapshot.parent.mkdir(parents=True)
            snapshot.write_bytes(b"shared-bytes")
            store = EventStore(root)
            first = store.add_event(
                camera_id="gate",
                kind="object",
                snapshot_path=str(snapshot),
                created_at="2020-01-01T00:00:00+00:00",
            )
            portable = first["snapshot_path"]
            store.add_event(
                camera_id="gate",
                kind="object",
                snapshot_path=str(snapshot),
                created_at="2020-06-01T00:00:00+00:00",
            )
            with store._connect() as connection:
                connection.execute(
                    "insert into scene_snapshot_assets values (?,?,?,?)",
                    (portable, "gate", "2021-01-01T00:00:00+00:00", len(b"shared-bytes")),
                )
                indexes = {
                    str(row["name"])
                    for row in connection.execute("pragma index_list('scene_snapshot_assets')")
                }

            plan = store.snapshot_retention_plan(
                datetime(2023, 1, 1, tzinfo=timezone.utc).timestamp()
            )
            candidates = store._snapshot_retention_candidates(
                "2023-01-01T00:00:00+00:00", 100
            )

            self.assertIn("scene_snapshot_assets_created_at", indexes)
            self.assertEqual(plan["file_count"], 1)
            self.assertEqual(plan["expired_files"], 1)
            self.assertEqual(plan["bytes"], len(b"shared-bytes"))
            self.assertEqual(len(candidates), 1)
            self.assertEqual(candidates[0]["snapshot_path"], portable)

            # A fresher event reference must keep the path out of candidates.
            with store._connect() as connection:
                connection.execute(
                    "update events set created_at=? where snapshot_path=?",
                    ("2024-01-01T00:00:00+00:00", portable),
                )
            fresh_plan = store.snapshot_retention_plan(
                datetime(2023, 1, 1, tzinfo=timezone.utc).timestamp()
            )
            fresh_candidates = store._snapshot_retention_candidates(
                "2023-01-01T00:00:00+00:00", 100
            )
            self.assertEqual(fresh_plan["file_count"], 1)
            self.assertEqual(fresh_plan["expired_files"], 0)
            self.assertEqual(fresh_candidates, [])

    def test_reopening_store_drops_the_removed_face_pipeline_tables(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            snapshot = root / "snapshots" / "gate" / "reference.webp"
            snapshot.parent.mkdir(parents=True)
            snapshot.write_bytes(b"reference")
            store = EventStore(root)
            event = store.add_event(
                camera_id="gate",
                kind="object",
                snapshot_path=str(snapshot),
                created_at="2020-01-01T00:00:00+00:00",
            )
            # The old pipeline's schema as installs that ran it still have it:
            # foreign keys between the tables, and triggers that bump a
            # revision counter in survng_metadata.
            with store._connect() as connection:
                connection.executescript(
                    """
                    create table face_people (id integer primary key, name text not null);
                    create table face_observations (
                        id integer primary key, event_id integer not null,
                        person_id integer references face_people(id) on delete set null,
                        snapshot_path text not null, reference_pinned integer not null default 0
                    );
                    create index idx_face_observations_pinned_snapshot
                        on face_observations(snapshot_path) where reference_pinned = 1;
                    create table face_unknown_members (
                        observation_id integer primary key
                            references face_observations(id) on delete cascade,
                        cluster_id integer not null
                    );
                    create table face_rejections (
                        observation_id integer not null references face_observations(id) on delete cascade,
                        person_id integer not null references face_people(id) on delete cascade,
                        primary key(observation_id, person_id)
                    );
                    create table event_face_requirements (
                        event_id integer primary key references events(id) on delete cascade,
                        state text not null
                    );
                    create table person_visit_decisions (
                        left_id text not null, right_id text not null,
                        left_event integer not null references events(id) on delete cascade,
                        primary key(left_id, right_id)
                    );
                    insert into survng_metadata (key, value) values
                        ('face_people_directory_revision_v1', '1'),
                        ('face_unknown_clusters_revision_v1', '1'),
                        ('face_requirements_migrated', '1'),
                        ('face_storage_root', '/media');
                    create trigger face_people_directory_insert_revision
                    after insert on face_people begin
                        update survng_metadata set value = cast(value as integer) + 1
                        where key = 'face_people_directory_revision_v1';
                    end;
                    """
                )
                connection.execute("insert into face_people (id, name) values (1, 'Alex')")
                connection.execute(
                    "insert into face_observations values (1, ?, 1, ?, 1)",
                    (event["id"], event["snapshot_path"]),
                )
                connection.execute("insert into face_unknown_members values (1, 1)")
                connection.execute("insert into face_rejections values (1, 1)")
                connection.execute(
                    "insert into event_face_requirements values (?, 'complete')", (event["id"],)
                )
                connection.execute(
                    "insert into person_visit_decisions values ('a', 'b', ?)", (event["id"],)
                )

            store = EventStore(root)

            with store._connect() as connection:
                remaining = {
                    str(row[0])
                    for row in connection.execute("select name from sqlite_master")
                    if str(row[0]).startswith(("face_", "idx_face_", "person_visit_", "event_face_"))
                }
                metadata = connection.execute(
                    "select count(*) from survng_metadata where key like 'face_%'"
                ).fetchone()[0]
                events = connection.execute("select count(*) from events").fetchone()[0]
            self.assertEqual(remaining, set())
            self.assertEqual(metadata, 0)
            self.assertEqual(events, 1)
            # The image the old pipeline had pinned now ages out like any other.
            cutoff = datetime(2023, 1, 1, tzinfo=timezone.utc).timestamp()
            self.assertEqual(store.snapshot_retention_plan(cutoff)["expired_files"], 1)
            self.assertEqual(store.apply_snapshot_retention(cutoff, 100)["selected_files"], 1)

    def test_reopening_store_recovers_snapshot_claim_after_unlink_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            snapshot = root / "snapshots" / "gate" / "old.webp"
            snapshot.parent.mkdir(parents=True)
            snapshot.write_bytes(b"snapshot")
            store = EventStore(root)
            event = store.add_event(
                camera_id="gate",
                kind="object",
                snapshot_path=str(snapshot),
                created_at="2020-01-01T00:00:00+00:00",
            )
            with store._connect() as connection:
                connection.execute(
                    "insert into media_deletion_claims(path, role, claimed_at) values (?, 'snapshot', ?)",
                    (event["snapshot_path"], "2026-01-01T00:00:00+00:00"),
                )
            snapshot.unlink()

            forget_startup_recovery()  # simulate a new process
            recovered = EventStore(root)

            with recovered._connect() as connection:
                row = connection.execute(
                    "select snapshot_path from events where id = ?", (event["id"],)
                ).fetchone()
                claims = connection.execute(
                    "select count(*) from media_deletion_claims where role = 'snapshot'"
                ).fetchone()[0]
            self.assertEqual(row["snapshot_path"], "")
            self.assertEqual(claims, 0)

    def test_reopening_store_keeps_snapshot_claim_when_stat_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            snapshot = root / "snapshots" / "gate" / "old.webp"
            snapshot.parent.mkdir(parents=True)
            snapshot.write_bytes(b"snapshot")
            store = EventStore(root)
            event = store.add_event(
                camera_id="gate",
                kind="object",
                snapshot_path=str(snapshot),
                created_at="2020-01-01T00:00:00+00:00",
            )
            with store._connect() as connection:
                connection.execute(
                    "insert into media_deletion_claims(path, role, claimed_at) values (?, 'snapshot', ?)",
                    (event["snapshot_path"], "2026-01-01T00:00:00+00:00"),
                )

            with patch(
                "survng.app.event_store.store.path_presence",
                return_value="unknown",
            ):
                recovered = EventStore(root)

            with recovered._connect() as connection:
                row = connection.execute(
                    "select snapshot_path from events where id = ?", (event["id"],)
                ).fetchone()
                claims = connection.execute(
                    "select count(*) from media_deletion_claims where role = 'snapshot'"
                ).fetchone()[0]
            self.assertEqual(row["snapshot_path"], event["snapshot_path"])
            self.assertEqual(claims, 1)
            self.assertTrue(snapshot.exists())

    def test_reopening_store_releases_claim_when_snapshot_still_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            snapshot = root / "snapshots" / "gate" / "old.webp"
            snapshot.parent.mkdir(parents=True)
            snapshot.write_bytes(b"snapshot")
            store = EventStore(root)
            event = store.add_event(
                camera_id="gate",
                kind="object",
                snapshot_path=str(snapshot),
                created_at="2020-01-01T00:00:00+00:00",
            )
            with store._connect() as connection:
                connection.execute(
                    "insert into media_deletion_claims(path, role, claimed_at) values (?, 'snapshot', ?)",
                    (event["snapshot_path"], "2026-01-01T00:00:00+00:00"),
                )

            forget_startup_recovery()  # simulate a new process
            recovered = EventStore(root)

            with recovered._connect() as connection:
                row = connection.execute(
                    "select snapshot_path from events where id = ?", (event["id"],)
                ).fetchone()
                claims = connection.execute(
                    "select count(*) from media_deletion_claims where role = 'snapshot'"
                ).fetchone()[0]
            self.assertEqual(row["snapshot_path"], event["snapshot_path"])
            self.assertEqual(claims, 0)
            self.assertTrue(snapshot.exists())

    def test_snapshot_retention_clears_missing_reference_on_a_low_space_location(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            evidence = root / "evidence"
            snapshot = evidence / "snapshots" / "gate" / "old.webp"
            snapshot.parent.mkdir(parents=True)
            snapshot.write_bytes(b"snapshot")
            registry = MediaStorageRegistry(
                root / "metadata",
                MediaStorageConfig(locations=[
                    MediaStorageLocationConfig(
                        id="evidence", path=str(evidence), roles=["snapshots"],
                        reserve_percent=15,
                    ),
                ]),
            )
            with patch(
                "survng.app.media_storage.shutil.disk_usage",
                return_value=shutil._ntuple_diskusage(1000, 870, 130),
            ):
                self.assertEqual(registry.status("evidence").state, "low_space")
                store = EventStore(root / "metadata", media_storage=registry)
                event = store.add_event(
                    camera_id="gate",
                    kind="object",
                    snapshot_path=str(snapshot),
                    created_at="2020-01-01T00:00:00+00:00",
                )
                snapshot.unlink()
                result = store.apply_snapshot_retention(
                    datetime(2023, 1, 1, tzinfo=timezone.utc).timestamp(),
                    100,
                )

            self.assertEqual(result["missing_files"], 1)
            self.assertEqual(result["failed_files"], 0)
            with store._connect() as connection:
                row = connection.execute(
                    "select snapshot_path from events where id = ?", (event["id"],)
                ).fetchone()
            self.assertEqual(row["snapshot_path"], "")

    def test_snapshot_retention_keeps_reference_when_location_is_offline(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            evidence = root / "evidence"
            snapshot = evidence / "snapshots" / "gate" / "old.webp"
            snapshot.parent.mkdir(parents=True)
            snapshot.write_bytes(b"snapshot")
            registry = MediaStorageRegistry(
                root / "metadata",
                MediaStorageConfig(locations=[
                    MediaStorageLocationConfig(
                        id="evidence",
                        path=str(evidence),
                        roles=["snapshots"],
                        require_mount=True,
                    ),
                ]),
            )
            self.assertEqual(registry.status("evidence").state, "not_mounted")
            store = EventStore(root / "metadata", media_storage=registry)
            event = store.add_event(
                camera_id="gate",
                kind="object",
                snapshot_path=str(snapshot),
                created_at="2020-01-01T00:00:00+00:00",
            )
            snapshot.unlink()

            result = store.apply_snapshot_retention(
                datetime(2023, 1, 1, tzinfo=timezone.utc).timestamp(),
                100,
            )

            self.assertEqual(result["deleted_files"], 0)
            self.assertEqual(result["missing_files"], 0)
            self.assertEqual(result["failed_files"], 1)
            with store._connect() as connection:
                row = connection.execute(
                    "select snapshot_path from events where id = ?", (event["id"],)
                ).fetchone()
                claims = connection.execute(
                    "select count(*) from media_deletion_claims where role = 'snapshot'"
                ).fetchone()[0]
                connection.execute(
                    "insert into media_deletion_claims(path, role, claimed_at) values (?, 'snapshot', ?)",
                    (event["snapshot_path"], "2026-01-01T00:00:00+00:00"),
                )
            self.assertEqual(row["snapshot_path"], event["snapshot_path"])
            self.assertEqual(claims, 0)

            recovered = EventStore(root / "metadata", media_storage=registry)
            with recovered._connect() as connection:
                row = connection.execute(
                    "select snapshot_path from events where id = ?", (event["id"],)
                ).fetchone()
                claims = connection.execute(
                    "select count(*) from media_deletion_claims where role = 'snapshot'"
                ).fetchone()[0]
            self.assertEqual(row["snapshot_path"], event["snapshot_path"])
            self.assertEqual(claims, 1)

    def test_protected_recording_paths_use_lexical_normalization(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = EventStore(root)
            recording = root / "secondary" / "recordings" / "gate" / ".." / "gate" / "segment.mp4"
            store.add_event(
                camera_id="gate",
                kind="object",
                snapshot_path="",
                recording_path=str(recording),
                objects_json="[]",
            )

            with patch(
                "survng.app.event_store.store.Path.resolve",
                side_effect=AssertionError("protection lookup must not resolve media paths"),
            ):
                protected = store.protected_recording_paths()

            self.assertEqual(protected, {str(root / "secondary" / "recordings" / "gate" / "segment.mp4")})

    def test_protected_recording_paths_expand_home_with_current_directory_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "home"
            store = EventStore(Path("."), database_dir=Path(tmpdir))
            event = store.add_event("gate", "motion")
            with store._connect() as conn:
                conn.execute("update events set recording_path=? where id=?", ("./~/segment.mp4", event["id"]))
            with patch.dict("os.environ", {"HOME": str(home)}):
                self.assertEqual(store.protected_recording_paths(), {str(home / "segment.mp4")})

    def test_protected_recording_paths_include_resolved_storage_root(self) -> None:
        """Retention compares these keys to the resolved recording index.

        A symlinked storage directory is the usual way to move recordings onto
        another disk. The index stores the real path; a lexical key alone does
        not match, so retention deletes segments incidents still reference.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            real = root / "disk"
            link = root / "storage"
            real.mkdir()
            link.symlink_to(real, target_is_directory=True)
            store = EventStore(link)
            recording = real / "recordings" / "gate" / "main" / "segment.mp4"
            recording.parent.mkdir(parents=True)
            recording.write_bytes(b"mp4")
            store.add_event(
                camera_id="gate",
                kind="object",
                snapshot_path="",
                recording_path=str(recording),
                objects_json="[]",
            )

            protected = store.protected_recording_paths()

            self.assertIn(str(recording.resolve()), protected)
            self.assertIn(str(link / "recordings" / "gate" / "main" / "segment.mp4"), protected)

    def test_refinement_removes_replaced_snapshot_when_unreferenced(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            snapshots = root / "snapshots" / "gate"
            snapshots.mkdir(parents=True)
            old = snapshots / "old.webp"
            new = snapshots / "new.webp"
            old.write_bytes(b"old")
            new.write_bytes(b"new")
            store = EventStore(root)
            event = store.add_event(
                camera_id="gate",
                kind="motion",
                snapshot_path=str(old),
                objects_json="[]",
            )

            store.refine_event_evidence(
                int(event["id"]),
                snapshot_path=str(new),
                recording_path="",
                objects_json="[]",
            )

            self.assertFalse(old.exists())
            self.assertTrue(new.exists())

    def test_refinement_keeps_old_snapshot_until_audit_reference_moves(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            snapshots = root / "snapshots" / "gate"
            snapshots.mkdir(parents=True)
            old = snapshots / "old.webp"
            new = snapshots / "new.webp"
            old.write_bytes(b"old")
            new.write_bytes(b"new")
            store = EventStore(root)
            event = store.add_event(
                camera_id="gate",
                kind="motion",
                snapshot_path=str(old),
                objects_json="[]",
            )
            audit_payload = {
                "decision_id": "gate-decision",
                "camera_id": "gate",
                "created_at": "2026-08-08T12:00:00+00:00",
                "mode": "camera_rescue",
                "sensitivity": "balanced",
                "score": 0.8,
                "threshold": 0.5,
                "reason": "visual_backup_trigger",
                "object_detected": True,
                "trigger_count": 1,
                "features": {},
                "category": "visual_backup",
                "event_id": int(event["id"]),
            }
            store.add_motion_audit(snapshot_path=str(old), **audit_payload)

            store.refine_event_evidence(
                int(event["id"]),
                snapshot_path=str(new),
                recording_path="",
                objects_json="[]",
            )
            self.assertTrue(old.exists())

            store.add_motion_audit(snapshot_path=str(new), **audit_payload)

            self.assertFalse(old.exists())
            self.assertTrue(new.exists())

    def test_refinement_cover_promotes_better_unique_subject_without_changing_admission(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            snapshots = root / "snapshots" / "back-right"
            snapshots.mkdir(parents=True)
            old = snapshots / "live.webp"
            new = snapshots / "main.webp"
            old.write_bytes(b"live")
            new.write_bytes(b"main-frame")
            store = EventStore(root)
            event = store.add_event(
                camera_id="back-right",
                kind="motion",
                snapshot_path=str(old),
                objects_json=json.dumps([{
                    "label": "person",
                    "confidence": 0.7759,
                    "incident_eligible": True,
                    "provisional_detection": True,
                    "frame_captured_at_epoch": 1000.0,
                    "detection_frame_width": 896,
                    "detection_frame_height": 512,
                    "box": {"x1": 524, "y1": 257, "x2": 591, "y2": 347},
                }]),
            )

            promoted = store.promote_refinement_cover(
                int(event["id"]),
                snapshot_path=str(new),
                recording_path="recordings/back-right/main.mp4",
                captured_at=1004.0,
                frame_width=4512,
                frame_height=2512,
                cover_objects=[
                    {
                        "label": "person",
                        "confidence": 0.91,
                        "confidence_eligible": True,
                        "zone_eligible": True,
                        "temporal_consensus": True,
                        "incident_eligible": False,
                        "box": {"x1": 3900, "y1": 1500, "x2": 4300, "y2": 2200},
                    },
                    {
                        "label": "car",
                        "confidence": 0.94,
                        "temporal_consensus": True,
                        "box": {"x1": 400, "y1": 700, "x2": 1100, "y2": 1300},
                    },
                ],
                source="recorded_main",
                timestamp_exact=True,
            )

            self.assertIsNotNone(promoted)
            updated = store.get(int(event["id"]))
            self.assertEqual(updated["snapshot_path"], "snapshots/back-right/main.webp")
            objects = json.loads(updated["objects_json"])
            person = next(item for item in objects if item.get("label") == "person")
            self.assertTrue(person["incident_eligible"])
            self.assertEqual(person["confidence"], 0.7759)
            self.assertEqual(person["box"], {"x1": 3900, "y1": 1500, "x2": 4300, "y2": 2200})
            self.assertEqual(person["detection_frame_width"], 4512)
            self.assertEqual(person["snapshot_source"], "recorded_main")
            self.assertTrue(person["snapshot_presentation_only"])
            promotion = next(
                item["cover_promotion"]
                for item in objects
                if item.get("status") == "cover_promotion"
            )
            self.assertTrue(promotion["admission_preserved"])
            self.assertTrue(old.exists(), "prior scene evidence survives a cover change")

    def test_refinement_cover_declines_ambiguous_same_label_subjects(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            snapshots = root / "snapshots" / "gate"
            snapshots.mkdir(parents=True)
            old = snapshots / "live.webp"
            new = snapshots / "main.webp"
            old.write_bytes(b"live")
            new.write_bytes(b"main")
            store = EventStore(root)
            event = store.add_event(
                camera_id="gate",
                kind="motion",
                snapshot_path=str(old),
                objects_json=json.dumps([{
                    "label": "person",
                    "confidence": 0.9,
                    "incident_eligible": True,
                    "provisional_detection": True,
                    "frame_captured_at_epoch": 1000.0,
                    "detection_frame_width": 640,
                    "detection_frame_height": 360,
                    "box": {"x1": 20, "y1": 20, "x2": 80, "y2": 180},
                }]),
            )
            candidates = [
                {
                    "label": "person",
                    "confidence": 0.9,
                    "temporal_consensus": True,
                    "box": {"x1": x, "y1": 100, "x2": x + 200, "y2": 700},
                }
                for x in (200, 900)
            ]

            self.assertIsNone(store.promote_refinement_cover(
                int(event["id"]),
                snapshot_path=str(new),
                recording_path="",
                captured_at=1002.0,
                frame_width=1920,
                frame_height=1080,
                cover_objects=candidates,
                source="recorded_main",
                timestamp_exact=True,
            ))
            self.assertEqual(store.get(int(event["id"]))["snapshot_path"], "snapshots/gate/live.webp")
            self.assertTrue(old.exists())

    def test_camera_intelligence_effectiveness_lifecycle_is_durable(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            evaluation = store.create_camera_intelligence_evaluation(
                camera_id="gate",
                baseline_review_id=4,
                evaluation_hours=24,
                applied_changes=[{"setting": "frame_width", "proposed": 480}],
                baseline_result={"analyzed": 8},
            )
            old_applied_at = "2026-01-01T00:00:00+00:00"
            with store._connect() as conn:
                conn.execute(
                    "update camera_intelligence_evaluations set applied_at = ? where id = ?",
                    (old_applied_at, evaluation["id"]),
                )

            ready = store.get_camera_intelligence_evaluation(evaluation["id"])
            reviewing = store.start_camera_intelligence_followup(
                evaluation["id"],
                12,
            )
            completed = store.complete_camera_intelligence_evaluation(
                evaluation["id"],
                followup_result={"analyzed": 7},
                comparison={"outcome": "improved"},
            )
            reloaded = EventStore(Path(tmpdir)).latest_camera_intelligence_evaluation(
                "gate"
            )

        self.assertEqual(ready["status"], "ready")
        self.assertEqual(reviewing["status"], "reviewing")
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(reloaded["comparison"]["outcome"], "improved")
        self.assertEqual(reloaded["baseline_result"]["analyzed"], 8)
        self.assertEqual(reloaded["followup_result"]["analyzed"], 7)

    def test_recent_camera_range_is_filtered_and_newest_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            store.add_event("gate", "motion", created_at="2026-07-28T10:00:00+00:00")
            newest = store.add_event("gate", "motion", created_at="2026-07-28T11:00:00+00:00")
            store.add_event("foyer", "motion", created_at="2026-07-28T11:30:00+00:00")

            rows = store.recent_for_camera_range(
                "gate",
                "2026-07-28T09:00:00+00:00",
                "2026-07-28T12:00:00+00:00",
                limit=1,
            )

        self.assertEqual([row["id"] for row in rows], [newest["id"]])

    def test_telemetry_activity_groups_events_objects_and_cameras(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            now = datetime.fromisoformat("2026-07-28T12:30:00+00:00")
            store.add_event(
                "gate",
                "motion",
                created_at="2026-07-28T12:10:00+00:00",
                objects_json=json.dumps([
                    {"label": "person", "incident_eligible": True},
                    {"label": "car", "incident_eligible": False},
                    {"status": "motion_qualification"},
                ]),
            )
            store.add_event(
                "foyer",
                "motion",
                created_at="2026-07-28T10:10:00+00:00",
                objects_json=json.dumps([
                    {"label": "person"},
                    {"label": "dog", "incident_eligible": True},
                ]),
            )
            store.add_event(
                "gate",
                "motion",
                created_at="2026-07-27T01:00:00+00:00",
                objects_json=json.dumps([{"label": "person", "incident_eligible": True}]),
            )

            summary = store.telemetry_activity(hours=24, now=now)

            self.assertEqual(len(summary["hourly"]), 24)
            self.assertEqual(summary["last_hour"]["events"], 1)
            self.assertEqual(summary["last_hour"]["object_events"], 1)
            self.assertEqual(summary["last_24h"]["events"], 2)
            self.assertEqual(summary["last_24h"]["objects"], 3)
            self.assertEqual(summary["last_24h"]["labels"], {"person": 2, "dog": 1})
            self.assertEqual(summary["by_camera"]["gate"]["last_24h"]["objects"], 1)
            self.assertEqual(summary["by_camera"]["foyer"]["last_hour"]["events"], 0)
            self.assertEqual(sum(item["events"] for item in summary["by_camera"]["foyer"]["hourly"]), 1)
            self.assertEqual(sum(item["objects"] for item in summary["by_camera"]["foyer"]["hourly"]), 2)

    def test_telemetry_activity_uses_one_snapshot_for_events_and_incidents(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            now = datetime.fromisoformat("2026-07-28T12:30:00+00:00")
            starts = store.object_incident_starts

            def commit_between_reads(*args, **kwargs):
                store.add_event(
                    "gate", "motion", created_at=(now - timedelta(minutes=1)).isoformat(),
                    objects_json=json.dumps([{"label": "person", "confidence": 0.9,
                                              "box": {"x1": 1, "y1": 1, "x2": 20, "y2": 25}}]),
                )
                return starts(*args, **kwargs)

            with patch.object(store, "object_incident_starts", side_effect=commit_between_reads):
                old = store.telemetry_activity(now=now)["last_hour"]
            new = store.telemetry_activity(now=now)["last_hour"]
            self.assertEqual((old["object_events"], old["object_incidents"]), (0, 0))
            self.assertEqual((new["object_events"], new["object_incidents"]), (1, 1))

    def test_telemetry_activity_bounds_requested_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            now = datetime.fromisoformat("2026-07-28T12:30:00+00:00")

            self.assertEqual(store.telemetry_activity(hours=0, now=now)["hours"], 1)
            self.assertEqual(store.telemetry_activity(hours=999, now=now)["hours"], 168)


    @staticmethod
    def _insert_raw_events(store: EventStore, rows: list[tuple[str, str, str]]) -> None:
        # Raw inserts keep malformed or non-canonical objects_json as written.
        conn = sqlite3.connect(store.db_path)
        try:
            conn.executemany(
                "insert into events(camera_id, kind, objects_json, created_at) "
                "values (?, 'object', ?, ?)",
                rows,
            )
            conn.commit()
        finally:
            conn.close()

    def test_telemetry_activity_keeps_counting_rules_for_every_row_shape(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            now = datetime.fromisoformat("2026-07-28T12:30:00+00:00")
            self._insert_raw_events(store, [
                ("gate", json.dumps([
                    {"label": "person"},
                    {"label": "car", "incident_eligible": False},
                    {"label": "dog", "status": "object_tracking"},
                    {"label": ""},
                    {"label": 0},
                    {"label": None},
                    {"incident_eligible": True},
                    {"label": 7},
                    {"label": True},
                    {"label": ["a"]},
                    {"label": "cat", "incident_eligible": 0},
                    {"label": "cat", "status": ""},
                    {"label": "cat", "status": {}},
                    {"label": "fox", "status": []},
                    "not an object",
                    None,
                ]), "2026-07-28T12:10:00+00:00"),
                ("gate", "{not json", "2026-07-28T11:05:00+00:00"),
                # Python accepts NaN, which SQLite's strict JSON check rejects.
                ("yard", '[{"label": "car", "score": NaN}, {"label": "car", "status": "x"}]',
                 "2026-07-28T11:20:00+00:00"),
                # More items than SQLite reads in place.
                ("yard", json.dumps([{"label": "bird"}] * 40), "2026-07-28T10:00:00Z"),
                ("yard", json.dumps({"label": "car"}), "2026-07-28T09:00:00+00:00"),
                ("yard", "", "2026-07-28T09:10:00+00:00"),
                ("gate", json.dumps([{"label": "person"}]), "not a time"),
                ("gate", json.dumps([{"label": "person"}]), "2026-07-28T12:20:00"),
                ("gate", json.dumps([{"label": "person"}]), "2026-07-27T12:59:00+00:00"),
            ])

            summary = store.telemetry_activity(hours=24, now=now)

            recent_labels = {
                "person": 2, "7": 1, "True": 1, "['a']": 1, "cat": 3, "fox": 1,
            }
            self.assertEqual(summary["last_hour"], {
                "events": 2, "object_events": 2, "object_incidents": 0, "objects": 9,
                "labels": recent_labels,
            })
            self.assertEqual(summary["last_24h"], {
                "events": 7, "object_events": 4, "object_incidents": 0, "objects": 50,
                "labels": {**recent_labels, "car": 1, "bird": 40},
            })
            hourly = {item["started_at"]: item for item in summary["hourly"]}
            self.assertEqual(
                [hourly[f"2026-07-28T{hour}:00:00+00:00"]["events"] for hour in ("09", "10", "11", "12")],
                [2, 1, 2, 2],
            )
            self.assertEqual(
                [hourly[f"2026-07-28T{hour}:00:00+00:00"]["objects"] for hour in ("09", "10", "11", "12")],
                [0, 40, 1, 9],
            )
            gate = summary["by_camera"]["gate"]
            yard = summary["by_camera"]["yard"]
            self.assertEqual(
                (gate["last_24h"]["events"], gate["last_24h"]["objects"]), (3, 9)
            )
            self.assertEqual(gate["last_hour"]["labels"], recent_labels)
            self.assertEqual(
                (yard["last_24h"]["events"], yard["last_24h"]["object_events"]), (4, 2)
            )
            self.assertEqual(yard["last_24h"]["labels"], {"car": 1, "bird": 40})
            self.assertEqual(yard["hourly"][21]["labels"], {"bird": 40})
            self.assertEqual(yard["last_hour"]["events"], 0)

    def test_telemetry_activity_survives_rows_python_cannot_load(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            now = datetime.fromisoformat("2026-07-28T12:30:00+00:00")
            self._insert_raw_events(store, [
                ("gate", '[{"label": ' + "1" * 5000 + "}]", "2026-07-28T12:10:00+00:00"),
                ("gate", json.dumps([{"label": "car"}]), "2026-07-28T12:11:00+00:00"),
            ])
            conn = sqlite3.connect(store.db_path)
            try:
                conn.execute(
                    "insert into events(camera_id, kind, objects_json, created_at) "
                    "values ('gate', 'object', ?, '2026-07-28T12:12:00+00:00')",
                    (json.dumps([{"label": "dog"}]).encode(),),
                )
                conn.commit()
            finally:
                conn.close()

            summary = store.telemetry_activity(hours=24, now=now)

            # Both oddities count as events without objects, as before.
            self.assertEqual(summary["last_hour"], {
                "events": 3, "object_events": 1, "object_incidents": 0, "objects": 1, "labels": {"car": 1},
            })

    def test_motion_history_avoids_payload_reads_and_survives_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = EventStore(root)
            stamp = "2099-07-27T12:00:00+00:00"
            large = "x" * 262144
            raw = json.dumps([{"status": "motion_qualification", "motion_qualification": {"mode": "m"}},
                              {"label": "car", "notes": large}])
            store.add_event("entry", "motion", created_at=stamp, objects_json=raw)
            store.add_motion_audit(
                camera_id="entry", snapshot_path="", created_at=stamp, mode="m", sensitivity="balanced",
                score=0.4, threshold=0.5, reason="test", object_detected=None, trigger_count=1,
                features={"telemetry": large, "depth_attribution": {"evaluated_count": 3}},
            )

            def measure(owner):
                real = owner._connect
                returned = []
                def connect():
                    db = real()
                    db.execute("pragma query_only=on")
                    def row(cur, values):
                        returned.extend(len(x) for x in values if isinstance(x, str))
                        return sqlite3.Row(cur, values)
                    db.row_factory = row
                    return db
                with patch.object(owner, "_connect", connect):
                    result = owner.motion_effectiveness()["by_camera"]
                return result, max(returned, default=0)

            original, before = measure(store)
            self.assertGreater(before, len(large))
            self.assertEqual(original["entry"]["m"]["object_events"], 1)
            self.assertEqual(original["entry"]["m"]["depth_shadow"]["objects_evaluated"], 3)
            store.prepare_motion_history()
            for owner in (store, EventStore(root)):
                result, after = measure(owner)
                self.assertEqual(result, original)
                self.assertLess(after, 4096)
                self.assertEqual(owner.motion_effectiveness(camera_id="entry")["by_camera"], original)
                self.assertEqual(owner.motion_effectiveness(camera_id="absent")["by_camera"], {})

    def test_motion_history_reflects_in_place_writes_and_unlinks_without_waiting(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            stamp = "2099-07-27T12:00:00+00:00"
            decision = {"status": "motion_qualification", "motion_qualification": {"mode": "camera"}}
            base = json.dumps([decision])
            event = store.add_event("gate", "motion", created_at=stamp, objects_json=base)
            params = dict(
                camera_id="gate", snapshot_path="", created_at=stamp, mode="camera", sensitivity="balanced",
                score=0.4, threshold=0.5, reason="test", object_detected=None, trigger_count=1, decision_id="decision",
            )
            store.add_motion_audit(**params, event_id=event["id"], features={"depth_attribution": {}})
            self.assertEqual(store.prepare_motion_history(), 2)

            def current():
                return store.motion_effectiveness()["by_camera"]["gate"]["camera"]

            self.assertEqual(current()["no_object_events"], 1)
            self.assertEqual(current()["visual_filtered"], 0)
            self.assertEqual(current()["depth_shadow"]["decisions"], 1)
            with store._connect() as db:
                db.execute("update events set objects_json=? where id=?",
                           (json.dumps([decision, {"label": "car"}]), event["id"]))
            self.assertEqual(current()["object_events"], 1)
            store.add_motion_audit(**params, event_id=event["id"], features={"suppression_verification": True})
            self.assertEqual(current()["depth_shadow"]["decisions"], 0)
            self.assertEqual(store.prepare_motion_history(), 2)
            self.assertEqual(current()["object_events"], 1)
            with store._connect() as db:
                db.execute("delete from events where id=?", (event["id"],))
            self.assertEqual(current()["allowed_events"], 0)
            self.assertEqual(current()["visual_filtered"], 1)
            self.assertEqual(current()["suppression_verification_checks"], 1)
            self.assertEqual(store.prepare_motion_history(), 1)
            self.assertEqual(current()["visual_filtered"], 1)
            with store._connect() as db:
                db.execute("delete from motion_audits")
            self.assertEqual(store.motion_effectiveness()["by_camera"], {})

    def test_motion_history_does_not_publish_a_stale_projection(self) -> None:
        from survng.app.event_store import motion_intelligence

        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            raw = json.dumps([{"status": "motion_qualification", "motion_qualification": {"mode": "old"}}])
            event = store.add_event("gate", "motion", objects_json=raw)
            original, audit = motion_intelligence._HISTORY_SOURCES

            def project(row):
                result = original[1](row)
                # On a different connection, after decoding but before publishing.
                with store._connect() as db:
                    db.execute("update events set objects_json=? where id=?", (raw.replace("old", "new"), event["id"]))
                return result

            with patch.object(motion_intelligence, "_HISTORY_SOURCES", ((original[0], project), audit)):
                self.assertEqual(store.prepare_motion_history(), 0)
            self.assertEqual(list(store.motion_effectiveness()["by_camera"]["gate"]), ["new"])
            self.assertEqual(store.prepare_motion_history(), 1)
            self.assertEqual(list(store.motion_effectiveness()["by_camera"]["gate"]), ["new"])

    def test_motion_history_rejects_name_collisions_without_dropping_user_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            with store._connect() as db:
                db.execute("drop table motion_report_rows")
                db.execute("create table Motion_Report_Rows(note text)")
                db.execute("insert into Motion_Report_Rows values ('keep')")
            with self.assertRaises(sqlite3.DatabaseError):
                EventStore(Path(tmpdir))
            with store._connect() as db:
                self.assertEqual(db.execute("select note from Motion_Report_Rows").fetchone()[0], "keep")
            self.assertEqual(store.motion_effectiveness()["by_camera"], {})

    def test_motion_history_bad_depth_row_does_not_block_other_cameras(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = EventStore(root)
            for camera, count in (("one", "unknown"), ("two", 3)):
                store.add_motion_audit(
                    camera_id=camera, snapshot_path="", created_at="2099-07-27T12:00:00+00:00", mode="cam",
                    sensitivity="balanced", score=0.4, threshold=0.48, reason="filter", object_detected=False,
                    trigger_count=1, features={"depth_attribution": {"evaluated_count": count}},
                )
            with self.assertRaises(ValueError):
                store.motion_effectiveness(camera_id="one")
            store.prepare_motion_history()
            store = EventStore(root)
            self.assertEqual(store.prepare_motion_history(), 0)
            other = store.motion_effectiveness(camera_id="two")["by_camera"]
            self.assertEqual(other["two"]["cam"]["depth_shadow"]["objects_evaluated"], 3)
            with self.assertRaises(ValueError):
                store.motion_effectiveness(camera_id="one")
            with store._connect() as db:
                db.execute("update motion_audits set features_json='{}' where camera_id='one'")
            self.assertEqual(store.prepare_motion_history(), 1)
            report = store.motion_effectiveness()["by_camera"]
            self.assertEqual(report["one"]["cam"]["visual_filtered"], 1)
            self.assertEqual(report["two"], other["two"])

    def test_motion_history_preparation_does_not_invalidate_a_warm_schema(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = EventStore(root)
            with store._connect() as db:
                cookie = db.execute("pragma schema_version").fetchone()[0]
            store.prepare_motion_history()
            with store._connect() as db:
                self.assertEqual(db.execute("pragma schema_version").fetchone()[0], cookie)
                db.execute("drop table motion_report_rows")
            # Startup repairs missing derived structures before any event DML.
            reopened = EventStore(root)
            reopened.add_event("entry", "motion")
            self.assertEqual(reopened.prepare_motion_history(), 1)

    def test_motion_history_rechecks_a_recreated_trigger_and_never_drops_history(self) -> None:
        from survng.app.event_store import motion_history

        with tempfile.TemporaryDirectory() as tmpdir, patch.object(motion_history, "_BATCH", 2):
            store = EventStore(Path(tmpdir))
            raw = json.dumps([{"status": "motion_qualification", "motion_qualification": {"mode": "old"}}])
            with store._connect() as db:
                db.executemany("insert into events(camera_id,kind,objects_json,created_at) values (?,'motion',?,?)",
                               [("gate", raw, "2099-01-01")] * 5)
            for _ in range(3):
                store.prepare_motion_history()
            with store._connect() as db:
                ddl = db.execute("select sql from sqlite_schema where name='motion_report_events_update'").fetchone()[0]
                db.execute("drop trigger motion_report_events_update")
                db.execute("update events set objects_json=?", (raw.replace("old", "updated"),))
                db.execute(ddl)
            for _ in range(3):
                report = store.motion_effectiveness()["by_camera"]["gate"]
                self.assertEqual(list(report), ["updated"])
                self.assertEqual(report["updated"]["allowed_events"], 5)
                store.prepare_motion_history()
                with store._connect() as db:
                    self.assertEqual(db.execute("select count(*) from motion_report_rows").fetchone()[0], 5)
            with store._connect() as db:
                self.assertEqual(db.execute("select count(distinct generation) from motion_report_rows").fetchone()[0], 1)

    def test_motion_history_yields_to_writers_and_retries_pending_work(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        with tempfile.TemporaryDirectory() as tmpdir, ThreadPoolExecutor(max_workers=1) as worker:
            store = EventStore(Path(tmpdir))
            store.add_event("gate", "motion")
            with store._database_write_lock:
                self.assertEqual(worker.submit(store.prepare_motion_history).result(timeout=3), 0)

            # A separate SQLite client does not share the application's RLock.
            # Report that lock conflict without holding up camera writes for
            # the normal database timeout. The next pass can retry the ticket.
            blocker = sqlite3.connect(store.db_path)
            try:
                blocker.execute("begin immediate")
                with self.assertRaises(sqlite3.OperationalError) as error:
                    worker.submit(store.prepare_motion_history).result(timeout=3)
                self.assertEqual(error.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
            finally:
                blocker.close()
            self.assertEqual(store.prepare_motion_history(), 1)
            with patch.object(store, "_connect", wraps=store._connect) as connect:
                self.assertEqual(store.prepare_motion_history(), 0)
                self.assertEqual(connect.call_count, 1)

    def test_motion_history_shutdown_during_decode_leaves_work_pending(self) -> None:
        from survng.app.event_store import motion_intelligence

        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            store.add_event("gate", "motion")
            stop = threading.Event()
            original, audit = motion_intelligence._HISTORY_SOURCES

            def cancel(row):
                stop.set()
                return original[1](row)

            with patch.object(motion_intelligence, "_HISTORY_SOURCES", ((original[0], cancel), audit)):
                self.assertEqual(store.prepare_motion_history(stop.is_set), 0)
            self.assertTrue(stop.is_set())
            self.assertEqual(store.prepare_motion_history(), 1)

    def test_motion_effectiveness_matches_only_the_selected_camera(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            camera = "entry + '&%_/side"
            now = "2099-07-27T12:00:00+00:00"
            qualification = {
                "status": "motion_qualification",
                "motion_qualification": {"mode": "adaptive"},
            }
            for name in (camera, "entry + '&%_/side-2"):
                store.add_event(name, "motion", created_at=now, objects_json=json.dumps([qualification]))
                store.add_motion_audit(
                    camera_id=name, snapshot_path="", created_at=now, mode="camera",
                    sensitivity="balanced", score=0.4, threshold=0.48, reason="micro_jitter",
                    object_detected=None, trigger_count=1, features={},
                )

            all_cameras = store.motion_effectiveness()["by_camera"]
            self.assertEqual(set(all_cameras), {camera, "entry + '&%_/side-2"})
            self.assertEqual(all_cameras[camera]["adaptive"]["allowed_events"], 1)
            self.assertEqual(all_cameras[camera]["camera"]["visual_filtered"], 1)
            scoped = store.motion_effectiveness(camera_id=camera)
            self.assertEqual(set(scoped), {"days", "since", "by_camera"})
            self.assertEqual(scoped["by_camera"], {camera: all_cameras[camera]})
            self.assertEqual(store.motion_effectiveness(camera_id="entry %")["by_camera"], {})
            self.assertEqual(store.motion_effectiveness(camera_id="")["by_camera"], all_cameras)

    def test_motion_effectiveness_handles_legacy_objects_and_uses_first_qualification(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))

            def record(value):
                return {"status": "motion_qualification", "motion_qualification": value}

            valid = record({"mode": "camera"})
            later = record({"mode": "adaptive"})
            rows = [
                '{"motion_qualification":',
                json.dumps(valid),
                json.dumps([record({}), valid]),
                json.dumps([None, record("invalid"), valid, later,
                            {"label": "car", "incident_eligible": False}]),
                json.dumps([{"label": "person"}, valid, later]),
            ]
            with store._connect() as conn:
                conn.executemany(
                    "insert into events(camera_id, kind, created_at, objects_json) "
                    "values ('gate', 'motion', '2099-07-27T12:00:00+00:00', ?)",
                    [(raw,) for raw in rows],
                )

            summary = store.motion_effectiveness()["by_camera"]["gate"]
            self.assertEqual(set(summary), {"camera"})
            self.assertEqual(summary["camera"]["allowed_events"], 2)
            self.assertEqual(summary["camera"]["object_events"], 1)
            self.assertEqual(summary["camera"]["no_object_events"], 1)
            self.assertEqual(store._qualification_from_objects(rows[-1]), {"mode": "camera"})
            self.assertIsNone(store._qualification_from_objects(rows[0]))

    def test_motion_effectiveness_preserves_qualification_keys_and_truthiness(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            rows = [
                # Duplicate keys use the final value. Numeric zero is not JSON false.
                '[{"status":"motion_qualification","motion_qualification":'
                '{"mode":"old","mode":"cam","trigger_source":"VISUAL_BACKUP","borderline_candidate":"false"}},'
                '{"label":"car","incident_eligible":false,"incident_eligible":0}]',
                # A status row may itself carry a label. Nested labels are irrelevant.
                r'[{"status":"motion_qualification","motion_qualific\u0061tion":'
                r'{"mode":"cam","trigger_source":"speech"}},{"status":"tracking","label":1}]',
                '[{"status":"motion_qualification","motion_qualification":{"mode":"cam",'
                '"trigger_source":"visual_backup","nested":{"label":"car"}}},{"label":"car","incident_eligible":false}]',
                # A nonempty qualification with no recognized keys still wins.
                '[{"status":"motion_qualification","motion_qualification":{"other":0}},'
                '{"status":"motion_qualification","motion_qualification":{"mode":"later"}}]',
                '[{"status":"motion_qualification","motion_qualification":{"mode":"bad"}}]trailing',
            ]
            with store._connect() as db:
                db.executemany(
                    "insert into events(camera_id,kind,created_at,objects_json) values ('gate','motion','2099',?)",
                    [(raw,) for raw in rows],
                )
            modes = store.motion_effectiveness()["by_camera"]["gate"]
            self.assertEqual(set(modes), {"cam", "unknown"})
            self.assertEqual(modes["unknown"]["allowed_events"], 1)
            summary = modes["cam"]
            self.assertEqual(summary["allowed_events"], 3)
            self.assertEqual(summary["object_events"], 2)
            self.assertEqual(summary["ema_object_events"], 1)
            self.assertEqual(summary["speech_object_events"], 1)
            self.assertEqual(summary["visual_backup_attempts"], 1)
            self.assertEqual(summary["visual_backup_objects"], 0)
            self.assertEqual(summary["borderline_rescued"], 1)

    def test_motion_effectiveness_preserves_mixed_legacy_and_projected_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            rows = [
                # A scalar entry makes this a legacy list. Only the first dict
                # qualification wins, with the last value of each repeated key.
                '[null,12,{"status":"motion_qualification","motion_qualification":"ignore"},'
                '{"status":"motion_qualification","motion_qualification":{"mode":"old","mode":"cam",'
                '"suppression_verification_candidate":"false"}},'
                '{"status":"motion_qualification","motion_qualification":{"mode":"later"}},'
                '{"label":{"key":0},"incident_eligible":0}]',
                # Nonstandard numbers and escaped names retain the Python decoder's semantics.
                '[{"status":"motion_qualification","motion_qualification":{"mode":"cam"}},{"label":NaN}]',
                r'[{"status":"motion_qualification","motion_qualification":{"m\u006fde":"cam"}},'
                r'{"label":"\u0000","incident_eligible":null}]',
                '[{"status":"motion_qualification","motion_qualification":{"mode":"cam"}},{"label":[]}]',
                '[{"status":"motion_qualification","motion_qualification":{"mode":"invalid"}}]\x00',
            ]
            with store._connect() as db:
                db.executemany(
                    "insert into events(camera_id,kind,created_at,objects_json) values ('gate','motion','2099',?)",
                    [(raw,) for raw in rows],
                )
                db.executemany(
                    "insert into motion_audits(camera_id,created_at,mode,sensitivity,score,threshold,reason,"
                    "features_json) values ('gate','2099','cam','balanced',0,0,'',?)",
                    [
                        ('{"depth_attribution":{"evaluated_count":18},"depth_attribution":{"evaluated_count":"3"},'
                         '"suppression_verification":true,"suppression_verification":false}',),
                        ('{"depth_attribution":{"stable_geometry_count":9007199254740993,'
                         '"alignment_reliable_count":2.75}}',),
                        ('{"suppression_verification":true}\x00',),
                        ('{"suppression_verification":-Infinity}',),
                    ],
                )

            report = store.motion_effectiveness()["by_camera"]
            self.assertEqual(store.motion_effectiveness(camera_id="gate")["by_camera"], report)
            self.assertEqual(set(report["gate"]), {"cam"})
            summary = report["gate"]["cam"]
            self.assertEqual(summary["allowed_events"], 4)
            self.assertEqual(summary["object_events"], 3)
            self.assertEqual(summary["visual_filtered"], 4)
            self.assertEqual(summary["suppression_verification_checks"], 2)
            self.assertEqual(summary["depth_shadow"]["decisions"], 2)
            self.assertEqual(summary["depth_shadow"]["objects_evaluated"], 3)
            self.assertEqual(summary["depth_shadow"]["stable_geometry"], 9007199254740993)
            self.assertEqual(summary["depth_shadow"]["alignment_reliable"], 2)

    def test_motion_effectiveness_preserves_top_level_audit_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            with store._connect() as db:
                linked = db.execute("insert into events(camera_id,kind,created_at) values ('gate','motion','2099')").lastrowid
                db.executemany(
                    "insert into motion_audits(camera_id,created_at,mode,sensitivity,score,threshold,reason,"
                    "event_id,object_detected,features_json) values ('gate','2099','cam','balanced',0,0,'',?,?,?)",
                    [
                        (None, None, '{"nested":{"suppression_verification":true,"depth_attribution":{}}}'),
                        (None, 0, r'{"suppression_verification":false,"suppression_verific\u0061tion":"false"}'),
                        (None, None, '{"suppression_verification":true,"depth_attribution":{}'),
                        (None, None, '{"depth_attribution":"{}","suppression_verification":false}'),
                        # A linked audit contributes depth, never a second decision or suppression check.
                        (linked, 1, r'{"suppression_verification":true,"depth_attribut\u0069on":{'
                         '"evaluated_count":0,"valid_depth_count":null,"near_depth_count":-2,'
                         '"would_admit_count":"7","alignment_reliable_count":2.75,"stable_geometry_count":9007199254740993,'
                         '"objects":[{"evaluated":true,"valid_depth":"false","spatial_match":1},null]}}'),
                    ],
                )
            report = store.motion_effectiveness()["by_camera"]
            self.assertEqual(store.motion_effectiveness(camera_id="gate")["by_camera"], report)
            summary = report["gate"]["cam"]
            self.assertEqual(summary["visual_filtered"], 4)
            self.assertEqual(summary["unreviewed_visual_filters"], 3)
            self.assertEqual(summary["suppression_verification_checks"], 1)
            self.assertEqual(summary["depth_shadow"], {
                "decisions": 1, "objects_evaluated": 0, "valid_depth": 1, "near_depth": 0, "would_admit": 7,
                "alignment_reliable": 2, "spatial_match": 1, "stable_geometry": 9007199254740993,
                "correlation_accepted": 1, "correlation_rejected": 0,
            })

    def test_motion_effectiveness_counts_legacy_non_mapping_filters(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            rows = ['[]', 'null', '12', 'true', '"suppression_verification"', '[{"depth_attribution":{}}]']
            with store._connect() as db:
                db.executemany(
                    "insert into motion_audits(camera_id,created_at,mode,sensitivity,score,threshold,reason,"
                    "features_json) values ('gate','2099','cam','balanced',0,0,'',?)",
                    [(raw,) for raw in rows],
                )
            summary = store.motion_effectiveness()["by_camera"]["gate"]["cam"]
            self.assertEqual(summary["visual_filtered"], len(rows))
            self.assertEqual(summary["unreviewed_visual_filters"], len(rows))
            self.assertEqual(summary["suppression_verification_checks"], 0)
            self.assertEqual(summary["depth_shadow"]["decisions"], 0)

    def test_motion_effectiveness_counts_visual_filters_and_rescues(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            created_at = "2099-07-27T12:00:00+00:00"

            def qualification_objects(
                *,
                object_label: str = "",
                borderline: bool = False,
                verification_rescue: bool = False,
            ) -> str:
                objects: list[dict] = [{
                    "status": "motion_qualification",
                    "motion_qualification": {
                        "mode": "camera",
                        "accepted": not borderline,
                        "borderline_candidate": borderline,
                        "suppression_verification_candidate": verification_rescue,
                        "suppression_verification_rescued": verification_rescue,
                    },
                }]
                if object_label:
                    objects.append({"label": object_label, "incident_eligible": True})
                return json.dumps(objects)

            store.add_event(
                "gate", "motion", objects_json=qualification_objects(object_label="person"),
                created_at=created_at,
            )
            rescued_event = store.add_event(
                "gate", "motion", objects_json=qualification_objects(borderline=True),
                created_at=created_at,
            )
            store.add_event(
                "gate", "motion",
                objects_json=qualification_objects(
                    object_label="person",
                    verification_rescue=True,
                ),
                created_at=created_at,
            )
            base_audit = {
                "camera_id": "gate",
                "snapshot_path": "",
                "created_at": created_at,
                "mode": "camera",
                "sensitivity": "balanced",
                "score": 0.4,
                "threshold": 0.48,
                "object_detected": None,
                "trigger_count": 1,
                "features": {},
            }
            store.add_motion_audit(**base_audit, reason="micro_jitter")
            store.add_motion_audit(
                **{**base_audit, "object_detected": False, "features": {"suppression_verification": True}},
                reason="stationary_foreground",
            )
            store.add_motion_audit(
                **{**base_audit, "object_detected": False},
                reason="micro_jitter",
                event_id=int(rescued_event["id"]),
            )

            summary = store.motion_effectiveness(days=7)["by_camera"]["gate"]["camera"]

            self.assertEqual(summary["allowed_events"], 3)
            self.assertEqual(summary["object_events"], 2)
            self.assertEqual(summary["no_object_events"], 1)
            self.assertEqual(summary["camera_object_events"], 2)
            self.assertEqual(summary["ema_object_events"], 0)
            self.assertEqual(summary["borderline_rescued"], 1)
            self.assertEqual(summary["suppression_verification_checks"], 2)
            self.assertEqual(summary["suppression_verification_rescues"], 1)
            self.assertEqual(summary["visual_filtered"], 2)
            self.assertEqual(summary["unreviewed_visual_filters"], 1)
            self.assertEqual(summary["total_decisions"], 5)
            self.assertEqual(summary["visual_rejection_rate"], 0.4)
            self.assertEqual(summary["object_yield_rate"], 0.6667)

    def test_motion_effectiveness_counts_ema_object_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            created_at = "2099-07-27T12:00:00+00:00"
            store.add_event(
                "gate",
                "motion",
                objects_json=json.dumps([
                    {
                        "status": "motion_qualification",
                        "motion_qualification": {
                            "mode": "camera_rescue",
                            "accepted": True,
                            "trigger_source": "visual_backup",
                        },
                    },
                    {"label": "person", "incident_eligible": True},
                ]),
                created_at=created_at,
            )
            store.add_event(
                "gate",
                "motion",
                objects_json=json.dumps([
                    {
                        "status": "motion_qualification",
                        "motion_qualification": {
                            "mode": "camera_rescue",
                            "accepted": True,
                            "trigger_source": "camera",
                        },
                    },
                    {"label": "person", "incident_eligible": True},
                ]),
                created_at=created_at,
            )

            summary = store.motion_effectiveness(days=7)["by_camera"]["gate"]["camera_rescue"]

            self.assertEqual(summary["object_events"], 2)
            self.assertEqual(summary["camera_object_events"], 1)
            self.assertEqual(summary["ema_object_events"], 1)

    def test_motion_effectiveness_counts_ema_followups_when_history_is_cached(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            for source in ("active_followup", "adaptive/active_followup", "camera"):
                store.add_event(
                    "drive", "motion", created_at="2099-07-27T12:00:00+00:00",
                    objects_json=json.dumps([
                        {"status": "motion_qualification", "motion_qualification": {
                            "mode": "camera_rescue", "trigger_source": source,
                        }},
                        {"label": "person", "incident_eligible": True},
                    ]),
                )
            for cached in (False, True):
                if cached:
                    store.prepare_motion_history()
                row = store.motion_effectiveness()["by_camera"]["drive"]["camera_rescue"]
                self.assertEqual((row["ema_object_events"], row["camera_object_events"]), (2, 1))
                self.assertEqual(row["visual_backup_attempts"], 0)

    def test_motion_effectiveness_summarizes_depth_shadow_attribution(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            store.add_motion_audit(
                camera_id="gate",
                snapshot_path="",
                created_at=datetime.now(timezone.utc).isoformat(),
                mode="adaptive",
                sensitivity="balanced",
                score=0.7,
                threshold=0.5,
                reason="object_detected",
                object_detected=True,
                trigger_count=1,
                features={
                    "depth_attribution": {
                        "evaluated_count": 2,
                        "valid_depth_count": 1,
                        "near_depth_count": 1,
                        "would_admit_count": 1,
                        "alignment_reliable_count": 1,
                        "spatial_match_count": 1,
                        "stable_geometry_count": 1,
                    }
                },
            )

            depth = store.motion_effectiveness(days=1)["by_camera"]["gate"]["adaptive"]["depth_shadow"]

            self.assertEqual(depth, {
                "decisions": 1,
                "objects_evaluated": 2,
                "valid_depth": 1,
                "near_depth": 1,
                "would_admit": 1,
                "alignment_reliable": 1,
                "spatial_match": 1,
                "stable_geometry": 1,
                "correlation_accepted": 1,
                "correlation_rejected": 0,
            })

    def test_database_can_be_local_while_media_paths_remain_in_storage(self) -> None:
        with tempfile.TemporaryDirectory() as storage, tempfile.TemporaryDirectory() as database:
            snapshot = Path(storage) / "snapshots" / "gate" / "event.jpg"
            snapshot.parent.mkdir(parents=True)
            snapshot.write_bytes(b"jpeg")
            store = EventStore(Path(storage), database_dir=Path(database))

            event = store.add_event("gate", "motion", snapshot_path=str(snapshot))
            reloaded = EventStore(Path(storage), database_dir=Path(database))
            persisted_snapshot = reloaded.get(int(event["id"]))["snapshot_path"]

            self.assertEqual(store.db_path, Path(database) / "survng.sqlite3")
            self.assertEqual(persisted_snapshot, "snapshots/gate/event.jpg")

    def test_recent_and_camera_range_queries_reject_unbounded_negative_limits(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            for index in range(3):
                store.add_event(
                    camera_id="gate",
                    kind="motion",
                    created_at=f"2026-07-15T12:00:0{index}+00:00",
                )

            self.assertEqual(len(store.recent(-1)), 1)
            self.assertEqual(
                len(store.for_camera_range("gate", "2026", "2027", limit=-1)),
                1,
            )

    def test_camera_range_uses_half_open_time_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            included = store.add_event(
                camera_id="gate",
                kind="motion",
                created_at="2026-07-15T12:00:00+00:00",
            )
            store.add_event(
                camera_id="gate",
                kind="motion",
                created_at="2026-07-15T12:00:10+00:00",
            )

            rows = store.for_camera_range(
                "gate",
                "2026-07-15T12:00:00+00:00",
                "2026-07-15T12:00:10+00:00",
            )

            self.assertEqual([row["id"] for row in rows], [included["id"]])

    def test_terminal_motion_ai_review_cannot_be_reopened_by_stale_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            review = store.create_motion_ai_review("gate", 3)
            completed = store.update_motion_ai_review(
                int(review["id"]),
                status="completed",
                analyzed=3,
                result={"summary": "done"},
            )

            stale = store.update_motion_ai_review(
                int(review["id"]),
                status="completed",
                analyzed=1,
                result={"summary": "stale"},
            )

            self.assertEqual(stale["status"], "completed")
            self.assertEqual(stale["analyzed"], completed["analyzed"])
            self.assertEqual(stale["result"], {"summary": "done"})

    def test_parallel_store_instances_wait_for_writers_instead_of_losing_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            first = EventStore(Path(tmpdir))
            second = EventStore(Path(tmpdir))
            barrier = threading.Barrier(3)
            failures: list[Exception] = []

            def write(store: EventStore, prefix: str) -> None:
                try:
                    barrier.wait()
                    for index in range(50):
                        store.add_event(camera_id=prefix, kind="motion", message=str(index))
                except Exception as exc:
                    failures.append(exc)

            threads = [
                threading.Thread(target=write, args=(first, "one")),
                threading.Thread(target=write, args=(second, "two")),
            ]
            for thread in threads:
                thread.start()
            barrier.wait()
            for thread in threads:
                thread.join(timeout=10)

            self.assertFalse(failures)
            self.assertTrue(all(not thread.is_alive() for thread in threads))
            self.assertEqual(len(first.recent(200)), 100)
            with sqlite3.connect(first.db_path) as connection:
                self.assertEqual(connection.execute("pragma journal_mode").fetchone()[0], "wal")

    def test_legacy_malformed_objects_do_not_break_audit_backfill(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            with sqlite3.connect(store.db_path) as connection:
                connection.execute(
                    """
                    insert into events (camera_id, kind, objects_json, created_at)
                    values (?, ?, ?, ?)
                    """,
                    (
                        "gate",
                        "motion",
                        json.dumps(["legacy", {"motion_qualification": "invalid"}]),
                        "2026-07-15T12:00:00+00:00",
                    ),
                )

            reloaded = EventStore(Path(tmpdir))
            rows, total = reloaded.motion_audits()

            self.assertEqual(rows, [])
            self.assertEqual(total, 0)

    def test_motion_audit_rejects_non_finite_numeric_payloads(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            base = {
                "camera_id": "gate",
                "snapshot_path": "",
                "created_at": "2026-07-15T12:00:00+00:00",
                "mode": "audit",
                "sensitivity": "balanced",
                "score": 0.5,
                "threshold": 0.4,
                "reason": "accepted",
                "object_detected": False,
                "trigger_count": 1,
                "features": {},
            }
            for field in ("score", "threshold"):
                with self.subTest(field=field):
                    with self.assertRaisesRegex(ValueError, "must be finite"):
                        store.add_motion_audit(**{**base, field: math.nan})
            with self.assertRaises(ValueError):
                store.add_motion_audit(**{**base, "features": {"noise": math.inf}})

    def test_motion_audit_rejects_decision_ids_that_would_collide_if_truncated(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            with self.assertRaisesRegex(ValueError, "at most 128"):
                store.add_motion_audit(
                    camera_id="gate",
                    snapshot_path="",
                    created_at="2026-07-15T12:00:00+00:00",
                    mode="audit",
                    sensitivity="balanced",
                    score=0.5,
                    threshold=0.4,
                    reason="accepted",
                    object_detected=False,
                    trigger_count=1,
                    features={},
                    decision_id="x" * 129,
                )

    def test_completed_migrations_are_not_rescanned_on_every_store_creation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            EventStore(Path(tmpdir))
            with (
                patch.object(EventStore, "_backfill_motion_audits") as backfill,
            ):
                EventStore(Path(tmpdir))

            backfill.assert_not_called()

    def test_compact_queries_keep_media_availability_and_support_keyset_paging(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            events = [
                store.add_event(
                    camera_id="front-door",
                    kind="motion",
                    message=f"message-{index}",
                    snapshot_path=f"/snapshots/{index}.jpg",
                    recording_path=f"/recordings/{index}.mp4",
                    created_at="2026-07-15T12:00:00+00:00",
                )
                for index in range(7)
            ]

            first_page = store.recent_compact(3)
            cursor = first_page[-1]
            second_page = store.recent_compact(3, cursor["created_at"], int(cursor["id"]))

            self.assertEqual([row["id"] for row in first_page], [events[6]["id"], events[5]["id"], events[4]["id"]])
            self.assertEqual([row["id"] for row in second_page], [events[3]["id"], events[2]["id"], events[1]["id"]])
            newer = store.recent_compact_since(10, cursor["created_at"], int(cursor["id"]))
            self.assertEqual(
                [row["id"] for row in newer],
                [events[6]["id"], events[5]["id"]],
            )
            self.assertEqual(
                set(first_page[0]),
                {"id", "camera_id", "kind", "snapshot_path", "recording_path", "objects_json", "created_at", "evidence_revision"},
            )
            self.assertTrue(first_page[0]["snapshot_path"])
            self.assertTrue(first_page[0]["recording_path"])

    def test_semantic_head_read_skips_older_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            head = "2026-07-15T12:00:00+00:00"
            newer = "2026-07-15T12:00:01+00:00"
            with store._connect() as conn:
                conn.executemany(
                    "insert into events(camera_id,kind,created_at) values('gate','motion',?)",
                    [("2026-07-01T12:00:00+00:00",)] * 10_000 + [(head,)] * 4 + [(newer,)] * 2,
                )

            steps = 0
            connect = store._connect

            def count() -> int:
                nonlocal steps
                steps += 100
                return 0

            def measured():
                reader = connect()
                reader.set_progress_handler(count, 100)
                return reader

            with patch.object(store, "_connect", measured):
                self.assertEqual(store.recent_compact_since(10, newer, 10_006), [])
                first = store.recent_compact_since(2, head, 10_001)
                second = store.recent_compact_since(10, head, 10_001, newer, first[-1]["id"])
                tied = store.recent_compact_since(10, head, 10_001, head, 10_004)
            self.assertEqual([r["id"] for r in first + second], [10_006, 10_005, 10_004, 10_003, 10_002])
            self.assertEqual([r["id"] for r in tied], [10_003, 10_002])
            # The empty poll and the bounded pages should all seek to the saved head.
            self.assertLess(steps, 20_000)

    def test_between_compact_returns_complete_range_without_large_payloads(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            for index in range(25):
                store.add_event(
                    camera_id="back-middle",
                    kind="motion",
                    message="large payload" * 100,
                    snapshot_path=f"/snapshots/{index}.jpg",
                    created_at=f"2026-07-15T12:00:{index:02d}+00:00",
                )

            rows = store.between_compact(
                "2026-07-15T12:00:00+00:00",
                "2026-07-15T12:01:00+00:00",
            )

            self.assertEqual(len(rows), 25)
            self.assertNotIn("message", rows[0])
            self.assertTrue(rows[0]["snapshot_path"])

    def test_between_compact_caps_the_window_and_reports_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            for index in range(8):
                store.add_event(
                    camera_id="back-middle",
                    kind="motion",
                    created_at=f"2026-07-15T12:00:{index:02d}+00:00",
                )

            with patch.object(EventStore, "MAX_COMPACT_WINDOW_ROWS", 5):
                with self.assertLogs(
                    "survng.app.event_store.store", level="WARNING"
                ) as logs:
                    rows = store.between_compact(
                        "2026-07-15T12:00:00+00:00",
                        "2026-07-15T12:01:00+00:00",
                    )

            self.assertEqual(len(rows), 5)
            self.assertEqual(rows[0]["created_at"], "2026-07-15T12:00:07+00:00")
            self.assertEqual(rows[-1]["created_at"], "2026-07-15T12:00:03+00:00")
            self.assertIn("oldest events", logs.output[0])

    def test_page_between_uses_stable_cursor_and_camera_filter(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            first = store.add_event(
                camera_id="gate",
                kind="motion",
                snapshot_path="snapshots/gate/first.webp",
                created_at="2026-08-10T12:00:00+00:00",
            )
            second = store.add_event(
                camera_id="gate",
                kind="motion",
                snapshot_path="snapshots/gate/second.webp",
                created_at="2026-08-10T12:00:00+00:00",
            )
            store.add_event(
                camera_id="foyer",
                kind="motion",
                snapshot_path="snapshots/foyer/third.webp",
                created_at="2026-08-10T12:00:01+00:00",
            )

            page_one = store.page_between(
                "2026-08-10T11:59:00+00:00",
                "2026-08-10T12:01:00+00:00",
                limit=1,
                camera_ids=("gate",),
                require_snapshot=True,
            )
            page_two = store.page_between(
                "2026-08-10T11:59:00+00:00",
                "2026-08-10T12:01:00+00:00",
                limit=1,
                before_created_at=page_one[-1]["created_at"],
                before_id=int(page_one[-1]["id"]),
                camera_ids=("gate",),
                require_snapshot=True,
            )

            self.assertEqual([row["id"] for row in page_one], [second["id"]])
            self.assertEqual([row["id"] for row in page_two], [first["id"]])

    def test_get_many_hydrates_only_requested_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            first = store.add_event(camera_id="gate", kind="motion", message="first")
            second = store.add_event(camera_id="gate", kind="motion", message="second")
            store.add_event(camera_id="gate", kind="motion", message="third")

            rows = store.get_many([int(second["id"]), int(first["id"])])

            self.assertEqual({row["message"] for row in rows}, {"first", "second"})
            self.assertEqual(len(rows), 2)

    def test_update_objects_persists_manual_detection_results(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            event = store.add_event(
                camera_id="back-middle",
                kind="motion",
                snapshot_path="/tmp/snapshot.jpg",
                objects_json=json.dumps([{"status": "no_recorded_frame"}]),
                created_at="2026-07-11T15:36:57+00:00",
            )

            updated = store.update_objects(
                int(event["id"]),
                json.dumps([{"label": "car", "confidence": 0.8, "detection_source": "manual_openvino"}]),
            )

            self.assertIsNotNone(updated)
            loaded = store.get(int(event["id"]))
            self.assertEqual(updated, loaded)
            objects = json.loads(loaded["objects_json"])
            self.assertEqual(objects[0]["label"], "car")
            self.assertEqual(objects[0]["detection_source"], "manual_openvino")

    def test_replace_detected_objects_preserves_motion_metadata_and_drops_old_tracking(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            event = store.add_event(
                camera_id="gate",
                kind="motion",
                objects_json=json.dumps([
                    {"label": "old", "confidence": 0.8},
                    {"status": "motion_qualification", "motion_qualification": {"score": 0.7}},
                    {"status": "object_tracking", "object_tracking": {"state": "active"}},
                ]),
            )

            updated = store.replace_detected_objects(
                int(event["id"]),
                json.dumps([{"label": "person", "confidence": 0.9}]),
                expected_snapshot_path=str(event["snapshot_path"]),
            )

        self.assertIsNotNone(updated)
        objects = json.loads(str(updated["objects_json"]))
        self.assertEqual(objects[0]["label"], "person")
        self.assertEqual(
            [item["status"] for item in objects[1:]],
            ["motion_qualification"],
        )

    def test_motion_audits_filter_and_backfill_rejected_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            event = store.add_event(
                camera_id="gate",
                kind="motion",
                snapshot_path=f"{tmpdir}/snapshots/gate/rejected.jpg",
                objects_json=json.dumps([
                    {"label": "car", "confidence": 0.82, "incident_eligible": True},
                    {
                        "status": "motion_qualification",
                        "motion_qualification": {
                            "mode": "audit",
                            "sensitivity": "balanced",
                            "score": 0.41,
                            "threshold": 0.48,
                            "reason": "edge_motion",
                            "trigger_count": 3,
                            "would_suppress": True,
                            "features": {"persistence": 0.75, "interior": 0.0},
                        },
                    },
                ], separators=(",", ":")),
                created_at="2026-07-16T12:00:00+00:00",
            )

            forget_startup_recovery()  # simulate a new process
            reloaded = EventStore(Path(tmpdir))
            object_rows, object_total = reloaded.motion_audits(outcome="object")
            clear_rows, clear_total = reloaded.motion_audits(outcome="clear")

            self.assertEqual(object_total, 1)
            self.assertEqual(clear_total, 0)
            self.assertEqual(object_rows[0]["event_id"], event["id"])
            self.assertEqual(object_rows[0]["reason"], "edge_motion")
            self.assertEqual(json.loads(object_rows[0]["features_json"])["persistence"], 0.75)
            self.assertEqual(clear_rows, [])

    def test_motion_audits_preserve_skipped_detector_outcome(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            audit = store.add_motion_audit(
                camera_id="front-door",
                snapshot_path="",
                created_at="2026-07-16T12:00:00+00:00",
                mode="enforce",
                sensitivity="balanced",
                score=0.22,
                threshold=0.48,
                reason="low_persistence",
                object_detected=None,
                trigger_count=2,
                features={
                    "persistence": 0.2,
                    "motion_tracks": [{
                        "id": 3,
                        "score": 0.71,
                        "persistence": 0.8,
                        "box": [0.1, 0.2, 0.3, 0.5],
                        "path": [[0.15, 0.25], [0.2, 0.3]],
                    }],
                },
            )

            rows, total = store.motion_audits(camera_id="front-door", outcome="not_run")

            self.assertEqual(total, 1)
            self.assertEqual(rows[0]["id"], audit["id"])
            self.assertIsNone(rows[0]["object_detected"])
            tracks = json.loads(rows[0]["features_json"])["motion_tracks"]
            self.assertEqual(tracks[0]["id"], 3)
            self.assertEqual(tracks[0]["path"][-1], [0.2, 0.3])

    def test_motion_audit_pipeline_configuration_is_deduplicated_and_hydrated(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            configuration = [{"id": "threshold", "implementation": "adaptive"}]
            base = {
                "camera_id": "gate",
                "snapshot_path": "",
                "mode": "camera",
                "sensitivity": "balanced",
                "score": 0.2,
                "threshold": 0.5,
                "object_detected": None,
                "trigger_count": 1,
                "features": {
                    "pipeline_telemetry": {
                        "graphs": {
                            "qualification": {
                                "configuration": configuration,
                                "invocation_timings": {},
                            }
                        }
                    }
                },
            }
            first = store.add_motion_audit(
                **base,
                created_at="2026-08-10T12:00:00+00:00",
                reason="low_score",
                decision_id="one",
            )
            store.add_motion_audit(
                **base,
                created_at="2026-08-10T12:00:01+00:00",
                reason="low_persistence",
                decision_id="two",
            )

            with sqlite3.connect(store.db_path) as conn:
                config_count = conn.execute(
                    "select count(*) from motion_audit_pipeline_configs"
                ).fetchone()[0]
                raw_features = json.loads(conn.execute(
                    "select features_json from motion_audits where id = ?",
                    (first["id"],),
                ).fetchone()[0])
            self.assertEqual(config_count, 1)
            raw_graph = raw_features["pipeline_telemetry"]["graphs"]["qualification"]
            self.assertNotIn("configuration", raw_graph)
            self.assertIn("configuration_fingerprint", raw_graph)
            hydrated = store.get_motion_audit(int(first["id"]))
            hydrated_features = json.loads(hydrated["features_json"])
            self.assertEqual(
                hydrated_features["pipeline_telemetry"]["graphs"]["qualification"]["configuration"],
                configuration,
            )

    def test_active_followup_audits_are_persisted_and_reported_separately(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            store.add_motion_audit(
                camera_id="gate",
                snapshot_path="",
                created_at=datetime.now(timezone.utc).isoformat(),
                mode="adaptive",
                sensitivity="balanced",
                score=0.8,
                threshold=0.48,
                reason="active_event_followup",
                object_detected=True,
                trigger_count=1,
                features={},
                category="active_followup",
            )

            rows, total = store.motion_audits(category="active_followup")
            summary = store.motion_effectiveness(days=1)["by_camera"]["gate"]["adaptive"]

            self.assertEqual(total, 1)
            self.assertEqual(rows[0]["category"], "active_followup")
            self.assertEqual(summary["active_followup_attempts"], 1)
            self.assertEqual(summary["active_followup_objects"], 1)
            self.assertEqual(summary["visual_filtered"], 0)
            self.assertEqual(summary["total_decisions"], 0)

    def test_motion_audits_filter_visual_backup_category(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            base = {
                "camera_id": "gate",
                "snapshot_path": "",
                "created_at": "2026-07-31T16:02:07+00:00",
                "mode": "camera_rescue",
                "sensitivity": "balanced",
                "score": 0.82,
                "threshold": 0.48,
                "object_detected": False,
                "trigger_count": 1,
                "features": {},
            }
            store.add_motion_audit(**base, reason="visual_backup_trigger", category="visual_backup")
            store.add_motion_audit(
                **{**base, "created_at": "2026-07-31T16:03:00+00:00"},
                reason="low_persistence",
            )

            backups, backup_total = store.motion_audits(category="visual_backup")
            qualification, qualification_total = store.motion_audits(category="qualification")

            self.assertEqual(backup_total, 1)
            self.assertEqual(backups[0]["reason"], "visual_backup_trigger")
            self.assertEqual(qualification_total, 1)
            self.assertEqual(qualification[0]["reason"], "low_persistence")

    def test_visual_backup_event_is_recovered_by_incremental_audit_backfill(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            event = store.add_event(
                camera_id="gate",
                kind="motion",
                created_at=(datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
                objects_json=json.dumps([
                    {"label": "car", "confidence": 0.88, "incident_eligible": True},
                    {
                        "status": "motion_qualification",
                        "motion_qualification": {
                            "mode": "camera_rescue",
                            "sensitivity": "balanced",
                            "score": 0.81,
                            "threshold": 0.48,
                            "reason": "qualified",
                            "trigger_count": 1,
                            "trigger_source": "visual_backup",
                            "would_suppress": False,
                            "features": {"persistence": 1.0},
                        },
                    },
                ]),
            )

            forget_startup_recovery()  # simulate a new process
            reloaded = EventStore(Path(tmpdir))
            rows, total = reloaded.motion_audits(category="visual_backup")

            self.assertEqual(total, 1)
            self.assertEqual(rows[0]["event_id"], event["id"])
            self.assertEqual(rows[0]["reason"], "visual_backup_trigger")
            self.assertTrue(rows[0]["object_detected"])
            features = json.loads(rows[0]["features_json"])
            self.assertEqual(features["visual_backup_original_reason"], "qualified")

            summary = reloaded.motion_effectiveness(days=90)["by_camera"]["gate"]["camera_rescue"]
            self.assertEqual(summary["visual_backup_attempts"], 1)
            self.assertEqual(summary["visual_backup_objects"], 1)
            self.assertEqual(summary["visual_filtered"], 0)

    def test_visual_backup_without_object_is_not_counted_as_visual_filter(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            store.add_motion_audit(
                camera_id="gate",
                snapshot_path="",
                created_at=datetime.now(timezone.utc).isoformat(),
                mode="camera_rescue",
                sensitivity="balanced",
                score=0.8,
                threshold=0.48,
                reason="visual_backup_trigger",
                object_detected=False,
                trigger_count=1,
                features={},
                category="visual_backup",
            )

            summary = store.motion_effectiveness(days=1)["by_camera"]["gate"]["camera_rescue"]

            self.assertEqual(summary["visual_backup_attempts"], 1)
            self.assertEqual(summary["visual_backup_no_object"], 1)
            self.assertEqual(summary["visual_filtered"], 0)
            self.assertEqual(summary["total_decisions"], 0)

    def test_visual_backup_scene_learning_hold_is_not_counted_as_detector_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            store.add_motion_audit(
                camera_id="front-door",
                snapshot_path="",
                created_at=datetime.now(timezone.utc).isoformat(),
                mode="camera_rescue",
                sensitivity="balanced",
                score=0.8,
                threshold=0.48,
                reason="startup_not_ready",
                object_detected=None,
                trigger_count=0,
                features={"visual_backup_scene_ready": False},
                category="visual_backup",
            )

            summary = store.motion_effectiveness(days=1)["by_camera"]["front-door"]["camera_rescue"]

            self.assertEqual(summary["visual_backup_not_ready"], 1)
            self.assertEqual(summary["visual_backup_attempts"], 0)
            self.assertEqual(summary["visual_backup_incomplete"], 0)

    def test_motion_already_covered_by_an_incident_is_no_detector_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            for reason in ("no_eligible_object", "route_target_already_admitted"):
                for category in ("visual_backup", "active_followup", "qualification"):
                    store.add_motion_audit(
                        camera_id="gate", snapshot_path="",
                        created_at=datetime.now(timezone.utc).isoformat(),
                        mode="camera_rescue", sensitivity="balanced", score=0.8, threshold=0.48,
                        reason=reason, object_detected=False if reason == "no_eligible_object" else None,
                        trigger_count=1, features={"entry": f"{reason}:{category}"}, category=category,
                    )

            summary = store.motion_effectiveness(days=1)["by_camera"]["gate"]["camera_rescue"]

            self.assertEqual(summary["visual_backup_attempts"], 1)
            self.assertEqual(summary["active_followup_attempts"], 1)
            self.assertEqual(summary["visual_filtered"], 1)
            self.assertEqual(summary["visual_backup_incomplete"], 0)
            self.assertEqual(summary["active_followup_incomplete"], 0)
            self.assertEqual(summary["unreviewed_visual_filters"], 0)

    def test_visual_backup_below_threshold_is_not_counted_as_detector_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            store.add_motion_audit(
                camera_id="back-left",
                snapshot_path="motion.webp",
                created_at=datetime.now(timezone.utc).isoformat(),
                mode="camera_rescue",
                sensitivity="balanced",
                score=0.697,
                threshold=0.48,
                reason="visual_backup_below_threshold",
                object_detected=None,
                trigger_count=0,
                features={"visual_backup_required_score": 0.73},
                category="visual_backup",
            )

            summary = store.motion_effectiveness(days=1)["by_camera"]["back-left"]["camera_rescue"]

            self.assertEqual(summary["visual_backup_below_threshold"], 1)
            self.assertEqual(summary["visual_backup_attempts"], 0)
            self.assertEqual(summary["visual_backup_incomplete"], 0)

    def test_suppressed_motion_audit_retry_is_idempotent_after_read_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            payload = {
                "decision_id": "decision-gate-1800",
                "camera_id": "gate",
                "snapshot_path": "",
                "created_at": "2026-07-26T18:00:00+00:00",
                "mode": "enforce",
                "sensitivity": "balanced",
                "score": 0.2,
                "threshold": 0.48,
                "reason": "low_score",
                "object_detected": None,
                "trigger_count": 1,
                "features": {"persistence": 0.2},
            }
            with patch.object(
                store,
                "get_motion_audit",
                side_effect=RuntimeError("post-commit read failed"),
            ):
                with self.assertRaisesRegex(RuntimeError, "post-commit read failed"):
                    store.add_motion_audit(**payload)

            retry = store.add_motion_audit(
                **{**payload, "snapshot_path": "snapshot-now-available.jpg"}
            )
            rows, total = store.motion_audits(camera_id="gate")

            self.assertEqual(total, 1)
            self.assertEqual(rows[0]["id"], retry["id"])
            self.assertEqual(rows[0]["decision_id"], "decision-gate-1800")
            self.assertEqual(rows[0]["snapshot_path"], "snapshot-now-available.jpg")


if __name__ == "__main__":
    unittest.main()
