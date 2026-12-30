from __future__ import annotations

import unittest
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import cv2
import numpy as np

from survng.app.config import DetectorConfig
from survng.app.detector import (
    OpenVinoDetector,
    _class_aware_nms,
    detection_failure,
)


# Scalar oracle for the vectorized YOLO decoder. It lived on the detector but
# only these parity and speed tests used it.
def parse_yolo_output_scalar_reference(
    detector: OpenVinoDetector,
    output: np.ndarray,
    metadata: dict[str, float],
    *,
    confidence_threshold: float | None = None,
) -> list[dict[str, Any]]:
    """Preserve the pre-vectorization parser for offline equivalence replay."""
    confidence_threshold = detector.config.confidence_threshold if confidence_threshold is None else confidence_threshold
    detections = np.squeeze(output)
    if detections.ndim != 2:
        return []
    expected_channels = len(detector.labels) + 4 if detector.labels else 0
    if detections.shape[0] < detections.shape[1] and (
        detections.shape[0] == expected_channels
        or (
            detections.shape[1] != expected_channels
            and detections.shape[1] > detections.shape[0] * 2
        )
    ):
        detections = detections.T

    boxes: list[list[int]] = []
    scores: list[float] = []
    class_ids: list[int] = []
    image_width = metadata["image_width"]
    image_height = metadata["image_height"]
    scale = metadata["scale"]
    pad_x = metadata["pad_x"]
    pad_y = metadata["pad_y"]

    for detection in detections:
        if len(detection) < 5:
            continue
        class_scores = np.asarray(detection[4:], dtype=np.float32)
        if class_scores.size == 0 or not np.all(np.isfinite(class_scores)):
            continue
        class_id = int(np.argmax(class_scores))
        confidence = float(class_scores[class_id])
        if (
            not np.isfinite(confidence)
            or confidence < confidence_threshold
        ):
            continue

        center_x, center_y, width, height = [
            float(value) for value in detection[:4]
        ]
        if (
            not np.all(np.isfinite([center_x, center_y, width, height]))
            or width <= 0
            or height <= 0
        ):
            continue
        x1 = (center_x - width / 2 - pad_x) / scale
        y1 = (center_y - height / 2 - pad_y) / scale
        x2 = (center_x + width / 2 - pad_x) / scale
        y2 = (center_y + height / 2 - pad_y) / scale
        x1 = max(0, min(image_width, x1))
        y1 = max(0, min(image_height, y1))
        x2 = max(0, min(image_width, x2))
        y2 = max(0, min(image_height, y2))
        if x2 <= x1 or y2 <= y1:
            continue

        boxes.append([int(x1), int(y1), int(x2 - x1), int(y2 - y1)])
        scores.append(confidence)
        class_ids.append(class_id)

    if not boxes:
        return []
    selected = _class_aware_nms(
        boxes,
        scores,
        class_ids,
        confidence_threshold,
        detector.config.nms_threshold,
    )
    objects: list[dict[str, Any]] = []
    for index in selected:
        x, y, width, height = boxes[index]
        class_id = class_ids[index]
        label = detector.labels[class_id] if class_id < len(detector.labels) else str(class_id)
        objects.append({
            "label": label,
            "confidence": round(scores[index], 4),
            "box": {
                "x1": x,
                "y1": y,
                "x2": x + width,
                "y2": y + height,
            },
        })
    return objects


class _FailingNet:
    def setInput(self, _tensor) -> None:
        raise RuntimeError("inference failed")


def make_detector(labels: list[str] | None = None) -> OpenVinoDetector:
    detector = OpenVinoDetector(DetectorConfig(enabled=False))
    detector.labels = labels or ["person", "car"]
    detector.config.confidence_threshold = 0.5
    detector.config.nms_threshold = 0.45
    detector.input_shape = (640, 640)
    return detector


