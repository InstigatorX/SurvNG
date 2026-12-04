"""Shared records for pipelines, crops, and classifier decisions."""

from __future__ import annotations

from dataclasses import dataclass, field


AOC_VERSION = "1"
CROP_PREPROCESS_VERSION = "crop-pad-v1"
MINIMUM_VERIFIED_CROPS = 30


class AdaptiveClassificationError(Exception):
    """A caller-facing failure that leaves the detector path untouched."""


class ArtifactError(AdaptiveClassificationError):
    """A model directory failed validation."""


class TrainingCancelled(AdaptiveClassificationError):
    """The caller set the cancellation token."""


class ReferenceExtractorRejected(AdaptiveClassificationError):
    """The reference extractor cannot be recorded without an explicit flag."""


@dataclass(frozen=True)
class FeatureExtractorIdentity:
    """Contract every backbone must declare before its vectors are cached."""

    implementation: str
    model_id: str
    version: str
    artifact_fingerprint: str
    input_width: int
    input_height: int
    input_layout: str
    color_format: str
    resize_policy: str
    padding_value: int
    normalization: str
    embedding_dimensions: int
    devices: tuple[str, ...]
    preprocessing_version: str
    license: str

    def as_dict(self) -> dict[str, object]:
        return {
            "implementation": self.implementation,
            "model_id": self.model_id,
            "version": self.version,
            "artifact_fingerprint": self.artifact_fingerprint,
            "input_width": self.input_width,
            "input_height": self.input_height,
            "input_layout": self.input_layout,
            "color_format": self.color_format,
            "resize_policy": self.resize_policy,
            "padding_value": self.padding_value,
            "normalization": self.normalization,
            "embedding_dimensions": self.embedding_dimensions,
            "devices": list(self.devices),
            "preprocessing_version": self.preprocessing_version,
            "license": self.license,
        }


@dataclass(frozen=True)
class PipelineSpec:
    """One classification head bound to a set of detector labels.

    Subclass names and advisory names are data. The trainer has no built-in
    animal or vehicle behavior.
    """

    pipeline_id: str
    parent_classes: frozenset[str]
    subclasses: tuple[str, ...]
    advisory_subclasses: frozenset[str] = field(default_factory=frozenset)
    minimum_verified_crops: int = MINIMUM_VERIFIED_CROPS

    def __post_init__(self) -> None:
        if not self.pipeline_id or not self.subclasses:
            raise ValueError("a pipeline needs an id and at least one subclass")
        unknown = self.advisory_subclasses - set(self.subclasses)
        if unknown:
            raise ValueError(f"advisory subclasses are not in this pipeline: {sorted(unknown)}")


@dataclass(frozen=True)
class Thresholds:
    """All three gates must pass before a subclass replaces the parent label."""

    minimum_score: float = 0.85
    minimum_margin: float = 0.20
    minimum_prototype_cosine: float = 0.50

    def as_dict(self) -> dict[str, float]:
        return {
            "minimum_score": self.minimum_score,
            "minimum_margin": self.minimum_margin,
            "minimum_prototype_cosine": self.minimum_prototype_cosine,
        }


@dataclass(frozen=True)
class Prediction:
    parent_label: str
    subclass: str
    accepted: bool
    advisory: bool
    effective_label: str
    probabilities: dict[str, float]
    margin: float
    prototype_cosine: float
    model_id: str


ANIMAL_PIPELINE = PipelineSpec(
    pipeline_id="animal",
    parent_classes=frozenset({"dog", "cat", "animal"}),
    subclasses=("dog", "cat", "non_animal"),
    advisory_subclasses=frozenset({"non_animal"}),
)

ANIMAL_LABEL_MAP = {
    "dog": "dog",
    "cat": "cat",
    "person": "non_animal",
    "car": "non_animal",
    "robot_lawnmower": "non_animal",
}
