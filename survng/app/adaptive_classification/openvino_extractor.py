"""Load a local OpenVINO feature-extractor package. Nothing is downloaded."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .contracts import AdaptiveClassificationError, FeatureExtractorIdentity


def _fingerprint(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(path.name.encode("utf-8"))
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    sibling = path.with_suffix(".bin")
    if sibling.is_file():
        digest.update(sibling.name.encode("utf-8"))
        with sibling.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
    return digest.hexdigest()[:24]


def load_openvino_package(package_dir: Path) -> FeatureExtractorIdentity:
    """Read an extractor manifest and refuse paths that leave the package.

    The returned identity describes the package. Compilation happens in
    ``OpenVinoPackageExtractor.embed`` so a missing weight file fails before
    any vector is cached. This function does not fetch weights.
    """

    package_dir = Path(package_dir)
    manifest_path = package_dir / "extractor.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(
            f"{package_dir} has no extractor.json. Adaptive classification does not download feature extractors."
        )
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise AdaptiveClassificationError("extractor.json is not valid JSON") from error
    model_name = str(manifest.get("model") or "")
    if not model_name or Path(model_name).is_absolute() or ".." in Path(model_name).parts:
        raise AdaptiveClassificationError("extractor model path must stay inside the package")
    model_path = (package_dir / model_name).resolve()
    root = package_dir.resolve()
    if root != model_path and root not in model_path.parents:
        raise AdaptiveClassificationError("extractor model path escapes the package")
    if not model_path.is_file():
        raise FileNotFoundError(f"extractor weights are not installed: {model_path.name}")
    width = int(manifest["input_width"])
    height = int(manifest["input_height"])
    dimensions = int(manifest["embedding_dimensions"])
    return FeatureExtractorIdentity(
        implementation="openvino_package",
        model_id=str(manifest["model_id"]),
        version=str(manifest.get("version") or "1"),
        artifact_fingerprint=_fingerprint(model_path),
        input_width=width,
        input_height=height,
        input_layout=str(manifest.get("input_layout") or "NCHW"),
        color_format=str(manifest.get("color_format") or "RGB"),
        resize_policy=str(manifest.get("resize_policy") or "letterbox"),
        padding_value=int(manifest.get("padding_value") or 114),
        normalization=str(manifest.get("normalization") or "image-net"),
        embedding_dimensions=dimensions,
        devices=tuple(str(device) for device in manifest.get("devices") or ["CPU"]),
        preprocessing_version=str(manifest["preprocessing_version"]),
        license=str(manifest.get("license") or "unspecified"),
    )


class OpenVinoPackageExtractor:
    """Compile a declared package on first use."""

    implementation = "openvino_package"

    def __init__(self, package_dir: Path, device: str = "CPU") -> None:
        self.package_dir = Path(package_dir)
        self.device = device
        self.identity = load_openvino_package(self.package_dir)
        self._compiled = None

    def embed(self, images):
        if self._compiled is None:
            self._compiled = _compile(self.package_dir, self.identity, self.device)
        return self._compiled(images)


def _compile(package_dir: Path, identity: FeatureExtractorIdentity, device: str):
    try:
        import openvino as ov
    except ImportError as error:
        raise AdaptiveClassificationError("OpenVINO is not installed") from error
    manifest = json.loads((package_dir / "extractor.json").read_text(encoding="utf-8"))
    model_path = package_dir / str(manifest["model"])
    core = ov.Core()
    model = core.read_model(model_path)
    compiled = core.compile_model(model, device)
    request = compiled.create_infer_request()
    output = compiled.output(0)

    def embed(images):
        import numpy as np

        rows = []
        for image in images:
            tensor = _tensor(image, identity)
            result = request.infer({compiled.input(0): tensor})[output]
            array = np.asarray(result, dtype=np.float32).reshape(-1)
            norm = float(np.linalg.norm(array))
            if not np.isfinite(norm) or norm <= 1e-12 or array.size != identity.embedding_dimensions:
                raise AdaptiveClassificationError("feature extractor returned an unexpected embedding")
            rows.append(array / norm)
        return np.stack(rows).astype(np.float32)

    return embed


def _tensor(image, identity: FeatureExtractorIdentity):
    import numpy as np

    from .preprocess import letterbox

    prepared = letterbox(image, identity.input_width, identity.input_height, identity.padding_value)
    if identity.color_format == "RGB":
        prepared = prepared[:, :, ::-1]
    array = prepared.astype(np.float32) / 255.0
    if identity.normalization == "image-net":
        mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
        std = np.array([0.229, 0.224, 0.225], dtype=np.float32)
        array = (array - mean) / std
    if identity.input_layout == "NCHW":
        array = np.transpose(array, (2, 0, 1))
    return np.expand_dims(array, axis=0)
