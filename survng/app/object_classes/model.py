"""Scoring for user-trained object classifiers over stored Smart Search crop vectors.

A crop is scored two ways and assigned a class only when they allow it:

* **Text.** Each prompted class is the mean of its prompt vectors (prompts are
  encoded exactly as written); every "other" prompt stays its own vector. The
  margin is the best class similarity minus the best competitor (another
  prompted class or any "other" prompt). This is the rule measured in the
  phase-1 study (docs/engineering/vehicle-classification-design.md).
* **Probe.** A small softmax over the classes tagged on at least two visits
  plus "other", trained on the user's tags and, in ``auto`` background mode,
  on recent crops the text puts clearly outside every class.

Everything here is pure NumPy, deterministic and independent of the database.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

import numpy as np

# Margins and probabilities of the decision rule. Measured for the built-in
# delivery classes on SigLIP 2; unmeasured for unprompted classes.
TEXT_MARGIN_ALONE = 0.02       # prompted class the probe does not know yet
TEXT_MARGIN_WITH_PROBE = 0.0   # prompted class the probe knows: both must agree
PROBE_AGREE = 0.5
PROBE_ONLY = 0.8               # unprompted class: no second opinion, so stricter
# Auto background: crops whose text margin is below this are taken as "other".
AUTO_BACKGROUND_MARGIN = -0.03
AUTO_BACKGROUND_LIMIT = 500
# A class (and, in tagged mode, "other") enters the probe with tags from this
# many visits; tags closer than VISIT_GAP_SECONDS belong to one visit.
MIN_VISITS = 2
VISIT_GAP_SECONDS = 1200.0
DEFAULT_MIN_SIDE = 64
OTHER = ""  # class key of "Not any of these"
# Bump when ``decide`` or ``hint`` changes, so stored results are rescored.
RULE_VERSION = 3

# The SigLIP 2 generation the built-in delivery thresholds were measured on.
SIGLIP2_GENERATION = ("542add7f7d476199508c3bd3", "c38b795c01361ecaaa411a8d")

DELIVERY_OTHER_PROMPTS: tuple[str, ...] = (
    "a car", "a sedan", "an SUV", "a pickup truck", "a white pickup truck", "a white van",
    "a cargo van", "a box truck", "a dump truck", "a vehicle at night", "headlights at night",
    "a blurry photo",
)
DELIVERY_CLASSES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("fedex", "FedEx", ("a FedEx delivery truck", "a white FedEx van with purple and orange logo", "a FedEx truck")),
    ("ups", "UPS", ("a UPS delivery truck", "a brown UPS package car", "a brown delivery truck")),
    ("usps", "USPS", ("a USPS mail truck", "a white postal service mail truck",
                      "a United States Postal Service delivery vehicle")),
    ("amazon", "Amazon", ("an Amazon delivery van", "a blue Amazon Prime delivery van",
                          "an Amazon Rivian electric delivery van")),
)
DELIVERY_CLASSIFIER = {
    "key": "delivery_vehicle", "name": "Delivery vehicle", "labels": ["car"], "noun": "vehicle",
    "background": "auto", "other_prompts": list(DELIVERY_OTHER_PROMPTS), "min_side": DEFAULT_MIN_SIDE,
}


def measured_fingerprint(
    generation: tuple[str, str], class_key: str, prompts: Sequence[str], other_prompts: Sequence[str],
) -> str:
    """Identity of a measured class: any edit to what was measured changes it."""
    payload = {
        "generation": list(generation), "class": class_key, "prompts": list(prompts),
        "other_prompts": list(other_prompts),
        "thresholds": [TEXT_MARGIN_ALONE, TEXT_MARGIN_WITH_PROBE, PROBE_AGREE],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def builtin_measured_fingerprints() -> dict[str, str]:
    return {
        key: measured_fingerprint(SIGLIP2_GENERATION, key, prompts, DELIVERY_OTHER_PROMPTS)
        for key, _label, prompts in DELIVERY_CLASSES
    }


@dataclass(frozen=True)
class ClassSpec:
    key: str
    label: str
    prompts: tuple[str, ...] = ()
    measured_fingerprint: str = ""


@dataclass(frozen=True)
class ClassifierSpec:
    id: int
    key: str
    name: str
    labels: tuple[str, ...]
    noun: str
    background: str  # 'auto' | 'tagged'
    other_prompts: tuple[str, ...]
    classes: tuple[ClassSpec, ...]
    min_side: int = DEFAULT_MIN_SIDE
    revision: int = 0
    enabled: bool = True

    def applies_to(self, label: str) -> bool:
        return str(label or "").strip().lower() in {item.lower() for item in self.labels}

    def is_measured(self, item: ClassSpec, generation: tuple[str, str]) -> bool:
        return bool(item.measured_fingerprint) and item.measured_fingerprint == measured_fingerprint(
            tuple(generation), item.key, item.prompts, self.other_prompts,
        )


def _normalize_rows(matrix: np.ndarray) -> np.ndarray:
    matrix = np.asarray(matrix, dtype=np.float32)
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return matrix / norms


@dataclass(frozen=True)
class TextBank:
    """Prompt vectors of one classifier under one generation."""

    class_keys: tuple[str, ...]
    class_vectors: np.ndarray  # (C, D), one mean vector per prompted class
    other_vectors: np.ndarray  # (O, D)

    @property
    def usable(self) -> bool:
        # A margin needs a competitor: another class or an "other" prompt.
        return bool(self.class_keys) and (len(self.class_keys) > 1 or len(self.other_vectors) > 0)

    def margins(self, vectors: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """(index of the best prompted class, margin) per row."""
        vectors = np.asarray(vectors, dtype=np.float32)
        if not self.usable:
            return np.full(len(vectors), -1), np.full(len(vectors), -np.inf, dtype=np.float32)
        scores = vectors @ self.class_vectors.T
        best = scores.argmax(1)
        top = scores.max(1)
        competitor = np.full(len(vectors), -np.inf, dtype=np.float32)
        if scores.shape[1] > 1:
            competitor = np.sort(scores, 1)[:, -2]
        if len(self.other_vectors):
            competitor = np.maximum(competitor, (vectors @ self.other_vectors.T).max(1))
        return best, (top - competitor).astype(np.float32)


def build_text_bank(spec: ClassifierSpec, encode_text: Callable[[Sequence[str]], np.ndarray]) -> TextBank:
    prompted = [item for item in spec.classes if item.prompts]
    texts = [prompt for item in prompted for prompt in item.prompts] + list(spec.other_prompts)
    if not texts:
        return TextBank((), np.empty((0, 0), np.float32), np.empty((0, 0), np.float32))
    encoded = _normalize_rows(encode_text(texts))
    if encoded.shape[0] != len(texts):
        raise ValueError("encoder returned the wrong number of text embeddings")
    vectors, start = [], 0
    for item in prompted:
        vectors.append(encoded[start:start + len(item.prompts)].mean(0))
        start += len(item.prompts)
    dimensions = encoded.shape[1]
    class_vectors = _normalize_rows(np.stack(vectors)) if vectors else np.empty((0, dimensions), np.float32)
    return TextBank(tuple(item.key for item in prompted), class_vectors, encoded[start:])


# Probe ---------------------------------------------------------------------


@dataclass(frozen=True)
class Probe:
    classes: tuple[str, ...]  # probe outputs; OTHER is always last
    weights: np.ndarray       # (D, K)
    bias: np.ndarray          # (K,)

    def probabilities(self, vectors: np.ndarray) -> np.ndarray:
        logits = np.asarray(vectors, dtype=np.float32) @ self.weights + self.bias
        logits -= logits.max(1, keepdims=True)
        weights = np.exp(logits)
        return weights / weights.sum(1, keepdims=True)

    def to_blob(self) -> tuple[bytes, str]:
        packed = np.concatenate([self.weights.astype(np.float32).ravel(), self.bias.astype(np.float32)])
        return packed.tobytes(), json.dumps({"classes": list(self.classes), "dimensions": int(self.weights.shape[0])})

    @classmethod
    def from_blob(cls, blob: bytes, classes_json: str) -> "Probe":
        meta = json.loads(classes_json)
        classes = tuple(meta["classes"])
        packed = np.frombuffer(blob, dtype=np.float32)
        dimensions = int(meta["dimensions"])
        count = len(classes)
        return cls(classes, packed[:dimensions * count].reshape(dimensions, count).copy(),
                   packed[dimensions * count:].copy())


def visit_count(epochs: Sequence[float], gap: float = VISIT_GAP_SECONDS) -> int:
    """Number of visits: tags closer than ``gap`` seconds (any camera) are one visit."""
    ordered = sorted(float(value) for value in epochs)
    if not ordered:
        return 0
    return 1 + sum(1 for a, b in zip(ordered, ordered[1:]) if b - a > gap)


@dataclass(frozen=True)
class Sample:
    class_key: str
    vector: np.ndarray
    captured_epoch: float


def probe_classes(spec: ClassifierSpec, samples: Sequence[Sample]) -> tuple[str, ...]:
    """Classes with tags from at least MIN_VISITS visits, plus OTHER when it may train."""
    active = {item.key for item in spec.classes}
    epochs: dict[str, list[float]] = {}
    for sample in samples:
        if sample.class_key == OTHER or sample.class_key in active:
            epochs.setdefault(sample.class_key, []).append(sample.captured_epoch)
    keys = tuple(item.key for item in spec.classes
                 if visit_count(epochs.get(item.key, ())) >= MIN_VISITS)
    if not keys:
        return ()
    if spec.background == "tagged" and visit_count(epochs.get(OTHER, ())) < MIN_VISITS:
        # Without "Not any of these" the softmax has no "none": every unknown
        # object would get the nearest name.
        return ()
    return keys + (OTHER,)


def train_probe(
    classes: Sequence[str], samples: Sequence[Sample], background: np.ndarray | None = None,
    *, l2: float = 1e-3, epochs: int = 400, learning_rate: float = 2.0,
) -> Probe | None:
    """Class-balanced softmax regression (the phase-1 probe), deterministic."""
    classes = tuple(classes)
    if len(classes) < 2 or classes[-1] != OTHER:
        return None
    index = {key: position for position, key in enumerate(classes)}
    rows = [(sample.vector, index[sample.class_key]) for sample in samples if sample.class_key in index]
    vectors = [np.asarray(vector, dtype=np.float32) for vector, _ in rows]
    targets = [target for _, target in rows]
    if background is not None and len(background):
        vectors.extend(np.asarray(background, dtype=np.float32))
        targets.extend([index[OTHER]] * len(background))
    if not vectors:
        return None
    x = _normalize_rows(np.stack(vectors))
    y = np.asarray(targets)
    count = len(classes)
    if any((y == k).sum() == 0 for k in range(count)):
        return None
    n, dimensions = x.shape
    weights = np.zeros((dimensions, count), dtype=np.float64)
    bias = np.zeros(count, dtype=np.float64)
    class_weight = np.array([n / (count * (y == k).sum()) for k in range(count)])
    one_hot = np.eye(count)[y]
    sample_weight = class_weight[y][:, None]
    for _ in range(epochs):
        logits = x @ weights + bias
        logits -= logits.max(1, keepdims=True)
        probabilities = np.exp(logits)
        probabilities /= probabilities.sum(1, keepdims=True)
        gradient = (probabilities - one_hot) * sample_weight / n
        weights -= learning_rate * (x.T @ gradient + l2 * weights)
        bias -= learning_rate * gradient.sum(0)
    return Probe(classes, weights.astype(np.float32), bias.astype(np.float32))


# Decision ------------------------------------------------------------------


@dataclass
class Scored:
    class_key: str            # OTHER when no class is assigned
    text_class: str = ""
    text_margin: float = float("-inf")
    probe_class: str = ""
    probe_score: float = 0.0
    candidates: list[str] = field(default_factory=list)


def decide(
    spec: ClassifierSpec, vectors: np.ndarray, text: TextBank | None, probe: Probe | None,
    *, generation: tuple[str, str],
) -> list[Scored]:
    """Class per crop vector under the rule in the design note; OTHER means none.

    Text alone assigns only a measured class (built-in prompts under the
    generation they were measured on). Every other class must be in the probe,
    which needs tags from MIN_VISITS visits.

    A probe never vetoes a class it was not trained on: its pick among the
    classes it knows says nothing against that class (an Amazon van is
    nearest UPS to a FedEx/UPS probe). A confident unprompted pick that
    disagrees with the text still leaves two candidates, hence none. A
    measured class the probe knows keeps its text-alone names unless the
    probe confidently picks something else, "other" included.
    """
    vectors = _normalize_rows(np.atleast_2d(np.asarray(vectors, dtype=np.float32)))
    archived_free = {item.key for item in spec.classes}
    prompted = {item.key for item in spec.classes if item.prompts}
    measured = {item.key for item in spec.classes if spec.is_measured(item, generation)}
    in_probe = set(probe.classes[:-1]) if probe is not None else set()
    text_best, text_margin = (text.margins(vectors) if text is not None and text.usable
                              else (np.full(len(vectors), -1), np.full(len(vectors), -np.inf)))
    probabilities = probe.probabilities(vectors) if probe is not None else None
    results: list[Scored] = []
    for row in range(len(vectors)):
        scored = Scored(OTHER)
        if text is not None and text_best[row] >= 0:
            scored.text_class = text.class_keys[int(text_best[row])]
            scored.text_margin = float(text_margin[row])
        if probabilities is not None:
            k = int(probabilities[row].argmax())
            scored.probe_class = probe.classes[k]
            scored.probe_score = float(probabilities[row, k])
        candidates: set[str] = set()
        probe_pick = scored.probe_class if scored.probe_class in archived_free else OTHER
        if probe_pick and probe_pick not in prompted and scored.probe_score >= PROBE_ONLY:
            candidates.add(probe_pick)
        c = scored.text_class
        if c and c in archived_free:
            if c in in_probe:
                agree = probe_pick == c and scored.probe_score >= PROBE_AGREE and scored.text_margin >= TEXT_MARGIN_WITH_PROBE
                # A probe from a few visits is a weak second opinion: it widens a
                # measured class but removes a text-alone name only when confident.
                text_alone = (c in measured and scored.text_margin >= TEXT_MARGIN_ALONE
                              and not (probe_pick != c and scored.probe_score >= PROBE_ONLY))
                if agree or text_alone:
                    candidates.add(c)
            elif c in measured and scored.text_margin >= TEXT_MARGIN_ALONE:
                candidates.add(c)
        scored.candidates = sorted(candidates)
        if len(candidates) == 1:
            scored.class_key = next(iter(candidates))
        results.append(scored)
    return results


def hint(spec: ClassifierSpec, scored: Scored) -> tuple[str, float]:
    """The class an unnamed crop leans to, for the review queue: (class, closeness).

    Closeness is how near the hint came to naming the crop: the text margin
    over TEXT_MARGIN_ALONE, or for an unprompted class the probe's p over
    PROBE_ONLY, capped at 1. A named or conflicting crop has no hint.
    """
    if scored.class_key or len(scored.candidates) > 1:
        return OTHER, 0.0
    keys = {item.key for item in spec.classes}
    if scored.text_class in keys and scored.text_margin >= TEXT_MARGIN_WITH_PROBE:
        return scored.text_class, min(1.0, scored.text_margin / TEXT_MARGIN_ALONE)
    prompted = {item.key for item in spec.classes if item.prompts}
    if (scored.probe_class in keys and scored.probe_class not in prompted
            and scored.probe_score >= PROBE_AGREE):
        return scored.probe_class, min(1.0, scored.probe_score / PROBE_ONLY)
    return OTHER, 0.0


def resolve_object_class(
    tags: Sequence[tuple[str, str]], crop_classes: Sequence[str],
) -> tuple[str, str] | None:
    """(class key, status) of one object, or None.

    ``tags`` are (created_at, class key) of samples on the object's
    observations: the newest decides, and OTHER means "Not any of these".
    Otherwise exactly one distinct automatic crop class gives an automatic
    result; disagreement gives none.
    """
    if tags:
        _created, key = max(tags)
        return (key, "confirmed") if key != OTHER else None
    named = {key for key in crop_classes if key}
    if len(named) == 1:
        return next(iter(named)), "automatic"
    return None


def spec_from_rows(classifier: Mapping, classes: Sequence[Mapping]) -> ClassifierSpec:
    return ClassifierSpec(
        id=int(classifier["id"]), key=str(classifier["key"]), name=str(classifier["name"]),
        labels=tuple(json.loads(classifier["labels_json"])), noun=str(classifier["noun"]),
        background=str(classifier["background"]),
        other_prompts=tuple(json.loads(classifier["other_prompts_json"])),
        classes=tuple(
            ClassSpec(str(item["key"]), str(item["label"]), tuple(json.loads(item["prompts_json"])),
                      str(item["measured_fingerprint"] or ""))
            for item in sorted(classes, key=lambda row: (row["position"], row["key"]))
            if not item["archived"]
        ),
        min_side=int(classifier["min_side"]), revision=int(classifier["revision"]),
        enabled=bool(classifier["enabled"]),
    )
