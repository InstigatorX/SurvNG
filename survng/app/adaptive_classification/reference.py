"""Deterministic extractor used by tests and the developer CLI.

Its vectors are not a production representation. Training refuses to record
them unless the caller passes the explicit developer flag.
"""

from __future__ import annotations

import numpy as np

from .contracts import FeatureExtractorIdentity
from .preprocess import letterbox


_INPUT = 32
_DIMENSIONS = 32


def _projection() -> np.ndarray:
    generator = np.random.Generator(np.random.PCG64(20260312))
    matrix = generator.standard_normal((_INPUT * _INPUT * 3, _DIMENSIONS)).astype(np.float64)
    scale = np.linalg.norm(matrix, axis=0, keepdims=True)
    return matrix / np.maximum(scale, 1e-12)


_PROJECTION = _projection()


class ReferenceExtractor:
    implementation = "reference"

    def __init__(self) -> None:
        self.identity = FeatureExtractorIdentity(
            implementation="reference",
            model_id="reference",
            version="1",
            artifact_fingerprint="reference-v1",
            input_width=_INPUT,
            input_height=_INPUT,
            input_layout="NHWC",
            color_format="BGR",
            resize_policy="letterbox",
            padding_value=114,
            normalization="uint8-letterbox-fixed-projection",
            embedding_dimensions=_DIMENSIONS,
            devices=("CPU",),
            preprocessing_version="reference-letterbox-32-v1",
            license="SurvNG-test-only",
        )
        self.embed_calls = 0

    def embed(self, images: list[np.ndarray]) -> np.ndarray:
        self.embed_calls += len(images)
        rows = []
        identity = self.identity
        for image in images:
            prepared = letterbox(image, identity.input_width, identity.input_height, identity.padding_value)
            flat = prepared.astype(np.float64).reshape(-1) / 255.0
            vector = flat @ _PROJECTION
            norm = float(np.linalg.norm(vector))
            rows.append(vector / max(norm, 1e-12))
        return np.stack(rows).astype(np.float32)
