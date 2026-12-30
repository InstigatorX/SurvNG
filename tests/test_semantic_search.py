from __future__ import annotations

import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
import cv2

from survng.app import semantic_changes
from survng.app.semantic_search import (
    IsolatedOpenVinoManifestEncoder,
    OpenVinoManifestEncoder,
    SemanticEvidence,
    SemanticIndex,
    SemanticInferenceError,
    SemanticModelIdentity,
    SemanticQueryPlan,
    SemanticSearchService,
    _semantic_encoder_worker_main,
    fingerprint_model_package,
    normalized_matrix,
    semantic_query_plan,
    semantic_event_objects,
    _semantic_text_inputs,
    _utc_epoch,
)


class SemanticCompilationPolicyTest(unittest.TestCase):
    def test_both_towers_receive_the_gpu_compilation_guard(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "image_encoder.xml").touch()
            (root / "text_encoder.xml").touch()
            identity = SemanticModelIdentity("test", "model", "preprocessing", 4)
            for device, expected in (("GPU", {"COMPILATION_NUM_THREADS": 1}), ("CPU", {})):
                with self.subTest(device=device):
                    core = Mock()
                    with (
                        patch("openvino.Core", return_value=core),
                        patch("survng.app.semantic_search._semantic_tokenizer"),
                    ):
                        OpenVinoManifestEncoder(root, {"image": {}, "text": {}}, device, identity)
                    self.assertEqual(core.compile_model.call_count, 2)
                    self.assertEqual(
                        [call.args for call in core.compile_model.call_args_list],
                        [(str(root / "image_encoder.xml"), device, expected),
                         (str(root / "text_encoder.xml"), device, expected)],
                    )


class SemanticTextWorkerTest(unittest.TestCase):
    def test_replacement_worker_must_use_the_same_vocabulary(self) -> None:
        identity = SemanticModelIdentity("test", "model", "prep", 2)
        ctx = Mock()
        links = [Mock() for _ in range(3)]
        processes = [Mock() for _ in links]
        # Even a rejected worker that ignores terminate must be reaped.
        processes[2].kill.side_effect = lambda: setattr(processes[2].is_alive, "return_value", False)
        ctx.Pipe.side_effect = [(link, Mock()) for link in links]
        ctx.Process.side_effect = processes
        for i, digest in enumerate(("a", "a", "b")):
            links[i].recv.side_effect = [
                {"type": "ready", "vocabulary_digest": digest * 64},
                {"type": "result", "id": i, "value": [[1, 0]]},
            ]
        with patch("survng.app.semantic_search.multiprocessing.get_context", return_value=ctx):
            proxy = IsolatedOpenVinoManifestEncoder(Path("unused"), {}, "CPU", identity)
            try:
                processes[0].is_alive.return_value = False
                np.testing.assert_array_equal(proxy.encode_text(["first"]), [[1, 0]])
                processes[1].is_alive.return_value = False
                with self.assertRaisesRegex(SemanticInferenceError, "vocabulary changed"):
                    proxy.encode_text(["second"])
                links[2].send.assert_not_called()
                links[2].close.assert_called_once()
                processes[2].terminate.assert_called_once()
                self.assertIsNone(proxy.worker_pid)
                with self.assertRaisesRegex(SemanticInferenceError, "vocabulary changed"):
                    proxy.encode_text(["third"])
                self.assertEqual(ctx.Process.call_count, 3)
                processes[2].kill.assert_called_once()
                self.assertEqual(processes[2].join.call_count, 2)
            finally:
                for process in processes:
                    process.is_alive.return_value = False
                proxy.close()

    def test_proxy_starts_and_retries_text_without_loading_the_vocabulary(self) -> None:
        identity = SemanticModelIdentity("test", "model", "prep", 2)
        messages = []
        links = [Mock(), Mock()]
        links[1].recv.return_value = {"type": "result", "id": 2, "value": [[3, 4], [0, 1]]}

        def start(proxy):
            process = proxy._process = Mock()
            process.is_alive.return_value = True

            def exit_worker():
                process.is_alive.return_value = False

            def disconnect(_request):
                exit_worker()
                raise BrokenPipeError

            process.terminate.side_effect = exit_worker
            proxy._connection = links.pop(0)
            if not messages:
                proxy._connection.send.side_effect = disconnect
            messages.append(proxy._connection.send)

        with (
            patch("survng.app.semantic_search._semantic_tokenizer") as tokenizer,
            patch.object(IsolatedOpenVinoManifestEncoder, "_start_locked", start),
        ):
            proxy = IsolatedOpenVinoManifestEncoder(Path("unused"), {}, "CPU", identity)
            try:
                texts = ("車", "Rain, at NIGHT")
                result = proxy.encode_text(texts)
                tokenizer.assert_not_called()
                self.assertIs(proxy.identity, identity)
                np.testing.assert_allclose(result, [[0.6, 0.8], [0, 1]])
                self.assertEqual(len(messages), 2)
                for number, send in enumerate(messages, 1):
                    send.assert_called_once_with({"op": "text", "id": number, "texts": list(texts)})
            finally:
                proxy.close()
            with self.assertRaisesRegex(RuntimeError, "closed"):
                proxy.encode_text(["late"])

    def test_worker_tokenizes_in_order_and_recovers_without_echoing_the_query(self) -> None:
        encoder = OpenVinoManifestEncoder.__new__(OpenVinoManifestEncoder)
        encoder.vocabulary_digest = "c" * 64
        tokens = {"input_ids": np.array([[1], [2]])}
        encoder._tokenizer = Mock(side_effect=[ValueError("private prompt"), tokens])
        encoder.encode_tokens = Mock(return_value=np.eye(2))
        texts = ["車", "Rain, at NIGHT"]
        requests = [
            {"op": "text", "id": 1, "texts": ["private prompt"]},
            {"op": "text", "id": 2, "texts": texts},
            {"op": "shutdown", "id": 3},
        ]
        link = Mock()
        link.recv.side_effect = requests
        with (
            patch("survng.app.semantic_search.OpenVinoManifestEncoder", return_value=encoder),
            patch("survng.app.inference._set_worker_process_name"),
            patch("survng.app.inference._disable_worker_core_dumps"),
        ):
            _semantic_encoder_worker_main(link, "unused", {}, "CPU")

        ready, error, result, stopped = [call.args[0] for call in link.send.call_args_list]
        self.assertEqual(ready["type"], "ready")
        self.assertEqual(ready["vocabulary_digest"], "c" * 64)
        self.assertEqual((error["type"], error["id"]), ("error", 1))
        self.assertIn("ValueError", error["error"])
        self.assertNotIn("private prompt", error["error"])
        self.assertEqual((result["type"], result["id"]), ("result", 2))
        np.testing.assert_array_equal(result["value"], np.eye(2))
        encoder._tokenizer.assert_called_with(texts)
        encoder.encode_tokens.assert_called_once_with(tokens)
        self.assertTrue(all("texts" not in request for request in requests))
        self.assertEqual(stopped, {"type": "stopped", "id": 3})
        link.close.assert_called_once_with()


