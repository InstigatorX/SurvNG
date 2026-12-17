from __future__ import annotations

import asyncio
import math
import sqlite3
import struct
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import numpy as np

from survng.app.appearance_index import AppearanceIndex
from survng.app.events import EventStore


def _exhaustive(db_path, event_id, *, start_at=None, end_at=None, track_id=None, cross_camera_only=True, limit=12):
    """Independent, deliberately unbounded oracle on a small synthetic corpus."""
    with closing(sqlite3.connect(db_path)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            "select a.*, e.created_at as event_time from appearance_embeddings a join events e on a.event_id=e.id"
        ).fetchall()
    vectors = {r["id"]: struct.unpack(f"={r['embedding_size']}f", r["embedding_blob"]) for r in rows}
    best = {}
    for a in rows:
        if a["event_id"] != event_id or (track_id is not None and a["track_id"] != track_id):
            continue
        for b in rows:
            if b["event_id"] == event_id or (cross_camera_only and a["camera_id"] == b["camera_id"]):
                continue
            if (start_at and b["created_at"] < start_at) or (end_at and b["created_at"] > end_at):
                continue
            if any(a[k] != b[k] for k in ("model_fingerprint", "model_kind", "embedding_size")):
                continue
            dot = math.fsum(x * y for x, y in zip(vectors[a["id"]], vectors[b["id"]], strict=True))
            score = max(-1.0, min(1.0, dot))
            rank = score, b["created_at"], b["id"], -a["id"]
            other = b["event_id"]
            if other not in best or rank > best[other][0]:
                best[other] = rank, a, b
    ordered = sorted(best.values(), key=lambda entry: (-entry[0][0], entry[2]["event_time"], entry[2]["event_id"]))
    return [
        (b["event_id"], a["track_id"], b["track_id"], round(rank[0], 4),
         rank[0] >= max(a["match_threshold"], b["match_threshold"]))
        for rank, a, b in ordered[:max(1, min(limit, 100))]
    ]


