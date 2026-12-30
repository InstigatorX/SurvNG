"""Zero-shot person attributes from existing Smart Search embeddings.

Smart Search stores one normalized image embedding per object crop and keeps
the whole model generation in an in-memory vector cache. A structured
attribute filter ("person, hat, shorts") therefore needs no new model and no
backfill: each attribute is a small set of text prototypes, and scoring is one
extra matrix multiply against vectors that are already resident.

    crop vectors (N x D)  @  prototypes.T (D x C)  ->  similarities (N x C)
                                                   ->  softmax per group
                                                   ->  class probabilities

Rules
-----
* **Contrastive groups.** Raw cosine scores are not calibrated across
  prompts, so each attribute is a group of competing classes (``backpack`` /
  ``handbag`` / ``no_bag``) and probabilities come from a softmax *within*
  the group.
* **Prompt ensembles.** Each class averages several templates x phrasings.
* **Winner and threshold.** A crop has an attribute only when that class wins
  its group *and* its probability clears the calibrated threshold
  (``ATTRIBUTE_RULE``). Classes in one group therefore never contradict each
  other, and an uncertain crop gets no tag rather than two.
* **Calibrated per generation.** Thresholds and temperature come from
  ``scripts/calibrate-semantic-attributes.py report`` for one model
  generation. Each threshold records its group's prompt fingerprint
  (``group_fingerprint``), so editing a group's prompts retires only that
  group's thresholds. An attribute without a matching calibrated threshold is
  never offered.
* **Person crops only.** Scores are meaningful only for ``object_crop`` rows
  whose effective label is ``person``; whole-frame snapshots never receive
  attribute tags.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

ATTRIBUTE_RULE = "group_winner_and_threshold"
CALIBRATION_SCHEMA_VERSION = 1

PERSON_TEMPLATES = (
    "a security camera photo of {}.",
    "a cctv image of {}.",
    "a low resolution photo of {}.",
    "a photo of {}.",
)


@dataclass(frozen=True)
class AttributeClass:
    """One competing outcome inside an attribute group."""

    key: str
    phrases: tuple[str, ...]
    label: str = ""


@dataclass(frozen=True)
class AttributeGroup:
    """Mutually exclusive classes scored with one softmax.

    ``reported`` names the classes exposed as filters; the remaining classes
    exist only to absorb probability mass (for example ``no_bag``).
    """

    key: str
    classes: tuple[AttributeClass, ...]
    reported: tuple[str, ...]
    label: str = ""
    templates: tuple[str, ...] = PERSON_TEMPLATES
    default_threshold: float = 0.70


DEFAULT_PERSON_ATTRIBUTES: tuple[AttributeGroup, ...] = (
    AttributeGroup(
        key="gender",
        label="Gender",
        classes=(
            AttributeClass("male", ("a man", "a male person", "a guy"), "Male"),
            AttributeClass("female", ("a woman", "a female person", "a lady"), "Female"),
        ),
        reported=("male", "female"),
        default_threshold=0.80,
    ),
    AttributeGroup(
        key="bag",
        label="Bag",
        classes=(
            AttributeClass("backpack", ("a person wearing a backpack", "a person with a backpack on their back"), "Backpack"),
            AttributeClass("handbag", ("a person carrying a handbag", "a person with a purse", "a person carrying a shoulder bag"), "Handbag"),
            AttributeClass("no_bag", ("a person with empty hands and no bag", "a person not carrying anything"), "No bag"),
        ),
        reported=("backpack", "handbag"),
    ),
    AttributeGroup(
        key="glasses",
        label="Glasses",
        classes=(
            AttributeClass("glasses", ("a person wearing glasses", "a person wearing sunglasses"), "Glasses"),
            AttributeClass("no_glasses", ("a person without glasses",), "No glasses"),
        ),
        reported=("glasses",),
    ),
    AttributeGroup(
        key="headwear",
        label="Headwear",
        classes=(
            AttributeClass("hat", ("a person wearing a hat", "a person wearing a baseball cap", "a person wearing a beanie"), "Hat"),
            AttributeClass("helmet", ("a person wearing a helmet", "a person wearing a bicycle helmet", "a person wearing a hard hat"), "Helmet"),
            AttributeClass("hood", ("a person wearing a hood up",), "Hood"),
            AttributeClass("bare_head", ("a person with nothing on their head", "a person with visible hair"), "Bare head"),
        ),
        reported=("hat", "helmet", "hood"),
    ),
    AttributeGroup(
        key="face_covering",
        label="Face covering",
        classes=(
            AttributeClass("mask", ("a person wearing a face mask", "a person with their face covered"), "Mask"),
            AttributeClass("no_mask", ("a person with an uncovered face",), "No mask"),
        ),
        reported=("mask",),
    ),
    AttributeGroup(
        key="upper_clothing",
        label="Upper clothing",
        classes=(
            AttributeClass("short_sleeves", ("a person wearing a t-shirt", "a person wearing short sleeves"), "Short sleeves"),
            AttributeClass("long_sleeves", ("a person wearing long sleeves", "a person wearing a sweater"), "Long sleeves"),
            AttributeClass("jacket", ("a person wearing a jacket", "a person wearing a coat", "a person wearing a hoodie"), "Jacket"),
            AttributeClass("vest", ("a person wearing a high visibility vest", "a person wearing a safety vest"), "Safety vest"),
        ),
        reported=("short_sleeves", "long_sleeves", "jacket", "vest"),
        default_threshold=0.60,
    ),
    AttributeGroup(
        key="lower_clothing",
        label="Lower clothing",
        classes=(
            AttributeClass("trousers", ("a person wearing long pants", "a person wearing jeans"), "Trousers"),
            AttributeClass("shorts", ("a person wearing shorts",), "Shorts"),
            AttributeClass("skirt_dress", ("a person wearing a skirt", "a person wearing a dress"), "Skirt or dress"),
        ),
        reported=("trousers", "shorts", "skirt_dress"),
        default_threshold=0.60,
    ),
)


def group_fingerprint(group: AttributeGroup, temperature: float) -> str:
    """Identify the prompts and temperature a group's thresholds belong to.

    The group key and display labels are excluded, so renaming a group keeps
    its calibration; any change to classes, phrases, templates or temperature
    retires it.
    """
    payload = {
        "temperature": round(float(temperature), 6),
        "classes": [[item.key, list(item.phrases)] for item in group.classes],
        "templates": list(group.templates),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:24]


def attribute_fingerprints(groups: Sequence[AttributeGroup], temperature: float) -> dict[str, str]:
    """Group fingerprint for every reported attribute."""
    return {
        name: group_fingerprint(group, temperature)
        for group in groups
        for name in group.reported
    }


@dataclass(frozen=True)
class AttributeBank:
    """Text prototypes for one model generation.

    ``prototypes`` has one normalized row per class, in ``columns`` order.
    ``group_slices`` maps each group key to its contiguous column range.
    """

    generation: str
    groups: tuple[AttributeGroup, ...]
    columns: tuple[tuple[str, str], ...]
    prototypes: np.ndarray
    group_slices: Mapping[str, slice]
    temperature: float
    thresholds: Mapping[str, float] = field(default_factory=dict)

    def threshold(self, attribute: str) -> float:
        if attribute in self.thresholds:
            return float(self.thresholds[attribute])
        return self.group_for(attribute).default_threshold

    def group_for(self, attribute: str) -> AttributeGroup:
        for group in self.groups:
            if attribute in group.reported:
                return group
        raise KeyError(f"unknown attribute: {attribute}")

    @property
    def reported(self) -> tuple[str, ...]:
        return tuple(name for group in self.groups for name in group.reported)

    @property
    def available(self) -> tuple[str, ...]:
        """Reported attributes that have a calibrated threshold."""
        return tuple(name for name in self.reported if name in self.thresholds)

    def restricted(self, attributes: Sequence[str]) -> "AttributeBank":
        """A bank holding only the groups of ``attributes``.

        Groups are scored independently, so a filter needs only its own
        groups' prototypes; this keeps the full-generation multiply small.
        """
        wanted = {self.group_for(name).key for name in attributes}
        groups = tuple(group for group in self.groups if group.key in wanted)
        rows: list[int] = []
        columns: list[tuple[str, str]] = []
        group_slices: dict[str, slice] = {}
        for group in groups:
            source = self.group_slices[group.key]
            group_slices[group.key] = slice(len(columns), len(columns) + (source.stop - source.start))
            rows.extend(range(source.start, source.stop))
            columns.extend(self.columns[source])
        return AttributeBank(
            generation=self.generation,
            groups=groups,
            columns=tuple(columns),
            prototypes=self.prototypes[rows],
            group_slices=group_slices,
            temperature=self.temperature,
            thresholds={
                name: value for name, value in self.thresholds.items()
                if any(name in group.reported for group in groups)
            },
        )


def _normalize_rows(value: np.ndarray) -> np.ndarray:
    matrix = np.asarray(value, dtype=np.float32)
    if matrix.ndim != 2:
        raise ValueError("attribute embeddings must be a matrix")
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    if not np.all(np.isfinite(norms)) or np.any(norms == 0):
        raise ValueError("attribute embeddings must be finite and non-zero")
    return matrix / norms


def build_attribute_bank(
    encode_text: Callable[[Sequence[str]], np.ndarray],
    generation: str,
    *,
    groups: Sequence[AttributeGroup] = DEFAULT_PERSON_ATTRIBUTES,
    temperature: float = 50.0,
    thresholds: Mapping[str, float] | None = None,
) -> AttributeBank:
    """Encode every prompt once and average each class into a prototype.

    ``encode_text`` is the active encoder's text tower. One batched call is
    made, so this is cheap enough to rebuild whenever the generation changes.
    """
    if not math.isfinite(temperature) or temperature <= 0:
        raise ValueError("attribute temperature must be positive")
    groups = tuple(groups)
    texts: list[str] = []
    spans: list[tuple[int, int]] = []
    columns: list[tuple[str, str]] = []
    group_slices: dict[str, slice] = {}
    for group in groups:
        unknown = set(group.reported) - {item.key for item in group.classes}
        if unknown or len(group.classes) < 2:
            raise ValueError(f"invalid attribute group: {group.key}")
        first = len(columns)
        for item in group.classes:
            start = len(texts)
            texts.extend(template.format(phrase) for phrase in item.phrases for template in group.templates)
            spans.append((start, len(texts)))
            columns.append((group.key, item.key))
        group_slices[group.key] = slice(first, len(columns))
    embedded = _normalize_rows(encode_text(texts))
    if embedded.shape[0] != len(texts):
        raise ValueError("encoder returned the wrong number of text embeddings")
    prototypes = _normalize_rows(np.stack([embedded[start:end].mean(axis=0) for start, end in spans]))
    return AttributeBank(
        generation=generation,
        groups=groups,
        columns=tuple(columns),
        prototypes=prototypes,
        group_slices=group_slices,
        temperature=float(temperature),
        thresholds=dict(thresholds or {}),
    )


def class_probabilities(bank: AttributeBank, similarities: np.ndarray) -> np.ndarray:
    """Softmax each group's columns of cosine similarities (N x C)."""
    matrix = np.asarray(similarities, dtype=np.float32)
    if matrix.ndim != 2 or matrix.shape[1] != len(bank.columns):
        raise ValueError("attribute similarities do not match the bank")
    result = np.empty_like(matrix)
    for group in bank.groups:
        columns = bank.group_slices[group.key]
        logits = matrix[:, columns] * bank.temperature
        logits -= logits.max(axis=1, keepdims=True)
        weights = np.exp(logits)
        result[:, columns] = weights / weights.sum(axis=1, keepdims=True)
    return result