class SemanticIndexTest(unittest.TestCase):
    def test_semantic_objects_exclude_boxes_not_visible_in_promoted_cover(self) -> None:
        visible = {"label": "car", "snapshot_visible": True}
        absent = {"label": "person", "snapshot_visible": False}

        self.assertEqual(
            semantic_event_objects({"objects": [visible, absent, {"status": "tracking"}]}),
            [visible],
        )

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temporary.name) / "events.db"
        with sqlite3.connect(self.database_path) as connection:
            connection.execute("create table events (id integer primary key)")
            connection.executemany("insert into events(id) values (?)", [(1,), (2,)])
        self.index = SemanticIndex(self.database_path)
        self.identity = SemanticModelIdentity("test", "model-a", "prep-a", 3)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_searches_served_counts_completed_text_and_image_searches(self) -> None:
        from survng.app.config import SemanticSearchConfig

        identity = self.identity

        class Encoder:
            def __init__(self) -> None:
                self.identity = identity
                self.worker_pid = 4242

            def encode_text(self, prompts):
                return np.asarray([[1, 0, 0]] * len(prompts), dtype=np.float32)

            def encode_images(self, images):
                return np.asarray([[1, 0, 0]], dtype=np.float32)

        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True), self.index,
            Path(self.temporary.name), {},
        )
        self.assertEqual(service.searches_served(), {"text": 0, "image": 0})
        self.assertIsNone(service.worker_pid)
        service.encoder = Encoder()

        service.search_text("person at the gate")
        service.search_image(np.ones((8, 8, 3), dtype=np.uint8))
        with self.assertRaises(ValueError):
            service.search_text("   ")

        self.assertEqual(service.searches_served(), {"text": 1, "image": 1})
        self.assertEqual(service.worker_pid, 4242)
        timing = service.search_timing()
        self.assertEqual(timing["last"]["kind"], "image")
        self.assertEqual(timing["last"]["prompts"], 1.0)
        for phase in ("encoder_wait_ms", "encode_ms", "database_ms", "total_ms"):
            self.assertGreaterEqual(timing["last"][phase], 0.0)
            self.assertIn(phase, timing["average"])

    def test_composed_search_validates_only_ranked_candidates_with_full_scan_parity(self) -> None:
        from survng.app.semantic_search import semantic_query_plan

        identity = SemanticModelIdentity("test", "parity-model", "parity-prep", 8)
        with sqlite3.connect(self.database_path) as connection:
            connection.executemany(
                "insert or ignore into events(id) values (?)",
                [(event_id,) for event_id in range(1, 121)],
            )
        rng = np.random.default_rng(7)
        evidence = [
            SemanticEvidence(
                event_id=1 + index // 3,
                camera_id="gate" if index % 2 else "drive",
                captured_at=f"2026-01-01T00:{index // 60:02d}:{index % 60:02d}+00:00",
                source_kind="object_crop",
                source_key=f"crop-{index}",
                image_path=f"snap-{index}.jpg",
                object_label="car",
            )
            for index in range(360)
        ]
        # A third of the evidence resembles "red car"; some rows are near-ties.
        target = rng.normal(size=8)
        base = rng.normal(size=(360, 8))
        base[::3] = target + rng.normal(scale=0.35, size=(120, 8))
        base[::21] = target + rng.normal(scale=0.01, size=(len(base[::21]), 8))
        self.index.upsert(evidence, base, identity)
        plan = semantic_query_plan("red car")
        self.assertTrue(plan.composed)
        component_names = tuple(plan.prompts)

        def red_car_query(seed: int) -> np.ndarray:
            local = np.random.default_rng(seed)
            query = local.normal(size=(len(component_names), 8))
            for name in ("full", "subject", "attribute"):
                query[component_names.index(name)] = target + local.normal(scale=0.2, size=8)
            return query

        executed: list[str] = []

        def search(cached: bool, query: np.ndarray, **filters: object) -> list:
            if cached:
                connect = self.index._connect

                def traced():
                    connection = connect()
                    connection.set_trace_callback(executed.append)
                    return connection

                with patch.object(self.index, "_connect", traced):
                    return self.index.search(query, identity, query_plan=plan, **filters)
            with patch.object(self.index, "_vector_cache_locked", return_value=None):
                return self.index.search(query, identity, query_plan=plan, **filters)

        cases = (
            {},
            {"limit": 3},
            {"limit": 5, "unique_events": True},
            {"camera_ids": ["gate"], "limit": 10},
            {"minimum_score": 0.2},
        )
        returned = 0
        for seed in range(6):
            query = red_car_query(seed)
            for filters in cases:
                with self.subTest(seed=seed, filters=filters):
                    executed.clear()
                    hits = search(True, query, **filters)
                    returned += len(hits)
                    self.assertEqual(hits, search(False, query, **filters))
                    full_scans = [
                        sql for sql in executed
                        if "from semantic_embeddings" in sql and "id in (" not in sql
                        and "order by captured_at" in sql
                    ]
                    self.assertEqual(full_scans, [])
        self.assertGreater(returned, 30)

        # Plain single-prompt searches validate ranked IDs in growing batches;
        # a small bulk size forces several batch sizes within one search.
        plain = SemanticQueryPlan("car", {"full": "car"})
        with patch.object(SemanticIndex, "VECTOR_LOAD_BATCH_ROWS", 16):
            for seed in range(4):
                query = red_car_query(seed)[[component_names.index("full")]]
                for filters in cases:
                    with self.subTest(plain_seed=seed, filters=filters):
                        cached = self.index.search(query, identity, query_plan=plain, **filters)
                        with patch.object(self.index, "_vector_cache_locked", return_value=None):
                            scanned = self.index.search(query, identity, query_plan=plain, **filters)
                        self.assertEqual(cached, scanned)
                        if not filters.get("minimum_score"):
                            self.assertTrue(cached)

    def test_search_reports_phase_timing(self) -> None:
        self.index.upsert(
            [SemanticEvidence(1, "gate", "2026-01-01T00:00:00+00:00", "full_frame", "frame", "a.jpg")],
            [[1, 0, 0]],
            self.identity,
        )
        timing: dict[str, float] = {}

        hits = self.index.search([1, 0, 0], self.identity, timing=timing)

        self.assertEqual(len(hits), 1)
        self.assertEqual(
            set(timing),
            {"prepare_ms", "cache_ms", "score_ms", "database_ms", "rank_ms"},
        )
        self.assertTrue(all(value >= 0.0 for value in timing.values()))

    def test_observation_lookup_uses_the_observation_index(self) -> None:
        with self.index._connect() as connection:
            plan = connection.execute(
                "explain query plan select 1 from semantic_embeddings "
                "where observation_id=? and image_path=? and model_fingerprint=? "
                "and preprocessing_fingerprint=? limit 1",
                ("observation", "snapshot.jpg", "model-a", "prep-a"),
            ).fetchall()
        detail = " ".join(str(row[-1]) for row in plan)
        self.assertIn("idx_semantic_observation", detail)

    def test_candidate_order_uses_the_generation_search_index(self) -> None:
        with self.index._connect() as connection:
            plan = connection.execute(
                "explain query plan select id from semantic_embeddings "
                "where model_fingerprint=? and preprocessing_fingerprint=? "
                "order by captured_at desc,id desc limit 10",
                ("model-a", "prep-a"),
            ).fetchall()
        detail = " ".join(str(row[-1]) for row in plan)
        self.assertIn("idx_semantic_generation_search", detail)
        self.assertNotIn("TEMP B-TREE", detail)

    def test_retained_cover_deduplication_uses_partial_index(self) -> None:
        with self.index._connect() as connection:
            plan = connection.execute(
                "explain query plan select 1 from semantic_embeddings candidate "
                "where exists(select 1 from semantic_embeddings observed "
                "where observed.observation_id<>'' "
                "and observed.event_id=candidate.event_id "
                "and observed.image_path=candidate.image_path "
                "and observed.bbox_json=candidate.bbox_json "
                "and observed.model_fingerprint=candidate.model_fingerprint "
                "and observed.preprocessing_fingerprint="
                "candidate.preprocessing_fingerprint)"
            ).fetchall()
        detail = " ".join(str(row[-1]) for row in plan)
        self.assertIn("idx_semantic_retained_cover", detail)

    def test_semantic_text_inputs_maps_multiple_manifest_inputs(self) -> None:
        tokens = {
            "input_ids": np.asarray([[1, 2]], dtype=np.int64),
            "attention_mask": np.asarray([[1, 1]], dtype=np.int64),
        }
        mapped = _semantic_text_inputs({
            "inputs": {
                "input_ids": "tokens",
                "attention_mask": "mask",
            }
        }, tokens, object())

        self.assertEqual(set(mapped), {"tokens", "mask"})
        np.testing.assert_array_equal(mapped["tokens"], tokens["input_ids"])
        np.testing.assert_array_equal(mapped["mask"], tokens["attention_mask"])

    def test_color_vehicle_query_is_decomposed_conservatively(self) -> None:
        plan = semantic_query_plan("white delivery truck")

        self.assertTrue(plan.composed)
        self.assertEqual(plan.prompts["subject"], "a delivery truck")
        self.assertEqual(plan.prompts["attribute"], "a white vehicle")
        self.assertIn("not_black", plan.contradictions)
        self.assertFalse(semantic_query_plan("person carrying a box").composed)

    def test_compound_query_rejects_contradictory_attribute_match(self) -> None:
        evidence = [
            SemanticEvidence(1, "gate", "now", "object_crop", "car:0", "one.webp", "car"),
            SemanticEvidence(2, "gate", "now", "object_crop", "car:0", "two.webp", "car"),
        ]
        # Candidate 1 supports the complete query, subject, and requested color.
        # Candidate 2 has a strong complete-query score but matches black better.
        self.index.upsert(
            evidence,
            [[0.8, 0.5, 0.3], [0.8, 0.5, -0.3]],
            self.identity,
        )
        plan = SemanticQueryPlan(
            "white delivery truck",
            {
                "full": "white delivery truck",
                "subject": "a delivery truck",
                "attribute": "a white vehicle",
                "not_black": "a black vehicle",
            },
            required=("subject", "attribute"),
            contradictions=("not_black",),
        )
        queries = normalized_matrix([
            [1.0, 0.0, 0.0],
            [0.8, 0.6, 0.0],
            [0.8, 0.0, 0.6],
            [0.8, 0.0, -0.6],
        ])

        hits = self.index.search(queries, self.identity, query_plan=plan, limit=10)

        self.assertEqual([hit.event_id for hit in hits], [1])
        self.assertEqual(hits[0].match_strength, "strong_match")
        self.assertEqual(
            set(hits[0].component_scores or {}),
            {"full", "subject", "attribute"},
        )

    def test_fixed_image_preprocessing_preserves_manifest_shape(self) -> None:
        image = np.zeros((80, 240, 3), dtype=np.uint8)
        prepared = OpenVinoManifestEncoder.prepare_images([image], {
            "size": 224,
            "resize_mode": "fixed",
            "mean": [0.0, 0.0, 0.0],
            "std": [1.0, 1.0, 1.0],
        })

        self.assertEqual(prepared.shape, (1, 3, 224, 224))

    def test_normalization_rejects_invalid_embeddings(self) -> None:
        with self.assertRaises(ValueError):
            normalized_matrix([0.0, 0.0])
        with self.assertRaises(ValueError):
            normalized_matrix([1.0, float("nan")])

    def test_search_ranks_cosine_similarity_and_preserves_evidence(self) -> None:
        evidence = [
            SemanticEvidence(1, "gate", "2026-08-03T12:00:00+00:00", "full_frame", "frame", "one.webp"),
            SemanticEvidence(2, "driveway", "2026-08-03T12:01:00+00:00", "object_crop", "car:0", "two.webp", "car", (1, 2, 3, 4)),
        ]
        self.assertEqual(
            self.index.upsert(evidence, [[1, 0, 0], [0.8, 0.2, 0]], self.identity),
            2,
        )

        hits = self.index.search([1, 0, 0], self.identity, limit=2)

        self.assertEqual([hit.event_id for hit in hits], [1, 2])
        self.assertEqual(hits[1].bbox, (1, 2, 3, 4))
        self.assertGreater(hits[0].score, hits[1].score)

    def test_search_scores_the_entire_generation_without_a_recent_row_cap(self) -> None:
        with sqlite3.connect(self.database_path) as connection:
            connection.executemany("insert into events(id) values (?)", [(3,), (4,)])
        evidence = [
            SemanticEvidence(1, "gate", "2026-01-01", "full_frame", "frame", "one.webp"),
            SemanticEvidence(2, "gate", "2026-02-01", "full_frame", "frame", "two.webp"),
            SemanticEvidence(3, "gate", "2026-03-01", "full_frame", "frame", "three.webp"),
            SemanticEvidence(4, "gate", "2026-04-01", "full_frame", "frame", "four.webp"),
        ]
        self.index.upsert(
            evidence,
            [[1, 0, 0], [0, 1, 0], [0, 1, 0], [0, 1, 0]],
            self.identity,
        )
        # A legacy newest-row cap of two would exclude the oldest, best match.
        self.index.MAX_CANDIDATE_ROWS = 2

        hits = self.index.search([1, 0, 0], self.identity, limit=1)

        self.assertEqual([hit.event_id for hit in hits], [1])
        self.assertIsNone(
            self.index.search_cache_status(self.identity)["candidate_cap"]
        )

    def test_ranked_metadata_batches_continue_until_filters_find_a_match(self) -> None:
        with sqlite3.connect(self.database_path) as connection:
            connection.executemany("insert into events(id) values (?)", [(3,), (4,)])
        evidence = [
            SemanticEvidence(1, "other", "one", "full_frame", "frame", "one.webp"),
            SemanticEvidence(2, "other", "two", "full_frame", "frame", "two.webp"),
            SemanticEvidence(3, "gate", "three", "full_frame", "frame", "three.webp"),
            SemanticEvidence(4, "gate", "four", "full_frame", "frame", "four.webp"),
        ]
        self.index.upsert(
            evidence,
            [[1, 0, 0], [.9, .1, 0], [.8, .2, 0], [0, 1, 0]],
            self.identity,
        )
        self.index.VECTOR_LOAD_BATCH_ROWS = 2

        hits = self.index.search(
            [1, 0, 0], self.identity, camera_ids=["gate"], limit=1,
        )

        self.assertEqual([hit.event_id for hit in hits], [3])

    def test_vector_cache_applies_live_upsert_delta(self) -> None:
        evidence = [
            SemanticEvidence(1, "gate", "now", "full_frame", "frame", "one.webp")
        ]
        self.index.upsert(evidence, [[1, 0, 0]], self.identity)
        self.index.search([1, 0, 0], self.identity)

        self.index.upsert(evidence, [[0, 1, 0]], self.identity)
        hits = self.index.search([0, 1, 0], self.identity)

        self.assertAlmostEqual(hits[0].score, 1.0, places=3)
        status = self.index.search_cache_status(self.identity)
        self.assertEqual(status["state"], "ready")
        self.assertEqual(status["rows"], 1)
        self.assertEqual(status["delta_rows"], 1)

    def test_deletes_in_other_generations_leave_live_deltas_and_observations_intact(self) -> None:
        other = SemanticModelIdentity("test", "model-a", "prep-b", 3)
        frame = SemanticEvidence(1, "gate", "now", "full_frame", "frame", "one.webp")
        scene = SemanticEvidence(1, "gate", "now", "object_crop", "crop", "scene.webp",
                                 observation_id="observation")
        self.index.upsert([frame], [[0, 0, 1]], other)
        self.index.upsert([scene], [[1, 0, 0]], self.identity)
        self.index.warm_search_cache(self.identity)
        self.index.upsert([scene], [[0, 1, 0]], self.identity)
        listener = Mock()
        self.index.add_write_listener(listener)
        with patch.object(
            self.index, "_build_vector_cache_locked", wraps=self.index._build_vector_cache_locked,
        ) as build:
            self.assertEqual(self.index.delete_event(1, expected_event={"id": 1}), 1)
            listener.assert_called_once_with(None, frozenset({1}))
            self.index.warm_search_cache(self.identity)
            self.assertEqual(self.index.search([0, 1, 0], self.identity)[0].score, 1.0)
            build.assert_not_called()
            self.assertEqual(self.index.delete_event(1, expected_event={"id": 1}, include_observations=True), 1)
            self.assertEqual(self.index.search([0, 1, 0], self.identity), [])
            build.assert_called_once()

    def test_forced_rebuild_uses_committed_writes_without_scanning_between_them(self) -> None:
        frame = SemanticEvidence(1, "gate", "now", "full_frame", "frame", "one.webp")
        crop = SemanticEvidence(2, "gate", "now", "object_crop", "crop", "two.webp")
        self.index.upsert([frame, crop], [[1, 0, 0], [0, 0, 1]], self.identity)
        self.index.warm_search_cache(self.identity)
        with patch.object(self.index, "_generation_signature", wraps=self.index._generation_signature) as scan:
            self.assertEqual(self.index.delete_generation_source(self.identity, "object_crop"), 1)
            self.index.upsert([frame], [[0, 1, 0]], self.identity)
            scan.assert_not_called()
        hits = self.index.search([0, 1, 0], self.identity)
        self.assertEqual([(hit.event_id, hit.score) for hit in hits], [(1, 1.0)])

    def test_delete_invalidates_a_generation_loaded_during_its_transaction(self) -> None:
        from contextlib import contextmanager

        other = SemanticModelIdentity("test", "model-b", "prep-a", 3)
        frame = SemanticEvidence(1, "gate", "now", "full_frame", "frame", "one.webp")
        self.index.upsert([frame], [[1, 0, 0]], other)
        self.index.warm_search_cache(self.identity)
        connect = self.index._connect

        @contextmanager
        def switch_before_commit():
            with connect() as connection:
                yield connection
                with patch.object(self.index, "_connect", connect):
                    self.index.warm_search_cache(other)
                    self.assertEqual(self.index.search_cache_status(other)["rows"], 1)

        with patch.object(self.index, "_connect", switch_before_commit):
            self.assertEqual(self.index.delete_event(1), 1)
        self.index.warm_search_cache(other)
        status = self.index.search_cache_status(other)
        self.assertEqual(status["rows"], 0)
        self.assertEqual(status["build_counts"], {"cold": 1, "generation": 1, "forced": 1})
        self.assertEqual(status["last_build"]["reason"], "forced")
        for phase in ("signature_ms", "ids_ms", "vector_fetch_ms", "materialize_ms"):
            self.assertGreaterEqual(status["last_build"][phase], 0)

    def test_receipt_only_write_does_not_mask_an_external_insert(self) -> None:
        self.index.warm_search_cache(self.identity)
        other = SemanticIndex(self.database_path)
        frame = SemanticEvidence(2, "gate", "now", "full_frame", "frame", "two.webp")
        other.upsert([frame], [[1, 0, 0]], self.identity)
        self.index.upsert([], [], self.identity, expected_event={"id": 1}, projection_receipt={"plan_key": "p"})
        hits = self.index.search([1, 0, 0], self.identity)
        self.assertEqual([hit.event_id for hit in hits], [2])
        self.assertEqual(self.index.search_cache_status()["build_counts"], {"cold": 1, "signature": 1})

    def test_live_delta_does_not_mask_an_external_insert(self) -> None:
        other = SemanticIndex(self.database_path)
        frame = SemanticEvidence(1, "gate", "now", "full_frame", "frame", "one.webp")
        second = SemanticEvidence(2, "gate", "now", "full_frame", "frame", "two.webp")
        self.index.warm_search_cache(self.identity)
        other.upsert([second], [[1, 0, 0]], self.identity)
        self.index.upsert([frame], [[0, 1, 0]], self.identity)
        hits = self.index.search([1, 0, 0], self.identity)
        self.assertEqual([hit.event_id for hit in hits], [2, 1])
        # Removing and reinserting a different event leaves the count unchanged.
        other.delete_event(2)
        other.upsert([second], [[0, 0, 1]], self.identity)
        self.index.upsert([frame], [[1, 0, 0]], self.identity)
        hits = self.index.search([0, 0, 1], self.identity)
        self.assertEqual([hit.event_id for hit in hits], [2, 1])

    def test_live_insert_does_not_mask_an_external_replacement(self) -> None:
        other = SemanticIndex(self.database_path)
        first = SemanticEvidence(1, "gate", "now", "full_frame", "frame", "one.webp")
        second = SemanticEvidence(2, "gate", "now", "full_frame", "frame", "two.webp")
        self.index.upsert([first], [[0, 0, 1]], self.identity)
        self.index.warm_search_cache(self.identity)
        # The external replacement keeps the same row count. A later local
        # insert also accounts for the newest id, but not both new rows.
        other.delete_event(1)
        other.upsert([first], [[1, 0, 0]], self.identity)
        self.index.upsert([second], [[0, 1, 0]], self.identity)
        hits = self.index.search([1, 0, 0], self.identity)
        self.assertEqual([(hit.event_id, hit.score) for hit in hits], [(1, 1.0), (2, 0.0)])
        self.assertEqual(self.index.search_cache_status()["last_build"]["reason"], "signature")

    def test_new_ids_from_other_generations_allow_a_bounded_refresh(self) -> None:
        other = SemanticModelIdentity("test", "model-b", "prep-a", 3)
        first = SemanticEvidence(1, "gate", "now", "full_frame", "frame", "one.webp")
        second = SemanticEvidence(2, "gate", "now", "full_frame", "frame", "two.webp")
        self.index.warm_search_cache(self.identity)
        self.index.upsert([first], [[0, 1, 0]], other)
        self.index.upsert([second], [[1, 0, 0]], self.identity)
        self.index.warm_search_cache(self.identity)
        self.assertEqual(self.index.search_cache_status()["build_counts"], {"cold": 1})
        self.assertEqual(self.index.search_cache_status()["delta_rows"], 1)

        # With three rows to check and a two-row budget, rebuild conservatively.
        self.index.VECTOR_CACHE_MAX_DELTA_ROWS = 2
        crop = SemanticEvidence(2, "gate", "now", "object_crop", "crop", "two.webp")
        self.index.upsert([second, crop], [[0, 0, 1], [0, 1, 0]], other)
        self.index.upsert([first], [[0, 1, 0]], self.identity)
        hits = self.index.search([1, 0, 0], self.identity)
        self.assertEqual([hit.event_id for hit in hits], [2, 1])
        self.assertEqual(self.index.search_cache_status()["rows"], 2)
        self.assertEqual(self.index.search_cache_status()["last_build"]["reason"], "signature")

    def test_external_retention_delete_rebuilds_the_vector_cache(self) -> None:
        evidence = [
            SemanticEvidence(1, "gate", "now", "full_frame", "frame", "one.webp"),
            SemanticEvidence(2, "gate", "now", "full_frame", "frame", "two.webp"),
        ]
        self.index.upsert(evidence, [[1, 0, 0], [0, 1, 0]], self.identity)
        self.assertEqual(len(self.index.search([1, 0, 0], self.identity)), 2)

        with self.index._connect() as connection:
            connection.execute("delete from events where id=1")

        hits = self.index.search([1, 0, 0], self.identity)

        self.assertEqual([hit.event_id for hit in hits], [2])
        self.assertEqual(self.index.search_cache_status(self.identity)["rows"], 1)

    def test_memory_budget_falls_back_to_an_exact_chunked_full_scan(self) -> None:
        evidence = [
            SemanticEvidence(1, "gate", "old", "full_frame", "frame", "one.webp"),
            SemanticEvidence(2, "gate", "new", "full_frame", "frame", "two.webp"),
        ]
        self.index.upsert(evidence, [[1, 0, 0], [0, 1, 0]], self.identity)
        self.index.VECTOR_CACHE_MAX_BYTES = 1

        hits = self.index.search([1, 0, 0], self.identity, limit=2)

        self.assertEqual([hit.event_id for hit in hits], [1, 2])
        status = self.index.search_cache_status(self.identity)
        self.assertEqual(status["state"], "fallback")
        self.assertIn("memory budget", status["error"])

    def test_search_filters_normalized_source_kinds(self) -> None:
        evidence = [
            SemanticEvidence(1, "gate", "now", "full_frame", "frame", "one.webp"),
            SemanticEvidence(2, "gate", "now", "object_crop", "car:0", "two.webp", "car"),
        ]
        self.index.upsert(evidence, [[1, 0, 0], [1, 0, 0]], self.identity)

        hits = self.index.search(
            [1, 0, 0],
            self.identity,
            source_kinds=[" OBJECT_CROP ", "object_crop"],
        )

        self.assertEqual([hit.event_id for hit in hits], [2])
        self.assertEqual(hits[0].source_kind, "object_crop")

    def test_generations_are_isolated(self) -> None:
        evidence = [SemanticEvidence(1, "gate", "now", "full_frame", "frame", "one.webp")]
        self.index.upsert(evidence, [[1, 0, 0]], self.identity)
        other = SemanticModelIdentity("test", "model-b", "prep-a", 3)
        self.index.upsert(evidence, [[0, 1, 0]], other)

        self.assertEqual(self.index.coverage(self.identity)["event_count"], 1)
        self.assertEqual(self.index.coverage(other)["event_count"], 1)
        self.assertEqual(self.index.search([1, 0, 0], self.identity)[0].score, 1.0)

    def test_model_fingerprint_detects_same_size_change_beyond_first_chunk(self) -> None:
        model_dir = Path(self.temporary.name) / "model"
        model_dir.mkdir()
        model_file = model_dir / "weights.bin"
        model_file.write_bytes(b"a" * (1024 * 1024 + 16))
        before = fingerprint_model_package(model_dir)
        with model_file.open("r+b") as handle:
            handle.seek(1024 * 1024 + 8)
            handle.write(b"b")

        self.assertNotEqual(before, fingerprint_model_package(model_dir))

    def _image_manifest(self, model_dir: Path) -> dict:
        model_dir.mkdir(parents=True, exist_ok=True)
        (model_dir / "image_encoder.xml").write_text("<net/>", encoding="utf-8")
        (model_dir / "image_encoder.bin").write_bytes(b"image-weights")
        (model_dir / "text_encoder.xml").write_text("<text/>", encoding="utf-8")
        (model_dir / "text_encoder.bin").write_bytes(b"text-weights")
        tokenizer = model_dir / "tokenizer" / "bpe_simple_vocab_16e6.txt.gz"
        tokenizer.parent.mkdir()
        tokenizer.write_bytes(b"tokenizer")
        return {
            "implementation": "openvino_manifest",
            "dimensions": 3,
            "image_model": "image_encoder.xml",
            "image": {"size": 224, "mean": [0.0, 0.0, 0.0]},
            "text": {"tokenizer_kind": "openclip_bpe", "max_length": 77},
        }


    def test_changed_embedding_tower_starts_new_generation_and_keeps_old_rows(self) -> None:
        model_dir = Path(self.temporary.name) / "model"
        manifest = self._image_manifest(model_dir)
        original = self.index.resolve_model_identity(model_dir, manifest)
        self.index.upsert(
            [SemanticEvidence(1, "gate", "now", "full_frame", "frame", "a.jpg")],
            [[1, 0, 0]],
            original,
        )
        (model_dir / "text_encoder.xml").write_text("<text changed/>", encoding="utf-8")
        text_revised = self.index.resolve_model_identity(model_dir, manifest)
        self.assertNotEqual(text_revised.generation, original.generation)
        (model_dir / "image_encoder.bin").write_bytes(b"different-weights")
        revised = self.index.resolve_model_identity(model_dir, manifest)

        self.assertNotEqual(revised.generation, text_revised.generation)
        self.assertEqual(self.index.coverage(original)["evidence_count"], 1)
        self.assertEqual(self.index.coverage(revised)["evidence_count"], 0)

    def test_backfill_resumes_after_saved_cursor(self) -> None:
        from survng.app.config import SemanticSearchConfig
        from survng.app.semantic_search import SemanticBackfillState

        model_dir = Path(self.temporary.name) / "model"
        manifest = self._image_manifest(model_dir)
        identity = self.index.resolve_model_identity(model_dir, manifest)
        self.index.save_backfill_state(identity, SemanticBackfillState(
            before_created_at="b", before_id=2, head_created_at="c", head_id=3, complete=False,
        ))
        seen: list[tuple] = []

        class Store:
            def recent_compact_since(self, *_args, **_kwargs):
                return []

            def recent_compact(self, _limit, before_created_at=None, before_id=None, camera_id=""):
                seen.append((before_created_at, before_id))
                if before_id == 2:
                    return [{"id": 1, "created_at": "a", "objects_json": "[]"}]
                return []

        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True, backfill_batch_size=2),
            self.index,
            model_dir,
            manifest,
        )
        service.encoder = type("Encoder", (), {"identity": identity})()
        service._backfill(Store())

        self.assertEqual(seen, [("b", 2)])
        state = self.index.backfill_state(identity)
        self.assertTrue(state.complete)
        self.assertEqual((state.before_created_at, state.before_id), ("a", 1))
        self.assertEqual((state.head_created_at, state.head_id), ("c", 3))

    def test_completed_backfill_indexes_only_newer_incidents(self) -> None:
        from survng.app.config import SemanticSearchConfig
        from survng.app.semantic_search import SemanticBackfillState

        model_dir = Path(self.temporary.name) / "model"
        manifest = self._image_manifest(model_dir)
        identity = self.index.resolve_model_identity(model_dir, manifest)
        self.index.save_backfill_state(identity, SemanticBackfillState(
            before_created_at="a", before_id=1, head_created_at="b", head_id=2, complete=True,
        ))
        newer = {
            "id": 4,
            "created_at": "d",
            "snapshot_path": "d.jpg",
            "evidence_revision": 0,
            "objects_json": '[{"label":"person","box":{"x1":1,"y1":1,"x2":2,"y2":2}}]',
        }

        class Store:
            def recent_compact(self, *_args, **_kwargs):
                raise AssertionError("completed backfill walked old history")

            def recent_compact_since(
                self, _limit, after_created_at, after_id,
                before_created_at=None, before_id=None,
            ):
                self.seen = (after_created_at, after_id, before_created_at, before_id)
                return [newer]

        store = Store()
        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True, index_object_crops=False),
            self.index,
            model_dir,
            manifest,
        )
        service.encoder = type("Encoder", (), {"identity": identity})()
        service._backfill(store)

        self.assertEqual(store.seen, ("b", 2, None, None))
        _priority, _sequence, queued = service._queue.get_nowait()
        self.assertEqual(queued["id"], 4)
        state = self.index.backfill_state(identity)
        self.assertTrue(state.complete)
        self.assertEqual((state.head_created_at, state.head_id), ("d", 4))
        self.assertEqual((state.before_created_at, state.before_id), ("a", 1))

    def test_upsert_is_idempotent_per_generation_and_source(self) -> None:
        evidence = [SemanticEvidence(1, "gate", "now", "full_frame", "frame", "one.webp")]
        self.index.upsert(evidence, [[1, 0, 0]], self.identity)
        self.index.upsert(evidence, [[0, 1, 0]], self.identity)

        self.assertEqual(self.index.coverage(self.identity), {"evidence_count": 1, "event_count": 1})
        self.assertAlmostEqual(
            self.index.search([0, 1, 0], self.identity)[0].score,
            1.0,
            places=3,
        )

    def test_motion_metadata_is_not_semantic_evidence(self) -> None:
        from survng.app.config import SemanticSearchConfig

        self.index.upsert(
            [SemanticEvidence(1, "boiler", "now", "full_frame", "frame", "old.webp")],
            [[1, 0, 0]],
            self.identity,
        )
        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True), self.index, Path(self.temporary.name), {}
        )
        service.encoder = type("Encoder", (), {"identity": self.identity})()
        motion_only = {
            "id": 1,
            "camera_id": "boiler",
            "snapshot_path": "snapshot.webp",
            "objects_json": '[{"status":"motion_qualification","motion_qualification":{"accepted":true}}]',
        }

        # Negative evidence settles synchronously, without an encoder task
        # that could race the outbox's authoritative deletion.
        self.assertTrue(service.queue_event(motion_only))
        self.assertTrue(service._queue.empty())
        self.assertEqual(self.index.coverage(self.identity), {"evidence_count": 0, "event_count": 0})

    def test_backdated_event_keeps_cover_time_for_live_and_historical_search(self) -> None:
        from survng.app.config import SemanticSearchConfig

        root = Path(self.temporary.name)
        cv2.imwrite(str(root / "snapshot.jpg"), np.full((100, 200, 3), 127, dtype=np.uint8))
        service = SemanticSearchService(SemanticSearchConfig(enabled=True), self.index, root, {})
        service.encoder = Mock(identity=self.identity)
        service.encoder.encode_images.return_value = np.eye(3, dtype=np.float32)[:2]
        service._storage_dir = root
        captured = "2026-12-01T08:00:12+00:00"
        # Late route confirmation extended the event before indexing its original cover.
        event = {
            "id": 1, "camera_id": "gate", "snapshot_path": "snapshot.jpg",
            "created_at": "2026-12-01T08:00:01+00:00", "evidence_at": captured,
            "objects_json": '[{"label":"car","box":{"x1":10,"y1":20,"x2":110,"y2":80}}]',
        }
        service.index_event(event)
        historical = service._revision_event({**event, "id": 2})
        historical["_semantic_revision"].historical = True
        service.index_event(historical)

        hits = self.index.search(np.array([1, 0, 0]), self.identity, start_at="2026-12-01T08:00:10+00:00")
        self.assertCountEqual(
            [(hit.event_id, hit.source_kind, hit.captured_at) for hit in hits],
            [(i, kind, captured) for i in (1, 2) for kind in ("full_frame", "object_crop")],
        )

    def test_service_indexes_full_frame_and_object_crop(self) -> None:
        from survng.app.config import SemanticSearchConfig

        image_path = Path(self.temporary.name) / "snapshot.jpg"
        cv2.imwrite(str(image_path), np.full((100, 200, 3), 127, dtype=np.uint8))

        class FakeEncoder:
            identity = self.identity

            def encode_images(self, images):
                self.calls = getattr(self, "calls", [])
                self.calls.append([image.shape for image in images])
                vectors = [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
                return np.asarray(vectors[:len(images)], dtype=np.float32)

            def encode_text(self, texts):
                return np.asarray([[1, 0, 0]], dtype=np.float32)

            def close(self):
                return

        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True), self.index, Path(self.temporary.name), {}
        )
        encoder = FakeEncoder()
        service.encoder = encoder
        service._storage_dir = Path(self.temporary.name)
        written = service.index_event({
            "id": 1, "camera_id": "gate", "created_at": "now",
            "snapshot_path": "snapshot.jpg",
            "objects_json": '[{"label":"car","box":{"x1":10,"y1":20,"x2":110,"y2":80}}]',
        })

        self.assertEqual(written, 2)
        self.assertEqual(encoder.calls, [[(100, 200, 3), (60, 100, 3)]])
        self.assertEqual(self.index.coverage(self.identity), {"evidence_count": 2, "event_count": 1})

        # A second pass for the same model generation performs no inference.
        written = service.index_event({
            "id": 1, "camera_id": "gate", "created_at": "now",
            "snapshot_path": "snapshot.jpg",
            "objects_json": '[{"label":"car","box":{"x1":10,"y1":20,"x2":110,"y2":80}}]',
        })
        self.assertEqual(written, 0)
        self.assertEqual(len(encoder.calls), 1)

        # If only crops are missing, repair them without re-encoding the frame.
        self.index.upsert(
            [SemanticEvidence(2, "gate", "now", "full_frame", "frame", "snapshot.jpg")],
            [[1, 0, 0]],
            self.identity,
        )
        service._index_event({
            "id": 2, "camera_id": "gate", "created_at": "now",
            "snapshot_path": "snapshot.jpg",
            "objects_json": '[{"label":"car","box":{"x1":10,"y1":20,"x2":110,"y2":80}}]',
        })
        self.assertEqual(encoder.calls[1], [(60, 100, 3)])
        self.assertEqual(self.index.coverage(self.identity), {"evidence_count": 4, "event_count": 2})

    def test_search_event_object_encodes_scaled_snapshot_crop(self) -> None:
        from survng.app.config import SemanticSearchConfig

        image_path = Path(self.temporary.name) / "snapshot.jpg"
        cv2.imwrite(str(image_path), np.full((100, 200, 3), 127, dtype=np.uint8))
        self.index.upsert(
            [SemanticEvidence(
                2,
                "driveway",
                "now",
                "full_frame",
                "frame",
                "candidate.jpg",
            )],
            [[1, 0, 0]],
            self.identity,
        )

        class FakeEncoder:
            identity = self.identity

            def encode_images(self, images):
                self.calls = getattr(self, "calls", [])
                self.calls.append([image.shape for image in images])
                return np.asarray([[1, 0, 0]], dtype=np.float32)

        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True),
            self.index,
            Path(self.temporary.name),
            {},
        )
        encoder = FakeEncoder()
        service.encoder = encoder
        service._storage_dir = Path(self.temporary.name)

        hits = service.search_event_object(
            {
                "id": 1,
                "snapshot_path": "snapshot.jpg",
                "objects": [{
                    "label": "car",
                    "box": [10, 10, 60, 40],
                    "detection_frame_width": 100,
                    "detection_frame_height": 50,
                }],
            },
            0,
            source_kinds=["full_frame"],
        )

        self.assertEqual(encoder.calls, [[(60, 100, 3)]])
        self.assertEqual([hit.event_id for hit in hits], [2])

    def test_clone_image_generation_preserves_source_and_is_idempotent(self) -> None:
        target = SemanticModelIdentity("candidate", "model-new", "preprocess-new", 3)
        self.index.upsert(
            [SemanticEvidence(1, "gate", "now", "full_frame", "frame", "x.webp")],
            [[1, 0, 0]],
            self.identity,
        )

        self.assertEqual(self.index.clone_image_generation(self.identity, target), 1)
        self.assertEqual(self.index.clone_image_generation(self.identity, target), 0)
        self.assertEqual(self.index.coverage(self.identity)["evidence_count"], 1)
        self.assertEqual(self.index.coverage(target)["evidence_count"], 1)

        incompatible = SemanticModelIdentity("candidate", "other", "other-pre", 4)
        with self.assertRaisesRegex(ValueError, "dimensions"):
            self.index.clone_image_generation(self.identity, incompatible)

    def test_object_crops_are_scaled_ranked_and_bounded(self) -> None:
        from survng.app.config import SemanticSearchConfig

        image_path = Path(self.temporary.name) / "snapshot.jpg"
        cv2.imwrite(str(image_path), np.full((100, 200, 3), 127, dtype=np.uint8))

        class FakeEncoder:
            identity = self.identity

            def encode_images(self, images):
                self.calls = getattr(self, "calls", [])
                self.calls.append([image.shape for image in images])
                if getattr(self, "fail", False):
                    raise RuntimeError("temporary inference failure")
                return np.asarray([[1, 0, 0]] * len(images), dtype=np.float32)

        service = SemanticSearchService(
            SemanticSearchConfig(
                enabled=True,
                index_full_frame=False,
                max_object_crops_per_event=1,
            ),
            self.index,
            Path(self.temporary.name),
            {},
        )
        encoder = FakeEncoder()
        service.encoder = encoder
        service._storage_dir = Path(self.temporary.name)
        event = {
            "id": 1,
            "camera_id": "gate",
            "created_at": "now",
            "snapshot_path": "snapshot.jpg",
            "objects": [
                {"label": "person", "confidence": 0.4, "box": [0, 0, 20, 20]},
                {
                    "label": "car",
                    "confidence": 0.9,
                    "box": [10, 10, 60, 40],
                    "detection_frame_width": 100,
                    "detection_frame_height": 50,
                },
            ],
        }
        service._index_event(event)

        self.assertEqual(encoder.calls, [[(60, 100, 3)]])
        hit = self.index.search([1, 0, 0], self.identity)[0]
        self.assertTrue(hit.source_key.startswith("car:1:"))
        self.assertEqual(hit.bbox, (20, 20, 120, 80))

        # Raising the cap adds only the newly eligible crop.
        service.config.max_object_crops_per_event = 2
        service._index_event(event)
        self.assertEqual(encoder.calls[1], [(20, 20, 3)])
        self.assertEqual(self.index.coverage(self.identity)["evidence_count"], 2)

        # A replacement detection at the same list position replaces stale evidence.
        event["objects"][0]["box"] = [0, 0, 30, 30]
        previous_keys = self.index.event_source_keys(1, self.identity, "object_crop")
        encoder.fail = True
        with self.assertRaisesRegex(RuntimeError, "temporary inference failure"):
            service._index_event(event)
        self.assertEqual(
            self.index.event_source_keys(1, self.identity, "object_crop"),
            previous_keys,
        )
        encoder.fail = False
        service._index_event(event)
        self.assertEqual(encoder.calls[3], [(30, 30, 3)])
        self.assertEqual(self.index.coverage(self.identity)["evidence_count"], 2)

    def test_backfill_skips_noop_motion_cleanup_and_boxless_crop_retry(self) -> None:
        from survng.app.config import SemanticSearchConfig

        class EventStore:
            calls = 0

            def recent_compact(inner_self, *_args):
                inner_self.calls += 1
                if inner_self.calls > 1:
                    return []
                return [
                    {"id": 2, "created_at": "old", "objects_json": "[]"},
                    {
                        "id": 1,
                        "created_at": "new",
                        "objects_json": '[{"label":"person"}]',
                    },
                ]

        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True, index_full_frame=False),
            self.index,
            Path(self.temporary.name),
            {},
        )
        service.encoder = type("Encoder", (), {"identity": self.identity})()
        with patch.object(self.index, "delete_event", wraps=self.index.delete_event) as delete:
            service._backfill(EventStore())

        delete.assert_not_called()
        self.assertTrue(service._queue.empty())

    def test_close_during_initialization_cannot_publish_workers(self) -> None:
        from survng.app.config import SemanticSearchConfig

        constructing = threading.Event()
        release = threading.Event()
        closed = threading.Event()

        class FakeEncoder:
            def __init__(inner_self, *_args):
                constructing.set()
                release.wait(2.0)

            def close(inner_self):
                closed.set()

        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True), self.index, Path(self.temporary.name), {}
        )
        with patch("survng.app.semantic_search.IsolatedOpenVinoManifestEncoder", FakeEncoder):
            service.start(object(), Path(self.temporary.name))
            self.assertTrue(constructing.wait(1.0))
            close_thread = threading.Thread(target=service.close)
            close_thread.start()
            release.set()
            close_thread.join(3.0)

        self.assertFalse(close_thread.is_alive())
        self.assertTrue(closed.is_set())
        self.assertEqual(service.status()["state"], "stopped")
        self.assertIsNone(service.encoder)
        self.assertIsNone(service._thread)
        self.assertIsNone(service._backfill_thread)

    def test_initialization_retries_isolated_worker_crash_and_recovers(self) -> None:
        from survng.app.config import SemanticSearchConfig

        class EventStore:
            def recent_compact(self, *_args):
                return []

        class FakeEncoder:
            identity = self.identity
            worker_pid = 123

            def close(self):
                return

        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True), self.index, Path(self.temporary.name), {}
        )
        with (
            patch(
                "survng.app.semantic_search.IsolatedOpenVinoManifestEncoder",
                side_effect=[RuntimeError(""), FakeEncoder()],
            ) as encoder,
            patch("survng.app.semantic_search.SEMANTIC_WORKER_RETRY_INITIAL_SECONDS", 0.001),
        ):
            service.start(EventStore(), Path(self.temporary.name))
            deadline = time.monotonic() + 2.0
            while service.status()["state"] != "ready" and time.monotonic() < deadline:
                time.sleep(0.005)

        status = service.status()
        self.assertEqual(status["state"], "ready")
        self.assertEqual(status["initialization_attempts"], 1)
        self.assertEqual(status["error"], "")
        self.assertEqual(status["retry_in_seconds"], 0.0)
        self.assertEqual(encoder.call_count, 2)
        service.close()

    def test_close_interrupts_worker_startup_retry_delay(self) -> None:
        from survng.app.config import SemanticSearchConfig

        failed = threading.Event()

        def fail(*_args):
            failed.set()
            raise RuntimeError("native worker exited")

        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True), self.index, Path(self.temporary.name), {}
        )
        with (
            patch(
                "survng.app.semantic_search.IsolatedOpenVinoManifestEncoder",
                side_effect=fail,
            ),
            patch("survng.app.semantic_search.SEMANTIC_WORKER_RETRY_INITIAL_SECONDS", 30.0),
        ):
            service.start(object(), Path(self.temporary.name))
            self.assertTrue(failed.wait(1.0))
            deadline = time.monotonic() + 1.0
            while service.status()["state"] != "recovering" and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertEqual(service.status()["state"], "recovering")
            started = time.monotonic()
            service.close()

        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(service.status()["state"], "stopped")

    def test_restart_discards_sentinel_left_by_stop_during_bootstrap(self) -> None:
        from survng.app.config import SemanticSearchConfig

        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True), self.index, Path(self.temporary.name), {}
        )
        service._state = "initializing"
        service.close()
        self.assertEqual(service._queue.qsize(), 1)

        fake_thread = Mock()
        fake_thread.is_alive.return_value = False
        with patch(
            "survng.app.semantic_search.threading.Thread",
            return_value=fake_thread,
        ):
            service.start(object(), Path(self.temporary.name))

        self.assertEqual(service._queue.qsize(), 0)
        fake_thread.start.assert_called_once()

    def test_close_fails_if_a_semantic_worker_remains_alive(self) -> None:
        from survng.app.config import SemanticSearchConfig

        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True), self.index, Path(self.temporary.name), {}
        )
        encoder = Mock()
        worker = Mock(name="semantic-worker")
        worker.name = "survng-semantic"
        worker.is_alive.return_value = True
        service.encoder = encoder
        service._thread = worker
        service._state = "ready"

        with self.assertRaisesRegex(RuntimeError, "workers did not stop"):
            service.close()

        self.assertEqual(service._state, "stopping")
        encoder.abort.assert_called_once()
        encoder.close.assert_not_called()

    def test_initialization_falls_back_to_cpu_after_configured_device_crashes(self) -> None:
        from survng.app.config import SemanticSearchConfig

        class EventStore:
            def recent_compact(self, *_args):
                return []

        class FakeEncoder:
            identity = self.identity
            worker_pid = 456

            def close(self):
                return

        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True, device="GPU"),
            self.index,
            Path(self.temporary.name),
            {},
        )
        with (
            patch(
                "survng.app.semantic_search.IsolatedOpenVinoManifestEncoder",
                side_effect=[
                    RuntimeError("GPU compiler crash"),
                    RuntimeError("GPU compiler crash"),
                    FakeEncoder(),
                ],
            ) as encoder,
            patch("survng.app.semantic_search.SEMANTIC_WORKER_RETRY_INITIAL_SECONDS", 0.001),
            patch("survng.app.semantic_search.SEMANTIC_WORKER_FALLBACK_DELAY_SECONDS", 0.001),
        ):
            service.start(EventStore(), Path(self.temporary.name))
            deadline = time.monotonic() + 2.0
            while service.status()["state"] != "ready" and time.monotonic() < deadline:
                time.sleep(0.005)

        status = service.status()
        self.assertEqual(status["state"], "ready")
        self.assertEqual(status["configured_device"], "GPU")
        self.assertEqual(status["device"], "CPU")
        self.assertTrue(status["fallback_active"])
        self.assertEqual(status["initialization_attempts"], 2)
        self.assertEqual([call.args[2] for call in encoder.call_args_list], ["GPU", "GPU", "CPU"])
        service.close()

    def test_backfill_supervisor_retries_transient_failures(self) -> None:
        from survng.app.config import SemanticSearchConfig

        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True), self.index, Path(self.temporary.name), {}
        )
        with (
            patch.object(
                service,
                "_backfill",
                side_effect=[sqlite3.OperationalError("busy"), None],
            ) as backfill,
            patch("survng.app.semantic_search.SEMANTIC_BACKFILL_RETRY_SECONDS", 0.001),
        ):
            service._run_backfill(object())

        self.assertEqual(backfill.call_count, 2)

    def test_evidence_field_changes_cancel_in_flight_indexing(self) -> None:
        from survng.app.config import SemanticSearchConfig

        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True), self.index, Path(self.temporary.name), {}
        )
        stored = {
            "id": 1,
            "snapshot_path": "a.webp",
            "evidence_revision": 1,
            "scene_media_revision": 0,
            "objects_json": "[]",
            "cover_requirement": {"attempts": 1},
        }

        class Store:
            def get(self, _event_id: int) -> dict[str, object]:
                return dict(stored)

        service._event_store = Store()
        first = service._revision_event({"id": 1})
        token = first["_semantic_revision"]
        stored["cover_requirement"] = {"attempts": 2}
        second = service._revision_event({"id": 1}, refresh=True)
        self.assertIs(second["_semantic_revision"], token)
        self.assertTrue(token.valid)
        self.assertEqual(token.event["cover_requirement"], {"attempts": 2})
        stored["snapshot_path"] = "b.webp"
        third = service._revision_event({"id": 1}, refresh=True)
        self.assertFalse(token.valid)
        self.assertIsNot(third["_semantic_revision"], token)
        self.assertEqual(third["snapshot_path"], "b.webp")

    def test_cover_receipt_keeps_terminal_scene_skips_for_the_same_revision(self) -> None:
        event = {"id": 1, "snapshot_path": "cover.webp", "scene_media_revision": 0}
        self.index.record_skipped_observations(
            event, self.identity, {("observation-empty", "scene.png")},
        )
        self.index.upsert(
            [],
            [],
            self.identity,
            expected_event=event,
            projection_receipt={
                "plan_key": "plan",
                "indexed_crop_keys": [],
                "skipped_crops": {"crop-1": "empty_after_clipping"},
            },
        )

        self.assertEqual(
            self.index.skipped_observation_keys(1, self.identity, 0),
            {("observation-empty", "scene.png")},
        )
        receipt = self.index.projection_receipt(event, self.identity, "plan")
        self.assertEqual(receipt["skipped_crops"], {"crop-1": "empty_after_clipping"})
        advanced = {**event, "scene_media_revision": 1}
        self.index.upsert(
            [],
            [],
            self.identity,
            expected_event=advanced,
            projection_receipt={"plan_key": "plan", "indexed_crop_keys": [], "skipped_crops": {}},
        )
        self.assertEqual(self.index.skipped_observation_keys(1, self.identity, 1), set())

    def test_unsearchable_event_without_scenes_drops_observation_vectors(self) -> None:
        from survng.app.config import SemanticSearchConfig

        self.index.upsert(
            [SemanticEvidence(
                1, "gate", "now", "object_crop", "scene:observation-1", "scene.png",
                "car", (0, 0, 2, 2), observation_id="observation-1",
            )],
            [[1, 0, 0]],
            self.identity,
        )
        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True), self.index, Path(self.temporary.name), {}
        )

        class Store:
            def get(self, event_id: int) -> dict[str, object]:
                return {"id": event_id, "objects": []}

        service._event_store = Store()
        self.assertTrue(service.queue_event({"id": 1, "objects": []}))
        self.assertEqual(self.index.coverage(self.identity), {"evidence_count": 0, "event_count": 0})

    def test_status_reports_backfill_work_not_an_idle_thread(self) -> None:
        from survng.app.config import SemanticSearchConfig

        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True), self.index, Path(self.temporary.name), {}
        )
        backfill = Mock()
        backfill.is_alive.return_value = True
        service._backfill_thread = backfill

        self.assertFalse(service.status()["backfill_active"])
        service._backfill_running = True
        self.assertTrue(service.status()["backfill_active"])

    def test_backfill_pass_clears_the_indexing_flag_before_quarantine_sleep(self) -> None:
        from survng.app.config import SemanticSearchConfig

        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True), self.index, Path(self.temporary.name), {}
        )
        service.encoder = type("Encoder", (), {"identity": self.identity})()
        observed: list[bool] = []

        def backfill(_event_store: object) -> None:
            observed.append(service.status()["backfill_active"])

        with (
            patch.object(service, "_retry_quarantined_media"),
            patch.object(service, "_backfill", side_effect=backfill),
            patch.object(service.index, "has_media_failures", return_value=False),
            patch.object(service.index, "warm_search_cache") as warm,
        ):
            service._run_backfill(object())

        warm.assert_called_once_with(self.identity, should_stop=service._stop.is_set)
        # The backfill thread's long index reads stop with the service.
        self.assertEqual(service.index._thread_stop.check, service._stop.is_set)
        self.assertEqual(observed, [True])
        self.assertFalse(service.status()["backfill_active"])

    def test_quarantine_retry_defers_a_projection_that_makes_no_progress(self) -> None:
        from survng.app.config import SemanticSearchConfig
        from survng.app.semantic_search import SEMANTIC_MEDIA_QUARANTINE_RETRY_SECONDS

        with sqlite3.connect(self.database_path) as connection:
            connection.executemany(
                "insert into events(id) values (?)",
                [(event_id,) for event_id in range(3, 13)],
            )
        error = RuntimeError("retained image is unavailable")
        recorded_at = time.time()
        with patch("survng.app.semantic_search.time.time", return_value=recorded_at):
            for event_id in range(1, 13):
                self.assertFalse(self.index.record_media_failure(self.identity, event_id, error))
                self.assertFalse(self.index.record_media_failure(self.identity, event_id, error))
                self.assertTrue(self.index.record_media_failure(self.identity, event_id, error))
        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True), self.index, Path(self.temporary.name), {}
        )
        service.encoder = type("Encoder", (), {"identity": self.identity})()

        class Store:
            def get(self, event_id: int) -> dict[str, object]:
                return {
                    "id": event_id,
                    "snapshot_path": "frame.webp",
                    "objects": [{"label": "car", "box": [0, 0, 2, 2]}],
                }

        with (
            patch(
                "survng.app.semantic_search.time.time",
                return_value=recorded_at + SEMANTIC_MEDIA_QUARANTINE_RETRY_SECONDS + 1,
            ),
            patch.object(service, "index_event", return_value=0),
            patch.object(service, "projection_current", return_value=False),
        ):
            service._retry_quarantined_media(Store())
            self.assertEqual(self.index.due_media_failures(self.identity), [11, 12])

    def test_quarantine_retry_defers_one_bad_event_and_continues(self) -> None:
        from survng.app.config import SemanticSearchConfig
        from survng.app.semantic_search import SEMANTIC_MEDIA_QUARANTINE_RETRY_SECONDS

        recorded_at = time.time()
        with patch("survng.app.semantic_search.time.time", return_value=recorded_at):
            for event_id in (1, 2):
                self.assertFalse(self.index.record_media_failure(self.identity, event_id, RuntimeError("media")))
                self.assertFalse(self.index.record_media_failure(self.identity, event_id, RuntimeError("media")))
                self.assertTrue(self.index.record_media_failure(self.identity, event_id, RuntimeError("media")))
        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True), self.index, Path(self.temporary.name), {}
        )
        service.encoder = type("Encoder", (), {"identity": self.identity})()
        seen: list[int] = []

        class Store:
            def get(self, event_id: int) -> dict[str, object]:
                return {"id": event_id, "snapshot_path": "frame.webp"}

        def index_event(event: dict[str, object]) -> int:
            event_id = int(event["id"])
            seen.append(event_id)
            if event_id == 1:
                raise ValueError("corrupt payload")
            return 1

        with (
            patch(
                "survng.app.semantic_search.time.time",
                return_value=recorded_at + SEMANTIC_MEDIA_QUARANTINE_RETRY_SECONDS + 1,
            ),
            patch.object(service, "index_event", side_effect=index_event),
            patch.object(service, "projection_current", return_value=True),
            patch.object(service, "_backfill") as backfill,
        ):
            service._retry_quarantined_media(Store())
            service._backfill(Store())

        self.assertEqual(seen, [1, 2])
        backfill.assert_called_once()
        with sqlite3.connect(self.database_path) as connection:
            row = connection.execute(
                "select next_attempt_at from semantic_media_failures where event_id = 1"
            ).fetchone()
        self.assertGreater(row[0], recorded_at + SEMANTIC_MEDIA_QUARANTINE_RETRY_SECONDS)

    def test_systemic_quarantine_failure_does_not_mark_later_events(self) -> None:
        from survng.app.config import SemanticSearchConfig
        from survng.app.semantic_search import SEMANTIC_MEDIA_QUARANTINE_RETRY_SECONDS

        recorded_at = time.time()
        with patch("survng.app.semantic_search.time.time", return_value=recorded_at):
            for event_id in (1, 2):
                self.assertFalse(self.index.record_media_failure(self.identity, event_id, RuntimeError("media")))
                self.assertFalse(self.index.record_media_failure(self.identity, event_id, RuntimeError("media")))
                self.assertTrue(self.index.record_media_failure(self.identity, event_id, RuntimeError("media")))
        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True), self.index, Path(self.temporary.name), {}
        )
        service.encoder = type("Encoder", (), {"identity": self.identity})()
        seen: list[int] = []

        class Store:
            def get(self, event_id: int) -> dict[str, object]:
                seen.append(event_id)
                if event_id == 1:
                    raise sqlite3.OperationalError("database is locked")
                return {"id": event_id}

        with (
            patch(
                "survng.app.semantic_search.time.time",
                return_value=recorded_at + SEMANTIC_MEDIA_QUARANTINE_RETRY_SECONDS + 1,
            ),
            patch.object(service, "_backfill") as backfill,
        ):
            with self.assertRaises(sqlite3.OperationalError):
                service._retry_quarantined_media(Store())
            backfill.assert_not_called()

        self.assertEqual(seen, [1])
        with sqlite3.connect(self.database_path) as connection:
            attempts = {
                row[0]: row[1]
                for row in connection.execute(
                    "select event_id, next_attempt_at from semantic_media_failures"
                )
            }
        self.assertLessEqual(attempts[1], recorded_at + SEMANTIC_MEDIA_QUARANTINE_RETRY_SECONDS)
        self.assertLessEqual(attempts[2], recorded_at + SEMANTIC_MEDIA_QUARANTINE_RETRY_SECONDS)

    def test_quarantine_retry_drops_an_event_that_cannot_be_indexed(self) -> None:
        from survng.app.config import SemanticSearchConfig
        from survng.app.semantic_search import SEMANTIC_MEDIA_QUARANTINE_RETRY_SECONDS

        error = RuntimeError("retained image is unavailable")
        recorded_at = time.time()
        with patch("survng.app.semantic_search.time.time", return_value=recorded_at):
            self.assertFalse(self.index.record_media_failure(self.identity, 1, error))
            self.assertFalse(self.index.record_media_failure(self.identity, 1, error))
            self.assertTrue(self.index.record_media_failure(self.identity, 1, error))
        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True), self.index, Path(self.temporary.name), {}
        )
        service.encoder = type("Encoder", (), {"identity": self.identity})()

        class Store:
            def get(self, event_id: int) -> dict[str, object]:
                return {"id": event_id}

        with (
            patch(
                "survng.app.semantic_search.time.time",
                return_value=recorded_at + SEMANTIC_MEDIA_QUARANTINE_RETRY_SECONDS + 1,
            ),
            patch.object(service, "index_event", return_value=0),
            patch.object(service, "projection_current", return_value=False),
        ):
            service._retry_quarantined_media(Store())

        self.assertFalse(self.index.has_media_failures(self.identity))

    def test_completed_backfill_does_not_load_every_embedding_id(self) -> None:
        from survng.app.config import SemanticSearchConfig
        from survng.app.semantic_search import SemanticBackfillState

        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True), self.index, Path(self.temporary.name), {}
        )
        service.encoder = type("Encoder", (), {"identity": self.identity})()
        self.index.save_backfill_state(self.identity, SemanticBackfillState(
            before_created_at="2026-01-01T00:00:00+00:00",
            before_id=1,
            head_created_at="2026-01-01T00:00:00+00:00",
            head_id=1,
            complete=True,
        ))

        class Store:
            def recent_compact_since(self, *_args: object) -> list[dict[str, object]]:
                return []

        with patch.object(self.index, "indexed_event_ids", side_effect=AssertionError("full scan")):
            service._backfill(Store())

    def test_stop_aborts_a_slow_cache_warm_without_disabling_the_cache(self) -> None:
        # On a large install the generation signature alone takes seconds,
        # longer than shutdown waits for the backfill thread.
        stop = threading.Event()
        started = threading.Event()

        def slow_signature(connection: sqlite3.Connection, _identity: object) -> object:
            started.set()
            connection.execute(
                "with recursive n(x) as (select 1 union all select x + 1 from n "
                "where x < 30000000) select count(*) from n"
            ).fetchone()  # seconds of work unless interrupted
            raise AssertionError("the signature query was not interrupted")

        with patch.object(SemanticIndex, "_generation_signature", side_effect=slow_signature):
            warm = threading.Thread(
                target=self.index.warm_search_cache,
                args=(self.identity,),
                kwargs={"should_stop": stop.is_set},
                daemon=True,
            )
            warm.start()
            self.assertTrue(started.wait(5.0))
            stopped_at = time.monotonic()
            stop.set()
            warm.join(timeout=5.0)

        self.assertFalse(warm.is_alive())
        self.assertLess(time.monotonic() - stopped_at, 1.0)
        self.assertEqual(self.index._vector_cache_disabled_until, 0.0)
        self.assertEqual(self.index._vector_cache_error, "")

    def _loaded_cache(self) -> object:
        from types import SimpleNamespace

        cache = SimpleNamespace(
            generation=self.identity.vector_key,
            force_rebuild=False,
            expected_signature=(0, 0),
            revisions=None,
            dirty_event_ids=set(),
            window_days=0,
        )
        self.index._vector_cache = cache
        return cache

    def test_stop_aborts_the_signature_read_after_a_semantic_write(self) -> None:
        # The worker records each write in the loaded cache by re-reading the
        # generation signature, the same multi-second statement as the warm-up.
        cache = self._loaded_cache()
        stop = threading.Event()

        def slow_signature(connection: sqlite3.Connection, _identity: object) -> object:
            stop.set()
            connection.execute(
                "with recursive n(x) as (select 1 union all select x + 1 from n "
                "where x < 30000000) select count(*) from n"
            ).fetchone()
            raise AssertionError("the signature query was not interrupted")

        self.index.bind_thread_stop(stop.is_set)
        try:
            with patch.object(SemanticIndex, "_generation_signature", side_effect=slow_signature):
                started = time.monotonic()
                self.index._record_cache_mutation(self.identity, [1])
        finally:
            self.index.bind_thread_stop(None)

        self.assertLess(time.monotonic() - started, 1.0)
        self.assertTrue(cache.force_rebuild)  # the committed write is picked up by a rebuild

    def test_signature_read_after_a_write_is_unchanged_without_a_bound_stop(self) -> None:
        cache = self._loaded_cache()
        with patch.object(SemanticIndex, "_generation_signature", return_value=(3, 9)):
            self.index._record_cache_mutation(self.identity, [1, 2])
        self.assertEqual(cache.expected_signature, (3, 9))
        self.assertEqual(cache.dirty_event_ids, {1, 2})
        self.assertFalse(cache.force_rebuild)

    def test_stop_during_an_in_place_refresh_forces_the_next_load_to_rebuild(self) -> None:
        import time as clock

        cache = self._loaded_cache()
        cache.dirty_event_ids = {1}
        cache.dimensions = self.identity.dimensions
        cache.built_monotonic = clock.monotonic()
        cache.overrides = {}
        stop = threading.Event()

        def interrupted(_connection: object, refreshed: object, _identity: object) -> None:
            refreshed.dirty_event_ids.clear()  # consumed before the interrupt, as the real refresh does
            stop.set()
            raise sqlite3.OperationalError("interrupted")

        with (
            patch.object(SemanticIndex, "_generation_signature", return_value=(0, 0)),
            patch.object(self.index, "_refresh_cache_events_locked", side_effect=interrupted),
        ):
            self.index.warm_search_cache(self.identity, should_stop=stop.is_set)

        self.assertIs(self.index._vector_cache, cache)
        self.assertTrue(cache.force_rebuild)
        self.assertEqual(self.index._vector_cache_error, "")

    def test_stop_during_cache_build_is_not_recorded_as_a_cache_failure(self) -> None:
        stop = threading.Event()

        def interrupted(*_args: object) -> None:
            stop.set()
            raise sqlite3.OperationalError("interrupted")

        with patch.object(self.index, "_build_vector_cache_locked", side_effect=interrupted):
            self.index.warm_search_cache(self.identity, should_stop=stop.is_set)

        self.assertEqual(self.index._vector_cache_disabled_until, 0.0)
        self.assertEqual(self.index._vector_cache_error, "")

    def test_database_error_without_a_stop_still_disables_the_cache(self) -> None:
        with (
            self.assertLogs("uvicorn.error", level="WARNING"),
            patch.object(
                self.index,
                "_build_vector_cache_locked",
                side_effect=sqlite3.OperationalError("disk I/O error"),
            ),
        ):
            self.index.warm_search_cache(self.identity, should_stop=lambda: False)

        self.assertGreater(self.index._vector_cache_disabled_until, 0.0)
        self.assertEqual(self.index._vector_cache_error, "disk I/O error")

    def test_vector_cache_budget_failure_is_logged_once(self) -> None:
        from survng.app.config import SemanticSearchConfig

        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True), self.index, Path(self.temporary.name), {}
        )
        with (
            self.assertLogs("uvicorn.error", level="WARNING") as logs,
            patch.object(
                self.index,
                "_build_vector_cache_locked",
                side_effect=MemoryError(
                    "semantic generation exceeds the exact vector cache memory budget"
                ),
            ),
        ):
            self.index.warm_search_cache(self.identity)
            self.index._vector_cache_disabled_until = 0
            self.index.warm_search_cache(self.identity)

        self.assertEqual(len(logs.output), 1)
        self.assertIn("exact vector cache", logs.output[0])
        self.assertEqual(service.status()["enabled"], True)

    def test_empty_scene_crop_does_not_keep_projection_pending(self) -> None:
        from survng.app.config import SemanticSearchConfig

        image_path = Path(self.temporary.name) / "scene.png"
        self.assertTrue(cv2.imwrite(str(image_path), np.zeros((4, 4, 3), dtype=np.uint8)))
        observation = {
            "id": "observation-empty",
            "event_id": 1,
            "camera_id": "gate",
            "snapshot_path": "scene.png",
            "captured_epoch": 1_000.0,
            "payload_json": (
                '{"label":"car","box":{"x1":900,"y1":1,"x2":950,"y2":2},'
                '"detection_frame_width":1000,"detection_frame_height":1000}'
            ),
        }

        class Store:
            def scene_search_observations(self, event_id=None, after_id="", limit=100):
                return [] if after_id else [observation]

            def scene_observation_media(self, _event_id):
                return [{"id": observation["id"], "snapshot_path": observation["snapshot_path"]}]

            def scene_observation_payloads(self, _ids):
                return [observation]

        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True, index_full_frame=False),
            self.index,
            Path(self.temporary.name),
            {},
        )
        service.encoder = type(
            "Encoder",
            (),
            {"identity": self.identity, "encode_images": Mock(side_effect=AssertionError("encode"))},
        )()
        service._event_store = Store()
        service._storage_dir = Path(self.temporary.name)
        event = {"id": 1, "scene_media_revision": 0}
        self.assertEqual(service._index_scene_observations(event, historical=True), 0)
        self.assertFalse(service._scene_projection_missing(1, self.identity, event))
        self.assertIn(
            ("observation-empty", "scene.png"),
            self.index.skipped_observation_keys(1, self.identity, 0),
        )

    def test_missing_retained_snapshot_is_counted_without_faulting_service(self) -> None:
        from survng.app.config import SemanticSearchConfig

        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True), self.index, Path(self.temporary.name), {}
        )
        service.encoder = type("Encoder", (), {"identity": self.identity})()
        service._storage_dir = Path(self.temporary.name)

        service._index_event({
            "id": 1,
            "snapshot_path": "expired.webp",
            "objects_json": '[{"label":"person"}]',
        })

        self.assertEqual(service.status()["skipped_missing_since_start"], 1)
        self.assertEqual(service.status()["error"], "")

    def test_missing_historical_snapshot_is_retryable(self) -> None:
        from survng.app.config import SemanticSearchConfig
        from survng.app.semantic_search import SemanticMediaUnavailable

        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True), self.index, Path(self.temporary.name), {}
        )
        service.encoder = type("Encoder", (), {"identity": self.identity})()
        service._storage_dir = Path(self.temporary.name)
        event = service._revision_event({
            "id": 1,
            "snapshot_path": "temporarily-unavailable.webp",
            "objects_json": '[{"label":"person"}]',
        })
        event["_semantic_revision"].historical = True

        with self.assertRaises(SemanticMediaUnavailable):
            service._index_event(event)

        invalid = service._revision_event({
            "id": 2,
            "snapshot_path": "/outside-storage/not-an-image.txt",
            "objects_json": '[{"label":"person"}]',
        })
        invalid["_semantic_revision"].historical = True
        with self.assertRaises(SemanticMediaUnavailable):
            service._index_event(invalid)

    def test_outbox_respects_durable_media_deadline_until_new_evidence(self):
        from survng.app.config import SemanticSearchConfig
        from survng.app.evidence_projection import EvidenceProjection
        from survng.app.semantic_search import SEMANTIC_MEDIA_QUARANTINE_RETRY_SECONDS

        event = {"id": 1, "snapshot_path": "missing.jpg", "objects": [{"label": "car"}],
                 "evidence_revision": 5, "scene_media_revision": 8}

        def reopen():
            service = SemanticSearchService(
                SemanticSearchConfig(enabled=True), SemanticIndex(self.database_path),
                Path(self.temporary.name), {},
            )
            service.encoder = Mock(identity=self.identity)
            return service

        with patch("survng.app.semantic_search.time.time", return_value=1000) as clock:
            for _ in range(3):
                self.index.record_media_failure(self.identity, 1, RuntimeError("missing"), event=event)
            service = reopen()
            projection = EvidenceProjection(None, lambda: service, None, Mock())
            for delay in (5, 10, 895):
                clock.return_value = 1000 + delay
                self.assertFalse(projection._semantic_current(service, event, delay))
                self.assertTrue(service._queue.empty())
            self.assertFalse(service.refresh_event(event))
            service._event_store = Mock(spec=["get"], get=Mock(return_value=event))
            compact = dict(event)
            del compact["scene_media_revision"]
            self.assertEqual(service._consume_backfill_rows(service._event_store, [compact]), [])
            for change in ({"evidence_revision": 6}, {"scene_media_revision": 9}, {"snapshot_path": "new.jpg"}):
                self.assertTrue(reopen().queue_event({**event, **change}))
            clock.return_value = 1000 + SEMANTIC_MEDIA_QUARANTINE_RETRY_SECONDS
            self.assertTrue(service.queue_event(event))
            self.assertEqual(len(service._consume_backfill_rows(service._event_store, [compact])), 1)
            self.assertEqual(service._queue.qsize(), 1)
            self.assertEqual(service.index.due_media_failures(self.identity), [1])
            service._retry_quarantined_media(Mock(get=Mock(return_value=event)))
            self.assertEqual(service.index.due_media_failures(self.identity), [1])
            self.assertTrue(service._queue.get_nowait()[2]["_semantic_revision"].historical)
            service.index.clear_media_failure(self.identity, 1)
            self.assertTrue(reopen().queue_event(event))

    def test_unchanged_missing_media_backs_off_across_restarts_and_producers(self):
        from survng.app.config import SemanticSearchConfig
        from survng.app.semantic_search import SemanticMediaUnavailable

        event = {"id": 1, "snapshot_path": "missing.jpg", "objects": [{"label": "car"}],
                 "evidence_revision": 5, "scene_media_revision": 8}
        error = SemanticMediaUnavailable("missing")
        with patch("survng.app.semantic_search.time.time", return_value=1000) as clock:
            for _ in range(3):
                self.index.record_media_failure(self.identity, 1, error, event=event)
            self.assertEqual(self.index.media_retry_at(self.identity, event), 1900)
            clock.return_value = 1900
            self.index.record_media_failure(self.identity, 1, error, event=event)
            self.assertEqual(self.index.media_retry_at(self.identity, event), 3700)
            # A persistent failure from an older installation must not overflow.
            with sqlite3.connect(self.database_path) as conn:
                conn.execute("update semantic_media_failures set failure_count=63608")
            clock.return_value = 3700
            self.index.record_media_failure(self.identity, 1, error, event=event)
            index = SemanticIndex(self.database_path)
            service = SemanticSearchService(SemanticSearchConfig(enabled=True), index,
                                            Path(self.temporary.name), {})
            service.encoder = Mock(identity=self.identity)
            deadline = 3700 + 24 * 3600
            self.assertEqual(index.media_retry_at(self.identity, event), deadline)
            clock.return_value = deadline - 1
            self.assertFalse(service.queue_event(event))
            self.assertFalse(service.refresh_event(event))
            self.assertEqual(service._consume_backfill_rows(None, [event]), [])
            self.assertTrue(service._queue.empty())
            self.assertEqual(index.due_media_failures(self.identity), [])
            changed = {**event, "scene_media_revision": 9}
            self.assertTrue(service.queue_event(changed))
            self.assertTrue(index.record_media_failure(self.identity, 1, error, event=changed))
            self.assertEqual(index.media_retry_at(self.identity, changed), clock.return_value + 900)
            clock.return_value += 900
            self.assertEqual(index.due_media_failures(self.identity), [1])

    def test_quarantined_replacement_failure_stays_scheduled_without_outbox(self):
        from survng.app.config import SemanticSearchConfig
        from survng.app.semantic_search import SemanticMediaUnavailable

        event = {"id": 1, "snapshot_path": "lost.jpg", "scene_media_revision": 2}
        service = SemanticSearchService(SemanticSearchConfig(enabled=True), self.index,
                                        Path(self.temporary.name), {})
        service.encoder = Mock(identity=self.identity)
        with patch("survng.app.semantic_search.time.time", return_value=1000) as clock:
            for _ in range(3):
                self.index.record_media_failure(self.identity, 1, RuntimeError("legacy"))
            clock.return_value = 1901
            with patch.object(service, "index_event", side_effect=SemanticMediaUnavailable("missing")):
                service._retry_quarantined_media(Mock(get=Mock(return_value=event)))
            self.assertEqual(self.index.due_media_failures(self.identity), [])
            self.assertEqual(self.index.media_retry_at(self.identity, event), 2801)
            clock.return_value = 2801
            self.assertEqual(self.index.due_media_failures(self.identity), [1])

    def test_missing_historical_media_is_durably_quarantined_and_retried(self) -> None:
        from survng.app.config import SemanticSearchConfig
        from survng.app.semantic_search import (
            SEMANTIC_MEDIA_QUARANTINE_RETRY_SECONDS,
            _SemanticEventRevision,
        )

        error = RuntimeError("retained image is unavailable")
        self.assertFalse(self.index.record_media_failure(self.identity, 1, error))
        self.assertFalse(self.index.record_media_failure(self.identity, 1, error))
        self.assertTrue(self.index.record_media_failure(self.identity, 1, error))

        reopened = SemanticIndex(self.database_path)
        self.assertTrue(reopened.has_media_failures(self.identity))
        with patch(
            "survng.app.semantic_search.time.time",
            return_value=time.time() + SEMANTIC_MEDIA_QUARANTINE_RETRY_SECONDS + 1,
        ):
            self.assertEqual(reopened.due_media_failures(self.identity), [1])

        # Quarantined work no longer prevents its page cursor from advancing.
        token = _SemanticEventRevision({"id": 1}, historical=True, outcome="quarantined")
        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True),
            reopened, Path(self.temporary.name), {},
        )
        self.assertTrue(service._finish_history_page([token]))
        reopened.clear_media_failure(self.identity, 1)
        self.assertFalse(reopened.has_media_failures(self.identity))

    def test_expired_scene_snapshot_advances_revision_and_removes_vector(self) -> None:
        import json
        from survng.app.config import SemanticSearchConfig
        from survng.app.events import EventStore

        root = Path(self.temporary.name) / "retention"
        store = EventStore(root)
        event = store.add_event(
            camera_id="gate", kind="motion",
            objects_json=json.dumps([{"label": "car", "box": {"x1": 1, "y1": 1, "x2": 8, "y2": 8}}]),
        )
        scene_path = "snapshots/gate/scene.webp"
        store.record_scene_observations(event["id"], [{
            "label": "person", "confidence": .9,
            "box": {"x1": 1, "y1": 1, "x2": 9, "y2": 9},
            "detection_frame_width": 10, "detection_frame_height": 10,
            "captured_at_epoch": 1000, "snapshot_path": scene_path,
        }])
        observation = next(
            item for item in store.scene_search_observations(event_id=event["id"])
            if item["snapshot_path"] == scene_path
        )
        index = SemanticIndex(store.db_path)
        identity = SemanticModelIdentity("test", "retention-model", "retention-prep", 3)
        index.upsert(
            [SemanticEvidence(
                event["id"], "gate", "now", "object_crop", "scene:test",
                scene_path, "person", (1, 1, 9, 9), observation_id=observation["id"],
            )],
            [[1, 0, 0]], identity, expected_observation=observation,
        )
        self.assertEqual(
            [hit.event_id for hit in index.search([1, 0, 0], identity)],
            [event["id"]],
        )
        before = store.get(event["id"])["scene_media_revision"]

        with store._lock, store._connect() as connection:
            store._clear_snapshot_references(connection, [scene_path])

        current = store.get(event["id"])
        self.assertEqual(current["scene_media_revision"], before + 1)
        self.assertTrue(any(
            row["payload"].get("reason") == "scene_snapshot_expired"
            for row in store.pending_evidence_updates()
        ))
        service = SemanticSearchService(
            SemanticSearchConfig(
                enabled=True, index_full_frame=False, index_object_crops=False,
            ),
            index, root, {},
        )
        service.encoder = type("Encoder", (), {"identity": identity})()
        service._event_store = store
        service._storage_dir = root
        service.index_event(current)
        self.assertEqual(index.indexed_observation_keys(event["id"], identity), set())
        self.assertEqual(index.search([1, 0, 0], identity), [])

    def test_live_events_have_priority_over_historical_backfill(self) -> None:
        from survng.app.config import SemanticSearchConfig

        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True), self.index, Path(self.temporary.name), {}
        )
        service.encoder = type("Encoder", (), {"identity": self.identity})()
        service._queue.put_nowait((1, next(service._queue_sequence), {"id": 1}))

        self.assertTrue(service.queue_event({
            "id": 2,
            "snapshot_path": "live.webp",
            "objects_json": '[{"label":"person"}]',
        }))

        priority, _sequence, event = service._queue.get_nowait()
        self.assertEqual(priority, 0)
        self.assertEqual(event["id"], 2)

    def test_historical_backfill_reserves_capacity_for_live_events(self) -> None:
        from survng.app.config import SemanticSearchConfig

        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True, worker_queue_size=16),
            self.index,
            Path(self.temporary.name),
            {},
        )
        service.encoder = type("Encoder", (), {"identity": self.identity})()

        self.assertEqual(service._live_queue_reserve, 4)
        for event_id in range(12):
            service._queue.put_nowait(
                (1, next(service._queue_sequence), {"id": event_id + 1})
            )
        self.assertFalse(service._history_queue_has_capacity())
        self.assertTrue(service.queue_event({
            "id": 99,
            "snapshot_path": "live.webp",
            "objects_json": '[{"label":"person"}]',
        }))

    def test_semantic_worker_uses_distinct_process_name(self) -> None:
        class FakeConnection:
            def __init__(self) -> None:
                self.sent = []

            def send(self, value) -> None:
                self.sent.append(value)

            def recv(self):
                return {"id": 1, "op": "shutdown"}

            def close(self) -> None:
                return

        class FakeEncoder:
            vocabulary_digest = "a" * 64

            def __init__(self, *_args, **_kwargs) -> None:
                return

            def close(self) -> None:
                return

        connection = FakeConnection()
        with (
            patch("survng.app.semantic_search.OpenVinoManifestEncoder", FakeEncoder),
            patch("survng.app.inference._set_worker_process_name") as set_name,
            patch("survng.app.inference._disable_worker_core_dumps"),
        ):
            _semantic_encoder_worker_main(connection, "/models", {}, "GPU")

        set_name.assert_called_once_with("semantic")
        self.assertEqual(connection.sent[0]["type"], "ready")
        self.assertEqual(connection.sent[-1], {"id": 1, "type": "stopped"})