class AppearanceIndexTest(unittest.TestCase):
    def test_matches_only_compatible_model_vectors_without_exposing_embeddings(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            anchor = store.add_event(
                "gate",
                "motion",
                created_at="2026-08-01T12:00:00+00:00",
            )
            similar = store.add_event(
                "upper-garage",
                "motion",
                created_at="2026-08-01T12:05:00+00:00",
            )
            different_model = store.add_event(
                "back-left",
                "motion",
                created_at="2026-08-01T12:06:00+00:00",
            )
            index = AppearanceIndex(store.db_path)
            common = {
                "track_id": 1,
                "label": "car",
                "model_kind": "vehicle",
                "model_fingerprint": "vehicle-model-v1",
                "match_threshold": 0.8,
                "observation_count": 5,
                "quality": 0.9,
                "first_seen": "2026-08-01T12:00:00+00:00",
                "last_seen": "2026-08-01T12:00:05+00:00",
            }
            index.replace_event(
                int(anchor["id"]),
                "gate",
                [{**common, "embedding": np.asarray([1.0, 0.0])}],
            )
            index.replace_event(
                int(similar["id"]),
                "upper-garage",
                [{
                    **common,
                    "label": "truck",
                    "embedding": np.asarray([0.98, 0.2]),
                    "last_seen": "2026-08-01T12:05:05+00:00",
                }],
            )
            index.replace_event(
                int(different_model["id"]),
                "back-left",
                [{
                    **common,
                    "model_fingerprint": "vehicle-model-v2",
                    "embedding": np.asarray([1.0, 0.0]),
                    "last_seen": "2026-08-01T12:06:05+00:00",
                }],
            )

            matches = index.matches(
                int(anchor["id"]),
                start_at="2026-08-01T11:00:00+00:00",
                end_at="2026-08-01T13:00:00+00:00",
            )

        self.assertEqual([item["event_id"] for item in matches], [similar["id"]])
        self.assertTrue(matches[0]["visually_similar"])
        self.assertGreater(matches[0]["similarity"], 0.97)
        self.assertEqual(matches[0]["anchor_label"], "car")
        self.assertEqual(matches[0]["candidate_label"], "truck")
        self.assertNotIn("embedding", matches[0])
        self.assertNotIn("model_fingerprint", matches[0])

    def test_cross_camera_filter_and_threshold_are_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            anchor = store.add_event("gate", "motion", created_at="2026-08-01T12:00:00+00:00")
            same_camera = store.add_event("gate", "motion", created_at="2026-08-01T12:01:00+00:00")
            other_camera = store.add_event("foyer", "motion", created_at="2026-08-01T12:02:00+00:00")
            index = AppearanceIndex(store.db_path)

            def save(event: dict, camera: str, vector: list[float]) -> None:
                index.replace_event(int(event["id"]), camera, [{
                    "track_id": 1,
                    "label": "person",
                    "model_kind": "person",
                    "model_fingerprint": "person-v1",
                    "match_threshold": 0.8,
                    "embedding": np.asarray(vector, dtype=np.float32),
                    "last_seen": event["created_at"],
                }])

            save(anchor, "gate", [1.0, 0.0])
            save(same_camera, "gate", [1.0, 0.0])
            save(other_camera, "foyer", [0.6, 0.8])

            cross_camera = index.matches(int(anchor["id"]))
            all_cameras = index.matches(int(anchor["id"]), cross_camera_only=False)
            status = index.status()

        self.assertEqual([item["event_id"] for item in cross_camera], [other_camera["id"]])
        self.assertFalse(cross_camera[0]["visually_similar"])
        self.assertEqual(all_cameras[0]["event_id"], same_camera["id"])
        self.assertEqual(status["vectors"], 3)
        self.assertEqual(status["events"], 3)

    def test_track_id_filters_to_selected_anchor_track(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            anchor = store.add_event("gate", "motion")
            first_match = store.add_event("foyer", "motion")
            second_match = store.add_event("driveway", "motion")
            index = AppearanceIndex(store.db_path)
            common = {
                "label": "person",
                "model_kind": "person",
                "model_fingerprint": "person-v1",
                "match_threshold": 0.8,
            }
            index.replace_event(int(anchor["id"]), "gate", [
                {
                    **common,
                    "track_id": 1,
                    "embedding": np.asarray([1.0, 0.0]),
                },
                {
                    **common,
                    "track_id": 2,
                    "embedding": np.asarray([0.0, 1.0]),
                },
            ])
            index.replace_event(int(first_match["id"]), "foyer", [{
                **common,
                "track_id": 10,
                "embedding": np.asarray([1.0, 0.0]),
            }])
            index.replace_event(int(second_match["id"]), "driveway", [{
                **common,
                "track_id": 20,
                "embedding": np.asarray([0.0, 1.0]),
            }])

            matches = index.matches(int(anchor["id"]), track_id=2)
            missing = index.matches(int(anchor["id"]), track_id=99)

        self.assertEqual(matches[0]["event_id"], second_match["id"])
        self.assertTrue(all(item["anchor_track_id"] == 2 for item in matches))
        self.assertEqual(missing, [])

    def test_scene_object_filters_anchor_to_one_subject(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            anchor = int(store.add_event("gate", "motion")["id"])
            person_match = int(store.add_event("foyer", "motion")["id"])
            car_match = int(store.add_event("driveway", "motion")["id"])
            legacy = int(store.add_event("gate", "motion")["id"])
            index = AppearanceIndex(store.db_path)
            person = {"label": "person", "model_kind": "person", "model_fingerprint": "person-v1", "match_threshold": 0.8}
            car = {"label": "car", "model_kind": "vehicle", "model_fingerprint": "vehicle-v1", "match_threshold": 0.8}
            index.replace_event(anchor, "gate", [
                {**person, "track_id": 1, "embedding": np.asarray([1.0, 0.0]), "scene_object_id": "subject-person"},
                {**car, "track_id": 2, "embedding": np.asarray([1.0, 0.0]), "scene_object_id": "subject-car"},
            ])
            # Vectors stored before subjects were recorded name none.
            index.replace_event(legacy, "gate", [
                {**person, "track_id": 1, "embedding": np.asarray([1.0, 0.0])},
                {**car, "track_id": 2, "embedding": np.asarray([1.0, 0.0])},
            ])
            index.replace_event(person_match, "foyer", [{**person, "track_id": 10, "embedding": np.asarray([1.0, 0.0])}])
            index.replace_event(car_match, "driveway", [{**car, "track_id": 20, "embedding": np.asarray([1.0, 0.0])}])

            def events(event_id, **subject):
                return sorted(item["event_id"] for item in index.matches(event_id, **subject))

            self.assertEqual(events(anchor), [person_match, car_match])
            self.assertEqual(events(anchor, scene_object_id="subject-car", model_kind="vehicle"), [car_match])
            self.assertEqual(events(anchor, scene_object_id="subject-person", model_kind="person"), [person_match])
            # No vector names the subject: its model family stands in.
            self.assertEqual(events(legacy, scene_object_id="subject-car", model_kind="vehicle"), [car_match])
            # A subject with neither has no appearance; another's is not used.
            self.assertEqual(events(legacy, scene_object_id="subject-dog"), [])

    def test_subject_track_separates_live_tracked_subjects_of_one_family(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            anchor = int(store.add_event("gate", "motion")["id"])
            first_match = int(store.add_event("foyer", "motion")["id"])
            second_match = int(store.add_event("driveway", "motion")["id"])
            index = AppearanceIndex(store.db_path)
            person = {"label": "person", "model_kind": "person", "model_fingerprint": "person-v1", "match_threshold": 0.8}
            # Live tracking stores vectors by track and names no subject.
            index.replace_event(anchor, "gate", [
                {**person, "track_id": 1, "embedding": np.asarray([1.0, 0.0])},
                {**person, "track_id": 2, "embedding": np.asarray([0.0, 1.0])},
            ])
            index.replace_event(first_match, "foyer", [{**person, "track_id": 10, "embedding": np.asarray([1.0, 0.0])}])
            index.replace_event(second_match, "driveway", [{**person, "track_id": 20, "embedding": np.asarray([0.0, 1.0])}])

            def similar(**subject):
                return [item["event_id"] for item in index.matches(anchor, scene_object_id="subject", model_kind="person", **subject)
                        if item["visually_similar"]]

            self.assertEqual(similar(subject_track_id=1), [first_match])
            self.assertEqual(similar(subject_track_id=2), [second_match])
            # A track with no vector on the event: the family stands in.
            self.assertEqual(sorted(similar(subject_track_id=99)), [first_match, second_match])
            self.assertEqual(sorted(similar()), [first_match, second_match])
            # The track only narrows a subject; it does not filter on its own.
            self.assertEqual(len(index.matches(anchor, subject_track_id=1)), 2)

    def test_oldest_exact_match_survives_more_than_ten_thousand_newer_vectors(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            index = AppearanceIndex(store.db_path)
            anchor, oldest, newer = (
                store.add_event(camera, "motion")["id"] for camera in ("gate", "drive", "foyer")
            )
            exact = {
                "model_kind": "person", "model_fingerprint": "v1", "label": "person",
                "embedding": [1.0, 0.0], "created_at": "2026-08-01",
            }
            index.replace_event(anchor, "gate", [exact])
            index.replace_event(oldest, "drive", [exact])
            # Repeated timestamps and tracks of one incident span many batches.
            orthogonal = np.array([0, 1], dtype=np.float32).tobytes()
            with index._connect() as connection:
                connection.executemany(
                    """insert into appearance_embeddings (
                        event_id, camera_id, track_id, label, model_kind, model_fingerprint,
                        embedding_size, embedding_blob, match_threshold, created_at
                    ) values (?, 'foyer', ?, 'person', 'person', 'v1', 2, ?, 0.8, '2026-08-02')""",
                    ((newer, track, orthogonal) for track in range(10_000)),
                )
            matches = index.matches(anchor, limit=1, start_at="2026-08-01", end_at="2026-08-02")
            self.assertEqual([(row["event_id"], row["similarity"]) for row in matches], [(oldest, 1.0)])

    def test_best_per_event_and_ties_are_independent_of_batch_size(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            index = AppearanceIndex(store.db_path)
            anchor, first, second, third = (
                store.add_event(camera, "motion", created_at="2026-08-01T12:00:00+00:00")["id"]
                for camera in ("gate", "drive", "foyer", "garage")
            )
            exact = {
                "model_kind": "person", "model_fingerprint": "v1", "label": "person",
                "embedding": [1.0, 0.0], "created_at": "2026-08-01",
            }
            index.replace_event(anchor, "gate", [exact])
            index.replace_event(first, "drive", [{**exact, "track_id": 1, "embedding": [0.0, 1.0]}])
            index.replace_event(second, "foyer", [exact])
            index.replace_event(third, "garage", [exact])
            index.append_event(first, "drive", [
                {**exact, "track_id": 2},
                {**exact, "track_id": 3},
                {**exact, "track_id": 4, "embedding": [1.0, 0.0, 0.0]},
                {**exact, "track_id": 5, "created_at": "2026-08-02"},
            ])
            for size in (1, 2, 512):
                with self.subTest(size=size), patch.object(index, "CANDIDATE_BATCH_SIZE", size):
                    matches = index.matches(anchor, limit=2, end_at="2026-08-01")
                    self.assertEqual([row["event_id"] for row in matches], [first, second])
                    self.assertEqual(matches[0]["candidate_track_id"], 3)

    def test_rounding_cannot_displace_a_stronger_match(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            index = AppearanceIndex(store.db_path)
            anchor, near, exact = (
                store.add_event(camera, "motion")["id"] for camera in ("gate", "drive", "foyer")
            )
            common = {
                "model_kind": "person", "model_fingerprint": "v1", "label": "person",
                "embedding": [1.0, 0.0], "match_threshold": 1.0,
            }
            index.replace_event(anchor, "gate", [common])
            index.replace_event(near, "drive", [{**common, "embedding": [1.0, 0.005]}])
            index.replace_event(exact, "foyer", [common])
            self.assertEqual(index.matches(anchor, limit=1)[0]["event_id"], exact)

    def test_matches_use_one_snapshot_while_a_writer_replaces_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            index = AppearanceIndex(store.db_path)
            anchor = store.add_event("gate", "motion")["id"]
            other = store.add_event("drive", "motion")["id"]
            exact = {
                "model_kind": "person", "model_fingerprint": "v1", "label": "person",
                "embedding": [1.0, 0.0],
            }
            index.replace_event(anchor, "gate", [exact])
            index.replace_event(other, "drive", [exact])

            def replace_after_read(row):
                if row["event_id"] == anchor:
                    writer.submit(index.replace_event, other, "drive", [
                        {**exact, "embedding": [0.0, 1.0]},
                    ]).result(timeout=5)
                return AppearanceIndex._vector(row)

            with ThreadPoolExecutor(1) as writer, patch.object(index, "_vector", replace_after_read):
                self.assertEqual(index.matches(anchor)[0]["similarity"], 1.0)
            self.assertEqual(index.matches(anchor)[0]["similarity"], 0.0)

    def test_cancelled_search_releases_wal_reader_before_traceback_is_discarded(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            index = AppearanceIndex(store.db_path)
            anchor, other = (store.add_event(camera, "motion")["id"] for camera in ("gate", "drive"))
            common = {
                "model_kind": "person", "model_fingerprint": "v1", "label": "person",
                "embedding": [1.0, 0.0],
            }
            index.replace_event(anchor, "gate", [common])
            index.replace_event(other, "drive", [{**common, "track_id": n} for n in range(4)])
            with closing(sqlite3.connect(store.db_path)) as monitor:
                monitor.execute("pragma wal_checkpoint(passive)").fetchone()

                def interrupt(row):
                    if row["event_id"] == other:
                        with index._connect() as writer:
                            writer.execute("update appearance_embeddings set quality=0.5 where event_id=?", (other,))
                        _, frames, copied = monitor.execute("pragma wal_checkpoint(passive)").fetchone()
                        self.assertGreater(frames, copied)
                        raise asyncio.CancelledError()
                    return AppearanceIndex._vector(row)

                with patch.object(index, "CANDIDATE_BATCH_SIZE", 1), patch.object(index, "_vector", interrupt):
                    try:
                        index.matches(anchor)
                    except asyncio.CancelledError:
                        # Pending sqlite3 statements can pin a WAL snapshot even
                        # after the parent connection has been closed.
                        busy, frames, copied = monitor.execute("pragma wal_checkpoint(passive)").fetchone()
                        self.assertEqual((busy, copied), (0, frames))
                    else:
                        self.fail("Search returned an incomplete result")
                self.assertEqual(index.matches(anchor)[0]["event_id"], other)

    def test_random_eligible_results_equal_exhaustive_pairwise_reference(self) -> None:
        rng = np.random.default_rng(42601)
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            index = AppearanceIndex(store.db_path)
            models = [
                ("person", "v1", 5), ("person", "v1", 7), ("vehicle", "v1", 3),
                ("person", "v2", 5), ("person", "other", 5), ("vehicle", "v1", 5),
            ]

            def record(track, model):
                kind, fingerprint, dim = models[model]
                return {
                    "track_id": track, "model_kind": kind, "model_fingerprint": fingerprint, "label": kind,
                    "embedding": rng.normal(size=dim), "match_threshold": rng.uniform(0.2, 0.9),
                    "created_at": f"2026-08-0{rng.integers(1, 6)}",
                }

            anchor = store.add_event("c0", "motion")["id"]
            index.replace_event(anchor, "c0", [record(i, i % 4) for i in range(9)])
            for i in range(35):
                camera = f"c{i % 4}"
                event = store.add_event(camera, "motion", created_at=f"2026-08-0{1+i%3}T12:00:00+00:00")
                rows = [record(j, rng.integers(len(models))) for j in range(19)]
                index.replace_event(event["id"], camera, rows)
            for filters in (
                {"limit": 1}, {"limit": 7, "cross_camera_only": False},
                {"start_at": "2026-08-02", "end_at": "2026-08-04", "track_id": 0},
                {"start_at": "2026-08-05", "track_id": 6, "limit": 999},
                {"end_at": "2026-07-31"}, {"track_id": 100},
            ):
                expected = _exhaustive(store.db_path, anchor, **filters)
                for anchors, page in ((1, 1), (3, 13), (64, 512)):
                    with (
                        self.subTest(anchors=anchors, page=page, filters=filters),
                        patch.object(index, "ANCHOR_BATCH_SIZE", anchors),
                        patch.object(index, "CANDIDATE_BATCH_SIZE", page),
                    ):
                        results = index.matches(anchor, **filters)
                        self.assertEqual([
                            (m["event_id"], m["anchor_track_id"], m["candidate_track_id"],
                             m["similarity"], m["visually_similar"]) for m in results
                        ], expected)

    def test_reject_malformed_or_incompatible_vectors_without_losing_valid_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            index = AppearanceIndex(store.db_path)
            anchor, invalid, valid = (store.add_event(camera, "motion")["id"] for camera in ("gate", "drive", "shop"))
            common = {
                "model_kind": "person", "model_fingerprint": "v1", "label": "person",
                "embedding": [1.0, 0.0],
            }
            index.replace_event(anchor, "gate", [{**common, "track_id": n} for n in range(2)])
            index.replace_event(valid, "shop", [{**common, "embedding": [-1.0, 0.0]}])
            bad = [
                ("invalid", b"bad"), (2, b"short"), (2, "abcdefgh"),
                (2, struct.pack("=ff", math.nan, 0)), (2, struct.pack("=ff", math.inf, 0)),
                (2, struct.pack("=ff", 0, 0)), (2, struct.pack("=ff", 2, 0)),
                (3, struct.pack("=fff", 1, 0, 0)),
            ]
            index.replace_event(invalid, "drive", [{**common, "track_id": n} for n in range(len(bad))])
            with index._connect() as db:
                db.executemany(
                    "update appearance_embeddings set embedding_size=?, embedding_blob=? where event_id=? and track_id=?",
                    ((width, blob, invalid, track) for track, (width, blob) in enumerate(bad)),
                )
                db.execute("update appearance_embeddings set embedding_size='bad' where event_id=? and track_id=0",
                           (anchor,))
            self.assertEqual(index.matches(anchor, track_id=0), [])
            [match] = index.matches(anchor)
            self.assertEqual((match["event_id"], match["similarity"]), (valid, -1.0))

    def test_clipping_roundoff_uses_the_same_anchor_across_page_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            index = AppearanceIndex(store.db_path)
            anchor, other = (store.add_event(camera, "motion")["id"] for camera in ("gate", "drive"))
            common = {
                "model_kind": "person", "model_fingerprint": "v1", "label": "person",
                "embedding": [1.0, 0.0],
            }
            index.replace_event(anchor, "gate", [{**common, "track_id": n} for n in (1, 2)])
            index.replace_event(other, "drive", [common])
            # Float32 normalization can produce a dot product just above 1.
            with index._connect() as db:
                db.execute(
                    "update appearance_embeddings set embedding_blob=? where event_id=? and track_id=2",
                    (struct.pack("=ff", 1.0 + 2**-23, 0), anchor),
                )
            for batch in (1, 64):
                with patch.object(index, "ANCHOR_BATCH_SIZE", batch):
                    self.assertEqual(index.matches(anchor)[0]["anchor_track_id"], 1)

    def test_invalid_replacement_does_not_erase_a_valid_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = EventStore(Path(tmpdir))
            event = store.add_event("gate", "motion")
            index = AppearanceIndex(store.db_path)
            saved = index.replace_event(int(event["id"]), "gate", [{
                "track_id": 1,
                "label": "car",
                "model_kind": "vehicle",
                "model_fingerprint": "vehicle-v1",
                "match_threshold": 0.8,
                "embedding": np.asarray([1.0, 0.0]),
                "last_seen": event["created_at"],
            }])
            rejected = index.replace_event(int(event["id"]), "gate", [{
                "track_id": 1,
                "label": "car",
                "model_kind": "vehicle",
                "model_fingerprint": "vehicle-v1",
                "embedding": np.asarray([float("nan")]),
            }])
            status = index.status()

        self.assertEqual(saved, 1)
        self.assertEqual(rejected, 0)
        self.assertEqual(status["vectors"], 1)
