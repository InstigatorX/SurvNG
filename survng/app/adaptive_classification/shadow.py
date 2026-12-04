"""Score stored observations without writing incident evidence.

Results live in ``aoc.sqlite3``. The detector label, incident revision, and
observation payload are not inputs this module can change: it receives a
detached copy of the label, box, and image path.
"""

from __future__ import annotations

from collections import deque
import json
import logging
from pathlib import Path
import threading
import time

import numpy as np

from .artifacts import load_head
from .contracts import ANIMAL_PIPELINE, Thresholds
from .head import predict_embedding
from .preprocess import read_image

LOGGER = logging.getLogger(__name__)

MINIMUM_SIDE = 48
AGREEMENT_COUNT = 3
MAX_QUEUED = 32
MAX_IMAGE_BYTES = 30 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000


class ShadowClassifier:
    """Score queued crops on one background thread, at most one per second."""

    def __init__(
        self,
        owner,
        *,
        interval_seconds: float = 1.0,
        agreement_count: int = AGREEMENT_COUNT,
        minimum_side: int = MINIMUM_SIDE,
        embedder=None,
        sleeper=time.sleep,
        clock=time.monotonic,
    ) -> None:
        self._owner = owner
        self._interval = max(0.0, float(interval_seconds))
        self._agreement = int(agreement_count)
        self._minimum_side = int(minimum_side)
        self._embedder = embedder
        self._sleeper = sleeper
        self._clock = clock
        self._queue: deque[list[dict[str, str]]] = deque()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._last_score = 0.0
        self._cached_id = ""
        self._cached = None
        self._extractor = None
        self._extractor_path = ""
        self.skipped_small = 0
        self.skipped_stable = 0
        self.errors = 0
        self.dropped = 0

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run,
                name="survng-classification-shadow",
                daemon=True,
            )
            self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=5.0)
        with self._lock:
            if self._thread is thread:
                self._thread = None

    def reset_model(self) -> None:
        with self._lock:
            self._cached_id = ""
            self._cached = None
            self._extractor = None
            self._extractor_path = ""

    def note(self, observations: list[dict[str, object]]) -> int:
        """Queue detached copies. Returns how many were queued."""

        if not self._owner.enabled:
            return 0
        frozen = []
        for row in observations:
            item = _copy_observation(row)
            if item["id"]:
                frozen.append(item)
        if not frozen:
            return 0
        with self._lock:
            if len(self._queue) >= MAX_QUEUED:
                self.dropped += len(frozen)
                return 0
            self._queue.append(frozen)
        self.start()
        self._wake.set()
        return len(frozen)

    def score(self, observations: list[dict[str, object]]) -> int:
        """Score one batch on the caller thread. Used by the worker and by tests."""

        if not self._owner.enabled:
            return 0
        written = 0
        for row in observations:
            if self._stop.is_set():
                break
            try:
                if self._score_one(_copy_observation(row)):
                    written += 1
            except Exception:
                self.errors += 1
                LOGGER.exception("classification shadow dropped an observation")
        return written

    def status(self) -> dict[str, object]:
        store = self._owner._store()
        try:
            summary = store.shadow_summary()
        finally:
            store.close()
        summary.update({
            "skipped_small": self.skipped_small,
            "skipped_stable": self.skipped_stable,
            "errors": self.errors,
            "dropped": self.dropped,
        })
        return summary

    def _run(self) -> None:
        while not self._stop.is_set():
            batch = self._pop()
            if batch is None:
                self._wake.wait(1.0)
                self._wake.clear()
                continue
            try:
                self.score(batch)
            except Exception:
                self.errors += 1
                LOGGER.exception("classification shadow batch failed")

    def _pop(self) -> list[dict[str, str]] | None:
        with self._lock:
            if not self._queue:
                return None
            return self._queue.popleft()

    def _score_one(self, row: dict[str, str]) -> bool:
        payload, box = _payload_box(row["payload_json"])
        parent = str(payload.get("label") or "")
        active = self._active()
        if active is None:
            return False
        model_id, head, thresholds, parents, advisory = active
        if parent not in parents:
            return False
        if min(box["x2"] - box["x1"], box["y2"] - box["y1"]) < self._minimum_side:
            self.skipped_small += 1
            return False
        store = self._owner._store()
        try:
            if store.shadow_agreement(row["object_id"], model_id) >= self._agreement:
                self.skipped_stable += 1
                return False
        finally:
            store.close()
        self._wait_turn()
        if self._stop.is_set():
            return False
        started = self._clock()
        crop = _crop(Path(row["image_path"]), box)
        embedding = self._embed(crop)
        decision = predict_embedding(
            head,
            embedding,
            parent_label=parent,
            thresholds=thresholds,
            advisory_subclasses=advisory,
            model_id=model_id,
        )
        elapsed_ms = max(0.0, (self._clock() - started) * 1000.0)
        store = self._owner._store()
        try:
            return store.put_shadow_result(
                observation_id=row["id"],
                model_id=model_id,
                scene_object_id=row["object_id"],
                parent_label=parent,
                subclass=decision.subclass,
                effective_label=decision.effective_label,
                accepted=decision.accepted,
                advisory=decision.advisory,
                score=float(decision.probabilities.get(decision.subclass, 0.0)),
                margin=decision.margin,
                prototype_cosine=decision.prototype_cosine,
                elapsed_ms=elapsed_ms,
            )
        finally:
            store.close()

    def _wait_turn(self) -> None:
        if self._interval <= 0:
            self._last_score = self._clock()
            return
        remaining = self._interval - (self._clock() - self._last_score)
        if remaining > 0 and not self._stop.is_set():
            self._sleeper(remaining)
        self._last_score = self._clock()

    def _active(self):
        store = self._owner._store()
        try:
            model_id, _previous = store.activation(ANIMAL_PIPELINE.pipeline_id)
            if not model_id:
                return None
            with self._lock:
                if self._cached_id == model_id and self._cached is not None:
                    return self._cached
            model = store.get_model(model_id)
            if model is None:
                return None
            manifest, head = load_head(Path(str(model["directory"])))
            raw_thresholds = manifest.get("thresholds") or {}
            thresholds = Thresholds(
                minimum_score=float(raw_thresholds.get("minimum_score", 0.85)),
                minimum_margin=float(raw_thresholds.get("minimum_margin", 0.20)),
                minimum_prototype_cosine=float(raw_thresholds.get("minimum_prototype_cosine", 0.50)),
            )
            parents = frozenset(str(label) for label in manifest.get("parent_classes") or ANIMAL_PIPELINE.parent_classes)
            advisory = frozenset(str(label) for label in manifest.get("advisory_subclasses") or ())
            loaded = (model_id, head, thresholds, parents, advisory)
            with self._lock:
                self._cached_id = model_id
                self._cached = loaded
            return loaded
        finally:
            store.close()

    def _embed(self, crop: np.ndarray) -> np.ndarray:
        if self._embedder is not None:
            return np.asarray(self._embedder([crop])[0], dtype=np.float32)
        path = str(self._owner.extractor or "")
        if not path:
            raise RuntimeError("classification extractor is not configured")
        if self._extractor is None or self._extractor_path != path:
            from .openvino_extractor import OpenVinoPackageExtractor

            self._extractor = OpenVinoPackageExtractor(Path(path))
            self._extractor_path = path
        return np.asarray(self._extractor.embed([crop])[0], dtype=np.float32)


