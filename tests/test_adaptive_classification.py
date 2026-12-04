"""Acceptance checks for the standalone adaptive classification engine."""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path

import cv2
import numpy as np

from survng.app.adaptive_classification.artifacts import load_head, save_head
from survng.app.adaptive_classification.cache import ClassificationStore, embedding_cache_key
from survng.app.adaptive_classification.contracts import (
    ANIMAL_PIPELINE,
    AdaptiveClassificationError,
    ArtifactError,
    PipelineSpec,
    ReferenceExtractorRejected,
    Thresholds,
)
from survng.app.adaptive_classification.head import TrainedHead, fit_logistic_head, l2_normalize, predict_embedding
from survng.app.adaptive_classification.openvino_extractor import load_openvino_package
from survng.app.adaptive_classification.partitions import group_for_filename, hold_out_calibration
from survng.app.adaptive_classification.preprocess import yolo_box_to_pixels
from survng.app.adaptive_classification.reference import ReferenceExtractor
from survng.app.adaptive_classification.shadow import ShadowClassifier
from survng.app.adaptive_classification.train import train_classifier
from survng.app.adaptive_classification.yolo_import import import_yolo_dataset, load_manifest
from survng.app.adaptive_classification.__main__ import main
from survng.app.adaptive_classification.routes import create_classification_router
from survng.app.adaptive_classification.service import (
    ClassificationDisabled,
    ClassificationService,
    incident_crop_from_observation,
)
from survng.app.config import ClassificationConfig
from survng.app.security import required_api_scope