def gated_probabilities(bank: AttributeBank, probabilities: np.ndarray) -> dict[str, np.ndarray]:
    """Probability per reported attribute, or 0 where its class does not win.

    Ties keep the first class in group order, so exactly one class wins.
    """
    matrix = np.asarray(probabilities, dtype=np.float32)
    if matrix.ndim != 2 or matrix.shape[1] != len(bank.columns):
        raise ValueError("attribute probabilities do not match the bank")
    result: dict[str, np.ndarray] = {}
    for group in bank.groups:
        columns = bank.group_slices[group.key]
        block = matrix[:, columns]
        winner = block.argmax(axis=1)
        keys = [key for _group, key in bank.columns[columns]]
        for name in group.reported:
            position = keys.index(name)
            result[name] = np.where(winner == position, block[:, position], 0.0).astype(np.float32)
    return result


def score_attributes(bank: AttributeBank, vectors: np.ndarray) -> dict[str, np.ndarray]:
    """Gated attribute scores for normalized image embeddings (N x D)."""
    return gated_probabilities(bank, class_probabilities(bank, similarities_for(bank, vectors)))


def similarities_for(bank: AttributeBank, vectors: np.ndarray) -> np.ndarray:
    image = np.asarray(vectors, dtype=np.float32)
    if image.ndim != 2 or image.shape[1] != bank.prototypes.shape[1]:
        raise ValueError("image embeddings do not match the attribute bank")
    return image @ bank.prototypes.T


