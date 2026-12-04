"""Versioned classifier directories. The loader never unpickles a model."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np

from .contracts import ArtifactError, Thresholds
from .head import TrainedHead


SCHEMA_VERSION = 1
_FILES = ("weights.f32", "bias.f32", "prototypes.f32")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_array(path: Path, array: np.ndarray) -> None:
    np.ascontiguousarray(array, dtype="<f4").tofile(path)


def _read_array(path: Path, shape: tuple[int, ...]) -> np.ndarray:
    expected = int(np.prod(shape))
    array = np.fromfile(path, dtype="<f4")
    if array.size != expected:
        raise ArtifactError(f"{path.name} has {array.size} values, expected {expected}")
    if not np.all(np.isfinite(array)):
        raise ArtifactError(f"{path.name} contains a non-finite value")
    return np.ascontiguousarray(array.reshape(shape), dtype=np.float32)


def save_head(
    directory: Path,
    head: TrainedHead,
    *,
    model_id: str,
    pipeline_id: str,
    parent_classes: list[str],
    advisory_subclasses: list[str],
    extractor_fingerprint: str,
    preprocessing_version: str,
    snapshot_id: str,
    seed: int,
    thresholds: Thresholds,
    implementation: str,
    production_candidate: bool,
    metrics: dict[str, object] | None = None,
) -> Path:
    """Write a manifest and raw float32 arrays. Existing files are replaced."""

    directory.mkdir(parents=True, exist_ok=True)
    for name in directory.iterdir():
        if name.suffix in {".pkl", ".pickle", ".joblib"}:
            raise ArtifactError(f"refusing to keep unsafe model file {name.name}")
    _write_array(directory / "weights.f32", head.weights)
    _write_array(directory / "bias.f32", head.bias)
    _write_array(directory / "prototypes.f32", head.prototypes)
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "aoc_version": "1",
        "model_id": model_id,
        "pipeline_id": pipeline_id,
        "class_names": list(head.class_names),
        "parent_classes": parent_classes,
        "advisory_subclasses": advisory_subclasses,
        "weight_shape": list(head.weights.shape),
        "bias_shape": [int(head.bias.shape[0])],
        "prototype_shape": list(head.prototypes.shape),
        "temperature": head.temperature,
        "extractor_fingerprint": extractor_fingerprint,
        "preprocessing_version": preprocessing_version,
        "snapshot_id": snapshot_id,
        "seed": seed,
        "thresholds": thresholds.as_dict(),
        "implementation": implementation,
        "production_candidate": production_candidate,
        "metrics": metrics or {},
        "checksums": {name: _sha256(directory / name) for name in _FILES},
    }
    encoded = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")
    temporary = directory / "manifest.json.tmp"
    temporary.write_bytes(encoded)
    temporary.replace(directory / "manifest.json")
    return directory / "manifest.json"


def load_head(directory: Path) -> tuple[dict[str, object], TrainedHead]:
    """Load a candidate directory or raise ``ArtifactError``."""

    directory = Path(directory)
    for name in directory.glob("*"):
        if name.suffix in {".pkl", ".pickle", ".joblib"}:
            raise ArtifactError(f"refusing to load unsafe model file {name.name}")
    manifest_path = directory / "manifest.json"
    if not manifest_path.is_file():
        raise ArtifactError("model manifest is missing")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise ArtifactError("model manifest is not valid JSON") from error
    if not isinstance(manifest, dict) or manifest.get("schema_version") != SCHEMA_VERSION:
        raise ArtifactError("model manifest schema is unsupported")
    checksums = manifest.get("checksums")
    if not isinstance(checksums, dict):
        raise ArtifactError("model manifest has no checksums")
    for name in _FILES:
        path = directory / name
        if not path.is_file():
            raise ArtifactError(f"model file {name} is missing")
        actual = _sha256(path)
        if actual != checksums.get(name):
            raise ArtifactError(f"checksum mismatch for {name}")
    class_names = tuple(str(name) for name in manifest["class_names"])
    weight_shape = tuple(int(value) for value in manifest["weight_shape"])
    bias_shape = tuple(int(value) for value in manifest["bias_shape"])
    prototype_shape = tuple(int(value) for value in manifest["prototype_shape"])
    if weight_shape[0] != len(class_names) or prototype_shape != weight_shape or bias_shape != (len(class_names),):
        raise ArtifactError("model shapes do not match the class list")
    head = TrainedHead(
        class_names=class_names,
        weights=_read_array(directory / "weights.f32", weight_shape),
        bias=_read_array(directory / "bias.f32", bias_shape),
        prototypes=_read_array(directory / "prototypes.f32", prototype_shape),
        temperature=float(manifest.get("temperature") or 1.0),
    )
    return manifest, head