class SemanticCacheWindowTest(unittest.TestCase):
    """The cache holds recent vectors; older ones are read from the database."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temporary.name) / "events.db"
        with sqlite3.connect(self.database_path) as connection:
            connection.execute("create table events (id integer primary key)")
            connection.executemany("insert into events(id) values (?)", [(1,), (2,), (3,), (4,)])
        self.index = SemanticIndex(self.database_path)
        self.identity = SemanticModelIdentity("test", "model-a", "prep-a", 3)
        now = time.time()
        self.old = self._iso(now - 40 * 86_400)
        self.recent = self._iso(now - 86_400)
        evidence = [
            SemanticEvidence(1, "gate", self.old, "full_frame", "frame", "one.webp"),
            SemanticEvidence(2, "gate", self.recent, "full_frame", "frame", "two.webp"),
            SemanticEvidence(3, "gate", self.recent, "full_frame", "frame", "three.webp"),
            SemanticEvidence(4, "gate", self.old, "full_frame", "frame", "four.webp"),
        ]
        self.index.upsert(
            evidence, [[1, 0, 0], [0.9, 0.1, 0], [0, 1, 0], [0.8, 0.2, 0]], self.identity,
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    @staticmethod
    def _iso(epoch: float, suffix: str = "+00:00") -> str:
        from datetime import datetime, timezone

        text = datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")
        return text + suffix

    def _ranked(self, **filters: object) -> list[tuple[int, float]]:
        hits = self.index.search([1, 0, 0], self.identity, limit=10, **filters)
        return [(hit.event_id, round(hit.score, 4)) for hit in hits]

    def _traced(self) -> tuple[list[str], object]:
        executed: list[str] = []
        connect = self.index._connect

        def traced():
            connection = connect()
            connection.set_trace_callback(executed.append)
            return connection

        return executed, patch.object(self.index, "_connect", traced)

    @staticmethod
    def _vector_reads(executed: list[str]) -> list[str]:
        return [sql for sql in executed if sql.startswith("select id, embedding_size, embedding_blob")]

    def test_window_results_match_the_whole_generation_and_no_cache(self) -> None:
        whole = self._ranked()
        self.assertEqual([event_id for event_id, _score in whole], [1, 2, 4, 3])
        with patch.object(self.index, "_vector_cache_locked", return_value=None):
            self.assertEqual(self._ranked(), whole)
        self.index.set_cache_window_days(30)
        self.assertEqual(self._ranked(), whole)
        status = self.index.search_cache_status(self.identity)
        self.assertEqual(status["mode"], "exact_recent_window")
        self.assertEqual((status["window_days"], status["rows"], status["older_rows"]), (30, 2, 2))
        self.assertTrue(self.old < status["horizon"] < self.recent)

    def test_startup_defers_vector_warm_without_blocking_search_or_shutdown(self) -> None:
        from survng.app.config import SemanticSearchConfig

        self.index._initial_warm_ready = Mock(side_effect=[False, True])
        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True), self.index, Path(self.temporary.name), {}
        )
        service.encoder = Mock(identity=self.identity)
        during = []

        def pending(seconds):
            self.assertLessEqual(seconds, 1)
            self.assertFalse(service._backfill_running)
            during.append(self._ranked())
            self.assertIsNone(self.index._vector_cache)
            return False

        with (
            patch.object(service, "_retry_quarantined_media"),
            patch.object(service, "_backfill"),
            patch.object(self.index, "has_media_failures", return_value=False),
            patch.object(service._stop, "wait", side_effect=pending),
        ):
            service._run_backfill(object())
        self.assertEqual(during, [self._ranked()])
        self.assertEqual([key for key, _ in during[0]], [1, 2, 4, 3])
        self.assertIsNotNone(self.index._vector_cache)
        self.assertFalse(self.index.initial_warm_pending)

    def test_startup_stop_wakes_cache_deferral(self) -> None:
        from survng.app.config import SemanticSearchConfig

        self.index._initial_warm_ready = lambda: False
        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True), self.index, Path(self.temporary.name), {}
        )
        service.encoder = Mock(identity=self.identity)
        with (
            patch.object(service, "_retry_quarantined_media"),
            patch.object(service, "_backfill"),
            patch.object(self.index, "has_media_failures", return_value=False),
            patch.object(self.index, "warm_search_cache") as warm,
            patch.object(service._stop, "wait", return_value=True) as wait,
        ):
            service._run_backfill(object())
        warm.assert_not_called()
        wait.assert_called_once()

    def test_a_range_inside_the_window_reads_no_vectors_from_the_database(self) -> None:
        self.index.set_cache_window_days(30)
        self._ranked()
        executed, traced = self._traced()
        with traced:
            ranked = self._ranked(start_at=self._iso(time.time() - 5 * 86_400, "Z"))
        self.assertEqual([event_id for event_id, _score in ranked], [2, 3])
        self.assertEqual(self._vector_reads(executed), [])

    def test_a_search_past_the_window_reads_only_the_older_vectors(self) -> None:
        self.index.set_cache_window_days(30)
        self._ranked()
        executed, traced = self._traced()
        with traced:
            self._ranked()
        reads = self._vector_reads(executed)
        self.assertEqual(len(reads), 1)
        self.assertIn("and captured_at < '", reads[0])

    def test_a_range_before_the_window_does_not_use_the_cache(self) -> None:
        self.index.set_cache_window_days(30)
        self._ranked()
        with patch.object(self.index, "_cached_scores") as cached, \
                patch.object(self.index, "_vector_cache_locked") as load:
            # Nor does it wait for a load another search is making.
            held = threading.Event()
            release = threading.Event()

            def loading() -> None:
                with self.index._cache_lock:
                    held.set()
                    release.wait(10)

            other = threading.Thread(target=loading)
            other.start()
            held.wait(5)
            try:
                ranked = self._ranked(end_at=self._iso(time.time() - 35 * 86_400, "Z"))
            finally:
                release.set()
                other.join()
        cached.assert_not_called()
        load.assert_not_called()
        self.assertEqual([event_id for event_id, _score in ranked], [1, 4])

    def test_a_row_moved_before_the_window_is_counted_once(self) -> None:
        self.index.set_cache_window_days(30)
        self._ranked()
        # A live rewrite of a cached row with an older time: it is in the
        # cache's live delta and in the older database read.
        self.index.upsert(
            [SemanticEvidence(2, "gate", self.old, "full_frame", "frame", "two.webp")],
            [[0.7, 0.3, 0]], self.identity,
        )
        ranked = self._ranked()
        self.assertEqual([event_id for event_id, _score in ranked], [1, 4, 2, 3])
        self.assertEqual([event_id for event_id, _score in self._ranked(end_at=self.old)], [1, 4, 2])

    def test_scoring_does_not_hold_the_cache_lock(self) -> None:
        self.index.set_cache_window_days(30)
        self._ranked()
        scan = self.index._scan_scores
        acquired: list[bool] = []

        def take_the_lock() -> None:
            got = self.index._cache_lock.acquire(timeout=5)
            acquired.append(got)
            if got:
                self.index._cache_lock.release()

        def scan_while_another_search_takes_the_lock(*args, **kwargs):
            other = threading.Thread(target=take_the_lock)
            other.start()
            other.join()
            return scan(*args, **kwargs)

        cached = self.index._cached_scores

        def score_while_another_search_takes_the_lock(*args, **kwargs):
            other = threading.Thread(target=take_the_lock)
            other.start()
            other.join()
            return cached(*args, **kwargs)

        with patch.object(self.index, "_scan_scores", side_effect=scan_while_another_search_takes_the_lock), \
                patch.object(self.index, "_cached_scores", side_effect=score_while_another_search_takes_the_lock):
            self._ranked()
        # Neither scoring the cache nor reading older vectors holds the lock.
        self.assertEqual(acquired, [True, True])

    def test_changing_the_window_rebuilds_the_cache(self) -> None:
        self._ranked()
        self.assertEqual(self.index.search_cache_status(self.identity)["rows"], 4)
        self.index.set_cache_window_days(30)
        self._ranked()
        self.assertEqual(self.index.search_cache_status(self.identity)["rows"], 2)
        self.index.set_cache_window_days(0)
        self._ranked()
        status = self.index.search_cache_status(self.identity)
        self.assertEqual((status["mode"], status["rows"], status["horizon"]), ("exact_full_generation", 4, ""))

    def test_a_bound_in_another_layout_keeps_what_sql_keeps(self) -> None:
        # SQL compares times as text: "…T17:04:30…" <= "…T17:04Z". The
        # cache's date prefilter must not drop what that comparison keeps.
        minute = self.recent[:16] + "Z"
        with patch.object(self.index, "_vector_cache_locked", return_value=None):
            expected = self._ranked(end_at=minute)
        self.assertIn(2, [event_id for event_id, _score in expected])
        self.index.set_cache_window_days(30)
        self.assertEqual(self._ranked(end_at=minute), expected)

    def test_a_late_write_before_the_window_is_read_from_the_database(self) -> None:
        self.index.set_cache_window_days(30)
        self._ranked()
        self.index.upsert(
            [SemanticEvidence(4, "gate", self.old, "object_crop", "car:0", "car.webp", "car")],
            [[0.95, 0.05, 0]], self.identity,
        )
        ranked = self._ranked()
        self.assertEqual([event_id for event_id, _score in ranked], [1, 4, 2, 4, 3])
        self.assertEqual(self.index.search_cache_status(self.identity)["delta_rows"], 0)

    def test_status_describes_the_loaded_cache_until_a_new_window_loads(self) -> None:
        self.index.set_cache_window_days(30)
        self._ranked()
        self.index.set_cache_window_days(0)
        status = self.index.search_cache_status(self.identity)
        self.assertEqual((status["mode"], status["window_days"], status["older_rows"]),
                         ("exact_recent_window", 30, 2))

    def test_the_service_applies_its_window_when_its_loader_runs(self) -> None:
        from survng.app.config import SemanticSearchConfig

        service = SemanticSearchService(
            SemanticSearchConfig(enabled=True, search_cache_days=7), self.index, Path(), {},
        )
        self.assertEqual(self.index._cache_window_days, 0)
        service._stop.set()
        service._initialize(Mock())
        self.assertEqual(self.index._cache_window_days, 7)

    def test_a_changed_window_loads_even_for_a_range_before_the_old_one(self) -> None:
        self.index.set_cache_window_days(30)
        self._ranked()
        self.index.set_cache_window_days(365)
        self._ranked(end_at=self._iso(time.time() - 35 * 86_400, "Z"))
        status = self.index.search_cache_status(self.identity)
        self.assertEqual((status["window_days"], status["rows"]), (365, 4))

    def test_a_rewrite_with_an_unusable_vector_is_not_scored_from_memory(self) -> None:
        self.index.set_cache_window_days(30)
        self._ranked()
        with self.index._connect() as connection:
            connection.execute("update semantic_embeddings set embedding_blob=x'00' where event_id=2")
        self.index._record_cache_mutation(self.identity, [2])
        self.assertNotIn(2, [event_id for event_id, _score in self._ranked()])

    def test_an_unusable_row_that_was_never_loaded_does_not_rebuild(self) -> None:
        self.index.set_cache_window_days(30)
        self._ranked()
        with self.index._connect() as connection:
            connection.execute("update semantic_embeddings set embedding_blob=x'00' where event_id=1")
        self.index._record_cache_mutation(self.identity, [1])
        with patch.object(
            self.index, "_build_vector_cache_locked", wraps=self.index._build_vector_cache_locked,
        ) as build:
            ranked = self._ranked()
        build.assert_not_called()
        self.assertEqual([event_id for event_id, _score in ranked], [2, 4, 3])

    def test_a_failed_load_for_a_replaced_window_does_not_hold_off_the_new_one(self) -> None:
        self.index.set_cache_window_days(365)

        def changed_during_the_load(*_args: object) -> None:
            self.index.set_cache_window_days(30)
            raise MemoryError("the last 365 days of semantic vectors exceed the budget")

        with patch.object(self.index, "_build_vector_cache_locked", side_effect=changed_during_the_load):
            self._ranked()
        self.assertFalse(self.index._quarantined(time.monotonic(), 30))
        self._ranked()
        status = self.index.search_cache_status(self.identity)
        self.assertEqual((status["state"], status["window_days"], status["rows"]), ("ready", 30, 2))

    def test_a_rebuild_during_a_database_read_frees_the_old_cache(self) -> None:
        import gc
        import weakref

        self.index.set_cache_window_days(30)
        self._ranked()
        old = weakref.ref(self.index._vector_cache)
        scan = self.index._scan_scores
        alive: list[bool] = []

        def rebuild_meanwhile(*args, **kwargs):
            with self.index._cache_lock:
                self.index._vector_cache.force_rebuild = True
            other = threading.Thread(target=lambda: self._ranked(start_at=self.recent))
            other.start()
            other.join()
            gc.collect()
            alive.append(old() is not None)
            return scan(*args, **kwargs)

        with patch.object(self.index, "_scan_scores", side_effect=rebuild_meanwhile):
            self._ranked()
        self.assertEqual(alive, [False])

    def _stored_rows(self) -> dict[int, tuple[int, bytes, str]]:
        with sqlite3.connect(self.database_path) as connection:
            return {
                row_id: (event_id, blob, captured)
                for row_id, event_id, blob, captured in connection.execute(
                    "select id, event_id, embedding_blob, captured_at from semantic_embeddings"
                )
            }

    def _build(self, window_days: int, connection: object | None = None):
        with self.index._connect() as opened:
            signature = self.index._generation_signature(opened, self.identity)
            return self.index._build_vector_cache_locked(
                opened if connection is None else connection(opened),
                self.identity, signature, window_days,
            )

    def _assert_cache_holds(self, cache, row_ids: list[int]) -> None:
        stored = self._stored_rows()
        self.assertEqual(cache.row_ids.tolist(), row_ids)
        self.assertEqual(cache.positions, {row_id: index for index, row_id in enumerate(row_ids)})
        for position, row_id in enumerate(row_ids):
            _event_id, blob, captured = stored[row_id]
            np.testing.assert_array_equal(
                cache.vectors[position], np.frombuffer(blob, dtype=np.float16),
            )
            expected = _utc_epoch(captured)
            if expected is None:
                self.assertTrue(np.isnan(cache.captured[position]))
            else:
                self.assertEqual(cache.captured[position], expected)

    def test_the_cache_is_in_id_order_whatever_order_its_read_returns(self) -> None:
        # The covering index can return IDs by event or newest capture first.
        self.index.upsert(
            [SemanticEvidence(1, "gate", self.recent, "full_frame", "frame-b", "one-b.webp")],
            [[0.5, 0.5, 0]], self.identity,
        )
        stored = self._stored_rows()
        recent = sorted(row_id for row_id, row in stored.items() if row[2] == self.recent)
        self.assertEqual(len(recent), 3)
        for batch_rows in (self.index.VECTOR_LOAD_BATCH_ROWS, 2):
            with patch.object(self.index, "VECTOR_LOAD_BATCH_ROWS", batch_rows):
                self._assert_cache_holds(self._build(0), sorted(stored))
                self._assert_cache_holds(self._build(30), recent)

    def test_warm_reads_dense_and_sparse_vector_batches_by_primary_key(self) -> None:
        other = SemanticModelIdentity("test", "model-a", "prep-b", 3)
        extra = SemanticEvidence(1, "gate", self.recent, "object_crop", "crop", "crop.webp")
        self.index.upsert([extra], [[0, 0, 1]], other)
        foreign_id = max(self._stored_rows())
        self.index.upsert([extra], [[0, 1, 0]], self.identity)
        executed, traced = self._traced()
        with traced, patch.object(self.index, "VECTOR_LOAD_BATCH_ROWS", 3):
            self.index.warm_search_cache(self.identity)
        self._assert_cache_holds(self.index._vector_cache, sorted(set(self._stored_rows()) - {foreign_id}))
        reads = [sql for sql in executed if sql.startswith("select id, captured_at, embedding_size, embedding_blob")]
        self.assertEqual(len(reads), 2)
        with self.index._connect() as conn:
            for sql in reads:
                plan = [r[3] for r in conn.execute("explain query plan " + sql)]
                self.assertTrue(any("SEARCH semantic_embeddings USING INTEGER PRIMARY KEY" in r for r in plan), plan)
                self.assertFalse(any("TEMP B-TREE" in r for r in plan), plan)

    def test_warm_uses_one_snapshot_across_vector_batches(self) -> None:
        before = self._stored_rows()
        victim = max(before)
        removed = False

        def remove_during_load(text):
            nonlocal removed
            if not removed:
                with sqlite3.connect(self.database_path) as other:
                    other.execute("delete from semantic_embeddings where id=?", (victim,))
                removed = True
            return _utc_epoch(text)

        with (
            patch.object(self.index, "VECTOR_LOAD_BATCH_ROWS", 1),
            patch("survng.app.semantic_search._utc_epoch", side_effect=remove_during_load),
        ):
            self.index.warm_search_cache(self.identity)
        self.assertTrue(removed)
        self.assertEqual(self.index._vector_cache.row_ids.tolist(), sorted(before))
        self.assertEqual(self.index._vector_cache.vectors[-1].tobytes(), before[victim][1])
        self.index.warm_search_cache(self.identity)
        self._assert_cache_holds(self.index._vector_cache, sorted(set(before) - {victim}))
        self.assertEqual(self.index.search_cache_status()["last_build"]["reason"], "signature")

    def _enable_stamps(self, *, sparse: bool = True) -> None:
        # Rows predate the main-store migration. Untouched blocks have no
        # stamp and must not need a synchronous startup backfill.
        with sqlite3.connect(self.database_path) as connection:
            # Recreate the pre-migration fixture. Even a fresh standalone
            # projection now installs stamps, so discard them before loading
            # sparse historical IDs with no corresponding change history.
            for name, in connection.execute(
                "select name from sqlite_schema where type='trigger' and name glob 'semantic_stamp_*'"
            ).fetchall():
                connection.execute(f"drop trigger {name}")
            connection.execute("drop table semantic_cache_blocks")
            if sparse:
                connection.execute("update semantic_embeddings set id=id*512")
            connection.execute(
                "create table semantic_cache_blocks(block integer primary key, revision blob not null)"
            )
        self.index = SemanticIndex(self.database_path)
        self.index.WARM_SINGLE_SNAPSHOT_ROWS = 1
        self.index.WARM_INDEX_PAGE_ROWS = 1

    def test_stamps_cover_hidden_replace_deletes_cascades_rollback_and_clone_counts(self) -> None:
        self._enable_stamps()
        with self.index._connect() as connection:
            connection.execute("pragma recursive_triggers=off")
            before = semantic_changes.revisions(connection)
            self.assertEqual(before.blocks, {})
            connection.execute(
                "insert or replace into semantic_embeddings("
                "id,event_id,camera_id,captured_at,source_kind,source_key,implementation,"
                "model_fingerprint,preprocessing_fingerprint,embedding_size,embedding_blob,created_at) "
                "select 4096,event_id,camera_id,captured_at,source_kind,source_key,implementation,"
                "model_fingerprint,preprocessing_fingerprint,embedding_size,embedding_blob,created_at "
                "from semantic_embeddings where event_id=1"
            )
            inserted = semantic_changes.revisions(connection)
            self.assertEqual(before.changed(inserted), {1, 8})
            connection.execute(
                "update or replace semantic_embeddings set id=5120,event_id=2 "
                "where event_id=1"
            )
            updated = semantic_changes.revisions(connection)
            self.assertEqual(inserted.changed(updated), {2, 8, 10})
            connection.execute("delete from events where id=2")
            self.assertEqual(updated.changed(semantic_changes.revisions(connection)), {10})
            connection.rollback()
            self.assertEqual(semantic_changes.revisions(connection), before)
        other = SemanticModelIdentity("test", "model-a", "prep-b", 3)
        self.assertEqual(self.index.clone_image_generation(self.identity, other), 4)
        self.assertEqual(self.index.clone_image_generation(self.identity, other), 0)

    def test_segmented_warm_reloads_changed_blocks_and_publishes_only_one_exact_view(self) -> None:
        self._enable_stamps()
        self.index.set_cache_window_days(30)
        decode = self.index._decode_vectors
        decoded = []
        new_vector = np.array([0, 0, 1], dtype=np.float16).tobytes()

        def rewrite_between_reads(batch, dimensions):
            # While decoding, no snapshot should block a checkpoint. A
            # concurrent foreground search can score its own snapshot.
            first_batch = not decoded
            decoded.extend(row[0] for row in batch)
            if first_batch:
                self.assertEqual(self.index.search_cache_status()["state"], "cold")
                self.assertEqual(len(self._ranked()), 4)
                self.index.warm_search_cache(self.identity)
                with self.index._connect() as other:
                    other.execute("delete from events where id=3")
                    other.execute("update semantic_embeddings set captured_at=? where event_id=1", (self.recent,))
                    other.execute("update semantic_embeddings set embedding_blob=? where event_id=2", (new_vector,))
                self.index.upsert(
                    [SemanticEvidence(4, "gate", self.recent, "full_frame", "late", "late.webp")],
                    [[0, 0, 1]], self.identity,
                )
                with sqlite3.connect(self.database_path, timeout=0.1) as other:
                    self.assertEqual(other.execute("pragma wal_checkpoint(truncate)").fetchone()[0], 0)
            return decode(batch, dimensions)

        with patch.object(self.index, "_decode_vectors", side_effect=rewrite_between_reads):
            self.index.warm_search_cache(self.identity)
        stored = self._stored_rows()
        recent = sorted(key for key, row in stored.items() if row[2] == self.recent)
        self.assertEqual(len(recent), 3)
        self._assert_cache_holds(self.index._vector_cache, recent)
        self.assertEqual(self.index._vector_cache.signature, (4, max(stored)))
        status = self.index.search_cache_status()
        self.assertEqual(status["older_rows"], 1)
        self.assertEqual(status["build_counts"], {"cold": 1})
        self.assertGreaterEqual(status["last_build"]["elapsed_ms"], status["last_build"]["vector_fetch_ms"])
        self.assertEqual(decoded.count(1024), 2)

    def test_moving_rows_across_index_pages_and_during_catchup_converge(self) -> None:
        self._enable_stamps()
        page = semantic_changes.generation_page
        reload = semantic_changes.reload_block
        moved = retried = False

        def move_row(*args):
            nonlocal moved
            rows = page(*args)
            if not moved:
                moved = True
                # This row moves above the keyset cursor, into a new block.
                with self.index._connect() as other:
                    other.execute("update semantic_embeddings set id=5121,captured_at='tomorrow' where id=512")
            return rows

        def change_again(*args):
            nonlocal retried
            rows = reload(*args)
            if not retried:
                retried = True
                with self.index._connect() as other:
                    other.execute("delete from events where id=4")
            return rows

        with (
            patch.object(semantic_changes, "generation_page", side_effect=move_row),
            patch.object(semantic_changes, "reload_block", side_effect=change_again),
            patch.object(self.index, "_pack_blocks", wraps=self.index._pack_blocks) as pack,
        ):
            self.index.warm_search_cache(self.identity)
        pack.assert_called_once()
        self.assertTrue(moved and retried)
        self._assert_cache_holds(self.index._vector_cache, [1024, 1536, 5121])
        self.assertEqual(self.index._vector_cache.signature, (3, 5121))

    def test_large_background_rebuilds_stay_segmented_and_release_the_old_cache(self) -> None:
        import weakref

        self._enable_stamps()
        self.index.warm_search_cache(self.identity)
        for reason in ("age", "forced", "signature", "window", "delta_limit"):
            previous = weakref.ref(self.index._vector_cache)
            if reason == "age":
                previous().built_monotonic -= self.index.VECTOR_CACHE_MAX_AGE_SECONDS
            elif reason == "forced":
                previous().force_rebuild = True
            elif reason == "signature":
                with sqlite3.connect(self.database_path) as other:
                    other.execute("delete from semantic_embeddings where event_id=1")
            elif reason == "window":
                self.index.set_cache_window_days(30)
            else:
                self.index.VECTOR_CACHE_MAX_DELTA_ROWS = 0
                self.index.upsert(
                    [SemanticEvidence(2, "gate", self.recent, "full_frame", "frame", "two.webp")],
                    [[0, 1, 0]], self.identity,
                )
            with (
                self.subTest(reason=reason),
                patch.object(self.index, "_build_vector_cache_locked") as single,
                patch.object(self.index, "_generation_signature") as scan,
                patch.object(semantic_changes, "generation_page", wraps=semantic_changes.generation_page) as pages,
            ):
                self.index.warm_search_cache(self.identity)
                single.assert_not_called()
                scan.assert_not_called()
                self.assertGreater(pages.call_count, 1)
                self.assertIsNone(previous())
                self.assertEqual(self.index.search_cache_status()["last_build"]["reason"], reason)

    def test_foreground_bypasses_an_excessive_number_of_dirty_blocks(self) -> None:
        self._enable_stamps()
        self.index.warm_search_cache(self.identity)
        expected = self._ranked()
        with sqlite3.connect(self.database_path) as other:
            other.executemany(
                "insert into semantic_embeddings("
                "id,event_id,camera_id,captured_at,source_kind,source_key,implementation,"
                "model_fingerprint,preprocessing_fingerprint,embedding_size,embedding_blob,created_at) "
                "select ?,event_id,camera_id,captured_at,source_kind,source_key,implementation,"
                "?,preprocessing_fingerprint,embedding_size,embedding_blob,created_at "
                "from semantic_embeddings where id=512",
                [(i * 512, f"other-{i}") for i in range(10, 19)],
            )
        # Both searches pass the pre-warm check before either takes the
        # lock. Neither may fall through to a single-snapshot rebuild.
        ready = threading.Barrier(2, timeout=5)
        connect = self.index._connect

        def simultaneous():
            ready.wait()
            return connect()

        with patch.object(self.index, "_build_vector_cache_locked", wraps=self.index._build_vector_cache_locked) as single:
            with patch.object(self.index, "_connect", simultaneous), ThreadPoolExecutor(max_workers=2) as pool:
                searches = [pool.submit(self._ranked) for _ in range(2)]
                self.assertEqual([task.result(timeout=10) for task in searches], [expected, expected])
            single.assert_not_called()
            self.assertEqual(self.index.search_cache_status()["state"], "cold")
            # The backfill thread can have exited already. The next
            # ordinary search must be able to recover without a manual warm.
            self.assertEqual(self._ranked(), expected)
            single.assert_not_called()
        self.assertEqual(self.index.search_cache_status()["state"], "ready")
        self.assertEqual(self.index.search_cache_status()["last_build"]["reason"], "signature")
        self.assertEqual(self._ranked(), expected)

    def test_large_cache_can_be_warmed_after_shrinking_to_one_row(self) -> None:
        self._enable_stamps()
        with sqlite3.connect(self.database_path) as other:
            other.executemany(
                "insert into semantic_embeddings("
                "id,event_id,camera_id,captured_at,source_kind,source_key,implementation,"
                "model_fingerprint,preprocessing_fingerprint,embedding_size,embedding_blob,created_at) "
                "select ?,event_id,camera_id,captured_at,source_kind,?,implementation,"
                "model_fingerprint,preprocessing_fingerprint,embedding_size,embedding_blob,created_at "
                "from semantic_embeddings where id=512",
                [(i * 512, f"source-{i}") for i in range(10, 19)],
            )
        self.index.warm_search_cache(self.identity)
        with sqlite3.connect(self.database_path) as other:
            other.execute("delete from semantic_embeddings where id!=512")
        self.index.warm_search_cache(self.identity)
        self._assert_cache_holds(self.index._vector_cache, [512])

    def test_older_inserts_cannot_keep_the_generation_scan_open(self) -> None:
        self._enable_stamps()
        self.index.set_cache_window_days(30)
        page = semantic_changes.generation_page
        page_count = 0

        def append_older(*args):
            nonlocal page_count
            page_count += 1
            self.assertLessEqual(page_count, 5)
            rows = page(*args)
            self.index.upsert(
                [SemanticEvidence(1, "gate", self.old, "full_frame", f"late-{page_count}", "late.webp")],
                [[0, 0, 1]], self.identity,
            )
            return rows

        with patch.object(semantic_changes, "generation_page", side_effect=append_older):
            self.index.warm_search_cache(self.identity)
        self.assertEqual(page_count, 5)
        self._assert_cache_holds(self.index._vector_cache, [1024, 1536])
        self.assertEqual(self.index._vector_cache.signature, (9, max(self._stored_rows())))
        self.assertEqual(self.index._vector_cache.older_rows, 7)

    def test_write_during_final_pack_never_publishes_or_builds_a_second_matrix(self) -> None:
        self._enable_stamps()
        pack = self.index._pack_blocks

        def late_delete(*args):
            result = pack(*args)
            with sqlite3.connect(self.database_path) as other:
                other.execute("delete from semantic_embeddings where id=512")
            return result

        with (
            self.assertLogs("uvicorn.error", level="WARNING"),
            patch.object(self.index, "_pack_blocks", side_effect=late_delete) as packed,
        ):
            self.index.warm_search_cache(self.identity)
        packed.assert_called_once()
        self.assertIsNone(self.index._vector_cache)
        self.assertEqual(self.index.search_cache_status()["state"], "fallback")
        self.assertEqual({event for event, _ in self._ranked()}, {2, 3, 4})

    def test_tracked_writes_share_the_next_reader_signature(self) -> None:
        self._enable_stamps(sparse=False)
        self.index.WARM_SINGLE_SNAPSHOT_ROWS = 20
        self.index.warm_search_cache(self.identity)
        cache = self.index._vector_cache
        for reader in ("search", "warm"):
            with (
                self.subTest(reader=reader),
                patch.object(self.index, "_generation_signature", wraps=self.index._generation_signature) as scan,
            ):
                self.index.upsert(
                    [SemanticEvidence(2, "gate", self.recent, "full_frame", "frame", "two.webp")],
                    [[0, 0, 1]], self.identity,
                )
                self.index.upsert(
                    [SemanticEvidence(3, "gate", self.recent, "full_frame", reader, "late.webp")],
                    [[1, 0, 0]], self.identity,
                )
                scan.assert_not_called()
                if reader == "warm":
                    self.index.warm_search_cache(self.identity)
                else:
                    self._ranked()
                scan.assert_called_once()
            self.assertIs(self.index._vector_cache, cache)
            stored = self._stored_rows()
            self.assertEqual(cache.signature, (len(stored), max(stored)))
            ranked = self._ranked()
            with patch.object(self.index, "_vector_cache_locked", return_value=None):
                self.assertEqual(ranked, self._ranked())

    def test_large_warm_recounts_dirty_generation_in_pages(self) -> None:
        self._enable_stamps(sparse=False)
        self.index.set_cache_window_days(30)
        self.index.warm_search_cache(self.identity)
        # A write outside the vector window changes the generation totals.
        self.index.upsert(
            [SemanticEvidence(1, "gate", self.old, "full_frame", "late", "late.webp")],
            [[0, 0, 1]], self.identity,
        )
        with (
            patch.object(self.index, "_generation_signature", wraps=self.index._generation_signature) as scan,
            patch.object(semantic_changes, "generation_page", wraps=semantic_changes.generation_page) as pages,
        ):
            self.index.warm_search_cache(self.identity)
            scan.assert_not_called()
            self.assertGreater(pages.call_count, 1)
        cache = self.index._vector_cache
        self._assert_cache_holds(cache, [2, 3])
        self.assertEqual(cache.signature, (5, max(self._stored_rows())))
        self.assertEqual(cache.older_rows, 3)

    def test_tracked_delta_checks_for_external_replacement_in_an_old_gap(self) -> None:
        self._enable_stamps(sparse=False)
        self.index.set_cache_window_days(30)
        self.index.warm_search_cache(self.identity)
        # The replaced row is outside the cached window, so comparing just
        # cached vectors would miss it. The new local row explains net growth.
        other = SemanticIndex(self.database_path)
        other.delete_event(4)
        other.upsert(
            [SemanticEvidence(4, "gate", self.old, "full_frame", "frame", "four.webp")],
            [[0, 0, 1]], self.identity,
        )
        self.index.upsert(
            [SemanticEvidence(3, "gate", self.recent, "full_frame", "late", "late.webp")],
            [[1, 0, 0]], self.identity,
        )
        ranked = self._ranked()
        self.assertEqual(self.index.search_cache_status()["last_build"]["reason"], "signature")
        with patch.object(self.index, "_vector_cache_locked", return_value=None):
            self.assertEqual(ranked, self._ranked())

    def test_local_upsert_cannot_hide_same_block_external_rewrite_after_warm(self) -> None:
        self._enable_stamps(sparse=False)
        self.index.warm_search_cache(self.identity)
        with sqlite3.connect(self.database_path) as other:
            other.execute(
                "update semantic_embeddings set embedding_blob=? where event_id=1",
                (np.array([0, 0, 1], dtype=np.float16).tobytes(),),
            )
        self.index.upsert(
            [SemanticEvidence(2, "gate", self.recent, "full_frame", "frame", "two.webp")],
            [[0, 1, 0]], self.identity,
        )
        self.assertEqual(self.index.search([0, 0, 1], self.identity)[0].event_id, 1)
        self._assert_cache_holds(self.index._vector_cache, sorted(self._stored_rows()))

    def test_segmented_warm_cancellation_window_and_budget_never_publish_partial_work(self) -> None:
        self._enable_stamps()
        stop = threading.Event()
        decode = self.index._decode_vectors

        def cancel(batch, dimensions):
            stop.set()
            return decode(batch, dimensions)

        with patch.object(self.index, "_decode_vectors", side_effect=cancel):
            self.index.warm_search_cache(self.identity, should_stop=stop.is_set)
        self.assertFalse(self.index._warming)
        self.assertEqual(self.index.search_cache_status()["state"], "cold")
        self.assertIsNone(self.index._vector_cache)

        def change_window(batch, dimensions):
            self.index.set_cache_window_days(30)
            return decode(batch, dimensions)

        with patch.object(self.index, "_decode_vectors", side_effect=change_window):
            self.index.warm_search_cache(self.identity)
        self.assertEqual(self.index.search_cache_status()["state"], "cold")
        self.index.VECTOR_CACHE_MAX_BYTES = 1
        with self.assertLogs("uvicorn.error", level="WARNING"), patch.object(self.index, "_vector_batch") as read:
            self.index.warm_search_cache(self.identity)
        read.assert_not_called()
        self.assertEqual(self.index.search_cache_status()["state"], "fallback")
        self.assertEqual(len(self._ranked()), 4)

    def test_missing_change_trigger_cannot_certify_a_partial_cache(self) -> None:
        self._enable_stamps()
        decode = self.index._decode_vectors
        removed = False

        def lose_tracking(batch, dimensions):
            nonlocal removed
            if not removed:
                removed = True
                with sqlite3.connect(self.database_path) as other:
                    other.execute("drop trigger semantic_stamp_delete")
                    other.execute("delete from semantic_embeddings where id=512")
            return decode(batch, dimensions)

        with (
            self.assertLogs("uvicorn.error", level="WARNING"),
            patch.object(self.index, "_decode_vectors", side_effect=lose_tracking),
        ):
            self.index.warm_search_cache(self.identity)
        self.assertIsNone(self.index._vector_cache)
        self.assertEqual(self.index.search_cache_status()["state"], "fallback")
        self.assertEqual({event for event, _ in self._ranked()}, {2, 3, 4})

    def test_segmented_warm_preserves_scope_and_malformed_vector_rules(self) -> None:
        self._enable_stamps()
        with sqlite3.connect(self.database_path) as other:
            other.execute("update semantic_embeddings set embedding_blob=x'00' where id=512")
            other.execute("update semantic_embeddings set captured_at='not UTC' where id=1024")
            other.execute(
                "update semantic_embeddings set embedding_blob=? where id=1536",
                (np.array([0, np.nan, 0], dtype=np.float16).tobytes(),),
            )
            other.execute("update semantic_embeddings set preprocessing_fingerprint='other' where id=2048")
        self.index.warm_search_cache(self.identity)
        self._assert_cache_holds(self.index._vector_cache, [1024])
        self.assertEqual(self.index._vector_cache.signature, (3, 1536))

    def test_continuous_writes_exhaust_bounded_catchup_and_use_exact_fallback(self) -> None:
        self._enable_stamps()
        decode = self.index._decode_vectors

        def rewrite(batch, dimensions):
            with sqlite3.connect(self.database_path) as other:
                other.execute("update semantic_embeddings set created_at='rewritten' where event_id=1")
            return decode(batch, dimensions)

        with (
            self.assertLogs("uvicorn.error", level="WARNING"),
            patch.object(self.index, "_decode_vectors", side_effect=rewrite) as reads,
        ):
            self.index.warm_search_cache(self.identity)
        self.assertLessEqual(reads.call_count, 4 + self.index.WARM_CATCHUP_PASSES + 1)
        self.assertIsNone(self.index._vector_cache)
        self.assertEqual(self.index.search_cache_status()["state"], "fallback")
        self.assertEqual(len(self._ranked()), 4)

    def test_stop_between_short_vector_reads_or_before_publication_discards_build(self) -> None:
        for stop_after in (1, len(self._stored_rows())):
            stop = threading.Event()
            decoded = 0

            def request_stop(text):
                nonlocal decoded
                decoded += 1
                if decoded == stop_after:
                    stop.set()
                return _utc_epoch(text)

            with (
                self.subTest(stop_after=stop_after),
                patch.object(self.index, "VECTOR_LOAD_BATCH_ROWS", 1),
                patch("survng.app.semantic_search._utc_epoch", side_effect=request_stop),
            ):
                self.index.warm_search_cache(self.identity, should_stop=stop.is_set)
                self.assertEqual(decoded, stop_after)
                self.assertIsNone(self.index._vector_cache)
                self.assertEqual(self.index.search_cache_status()["build_counts"], {})
                self.assertEqual(self.index._vector_cache_disabled_until, 0.0)
                self.assertEqual(self.index._vector_cache_error, "")
        self.index.warm_search_cache(self.identity)
        self._assert_cache_holds(self.index._vector_cache, sorted(self._stored_rows()))

    def test_the_cache_leaves_out_unusable_vectors_and_keeps_unparsed_times(self) -> None:
        self.index.upsert(
            [
                SemanticEvidence(3, "gate", self.recent, "full_frame", "short", "short.webp"),
                SemanticEvidence(3, "gate", self.recent, "full_frame", "text", "text.webp"),
            ],
            [[0, 1, 0], [0, 1, 0]], self.identity,
        )
        with sqlite3.connect(self.database_path) as connection:
            ids = {
                (event_id, Path(path).stem): row_id
                for row_id, event_id, path in connection.execute(
                    "select id, event_id, image_path from semantic_embeddings"
                )
            }
        with sqlite3.connect(self.database_path) as connection:
            connection.execute(
                "update semantic_embeddings set embedding_blob=? where event_id=2",
                (np.array([np.nan, 0, 0], dtype=np.float16).tobytes(),),
            )
            connection.execute("update semantic_embeddings set embedding_blob=x'00' where event_id=4")
            # A vector of another size, stored whole, is still not this generation's.
            connection.execute(
                "update semantic_embeddings set embedding_size=2, embedding_blob=? where id=?",
                (np.zeros(2, dtype=np.float16).tobytes(), ids[3, "short"]),
            )
            connection.execute(
                "update semantic_embeddings set embedding_blob='abcdef' where id=?", (ids[3, "text"],),
            )
            connection.execute("update semantic_embeddings set captured_at='yesterday' where event_id=1")
        # One row a batch also reaches the batches with nothing usable in them.
        for batch_rows in (self.index.VECTOR_LOAD_BATCH_ROWS, 1):
            with patch.object(self.index, "VECTOR_LOAD_BATCH_ROWS", batch_rows):
                cache = self._build(0)
            self._assert_cache_holds(cache, [ids[1, "one"], ids[3, "three"]])
            self.assertTrue(np.isnan(cache.captured[0]))

    def test_an_empty_generation_or_window_loads_an_empty_cache(self) -> None:
        with sqlite3.connect(self.database_path) as connection:
            connection.execute("delete from semantic_embeddings where captured_at=?", (self.recent,))
        self._assert_cache_holds(self._build(30), [])
        with sqlite3.connect(self.database_path) as connection:
            connection.execute("delete from semantic_embeddings")
        cache = self._build(0)
        self._assert_cache_holds(cache, [])
        self.assertEqual(cache.vectors.shape, (0, 3))

    def test_a_generation_over_the_budget_reads_no_ids(self) -> None:
        # An install over the budget tries again every few minutes; checking
        # first keeps each try to a count inside SQLite.
        self.index.VECTOR_CACHE_MAX_BYTES = 1
        for window_days in (0, 30):
            executed, traced = self._traced()
            with traced, self.assertRaises(MemoryError):
                self._build(window_days)
            self.assertFalse([sql for sql in executed if sql.startswith("select id from")])

    def test_rows_written_or_deleted_between_the_two_reads_are_left_out(self) -> None:
        ids = {event_id: row_id for row_id, (event_id, _blob, _captured) in self._stored_rows().items()}
        test = self

        class ChangedBeforeTheVectorRead:
            def __init__(self, connection: sqlite3.Connection) -> None:
                self.connection = connection

            def execute(self, sql: str, parameters: object = ()) -> sqlite3.Cursor:
                if "embedding_blob" in sql:
                    test.index.upsert(
                        [SemanticEvidence(2, "gate", test.recent, "full_frame", "late", "late.webp")],
                        [[0, 0, 1]], test.identity,
                    )
                    with sqlite3.connect(test.database_path) as other:
                        other.execute("delete from semantic_embeddings where event_id=3")
                return self.connection.execute(sql, parameters)

        # Callers read both in one transaction; this guards one that does not.
        cache = self._build(0, ChangedBeforeTheVectorRead)
        stored = self._stored_rows()
        self.assertEqual(len(stored), 4)
        self._assert_cache_holds(cache, [ids[1], ids[2], ids[4]])
        # The changed signature has the next search load the new row.
        late = max(stored)
        self.assertIn(2, [event_id for event_id, _score in self._ranked()])
        self.assertIn(late, self.index._vector_cache.positions)

    def test_a_rebuild_lets_go_of_the_old_cache_before_building(self) -> None:
        import gc
        import weakref

        self.index.set_cache_window_days(30)
        self._ranked()
        old = weakref.ref(self.index._vector_cache)
        build = self.index._build_vector_cache_locked
        seen: list[tuple[bool, bool]] = []

        def check_then_build(*args, **kwargs):
            gc.collect()
            seen.append((self.index._vector_cache is None, old() is None))
            return build(*args, **kwargs)

        # A changed window and a forced rebuild after a refresh both rebuild.
        self.index.set_cache_window_days(365)
        with patch.object(self.index, "_build_vector_cache_locked", side_effect=check_then_build):
            self._ranked()
            with self.index._cache_lock:
                self.index._vector_cache.force_rebuild = True
            old = weakref.ref(self.index._vector_cache)
            self._ranked()
        self.assertEqual(seen, [(True, True), (True, True)])
        self.assertEqual(self.index.search_cache_status(self.identity)["state"], "ready")

    def test_ranked_ids_are_checked_by_rowid(self) -> None:
        # Walking the generation index for each check batch cost ~200 ms a
        # batch on a live install.
        self.index.set_cache_window_days(30)
        self._ranked()
        composed = semantic_query_plan("red car")
        self.assertTrue(composed.composed)
        searches = {
            "plain": lambda: self._ranked(start_at=self._iso(time.time() - 5 * 86_400, "Z")),
            "composed": lambda: self.index.search(
                np.ones((len(composed.prompts), 3)), self.identity, limit=10, query_plan=composed,
            ),
        }
        for name, run in searches.items():
            with self.subTest(search=name):
                executed, traced = self._traced()
                with traced:
                    run()
                checks = [sql for sql in executed if " and id in (" in sql and "semantic_embeddings" in sql]
                self.assertTrue(checks)
                with self.index._connect() as connection:
                    for sql in checks:
                        rows = [row[3] for row in connection.execute("explain query plan " + sql)]
                        outer = [row for row in rows if row.startswith("SEARCH semantic_embeddings") or row.startswith("SCAN semantic_embeddings")]
                        self.assertEqual(outer, ["SEARCH semantic_embeddings USING INTEGER PRIMARY KEY (rowid=?)"], sql)

    def test_at_most_two_database_vector_reads_run_at_once(self) -> None:
        self.index.set_cache_window_days(30)
        self._ranked()
        scan = self.index._scan_scores
        lock = threading.Lock()
        running = [0]
        peak = [0]
        release = threading.Event()

        def slow_scan(*args, **kwargs):
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            release.wait(0.3)
            with lock:
                running[0] -= 1
            return scan(*args, **kwargs)

        with patch.object(self.index, "_scan_scores", side_effect=slow_scan):
            searches = [threading.Thread(target=self._ranked) for _ in range(4)]
            for search in searches:
                search.start()
            for search in searches:
                search.join()
        self.assertEqual(peak[0], 2)

    def test_a_window_too_large_for_memory_falls_back_to_the_database(self) -> None:
        self.index.set_cache_window_days(30)
        self.index.VECTOR_CACHE_MAX_BYTES = 1
        self.assertEqual([event_id for event_id, _score in self._ranked()], [1, 2, 4, 3])
        self.assertEqual(self.index.search_cache_status(self.identity)["state"], "fallback")


if __name__ == "__main__":
    unittest.main()
