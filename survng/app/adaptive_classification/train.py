"""Train one candidate head from verified rows and cached embeddings."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import threading

import numpy as np

from .artifacts import load_head, save_head
from .cache import ClassificationStore, embedding_cache_key
from .contracts import (
    CROP_PREPROCESS_VERSION,
    PipelineSpec,
    ReferenceExtractorRejected,
    Thresholds,
    TrainingCancelled,
)
from .evaluate import evaluate_labels
from .head import fit_logistic_head, predict_embedding
from .preprocess import read_image


def training_subclass(
    row: dict[str, object],
    pipeline: PipelineSpec,
    label_map: dict[str, str],
) -> str | None:
    """Prefer a human subclass, then the detector-label map."""

    verified = str(row.get("verified_label") or "")
    parent = str(row.get("parent_label") or "")
    if verified in pipeline.subclasses and verified != parent:
        return verified
    if verified in pipeline.subclasses:
        return verified
    mapped = label_map.get(parent)
    if mapped in pipeline.subclasses:
        return mapped
    return None


def select_training_rows(
    rows: list[dict[str, object]],
    pipeline: PipelineSpec,
    label_map: dict[str, str],
) -> tuple[list[dict[str, object]], list[str]]:
    """Keep verified rows whose subclass clears the group minimum."""

    prepared: list[dict[str, object]] = []
    groups: dict[str, set[str]] = {}
    for row in rows:
        if row.get("review_status") != "verified":
            continue
        subclass = training_subclass(row, pipeline, label_map)
        if subclass is None:
            continue
        item = dict(row)
        item["training_label"] = subclass
        prepared.append(item)
        groups.setdefault(subclass, set()).add(str(item.get("group_id") or item["sample_id"]))
    excluded = sorted(
        subclass for subclass in pipeline.subclasses
        if len(groups.get(subclass, ())) < pipeline.minimum_verified_crops
    )
    eligible = {subclass for subclass in pipeline.subclasses if subclass not in excluded}
    selected = [item for item in prepared if item["training_label"] in eligible]
    return selected, excluded


def _snapshot_id(rows: list[dict[str, object]]) -> str:
    material = [
        {
            "content_hash": row.get("content_hash"),
            "label": row.get("training_label"),
            "sample_id": row.get("sample_id"),
        }
        for row in sorted(rows, key=lambda item: str(item["sample_id"]))
    ]
    encoded = json.dumps(material, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _crop(row: dict[str, object], *, max_bytes: int, max_pixels: int) -> np.ndarray:
    image = read_image(Path(str(row["source_image"])), max_bytes=max_bytes, max_pixels=max_pixels)
    box = row["box"]
    assert isinstance(box, dict)
    crop = image[int(box["y1"]):int(box["y2"]), int(box["x1"]):int(box["x2"])].copy()
    del image
    if crop.size == 0:
        raise ValueError(f"empty crop for {row['sample_id']}")
    return crop


def _prefer_trainer_for_oom() -> str | None:
    """Ask the kernel to reclaim this process before the SurvNG service."""

    path = Path("/proc/self/oom_score_adj")
    try:
        previous = path.read_text(encoding="utf-8")
        path.write_text("800\n", encoding="utf-8")
    except OSError:
        return None
    return previous


def _restore_oom_score(previous: str | None) -> None:
    if previous is None:
        return
    try:
        Path("/proc/self/oom_score_adj").write_text(previous, encoding="utf-8")
    except OSError:
        return


def _store_embeddings(
    rows: list[dict[str, object]],
    positions: list[int],
    vectors: list[np.ndarray | None],
    cache_keys: list[str],
    extractor,
    store: ClassificationStore,
    *,
    batch_size: int,
    max_bytes: int,
    max_pixels: int,
    cancel: threading.Event | None,
) -> None:
    """Decode and embed a bounded number of frames at a time."""

    if batch_size < 1:
        raise ValueError("embed batch size must be positive")
    identity = extractor.identity
    for start in range(0, len(positions), batch_size):
        if cancel is not None and cancel.is_set():
            raise TrainingCancelled("classification training was cancelled")
        chunk = positions[start:start + batch_size]
        images = [_crop(rows[position], max_bytes=max_bytes, max_pixels=max_pixels) for position in chunk]
        embedded = extractor.embed(images)
        del images
        for offset, position in enumerate(chunk):
            fresh = np.array(embedded[offset], dtype=np.float32, copy=True)
            store.put_embedding(
                cache_keys[position],
                fresh,
                extractor_fingerprint=identity.artifact_fingerprint,
                preprocessing_version=identity.preprocessing_version,
                augmentation_id="none",
                content_hash=str(rows[position]["content_hash"]),
            )
            vectors[position] = fresh
        del embedded


def train_classifier(
    rows: list[dict[str, object]],
    pipeline: PipelineSpec,
    label_map: dict[str, str],
    extractor,
    output_dir: Path,
    *,
    seed: int,
    allow_reference: bool = False,
    thresholds: Thresholds | None = None,
    cancel: threading.Event | None = None,
    max_iterations: int = 80,
    max_image_bytes: int = 30 * 1024 * 1024,
    max_image_pixels: int = 40_000_000,
    embed_batch_size: int = 8,
) -> dict[str, object]:
    """Fit a candidate and leave any already-active model in place."""

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    if getattr(extractor, "implementation", "") == "reference" and not allow_reference:
        raise ReferenceExtractorRejected(
            "the reference extractor cannot be recorded without allow_reference"
        )
    selected, excluded = select_training_rows(rows, pipeline, label_map)
    fit_rows = [row for row in selected if row.get("split") != "val"]
    val_rows = [row for row in selected if row.get("split") == "val"]
    labels = tuple(sorted({str(row["training_label"]) for row in fit_rows}))
    snapshot = _snapshot_id(fit_rows) if fit_rows else "empty"
    run_id = hashlib.sha256(
        f"{pipeline.pipeline_id}:{snapshot}:{seed}:{datetime.now(timezone.utc).isoformat()}".encode("utf-8")
    ).hexdigest()[:16]
    previous_oom_score = _prefer_trainer_for_oom()
    store = ClassificationStore(output_dir / "aoc.sqlite3")
    store.insert_run(
        run_id,
        pipeline_id=pipeline.pipeline_id,
        snapshot_id=snapshot,
        seed=seed,
        state="running",
    )
    try:
        if cancel is not None and cancel.is_set():
            raise TrainingCancelled("classification training was cancelled")
        if len(labels) < 2:
            raise ValueError(
                f"training needs two subclasses with at least {pipeline.minimum_verified_crops} groups; excluded {excluded}"
            )
        identity = extractor.identity
        targets: list[int] = []
        index = {name: position for position, name in enumerate(labels)}
        cache_keys: list[str] = []
        cached_vectors: list[np.ndarray | None] = []
        for row in fit_rows:
            box = row["box"]
            assert isinstance(box, dict)
            key = embedding_cache_key(
                str(row["content_hash"]),
                {name: int(box[name]) for name in ("x1", "y1", "x2", "y2")},
                identity.preprocessing_version,
                "none",
                identity.artifact_fingerprint,
            )
            cache_keys.append(key)
            cached_vectors.append(store.get_embedding(
                key,
                extractor_fingerprint=identity.artifact_fingerprint,
                dimensions=identity.embedding_dimensions,
            ))
            targets.append(index[str(row["training_label"])])
        missing_positions = [position for position, vector in enumerate(cached_vectors) if vector is None]
        _store_embeddings(
            fit_rows,
            missing_positions,
            cached_vectors,
            cache_keys,
            extractor,
            store,
            batch_size=embed_batch_size,
            max_bytes=max_image_bytes,
            max_pixels=max_image_pixels,
            cancel=cancel,
        )
        if any(vector is None for vector in cached_vectors):
            raise RuntimeError("an embedding was missing after extraction")
        vectors = [vector for vector in cached_vectors if vector is not None]
        head = fit_logistic_head(
            np.stack(vectors),
            np.asarray(targets),
            labels,
            seed=seed,
            max_iterations=max_iterations,
            cancel=cancel,
        )
        metrics = _validation_metrics(
            head, val_rows, extractor, store, labels, thresholds or Thresholds(), pipeline,
            max_image_bytes, max_image_pixels, embed_batch_size, cancel,
        )
        version = store.next_version(pipeline.pipeline_id)
        model_id = f"{pipeline.pipeline_id}-v{version}-{snapshot[:8]}"
        model_dir = output_dir / "models" / model_id
        chosen_thresholds = thresholds or Thresholds()
        save_head(
            model_dir,
            head,
            model_id=model_id,
            pipeline_id=pipeline.pipeline_id,
            parent_classes=sorted(pipeline.parent_classes),
            advisory_subclasses=sorted(pipeline.advisory_subclasses),
            extractor_fingerprint=identity.artifact_fingerprint,
            preprocessing_version=identity.preprocessing_version,
            snapshot_id=snapshot,
            seed=seed,
            thresholds=chosen_thresholds,
            implementation=identity.implementation,
            production_candidate=identity.implementation != "reference",
            metrics=metrics,
        )
        load_head(model_dir)
        store.insert_model(
            model_id,
            pipeline_id=pipeline.pipeline_id,
            version=version,
            directory=str(model_dir),
        )
        store.finish_run(run_id, state="completed", model_id=model_id)
        return {
            "run_id": run_id,
            "model_id": model_id,
            "state": "completed",
            "class_names": list(labels),
            "excluded_subclasses": excluded,
            "snapshot_id": snapshot,
            "metrics": metrics,
            "preprocessing_version": CROP_PREPROCESS_VERSION,
        }
    except TrainingCancelled as error:
        store.finish_run(run_id, state="failed", error=str(error))
        return {"run_id": run_id, "state": "failed", "error": str(error), "excluded_subclasses": excluded}
    except Exception as error:
        store.finish_run(run_id, state="failed", error=str(error))
        raise
    finally:
        store.close()
        _restore_oom_score(previous_oom_score)


def _validation_metrics(
    head, rows, extractor, store, class_names, thresholds, pipeline,
    max_bytes, max_pixels, embed_batch_size, cancel,
):
    if not rows:
        return {"split": "val", "samples": 0}
    identity = extractor.identity
    truth: list[str] = []
    predicted: list[str] = []
    cache_keys: list[str] = []
    cached_vectors: list[np.ndarray | None] = []
    for row in rows:
        box = row["box"]
        key = embedding_cache_key(
            str(row["content_hash"]),
            {name: int(box[name]) for name in ("x1", "y1", "x2", "y2")},
            identity.preprocessing_version,
            "none",
            identity.artifact_fingerprint,
        )
        cache_keys.append(key)
        cached_vectors.append(store.get_embedding(
            key,
            extractor_fingerprint=identity.artifact_fingerprint,
            dimensions=identity.embedding_dimensions,
        ))
    missing_positions = [position for position, vector in enumerate(cached_vectors) if vector is None]
    _store_embeddings(
        rows,
        missing_positions,
        cached_vectors,
        cache_keys,
        extractor,
        store,
        batch_size=embed_batch_size,
        max_bytes=max_bytes,
        max_pixels=max_pixels,
        cancel=cancel,
    )
    for row, vector in zip(rows, cached_vectors):
        decision = predict_embedding(
            head,
            vector,
            parent_label=str(row["parent_label"]),
            thresholds=thresholds,
            advisory_subclasses=pipeline.advisory_subclasses,
            model_id="candidate",
        )
        truth.append(str(row["training_label"]))
        predicted.append(decision.effective_label if decision.accepted and not decision.advisory else decision.subclass)
    metrics = evaluate_labels(truth, predicted, class_names)
    metrics["split"] = "val"
    return metrics