def _write_png(path: Path, color: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    image = np.full((100, 100, 3), color, dtype=np.uint8)
    if not cv2.imwrite(str(path), image):
        raise RuntimeError(f"could not write {path}")


def _dataset(root: Path) -> None:
    for split in ("train", "val"):
        (root / "images" / split).mkdir(parents=True)
        (root / "labels" / split).mkdir(parents=True)
    (root / "dataset.yaml").write_text(
        "\n".join([
            f"path: {root}",
            "train: images/train",
            "val: images/val",
            "names:",
            "  0: person",
            "  1: car",
            "  2: cat",
            "  3: dog",
            "  4: robot_lawnmower",
            "",
        ]),
        encoding="utf-8",
    )


def _label(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def _row(directory: Path, name: str, label: str, group: str, *, verified: str | None = None) -> dict[str, object]:
    path = directory / name
    digest = hashlib.sha256(name.encode("utf-8")).digest()
    image = np.zeros((100, 100, 3), dtype=np.uint8)
    image.reshape(-1)[: len(digest)] = list(digest)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not cv2.imwrite(str(path), image):
        raise RuntimeError(f"could not write {path}")
    encoded = path.read_bytes()
    return {
        "sample_id": name,
        "content_hash": hashlib.sha256(encoded).hexdigest(),
        "source_image": str(path),
        "box": {"x1": 0, "y1": 0, "x2": 100, "y2": 100},
        "parent_label": label,
        "verified_label": verified or label,
        "review_status": "verified",
        "group_id": group,
        "split": "train",
        "camera": "gate",
        "timestamp": "1",
    }


class CropGeometryTest(unittest.TestCase):
    def test_border_box_is_clipped_and_tiny_box_is_rejected(self) -> None:
        kept = yolo_box_to_pixels(0.2, 0.5, 0.7, 0.7, 100, 100, pad_fraction=0.15, minimum_side=48)
        self.assertIsNotNone(kept)
        assert kept is not None
        self.assertEqual(kept.x1, 0)
        self.assertGreaterEqual(kept.width, 48)
        self.assertGreaterEqual(kept.height, 48)
        self.assertIsNone(yolo_box_to_pixels(0.5, 0.5, 0.1, 0.1, 100, 100, pad_fraction=0.15, minimum_side=48))


class ImportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.dataset = self.root / "dataset"
        self.output = self.root / "out"
        _dataset(self.dataset)
        _write_png(self.dataset / "images/train/frigate_gate_dog_1779132365_100000-aaaaaa.png", 20)
        _label(
            self.dataset / "labels/train/frigate_gate_dog_1779132365_100000-aaaaaa.txt",
            ["3 0.20 0.50 0.70 0.70", "3 0.50 0.50 0.50 0.50", "3 0.50 0.50 0.10 0.10"],
        )
        _write_png(self.dataset / "images/train/frigate_gate_person_1779134000_100000-empty.png", 30)
        _label(self.dataset / "labels/train/frigate_gate_person_1779134000_100000-empty.txt", [])
        _write_png(self.dataset / "images/val/frigate_gate_dog_1779132370_100000-bbbbbb.png", 40)
        _label(self.dataset / "labels/val/frigate_gate_dog_1779132370_100000-bbbbbb.txt", ["3 0.50 0.50 0.60 0.60"])

    def test_import_preserves_groups_and_rejects_secrets(self) -> None:
        first = import_yolo_dataset(self.dataset, self.output)
        second = import_yolo_dataset(self.dataset, self.output)
        self.assertEqual(first, second)
        self.assertEqual(
            (self.output / "import-report.json").read_text(encoding="utf-8"),
            (self.output / "import-report.json").read_text(encoding="utf-8"),
        )
        report_text = (self.output / "import-report.json").read_text(encoding="utf-8")
        self.assertEqual(json.loads(report_text), first)
        self.assertGreaterEqual(int(first["rejected_small"]), 1)
        self.assertEqual(int(first["empty_labels"]), 1)
        rows = load_manifest(self.output / "samples.jsonl")
        paired = [row for row in rows if row["source_image"].endswith("aaaaaa.png")]
        self.assertEqual(len(paired), 2)
        self.assertEqual(paired[0]["group_id"], paired[1]["group_id"])
        self.assertEqual(paired[0]["split"], paired[1]["split"])
        self.assertEqual(paired[0]["box"]["x1"], 0)
        self.assertTrue(any(row["flagged_cross_split"] for row in rows))
        near = group_for_filename("frigate_gate_dog_1779132365_100000-aaaaaa.png", "a")
        also_near = group_for_filename("frigate_gate_dog_1779132370_100000-bbbbbb.png", "b")
        later = group_for_filename("frigate_gate_dog_1779132600_100000-cccccc.png", "c")
        self.assertEqual(near.group_id, also_near.group_id)
        self.assertNotEqual(near.group_id, later.group_id)
        secrets = self.root / "secrets" / "dataset"
        secrets.mkdir(parents=True)
        with self.assertRaises(AdaptiveClassificationError):
            import_yolo_dataset(secrets, self.root / "secret-out")

    def test_command_line_import_matches_the_library(self) -> None:
        destination = self.root / "cli"
        self.assertEqual(main(["import-yolo", "--dataset", str(self.dataset), "--output", str(destination)]), 0)
        self.assertTrue((destination / "samples.jsonl").is_file())

    def test_train_command_requires_a_real_extractor_package(self) -> None:
        manifest = self.output / "samples.jsonl"
        with self.assertRaises(SystemExit):
            main([
                "train", "--manifest", str(manifest), "--output", str(self.root / "trained"),
                "--extractor", str(self.root / "missing-extractor"), "--allow-reference",
            ])
        with self.assertRaises(FileNotFoundError):
            main([
                "train", "--manifest", str(manifest), "--output", str(self.root / "trained"),
                "--extractor", str(self.root / "missing-extractor"),
            ])


class CacheAndHeadTest(unittest.TestCase):
    def test_cache_key_changes_with_the_extractor_fingerprint(self) -> None:
        box = {"x1": 0, "y1": 0, "x2": 10, "y2": 10}
        first = embedding_cache_key("abc", box, "prep", "none", "finger-a")
        again = embedding_cache_key("abc", box, "prep", "none", "finger-a")
        other = embedding_cache_key("abc", box, "prep", "none", "finger-b")
        self.assertEqual(first, again)
        self.assertNotEqual(first, other)
        with tempfile.TemporaryDirectory() as temporary:
            store = ClassificationStore(Path(temporary) / "aoc.sqlite3")
            extractor = ReferenceExtractor()
            image = np.full((32, 32, 3), 25, dtype=np.uint8)
            vector = extractor.embed([image])[0]
            store.put_embedding(
                first, vector,
                extractor_fingerprint="finger-a",
                preprocessing_version="prep",
                augmentation_id="none",
                content_hash="abc",
            )
            loaded = store.get_embedding(first, extractor_fingerprint="finger-a", dimensions=vector.size)
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertTrue(np.array_equal(loaded, vector))
            self.assertIsNone(store.get_embedding(other, extractor_fingerprint="finger-b", dimensions=vector.size))
            repeated = extractor.embed([image])[0]
            self.assertTrue(np.array_equal(vector, repeated))
            store.close()

    def test_far_point_keeps_the_parent_and_advisory_does_not_replace_it(self) -> None:
        dog = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
        cat = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)
        other = np.array([0.0, 0.0, 1.0, 0.0], dtype=np.float32)
        head = TrainedHead(
            class_names=("dog", "cat", "non_animal"),
            weights=np.stack([dog, cat, other]),
            bias=np.zeros(3, dtype=np.float32),
            prototypes=np.stack([dog, cat, other]),
            temperature=1.0,
        )
        thresholds = Thresholds(minimum_score=0.5, minimum_margin=0.2, minimum_prototype_cosine=0.5)
        unfamiliar = predict_embedding(
            head, np.array([0.0, 0.0, 0.0, 1.0], dtype=np.float32),
            parent_label="animal", thresholds=thresholds,
            advisory_subclasses=frozenset({"non_animal"}), model_id="animal-v1",
        )
        self.assertFalse(unfamiliar.accepted)
        self.assertEqual(unfamiliar.effective_label, "animal")
        advisory = predict_embedding(
            head, other, parent_label="dog", thresholds=thresholds,
            advisory_subclasses=frozenset({"non_animal"}), model_id="animal-v1",
        )
        self.assertTrue(advisory.accepted)
        self.assertTrue(advisory.advisory)
        self.assertEqual(advisory.subclass, "non_animal")
        self.assertEqual(advisory.effective_label, "dog")


class TrainingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.images = self.root / "images"
        self.rows = []
        for index in range(4):
            self.rows.append(_row(self.images, f"dog-{index}.png", "dog", f"dog-{index}"))
            self.rows.append(_row(self.images, f"cat-{index}.png", "cat", f"cat-{index}"))
            self.rows.append(_row(self.images, f"person-{index}.png", "person", f"person-{index}"))
        self.pipeline = PipelineSpec(
            pipeline_id="animal",
            parent_classes=frozenset({"dog", "cat", "animal"}),
            subclasses=("dog", "cat", "non_animal"),
            advisory_subclasses=frozenset({"non_animal"}),
            minimum_verified_crops=1,
        )
        self.label_map = {"dog": "dog", "cat": "cat", "person": "non_animal", "car": "non_animal"}
        self.loose = Thresholds(minimum_score=0.0, minimum_margin=0.0, minimum_prototype_cosine=-1.0)

    def _train(self, output: Path, rows: list[dict[str, object]] | None = None, **kwargs):
        return train_classifier(
            rows if rows is not None else self.rows,
            kwargs.pop("pipeline", self.pipeline),
            kwargs.pop("label_map", self.label_map),
            kwargs.pop("extractor", ReferenceExtractor()),
            output,
            seed=kwargs.pop("seed", 7),
            allow_reference=kwargs.pop("allow_reference", True),
            thresholds=self.loose,
            max_iterations=12,
            **kwargs,
        )

    def test_default_penalty_keeps_a_minority_class(self) -> None:
        generator = np.random.default_rng(4)
        shared = generator.normal(size=16)
        shared /= np.linalg.norm(shared)
        offset = generator.normal(size=16)
        offset -= shared * float(np.dot(shared, offset))
        offset /= np.linalg.norm(offset)

        def draw(sign: float, count: int) -> np.ndarray:
            noise = generator.normal(scale=0.08, size=(count, 16))
            rows = shared + (sign * 0.25 * offset) + noise
            return rows / np.linalg.norm(rows, axis=1, keepdims=True)

        features = np.concatenate([draw(1.0, 30), draw(-1.0, 300)])
        labels = np.array([0] * 30 + [1] * 300)
        head = fit_logistic_head(features, labels, ("minor", "major"), seed=1)
        units = np.stack([l2_normalize(row) for row in features[:30]])
        weights = np.asarray(head.weights, dtype=np.float64)
        bias = np.asarray(head.bias, dtype=np.float64)
        predicted = np.argmax(units @ weights.T + bias, axis=1)
        self.assertGreater(float((predicted == 0).mean()), 0.5)

    def test_same_seed_reproduces_weights_and_reference_is_refused(self) -> None:
        with self.assertRaises(ReferenceExtractorRejected):
            self._train(self.root / "refused", allow_reference=False)
        self.assertFalse((self.root / "refused" / "models").exists())
        self._train(self.root / "one")
        self._train(self.root / "two")
        first = (self.root / "one" / "models").glob("*/weights.f32")
        second = (self.root / "two" / "models").glob("*/weights.f32")
        self.assertEqual(next(first).read_bytes(), next(second).read_bytes())

    def test_new_subclass_reuses_cache_and_leaves_the_active_model(self) -> None:
        self.assertEqual(ANIMAL_PIPELINE.minimum_verified_crops, 30)
        extractor = ReferenceExtractor()
        first = self._train(self.root / "work", extractor=extractor)
        store = ClassificationStore(self.root / "work" / "aoc.sqlite3")
        store.activate(str(first["model_id"]))
        calls_after_first = extractor.embed_calls
        growing = PipelineSpec(
            pipeline_id="animal",
            parent_classes=self.pipeline.parent_classes,
            subclasses=("dog", "cat", "non_animal", "deer"),
            advisory_subclasses=frozenset({"non_animal"}),
            minimum_verified_crops=3,
        )
        deer_rows = list(self.rows)
        deer_rows.append(_row(self.images, "deer-1.png", "animal", "deer-1", verified="deer"))
        deer_rows.append(_row(self.images, "deer-2.png", "animal", "deer-2", verified="deer"))
        held = self._train(self.root / "work", rows=deer_rows, pipeline=growing, extractor=extractor)
        self.assertEqual(held["excluded_subclasses"], ["deer"])
        self.assertNotIn("deer", held["class_names"])
        self.assertEqual(extractor.embed_calls, calls_after_first)
        self.assertEqual(store.activation("animal")[0], first["model_id"])
        ready = PipelineSpec(
            pipeline_id="animal",
            parent_classes=self.pipeline.parent_classes,
            subclasses=growing.subclasses,
            advisory_subclasses=growing.advisory_subclasses,
            minimum_verified_crops=1,
        )
        promoted = self._train(self.root / "work", rows=deer_rows, pipeline=ready, extractor=extractor)
        self.assertIn("deer", promoted["class_names"])
        self.assertGreater(extractor.embed_calls, calls_after_first)
        self.assertEqual(store.activation("animal")[0], first["model_id"])
        store.activate(str(promoted["model_id"]))
        self.assertEqual(store.rollback("animal"), first["model_id"])
        self.assertEqual(store.activation("animal")[0], first["model_id"])
        vehicle = PipelineSpec(
            pipeline_id="vehicle",
            parent_classes=frozenset({"car", "vehicle"}),
            subclasses=("car", "truck"),
            minimum_verified_crops=1,
        )
        vehicle_rows = [
            _row(self.images, "car-1.png", "car", "car-1"),
            _row(self.images, "truck-1.png", "truck", "truck-1"),
        ]
        trained_vehicle = self._train(
            self.root / "work",
            rows=vehicle_rows,
            pipeline=vehicle,
            label_map={"car": "car", "truck": "truck"},
            extractor=ReferenceExtractor(),
        )
        self.assertEqual(trained_vehicle["class_names"], ["car", "truck"])
        self.assertEqual(store.activation("animal")[0], first["model_id"])
        store.close()

    def test_crops_are_embedded_in_small_batches(self) -> None:
        extractor = ReferenceExtractor()
        sizes: list[int] = []
        original = extractor.embed

        def wrapped(images):
            sizes.append(len(images))
            return original(images)

        extractor.embed = wrapped
        self._train(self.root / "batched", extractor=extractor, embed_batch_size=3)
        self.assertGreater(len(sizes), 1)
        self.assertTrue(all(size <= 3 for size in sizes))

    def test_cancellation_records_a_failed_run(self) -> None:
        token = threading.Event()
        token.set()
        result = self._train(self.root / "cancel", cancel=token)
        self.assertEqual(result["state"], "failed")
        store = ClassificationStore(self.root / "cancel" / "aoc.sqlite3")
        run = store.get_run(str(result["run_id"]))
        self.assertIsNotNone(run)
        assert run is not None
        self.assertEqual(run["state"], "failed")
        self.assertIn("cancelled", str(run["error"]))
        store.close()

    def test_corrupt_artifacts_are_rejected(self) -> None:
        self._train(self.root / "artifact")
        source = next((self.root / "artifact" / "models").iterdir())
        truncated = self.root / "truncated"
        shutil.copytree(source, truncated)
        (truncated / "weights.f32").unlink()
        with self.assertRaises(ArtifactError):
            load_head(truncated)
        mismatched = self.root / "mismatch"
        shutil.copytree(source, mismatched)
        manifest = json.loads((mismatched / "manifest.json").read_text(encoding="utf-8"))
        manifest["checksums"]["weights.f32"] = "0" * 64
        (mismatched / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaises(ArtifactError):
            load_head(mismatched)
        non_finite = self.root / "nonfinite"
        shutil.copytree(source, non_finite)
        weights = np.fromfile(non_finite / "weights.f32", dtype="<f4")
        weights[0] = np.nan
        weights.astype("<f4").tofile(non_finite / "weights.f32")
        manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
        digest = hashlib.sha256((non_finite / "weights.f32").read_bytes()).hexdigest()
        manifest["checksums"]["weights.f32"] = digest
        (non_finite / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaises(ArtifactError):
            load_head(non_finite)
        loaded_manifest, _head = load_head(source)
        self.assertEqual(loaded_manifest["implementation"], "reference")
        self.assertFalse(loaded_manifest["production_candidate"])

    def test_calibration_holdout_keeps_a_group_together(self) -> None:
        rows = [
            {"group_id": "g1", "split": "train", "sample_id": "a"},
            {"group_id": "g1", "split": "train", "sample_id": "b"},
            {"group_id": "g2", "split": "val", "sample_id": "c"},
        ]
        held = hold_out_calibration(rows, fraction=0.0, seed=1)
        self.assertEqual([row["split"] for row in held], ["train", "train", "val"])
        moved = hold_out_calibration(rows, fraction=0.99, seed=1)
        self.assertEqual(moved[0]["split"], moved[1]["split"])
        self.assertEqual(moved[2]["split"], "val")


class OpenVinoPackageTest(unittest.TestCase):
    def test_missing_package_and_escaping_path_are_refused(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with self.assertRaises(FileNotFoundError):
                load_openvino_package(root / "missing")
            package = root / "package"
            package.mkdir()
            (package / "extractor.json").write_text(json.dumps({
                "model": "../outside.xml",
                "model_id": "mobilenet",
                "input_width": 224,
                "input_height": 224,
                "embedding_dimensions": 128,
                "preprocessing_version": "v1",
            }), encoding="utf-8")
            with self.assertRaises(AdaptiveClassificationError):
                load_openvino_package(package)


class ArtifactRoundTripTest(unittest.TestCase):
    def test_save_rejects_a_pickle_sibling(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "model"
            directory.mkdir()
            (directory / "head.pkl").write_bytes(b"not a model")
            head = TrainedHead(
                class_names=("dog", "cat"),
                weights=np.zeros((2, 2), dtype=np.float32),
                bias=np.zeros(2, dtype=np.float32),
                prototypes=np.eye(2, dtype=np.float32),
                temperature=1.0,
            )
            with self.assertRaises(ArtifactError):
                save_head(
                    directory, head, model_id="animal-v1", pipeline_id="animal",
                    parent_classes=["dog"], advisory_subclasses=[],
                    extractor_fingerprint="reference-v1", preprocessing_version="v1",
                    snapshot_id="snap", seed=1, thresholds=Thresholds(),
                    implementation="reference", production_candidate=False,
                )


class ClassificationApiTest(unittest.TestCase):
    def setUp(self) -> None:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.service = ClassificationService(self.root / "workspace")
        app = FastAPI()
        app.include_router(create_classification_router(self.service))
        self.client = TestClient(app)

    def test_verified_incident_crop_is_stored_without_changing_the_snapshot(self) -> None:
        image = self.root / "snapshot.png"
        _write_png(image, 40)
        before = image.read_bytes()
        observation = {
            "id": "obs-1",
            "camera_id": "gate",
            "object_id": "object-1",
            "captured_epoch": 10,
            "payload_json": json.dumps({
                "label": "dog",
                "box": {"x1": 1, "y1": 2, "x2": 80, "y2": 90},
            }),
        }
        crop = incident_crop_from_observation(observation, image)
        crop["verified_label"] = "cat"
        saved = self.service.copy_verified_crop(crop)
        self.assertEqual(image.read_bytes(), before)
        self.assertEqual(saved["sample_id"], "incident:obs-1")
        self.assertEqual(saved["parent_label"], "dog")
        self.assertEqual(saved["verified_label"], "cat")
        listed = self.service.samples(offset=0, limit=10)
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["samples"][0]["annotation_source"], "incident_observation")
        moved = self.root / "other-workspace"
        self.service.reconfigure(ClassificationConfig(enabled=False, data_dir=str(moved)))
        self.assertEqual(self.service.root, moved)
        self.assertFalse(self.service.enabled)
        with self.assertRaises(ClassificationDisabled):
            self.service.copy_verified_crop(crop)

    def test_scopes_match_read_and_admin(self) -> None:
        self.assertEqual(required_api_scope("GET", "/api/classification/samples"), "read")
        self.assertEqual(required_api_scope("GET", "/api/classification/models"), "read")
        self.assertEqual(required_api_scope("GET", "/api/classification/shadow"), "read")
        for path in (
            "/api/classification/jobs",
            "/api/classification/datasets/import",
            "/api/classification/samples/train:gate:0/label",
            "/api/classification/models/animal-v1/activate",
            "/api/classification/models/animal/rollback",
        ):
            self.assertEqual(required_api_scope("POST", path), "admin")
        self.assertEqual(required_api_scope("DELETE", "/api/classification/jobs/abc"), "admin")

    def test_a_second_job_is_rejected_until_the_first_is_cancelled(self) -> None:
        import subprocess

        (self.service.root).mkdir(parents=True)
        (self.service.root / "samples.jsonl").write_text(
            json.dumps({"sample_id": "one", "split": "train"}) + "\n",
            encoding="utf-8",
        )
        sleepers: list[subprocess.Popen[bytes]] = []

        def starter(kind: str, payload: dict[str, object]) -> int:
            del kind, payload
            process = subprocess.Popen(["sleep", "30"])
            sleepers.append(process)
            return int(process.pid)

        self.addCleanup(lambda: [process.kill() for process in sleepers])
        self.service._starter = starter
        first = self.client.post("/api/classification/jobs", json={"allow_reference": True})
        self.assertEqual(first.status_code, 200, first.text)
        second = self.client.post("/api/classification/jobs", json={"allow_reference": True})
        self.assertEqual(second.status_code, 409)
        cancelled = self.client.delete(f"/api/classification/jobs/{first.json()['job_id']}")
        self.assertEqual(cancelled.status_code, 200)
        self.assertEqual(cancelled.json()["state"], "cancelled")
        self.assertFalse(any(process.poll() is None for process in sleepers))

    def test_import_train_and_activation_leave_the_detector_alone(self) -> None:
        dataset = self.root / "dataset"
        _dataset(dataset)
        for index in range(31):
            for label, class_id, base in (("dog", 3, 1_700_000_000), ("cat", 2, 1_800_000_000)):
                epoch = base + (index * 120)
                name = f"frigate_gate_{label}_{epoch}_100000-{label}{index}.png"
                _write_png(dataset / "images" / "train" / name, index + 1)
                _label(dataset / "labels" / "train" / f"{Path(name).stem}.txt", [f"{class_id} 0.50 0.50 0.80 0.80"])
        started = self.client.post("/api/classification/datasets/import", json={"dataset": str(dataset)})
        self.assertEqual(started.status_code, 200, started.text)
        imported = self._wait(started.json()["job_id"])
        self.assertEqual(imported["state"], "completed", imported)
        listed = self.client.get("/api/classification/samples", params={"limit": 100})
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.json()["count"], 62)
        sample_id = next(row["sample_id"] for row in listed.json()["samples"] if row["parent_label"] == "dog")
        labeled = self.client.post(
            f"/api/classification/samples/{sample_id}/label",
            json={"verified_label": "cat"},
        )
        self.assertEqual(labeled.status_code, 200, labeled.text)
        visible = self.client.get("/api/classification/samples", params={"limit": 100}).json()
        matched = next(row for row in visible["samples"] if row["sample_id"] == sample_id)
        self.assertEqual(matched["verified_label"], "cat")
        trained = self.client.post("/api/classification/jobs", json={"allow_reference": True, "seed": 3})
        self.assertEqual(trained.status_code, 200, trained.text)
        finished = self._wait(trained.json()["job_id"])
        self.assertEqual(finished["state"], "completed", finished)
        registry = self.client.get("/api/classification/models").json()
        self.assertEqual(registry["active_model_id"], "")
        model_id = finished["model_id"]
        activated = self.client.post(f"/api/classification/models/{model_id}/activate")
        self.assertEqual(activated.status_code, 200, activated.text)
        self.assertEqual(self.client.get("/api/classification/models").json()["active_model_id"], model_id)
        again = self.client.post("/api/classification/jobs", json={"allow_reference": True, "seed": 4})
        self.assertEqual(again.status_code, 200, again.text)
        second = self._wait(again.json()["job_id"])
        self.assertEqual(second["state"], "completed", second)
        self.client.post(f"/api/classification/models/{second['model_id']}/activate")
        restored = self.client.post("/api/classification/models/animal/rollback")
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(restored.json()["model_id"], model_id)

    def _wait(self, job_id: str) -> dict[str, object]:
        import time

        last: dict[str, object] = {}
        for _ in range(300):
            response = self.client.get(f"/api/classification/jobs/{job_id}")
            self.assertEqual(response.status_code, 200, response.text)
            last = response.json()
            if last["state"] != "running":
                return last
            time.sleep(0.1)
        self.fail(f"job stayed running: {last}")


class ShadowClassificationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.image = self.root / "snapshot.png"
        _write_png(self.image, 30)
        self.service = ClassificationService(self.root / "workspace", enabled=True)
        self.service._shadow = ShadowClassifier(self.service, interval_seconds=0, embedder=_dog_vector)
        directory = self.root / "model"
        _save_dog_head(directory)
        store = self.service._store()
        try:
            store.insert_model("animal-test", pipeline_id="animal", version=1, directory=str(directory))
            store.activate("animal-test")
        finally:
            store.close()
        self.evidence = _evidence_database(self.root / "evidence.sqlite3")

    def tearDown(self) -> None:
        self.service.close_shadow()

    def test_an_accepted_score_does_not_change_incident_evidence(self) -> None:
        payload = json.dumps({"label": "dog", "box": {"x1": 10, "y1": 10, "x2": 80, "y2": 90}})
        before = self.evidence.read_bytes()
        observation = {
            "id": "obs-1",
            "object_id": "obj-1",
            "payload_json": payload,
            "image_path": str(self.image),
        }
        written = self.service._shadow.score([observation])
        self.assertEqual(written, 1)
        self.assertEqual(observation["payload_json"], payload)
        self.assertEqual(self.evidence.read_bytes(), before)
        import sqlite3
        row = sqlite3.connect(self.service.root / "aoc.sqlite3").execute(
            "select parent_label, subclass, effective_label, accepted from shadow_results"
        ).fetchone()
        self.assertEqual(tuple(row), ("dog", "dog", "dog", 1))

    def test_a_person_and_a_small_crop_are_not_scored(self) -> None:
        person = json.dumps({"label": "person", "box": {"x1": 10, "y1": 10, "x2": 80, "y2": 90}})
        small = json.dumps({"label": "dog", "box": {"x1": 0, "y1": 0, "x2": 20, "y2": 20}})
        self.assertEqual(self.service._shadow.score([
            {"id": "person", "object_id": "obj-p", "payload_json": person, "image_path": str(self.image)},
            {"id": "small", "object_id": "obj-s", "payload_json": small, "image_path": str(self.image)},
        ]), 0)
        self.assertEqual(self.service._shadow.skipped_small, 1)
        self.assertEqual(self.service.shadow_status()["scores"], 0)

    def test_three_agreements_pause_later_observations(self) -> None:
        store = self.service._store()
        try:
            for index in range(3):
                store.put_shadow_result(
                    observation_id=f"old-{index}",
                    model_id="animal-test",
                    scene_object_id="obj-1",
                    parent_label="dog",
                    subclass="dog",
                    effective_label="dog",
                    accepted=True,
                    advisory=False,
                    score=0.99,
                    margin=0.9,
                    prototype_cosine=0.9,
                    elapsed_ms=1,
                )
        finally:
            store.close()
        payload = json.dumps({"label": "dog", "box": {"x1": 10, "y1": 10, "x2": 80, "y2": 90}})
        written = self.service._shadow.score([{
            "id": "obs-new",
            "object_id": "obj-1",
            "payload_json": payload,
            "image_path": str(self.image),
        }])
        self.assertEqual(written, 0)
        self.assertEqual(self.service._shadow.skipped_stable, 1)

    def test_note_returns_before_the_score_is_stored(self) -> None:
        import sqlite3
        import time

        payload = json.dumps({"label": "dog", "box": {"x1": 10, "y1": 10, "x2": 80, "y2": 90}})
        started = time.monotonic()
        queued = self.service.note_observations([{
            "id": "obs-bg",
            "object_id": "obj-bg",
            "payload_json": payload,
            "image_path": str(self.image),
        }])
        self.assertEqual(queued, 1)
        self.assertLess(time.monotonic() - started, 0.5)
        deadline = time.monotonic() + 2
        count = 0
        while time.monotonic() < deadline:
            count = sqlite3.connect(self.service.root / "aoc.sqlite3").execute(
                "select count(*) from shadow_results where observation_id = 'obs-bg'"
            ).fetchone()[0]
            if count:
                break
            time.sleep(0.02)
        self.assertEqual(count, 1)

    def test_disabled_classification_queues_nothing(self) -> None:
        self.service.enabled = False
        payload = json.dumps({"label": "dog", "box": {"x1": 10, "y1": 10, "x2": 80, "y2": 90}})
        queued = self.service.note_observations([{
            "id": "obs-1",
            "object_id": "obj-1",
            "payload_json": payload,
            "image_path": str(self.image),
        }])
        self.assertEqual(queued, 0)
        self.assertEqual(self.service.shadow_status()["scores"], 0)

    def test_an_extractor_error_leaves_the_evidence_file_unchanged(self) -> None:
        before = self.evidence.read_bytes()

        def fail(_images):
            raise RuntimeError("extractor failed")

        self.service._shadow._embedder = fail
        payload = json.dumps({"label": "dog", "box": {"x1": 10, "y1": 10, "x2": 80, "y2": 90}})
        written = self.service._shadow.score([{
            "id": "obs-1",
            "object_id": "obj-1",
            "payload_json": payload,
            "image_path": str(self.image),
        }])
        self.assertEqual(written, 0)
        self.assertEqual(self.service._shadow.errors, 1)
        self.assertEqual(self.evidence.read_bytes(), before)

    def test_v2_config_ignores_the_classification_key(self) -> None:
        import importlib
        import subprocess
        import sys

        source = subprocess.check_output(
            ["git", "show", "e7a3e5f77df6757a0d370bbdeb3bfbbc449202fa:survng/app/config.py"],
            text=True,
        )
        package = self.root / "v2rollback"
        package.mkdir()
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "proxy.py").write_text(
            "from pydantic import BaseModel\n\nclass ProxyConfig(BaseModel):\n    pass\n",
            encoding="utf-8",
        )
        (package / "config.py").write_text(source, encoding="utf-8")
        sys.path.insert(0, str(self.root))
        sys.modules.pop("v2rollback", None)
        sys.modules.pop("v2rollback.config", None)
        sys.modules.pop("v2rollback.proxy", None)
        try:
            module = importlib.import_module("v2rollback.config")
            loaded = module.AppConfig.model_validate({
                "classification": {
                    "enabled": True,
                    "data_dir": "classification",
                    "extractor": "models/extractors/mobilenetv3-small",
                },
            })
        finally:
            sys.path.remove(str(self.root))
            sys.modules.pop("v2rollback.config", None)
            sys.modules.pop("v2rollback.proxy", None)
            sys.modules.pop("v2rollback", None)
        self.assertNotIn("classification", loaded.model_dump())


def _dog_vector(_images):
    return np.array([[1.0, 0.0]], dtype=np.float32)


def _save_dog_head(directory: Path) -> None:
    weights = np.array([[5.0, 0.0], [0.0, 5.0], [-5.0, -5.0]], dtype=np.float32)
    prototypes = np.stack([l2_normalize(row) for row in weights]).astype(np.float32)
    head = TrainedHead(
        class_names=("dog", "cat", "non_animal"),
        weights=weights,
        bias=np.zeros(3, dtype=np.float32),
        prototypes=prototypes,
        temperature=1.0,
    )
    save_head(
        directory,
        head,
        model_id="animal-test",
        pipeline_id="animal",
        parent_classes=["dog", "cat", "animal"],
        advisory_subclasses=["non_animal"],
        extractor_fingerprint="test",
        preprocessing_version="crop-pad-v1",
        snapshot_id="snapshot",
        seed=0,
        thresholds=Thresholds(),
        implementation="test",
        production_candidate=True,
    )


def _evidence_database(path: Path) -> Path:
    import sqlite3

    connection = sqlite3.connect(path)
    connection.execute(
        "create table scene_incidents (id text primary key, revision integer not null, last_activity_epoch real not null)"
    )
    connection.execute("insert into scene_incidents values ('inc-1', 4, 100.0)")
    connection.execute(
        "create table scene_observations (id text primary key, payload_json text not null)"
    )
    connection.execute(
        "insert into scene_observations values ('obs-1', ?)",
        (json.dumps({"label": "dog", "box": {"x1": 10, "y1": 10, "x2": 80, "y2": 90}}),),
    )
    connection.commit()
    connection.close()
    return path


if __name__ == "__main__":
    unittest.main()