def attribute_mask(
    bank: AttributeBank,
    scores: Mapping[str, np.ndarray],
    required: Sequence[str],
) -> np.ndarray:
    """Rows satisfying every requested attribute at its calibrated threshold.

    ``scores`` are gated scores. Attributes from one group are OR-ed (``hat``
    or ``helmet``); different groups are AND-ed, matching checkbox semantics.
    """
    if not required:
        raise ValueError("at least one attribute is required")
    by_group: dict[str, list[np.ndarray]] = {}
    for name in required:
        group = bank.group_for(name)
        if name not in bank.thresholds:
            raise KeyError(f"attribute is not calibrated: {name}")
        by_group.setdefault(group.key, []).append(scores[name] >= bank.threshold(name))
    masks = [np.logical_or.reduce(parts) for parts in by_group.values()]
    return np.logical_and.reduce(masks)


def attribute_tags(bank: AttributeBank, scores: Mapping[str, np.ndarray], row: int) -> dict[str, float]:
    """Calibrated attributes present on one row, with their probabilities."""
    tags: dict[str, float] = {}
    for name in bank.available:
        value = float(scores[name][row])
        if value >= bank.threshold(name):
            tags[name] = round(value, 3)
    return tags


def attribute_catalog(
    groups: Sequence[AttributeGroup], thresholds: Mapping[str, float],
) -> list[dict[str, Any]]:
    """Display metadata for the calibrated attributes, grouped."""
    catalog: list[dict[str, Any]] = []
    for group in groups:
        labels = {item.key: item.label or item.key.replace("_", " ") for item in group.classes}
        items = [
            {"key": name, "label": labels[name]}
            for name in group.reported
            if name in thresholds
        ]
        if items:
            catalog.append({"key": group.key, "label": group.label or group.key, "attributes": items})
    return catalog