class OpenVinoDetectorTest(unittest.TestCase):
    def test_detection_failure_reports_worker_error(self) -> None:
        self.assertEqual(
            detection_failure([{"status": "detector_unavailable", "error": "timed out"}]),
            "timed out",
        )
        self.assertEqual(detection_failure([]), "")
        self.assertEqual(detection_failure(["legacy", None]), "")  # type: ignore[list-item]

    def test_output_format_distinguishes_two_class_raw_yolo_from_e2e(self) -> None:
        detector = make_detector(["person", "car"])
        detector.output_layers = [SimpleNamespace(shape=(1, 6, 8400))]
        detector.output_layer = detector.output_layers[0]
        self.assertEqual(detector._detect_output_format(), "yolo")

        detector.output_layers = [SimpleNamespace(shape=(1, 300, 6))]
        detector.output_layer = detector.output_layers[0]
        self.assertEqual(detector._detect_output_format(), "yolo-e2e")

    def test_yolo_e2e_suppresses_near_duplicate_same_class_boxes(self) -> None:
        detector = make_detector(["person", "car"])
        metadata = {
            "image_width": 640.0,
            "image_height": 640.0,
            "scale": 1.0,
            "pad_x": 0.0,
            "pad_y": 0.0,
        }
        output = np.array([[
            [100.0, 100.0, 200.0, 300.0, 0.90, 0.0],
            [102.0, 102.0, 198.0, 298.0, 0.82, 0.0],
            [400.0, 100.0, 500.0, 300.0, 0.88, 0.0],
        ]], dtype=np.float32)

        objects = detector._parse_yolo_e2e_output(output, metadata)

        self.assertEqual(len(objects), 2)
        self.assertEqual(
            [item["confidence"] for item in objects],
            [0.9, 0.88],
        )
        self.assertEqual(
            objects[0]["box"],
            {"x1": 100, "y1": 100, "x2": 200, "y2": 300},
        )

    def test_yolo_e2e_preserves_overlapping_different_classes(self) -> None:
        detector = make_detector(["person", "car"])
        metadata = {
            "image_width": 640.0,
            "image_height": 640.0,
            "scale": 1.0,
            "pad_x": 0.0,
            "pad_y": 0.0,
        }
        output = np.array([[
            [100.0, 100.0, 200.0, 300.0, 0.90, 0.0],
            [100.0, 100.0, 200.0, 300.0, 0.85, 1.0],
        ]], dtype=np.float32)

        objects = detector._parse_yolo_e2e_output(output, metadata)

        self.assertEqual(
            [item["label"] for item in objects],
            ["person", "car"],
        )

    def test_yolo_e2e_preserves_distinct_same_class_boxes(self) -> None:
        detector = make_detector(["person"])
        metadata = {
            "image_width": 640.0,
            "image_height": 640.0,
            "scale": 1.0,
            "pad_x": 0.0,
            "pad_y": 0.0,
        }
        output = np.array([[
            [100.0, 100.0, 200.0, 300.0, 0.90, 0.0],
            [150.0, 100.0, 250.0, 300.0, 0.88, 0.0],
        ]], dtype=np.float32)

        objects = detector._parse_yolo_e2e_output(output, metadata)

        self.assertEqual(len(objects), 2)

    def test_yolo_e2e_keeps_higher_confidence_duplicate_in_original_order(self) -> None:
        detector = make_detector(["person"])
        metadata = {
            "image_width": 640.0,
            "image_height": 640.0,
            "scale": 1.0,
            "pad_x": 0.0,
            "pad_y": 0.0,
        }
        output = np.array([[
            [400.0, 100.0, 500.0, 300.0, 0.70, 0.0],
            [102.0, 102.0, 198.0, 298.0, 0.82, 0.0],
            [100.0, 100.0, 200.0, 300.0, 0.90, 0.0],
        ]], dtype=np.float32)

        objects = detector._parse_yolo_e2e_output(output, metadata)

        self.assertEqual([item["confidence"] for item in objects], [0.7, 0.9])
        self.assertEqual(
            objects[1]["box"],
            {"x1": 100, "y1": 100, "x2": 200, "y2": 300},
        )

    def test_failed_inference_releases_active_counter_and_records_failure(self) -> None:
        detector = make_detector()
        detector.enabled = True
        detector.cv_net = _FailingNet()
        detector.output_format = "yolo"

        with self.assertRaisesRegex(ValueError, "uint8 BGR"):
            detector.detect(np.zeros((10, 10, 3), dtype=np.float32))

        runtime = detector.status()["runtime"]
        self.assertEqual(runtime["active_inferences"], 0)
        self.assertEqual(runtime["pending_frames"], 0)
        self.assertEqual(runtime["total_inferences"], 1)
        self.assertEqual(runtime["failed_inferences"], 1)

    def test_non_finite_override_threshold_is_rejected_and_restored(self) -> None:
        detector = make_detector()
        detector.enabled = True
        detector.cv_net = _FailingNet()
        detector.output_format = "yolo"

        with self.assertRaisesRegex(ValueError, "finite"):
            detector.detect(
                np.zeros((10, 10, 3), dtype=np.uint8),
                confidence_threshold=float("nan"),
            )

        self.assertEqual(detector.config.confidence_threshold, 0.5)

    def test_yolo_parser_skips_non_finite_rows_without_losing_valid_detection(self) -> None:
        detector = make_detector(["person"])
        metadata = {
            "image_width": 640.0,
            "image_height": 640.0,
            "scale": 1.0,
            "pad_x": 0.0,
            "pad_y": 0.0,
        }
        output = np.array(
            [[[100.0, 100.0, 40.0, 60.0, 0.9], [np.nan, 20.0, 4.0, 4.0, 0.99]]],
            dtype=np.float32,
        )

        objects = detector._parse_yolo_output(output, metadata)

        self.assertEqual(len(objects), 1)
        self.assertEqual(objects[0]["label"], "person")

    def test_yolo_nms_preserves_overlapping_different_classes(self) -> None:
        detector = make_detector(["person", "car"])
        metadata = {
            "image_width": 640.0,
            "image_height": 640.0,
            "scale": 1.0,
            "pad_x": 0.0,
            "pad_y": 0.0,
        }
        output = np.array([[
            [100.0, 100.0, 60.0, 80.0, 0.90, 0.05],
            [100.0, 100.0, 60.0, 80.0, 0.05, 0.88],
        ]], dtype=np.float32)

        objects = detector._parse_yolo_output(output, metadata)

        self.assertEqual([item["label"] for item in objects], ["person", "car"])

    def test_vectorized_yolo_parser_matches_scalar_reference(self) -> None:
        detector = make_detector(["person", "car", "dog", "truck", "face", "bird"])
        metadata = {
            "image_width": 1920.0,
            "image_height": 1080.0,
            "scale": 1 / 3,
            "pad_x": 0.0,
            "pad_y": 140.0,
        }
        rng = np.random.default_rng(20260804)
        rows = np.zeros((8400, 10), dtype=np.float32)
        rows[:, 0] = rng.uniform(-100, 740, size=8400)
        rows[:, 1] = rng.uniform(-100, 740, size=8400)
        rows[:, 2] = rng.uniform(1, 300, size=8400)
        rows[:, 3] = rng.uniform(1, 300, size=8400)
        rows[:, 4:] = rng.uniform(0.0, 0.49, size=(8400, 6))
        credible = rng.choice(8400, size=160, replace=False)
        classes = rng.integers(0, 6, size=len(credible))
        rows[credible, 4 + classes] = rng.uniform(0.5, 0.99, size=len(credible))
        rows[1, 4] = np.nan
        rows[2, 0] = np.inf
        rows[3, 2] = -1
        rows[4, 3] = 0

        for output in (rows[np.newaxis, ...], rows.T[np.newaxis, ...]):
            metrics: dict[str, float | int] = {}
            vectorized = detector._parse_yolo_output(output, metadata, metrics=metrics)
            scalar = parse_yolo_output_scalar_reference(detector, output, metadata)

            self.assertEqual(vectorized, scalar)
            self.assertEqual(metrics["raw"], 8400)
            self.assertGreater(metrics["confidence"], 0)
            self.assertEqual(metrics["selected"], len(vectorized))
            self.assertGreaterEqual(float(metrics["decode_ms"]), 0.0)
            self.assertGreaterEqual(float(metrics["nms_ms"]), 0.0)

    def test_vectorized_yolo_decode_is_faster_than_scalar_reference(self) -> None:
        detector = make_detector(["person", "car"])
        metadata = {
            "image_width": 640.0,
            "image_height": 640.0,
            "scale": 1.0,
            "pad_x": 0.0,
            "pad_y": 0.0,
        }
        output = np.zeros((1, 6, 8400), dtype=np.float32)
        output[:, :4, :] = 100.0
        output[:, 4:, :] = 0.1
        output[0, 4, :24] = 0.9
        detector._parse_yolo_output(output, metadata)
        parse_yolo_output_scalar_reference(detector, output, metadata)

        started = time.perf_counter()
        for _ in range(10):
            detector._parse_yolo_output(output, metadata)
        vectorized_ms = (time.perf_counter() - started) * 1000 / 10
        started = time.perf_counter()
        for _ in range(2):
            parse_yolo_output_scalar_reference(detector, output, metadata)
        scalar_ms = (time.perf_counter() - started) * 1000 / 2

        self.assertLess(vectorized_ms, scalar_ms * 0.5)

    def test_class_aware_nms_falls_back_when_batched_nms_fails(self) -> None:
        boxes = [[10, 10, 30, 30], [11, 11, 30, 30], [10, 10, 30, 30]]
        scores = [0.9, 0.8, 0.85]
        class_ids = [0, 0, 1]
        expected = _class_aware_nms(boxes, scores, class_ids, 0.5, 0.45)

        with patch(
            "survng.app.detector.cv2.dnn.NMSBoxesBatched",
            side_effect=cv2.error("unavailable"),
        ):
            fallback = _class_aware_nms(boxes, scores, class_ids, 0.5, 0.45)

        self.assertEqual(fallback, expected)

    def test_runtime_stats_expose_stage_percentiles_and_candidate_counts(self) -> None:
        detector = make_detector()
        detector._active_inferences = 1
        detector._finish_inference(
            {
                "queue": 1.0,
                "preprocess": 2.0,
                "inference": 3.0,
                "postprocess": 4.0,
                "postprocess_decode": 2.5,
                "postprocess_nms": 1.0,
                "postprocess_result": 0.5,
                "total": 10.0,
            },
            [{"label": "person"}],
            succeeded=True,
            candidate_counts={
                "raw": 8400,
                "confidence": 12,
                "valid_boxes": 11,
                "selected": 3,
            },
        )

        runtime = detector.status()["runtime"]

        self.assertEqual(runtime["stages"]["percentiles_ms"]["postprocess"]["p95"], 4.0)
        self.assertEqual(runtime["candidates"]["last"]["raw"], 8400)
        self.assertEqual(runtime["candidates"]["average"]["selected"], 3.0)

    def test_ssd_parser_clamps_boxes_and_supports_one_based_labels(self) -> None:
        detector = make_detector(["person", "car"])
        output = np.array(
            [[[[0.0, 1.0, 0.9, -0.1, 0.2, 1.2, 0.8], [0.0, 2.0, 0.8, np.nan, 0.0, 1.0, 1.0]]]],
            dtype=np.float32,
        )

        objects = detector._parse_ssd_output(output, 100, 50)

        self.assertEqual(len(objects), 1)
        self.assertEqual(objects[0]["label"], "person")
        self.assertEqual(objects[0]["box"], {"x1": 0, "y1": 10, "x2": 100, "y2": 40})

    def test_raw_yolo_segmentation_output_is_transposed_scored_and_nms_filtered(self) -> None:
        detector = make_detector(["person"])
        metadata = {
            "image_width": 640.0,
            "image_height": 640.0,
            "scale": 1.0,
            "pad_x": 0.0,
            "pad_y": 0.0,
        }
        rows = np.zeros((1201, 37), dtype=np.float32)
        rows[0, :5] = [100.0, 100.0, 40.0, 60.0, 0.9]
        rows[1, :5] = [101.0, 101.0, 40.0, 60.0, 0.8]
        detections = rows.T[np.newaxis, ...]
        prototypes = np.zeros((1, 32, 8, 8), dtype=np.float32)

        objects = detector._parse_yolo_seg_outputs([detections, prototypes], metadata)

        self.assertEqual(len(objects), 1)
        self.assertEqual(objects[0]["label"], "person")
        self.assertEqual(objects[0]["box"], {"x1": 80, "y1": 70, "x2": 120, "y2": 130})

    def test_raw_segmentation_keeps_mask_rows_aligned_after_filtering_and_nms(self) -> None:
        detector = make_detector()
        detector.output_format = "yolo-seg"
        metadata = dict(image_width=640, image_height=640, scale=1.0, pad_x=0, pad_y=0)
        prototypes = np.zeros((1, 32, 8, 8), dtype=np.float32)
        # The sign of coefficient zero selects the left or right half of the box.
        prototypes[0, 0, :, :4] = 1
        prototypes[0, 0, :, 4:] = -1
        rows = np.zeros((1201, 38), dtype=np.float32)
        rows[:, :4] = [320, 320, 640, 640]
        rows[0, 4:7] = [np.nan, .99, 1]
        rows[1, 4:7] = [.99, .1, 1]
        rows[1, 0] = np.inf
        rows[2, 4:7] = [.99, .1, 1]
        rows[2, 2] = -1
        rows[3, 4:7] = [.8, .1, -1]  # Suppressed by the higher scoring person.
        rows[4, 4:7] = [.1, .95, -1]
        rows[5, 4:7] = [.9, .1, 1]
        rows[6, 4:7] = [.1, .99, -1]
        rows[6, 0] = -640  # Entirely outside the image.
        expected = parse_yolo_output_scalar_reference(detector, rows[None, :, :6], metadata)
        for size in (7, 1201):
            for output in (rows[:size], rows[:size].T):
                with self.subTest(shape=output.shape):
                    result = detector._parse_yolo_seg_outputs([output[None], prototypes], metadata)
                    masks = [item.pop("mask_polygon") for item in result]
                    self.assertEqual(result, expected)
                    self.assertEqual([sorted(polygon) for polygon in masks], [
                        [[320, 0], [320, 560], [560, 0], [560, 560]],
                        [[0, 0], [0, 560], [240, 0], [240, 560]],
                    ])

    def test_raw_segmentation_respects_threshold_at_float32_boundary(self) -> None:
        detector = make_detector(["person"])
        detector.output_format = "yolo-seg"
        metadata = dict(image_width=640, image_height=640, scale=1.0, pad_x=0, pad_y=0)
        rows = np.zeros((1201, 37), dtype=np.float32)
        rows[:, :4] = [100, 100, 50, 50]
        rows[0, 4] = np.nextafter(np.float32(.25), np.float32(0))
        rows[1, 4] = np.nextafter(np.float32(.25), np.float32(1))
        rows[1, 0] = 300
        result = detector._parse_yolo_seg_outputs(
            [rows[None], np.zeros((1, 32, 8, 8), np.float32)], metadata, confidence_threshold=.25,
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["box"]["x1"], 275)

    def test_e2e_segmentation_output_is_not_confused_with_two_class_raw_output(self) -> None:
        detector = make_detector(["person", "car"])
        metadata = {
            "image_width": 640.0,
            "image_height": 640.0,
            "scale": 1.0,
            "pad_x": 0.0,
            "pad_y": 0.0,
        }
        detections = np.zeros((1, 300, 38), dtype=np.float32)
        detections[0, 0, :6] = [50.0, 60.0, 150.0, 180.0, 0.9, 1.0]
        prototypes = np.zeros((1, 32, 8, 8), dtype=np.float32)

        objects = detector._parse_yolo_seg_outputs([detections, prototypes], metadata)

        self.assertEqual(len(objects), 1)
        self.assertEqual(objects[0]["label"], "car")
        self.assertEqual(objects[0]["box"], {"x1": 50, "y1": 60, "x2": 150, "y2": 180})


if __name__ == "__main__":
    unittest.main()
