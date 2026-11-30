"""Zero-shot person attributes from existing Smart Search embeddings.

PROTOTYPE — not wired into routes or ``SemanticIndex.search`` yet.

Smart Search already stores one normalized image embedding per object crop and
keeps the whole model generation in an in-memory vector cache. A structured
attribute filter ("person, backpack, female") therefore needs no new model and
no backfill: each attribute is a small set of text prototypes, and scoring is
one extra matrix multiply against vectors that are already resident.

    crop vectors (N x D)  @  prototypes.T (D x C)  ->  logits (N x C)
                                                   ->  softmax per group
                                                   ->  probability per attribute

Design choices
--------------
* **Contrastive groups, not absolute similarity.** Raw cosine scores from
  CLIP-style models are not calibrated across prompts; "a person wearing a
  hat" may score 0.27 for everyone. Each attribute is a group of competing
  classes (``backpack`` vs ``no_bag``; ``male`` vs ``female``) and the
  probability comes from a softmax *within* the group, so only the relative
  evidence matters.
* **Prompt ensembles.** Each class averages several templates x phrasings and
  renormalizes, the standard CLIP zero-shot recipe, which reduces sensitivity
  to any one wording.
* **Abstain instead of guessing.** A crop whose winning class falls below the
  attribute's threshold is ``uncertain`` and is excluded by a filter; small,
  rear-facing or occluded people should drop out rather than be mislabelled.
* **Per-generation calibration.** Temperature and thresholds depend on the
  model generation (MobileCLIP2, SigLIP 2). Defaults are deliberately
  conservative placeholders until ``calibrate_threshold`` is run against a
  small hand-labelled set from real cameras. EmbeddingGemma (Ollama) is not a
  contrastive image/text model in the same sense and should stay disabled
  until it is measured separately.
* **Person crops only.** Scores are meaningful only for ``object_crop`` /
  retained-observation rows whose effective label is ``person``; whole-frame
  snapshots must never receive attribute tags.

Integration sketch (in ``SemanticIndex.search``)
-----------------------------------------------
The search path already computes ``cache.vectors @ query.T`` for the prompt
components of a query plan. Appending ``bank.prototypes`` as extra query rows
yields every attribute logit in that same multiply; ``probabilities_from_logits``
then turns those columns into probabilities and ``attribute_mask`` restricts the
candidate pool before the existing SQL validation batches run. Because the
filter is computed from the live cache, it automatically follows label
corrections, evidence revisions and generation changes without a migration.
If counts or SQL-side filtering are needed later, the same scores can be
materialized per row and generation as a follow-up.

Sensitive attributes
--------------------
Perceived gender is an appearance-based estimate that is unreliable at
surveillance resolutions and known to be biased. Treat it as a ranking hint,
label it as *perceived* in any UI, and keep it opt-in.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

import numpy as np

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


@dataclass(frozen=True)
class AttributeGroup:
    """Mutually exclusive classes scored with one softmax.

    ``reported`` names the classes exposed as filters; the remaining classes
    exist only to absorb probability mass (for example ``no_bag``).
    """

    key: str
    classes: tuple[AttributeClass, ...]
    reported: tuple[str, ...]
    sensitive: bool = False
    templates: tuple[str, ...] = PERSON_TEMPLATES
    default_threshold: float = 0.70


DEFAULT_PERSON_ATTRIBUTES: tuple[AttributeGroup, ...] = (
    AttributeGroup(
        key="perceived_gender",
        classes=(
            AttributeClass("male", ("a man", "a male person", "a guy")),
            AttributeClass("female", ("a woman", "a female person", "a lady")),
        ),
        reported=("male", "female"),
        sensitive=True,
        default_threshold=0.80,
    ),
    AttributeGroup(
        key="bag",
        classes=(
            AttributeClass("backpack", ("a person wearing a backpack", "a person with a backpack on their back")),
            AttributeClass("handbag", ("a person carrying a handbag", "a person with a purse", "a person carrying a shoulder bag")),
            AttributeClass("no_bag", ("a person with empty hands and no bag", "a person not carrying anything")),
        ),
        reported=("backpack", "handbag"),
    ),
    AttributeGroup(
        key="glasses",
        classes=(
            AttributeClass("glasses", ("a person wearing glasses", "a person wearing sunglasses")),
            AttributeClass("no_glasses", ("a person without glasses",)),
        ),
        reported=("glasses",),
    ),
    AttributeGroup(
        key="headwear",
        classes=(
            AttributeClass("hat", ("a person wearing a hat", "a person wearing a baseball cap", "a person wearing a beanie")),
            AttributeClass("helmet", ("a person wearing a helmet", "a person wearing a bicycle helmet", "a person wearing a hard hat")),
            AttributeClass("hood", ("a person wearing a hood up",)),
            AttributeClass("bare_head", ("a person with nothing on their head", "a person with visible hair")),
        ),
        reported=("hat", "helmet", "hood"),
    ),
    AttributeGroup(
        key="face_covering",
        classes=(
            AttributeClass("mask", ("a person wearing a face mask", "a person with their face covered")),
            AttributeClass("no_mask", ("a person with an uncovered face",)),
        ),
        reported=("mask",),
    ),
    AttributeGroup(
        key="upper_clothing",
        classes=(
            AttributeClass("short_sleeves", ("a person wearing a t-shirt", "a person wearing short sleeves")),
            AttributeClass("long_sleeves", ("a person wearing long sleeves", "a person wearing a sweater")),
            AttributeClass("jacket", ("a person wearing a jacket", "a person wearing a coat", "a person wearing a hoodie")),
            AttributeClass("vest", ("a person wearing a high visibility vest", "a person wearing a safety vest")),
        ),
        reported=("short_sleeves", "long_sleeves", "jacket", "vest"),
        default_threshold=0.60,
    ),
    AttributeGroup(
        key="lower_clothing",
        classes=(
            AttributeClass("trousers", ("a person wearing long pants", "a person wearing jeans")),
            AttributeClass("shorts", ("a person wearing shorts",)),
            AttributeClass("skirt_dress", ("a person wearing a skirt", "a person wearing a dress")),
        ),
        reported=("trousers", "shorts", "skirt_dress"),
        default_threshold=0.60,
    ),
)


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
        group = self.group_for(attribute)
        return group.default_threshold

    def group_for(self, attribute: str) -> AttributeGroup:
        for group in self.groups:
            if attribute in group.reported:
                return group
        raise KeyError(f"unknown attribute: {attribute}")

    @property
    def reported(self) -> tuple[str, ...]:
        return tuple(name for group in self.groups for name in group.reported)


def _normalize_rows(value: np.ndarray) -> np.ndarray:
    matrix = np.asarray(value, dtype=np.float32)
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
    if temperature <= 0:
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


def probabilities_from_logits(bank: AttributeBank, similarities: np.ndarray) -> dict[str, np.ndarray]:
    """Convert cosine similarities (N x C, ``bank.columns`` order) to probabilities.

    Returns one probability vector of length N per *reported* attribute.
    """
    matrix = np.asarray(similarities, dtype=np.float32)
    if matrix.ndim != 2 or matrix.shape[1] != len(bank.columns):
        raise ValueError("attribute similarities do not match the bank")
    result: dict[str, np.ndarray] = {}
    for group in bank.groups:
        columns = bank.group_slices[group.key]
        logits = matrix[:, columns] * bank.temperature
        logits -= logits.max(axis=1, keepdims=True)
        weights = np.exp(logits)
        probabilities = weights / weights.sum(axis=1, keepdims=True)
        keys = [key for _group, key in bank.columns[columns]]
        for name in group.reported:
            result[name] = probabilities[:, keys.index(name)]
    return result


def score_attributes(bank: AttributeBank, vectors: np.ndarray) -> dict[str, np.ndarray]:
    """Score normalized image embeddings (N x D) against every attribute."""
    image = np.asarray(vectors, dtype=np.float32)
    if image.ndim != 2 or image.shape[1] != bank.prototypes.shape[1]:
        raise ValueError("image embeddings do not match the attribute bank")
    return probabilities_from_logits(bank, image @ bank.prototypes.T)


def attribute_mask(
    bank: AttributeBank,
    probabilities: Mapping[str, np.ndarray],
    required: Mapping[str, float | None],
) -> np.ndarray:
    """Rows satisfying every requested attribute.

    ``required`` maps attribute -> minimum probability, or ``None`` for the
    calibrated threshold. Attributes from the same group are OR-ed (``hat`` or
    ``helmet``), different groups are AND-ed, matching checkbox semantics.
    """
    if not required:
        raise ValueError("at least one attribute is required")
    by_group: dict[str, list[np.ndarray]] = {}
    for name, minimum in required.items():
        group = bank.group_for(name)
        floor = bank.threshold(name) if minimum is None else float(minimum)
        by_group.setdefault(group.key, []).append(probabilities[name] >= floor)
    masks = [np.logical_or.reduce(parts) for parts in by_group.values()]
    return np.logical_and.reduce(masks)


def attribute_tags(
    bank: AttributeBank,
    probabilities: Mapping[str, np.ndarray],
    row: int,
    *,
    include_sensitive: bool = False,
) -> dict[str, float]:
    """Confident tags for one row, suitable for an evidence/inspector payload."""
    tags: dict[str, float] = {}
    for group in bank.groups:
        if group.sensitive and not include_sensitive:
            continue
        for name in group.reported:
            value = float(probabilities[name][row])
            if value >= bank.threshold(name):
                tags[name] = round(value, 3)
    return tags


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