def _copy_observation(row: dict[str, object]) -> dict[str, str]:
    return {
        "id": str(row.get("id") or ""),
        "object_id": str(row.get("object_id") or ""),
        "payload_json": str(row.get("payload_json") or ""),
        "image_path": str(row.get("image_path") or ""),
    }


def _payload_box(payload_json: str) -> tuple[dict[str, object], dict[str, int]]:
    payload = json.loads(payload_json or "{}")
    if not isinstance(payload, dict):
        raise ValueError("observation payload is not an object")
    box = payload.get("box")
    if not isinstance(box, dict):
        raise ValueError("observation has no box")
    pixels = {name: int(box[name]) for name in ("x1", "y1", "x2", "y2")}
    if pixels["x2"] <= pixels["x1"] or pixels["y2"] <= pixels["y1"]:
        raise ValueError("observation box is empty")
    return payload, pixels


def _crop(path: Path, box: dict[str, int]) -> np.ndarray:
    image = read_image(path, max_bytes=MAX_IMAGE_BYTES, max_pixels=MAX_IMAGE_PIXELS)
    height, width = image.shape[:2]
    left = min(max(box["x1"], 0), width)
    top = min(max(box["y1"], 0), height)
    right = min(max(box["x2"], left), width)
    bottom = min(max(box["y2"], top), height)
    crop = image[top:bottom, left:right].copy()
    del image
    if crop.size == 0:
        raise ValueError("observation crop is empty")
    return crop