class AttributeCalibrationError(ValueError):
    """A calibration file is missing, malformed, or for another model."""


@dataclass(frozen=True)
class AttributeCalibration:
    generation: str
    temperature: float
    thresholds: Mapping[str, float]
    fingerprints: Mapping[str, str]
    # Person boxes shorter than this (pixels, snapshot coordinates) were not
    # calibrated, so search neither filters nor tags them.
    min_crop_height: int = 0

    def current_thresholds(self, groups: Sequence[AttributeGroup]) -> tuple[dict[str, float], list[str]]:
        """Thresholds whose prompts still match ``groups``, and stale names."""
        expected = attribute_fingerprints(groups, self.temperature)
        current: dict[str, float] = {}
        stale: list[str] = []
        for name, value in self.thresholds.items():
            if name in expected and self.fingerprints.get(name) == expected[name]:
                current[name] = value
            else:
                stale.append(name)
        return current, sorted(stale)


def parse_attribute_calibration(payload: object) -> AttributeCalibration:
    """Validate a ``report --output`` document."""
    if not isinstance(payload, Mapping):
        raise AttributeCalibrationError("calibration must be a JSON object")
    if payload.get("rule") != ATTRIBUTE_RULE:
        raise AttributeCalibrationError(
            "calibration predates the group-winner rule; re-run the calibration report"
        )
    generation = payload.get("generation")
    raw_fingerprints = payload.get("attribute_fingerprints")
    if not isinstance(generation, str) or not generation:
        raise AttributeCalibrationError("calibration has no model generation")
    if not isinstance(raw_fingerprints, Mapping):
        raise AttributeCalibrationError("calibration has no prompt fingerprints")
    raw_temperature = payload.get("temperature")
    try:
        temperature = float(raw_temperature) if isinstance(raw_temperature, (int, float, str)) else math.nan
    except ValueError as exc:
        raise AttributeCalibrationError("calibration temperature is invalid") from exc
    if not math.isfinite(temperature) or temperature <= 0:
        raise AttributeCalibrationError("calibration temperature is invalid")
    raw_thresholds = payload.get("thresholds")
    if not isinstance(raw_thresholds, Mapping):
        raise AttributeCalibrationError("calibration thresholds are missing")
    thresholds: dict[str, float] = {}
    for name, value in raw_thresholds.items():
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise AttributeCalibrationError(f"threshold for {name} is invalid") from exc
        # Losing classes score exactly 0, so a 0 threshold would match every
        # crop and break the group-winner rule; a winner is always >= 1/k.
        if not math.isfinite(number) or not 0.0 < number <= 1.0:
            raise AttributeCalibrationError(f"threshold for {name} is invalid")
        thresholds[str(name)] = number
    fingerprints = {str(name): str(value) for name, value in raw_fingerprints.items()}
    raw_height = payload.get("min_crop_height", 0)
    if isinstance(raw_height, bool) or not isinstance(raw_height, int) or raw_height < 0:
        raise AttributeCalibrationError("calibration minimum crop height is invalid")
    return AttributeCalibration(generation, temperature, thresholds, fingerprints, raw_height)


def load_attribute_calibration(path: Path) -> AttributeCalibration:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise AttributeCalibrationError("calibration file not found") from exc
    except OSError as exc:
        raise AttributeCalibrationError("calibration file is unreadable") from exc
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AttributeCalibrationError("calibration file is not valid JSON") from exc
    return parse_attribute_calibration(payload)


def calibrate_threshold(
    probabilities: np.ndarray,
    labels: np.ndarray,
    *,
    target_precision: float = 0.9,
    minimum_support: int = 20,
    weights: np.ndarray | None = None,
) -> float | None:
    """Lowest threshold whose precision on labelled crops meets the target.

    ``weights`` are optional inverse inclusion probabilities, so a stratified
    labelling sample still estimates precision for the whole population.
    ``minimum_support`` counts actual labelled positives, not weighted ones.

    Returns ``None`` when there are too few positives or the target is never
    reached; the attribute should then stay hidden for this generation rather
    than ship with an uncalibrated threshold.
    """
    scores = np.asarray(probabilities, dtype=np.float64)
    truth = np.asarray(labels, dtype=bool)
    weight = np.ones_like(scores) if weights is None else np.asarray(weights, dtype=np.float64)
    if scores.shape != truth.shape or weight.shape != scores.shape or int(truth.sum()) < minimum_support:
        return None
    order = np.argsort(scores, kind="stable")[::-1]
    ordered_scores = scores[order]
    # Evaluate only at distinct score boundaries: ">= threshold" selects every
    # tied row, so precision must include the whole tie group.
    boundaries = np.flatnonzero(np.r_[ordered_scores[1:] != ordered_scores[:-1], True])
    hits = np.cumsum(weight[order] * truth[order])[boundaries]
    selected = np.cumsum(weight[order])[boundaries]
    precision = hits / selected
    passing = np.flatnonzero(precision >= target_precision)
    if passing.size == 0:
        return None
    return float(ordered_scores[boundaries[passing[-1]]])
