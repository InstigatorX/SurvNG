"""L2-regularized multinomial logistic regression over cached embeddings."""

from __future__ import annotations

from dataclasses import dataclass
import threading

import numpy as np

from .contracts import Prediction, Thresholds, TrainingCancelled


@dataclass(frozen=True)
class TrainedHead:
    class_names: tuple[str, ...]
    weights: np.ndarray
    bias: np.ndarray
    prototypes: np.ndarray
    temperature: float

    @property
    def dimensions(self) -> int:
        return int(self.weights.shape[1])


def l2_normalize(vector: np.ndarray) -> np.ndarray:
    array = np.ascontiguousarray(vector, dtype=np.float64).reshape(-1)
    norm = float(np.linalg.norm(array))
    if not np.isfinite(norm) or norm <= 1e-12:
        raise ValueError("embedding norm is zero")
    return array / norm


def _softmax(logits: np.ndarray) -> np.ndarray:
    shifted = logits - logits.max(axis=1, keepdims=True)
    exponent = np.exp(shifted)
    return exponent / exponent.sum(axis=1, keepdims=True)


def _loss_and_gradient(
    theta: np.ndarray,
    features: np.ndarray,
    labels: np.ndarray,
    class_count: int,
    dimensions: int,
    l2_penalty: float,
) -> tuple[float, np.ndarray]:
    weights = theta[: class_count * dimensions].reshape(class_count, dimensions)
    bias = theta[class_count * dimensions :]
    probabilities = _softmax(features @ weights.T + bias)
    rows = np.arange(features.shape[0])
    chosen = np.clip(probabilities[rows, labels], 1e-12, 1.0)
    loss = float(-np.log(chosen).mean() + (0.5 * l2_penalty * np.sum(weights * weights)))
    gradient_logits = probabilities.copy()
    gradient_logits[rows, labels] -= 1.0
    gradient_logits /= features.shape[0]
    gradient_weights = gradient_logits.T @ features + (l2_penalty * weights)
    gradient_bias = gradient_logits.sum(axis=0)
    gradient = np.concatenate([gradient_weights.ravel(), gradient_bias])
    return loss, gradient


def _two_loop_direction(
    gradient: np.ndarray,
    steps: list[np.ndarray],
    changes: list[np.ndarray],
    scales: list[float],
) -> np.ndarray:
    query = gradient.copy()
    alphas: list[float] = []
    for step, change, scale in zip(reversed(steps), reversed(changes), reversed(scales)):
        alpha = scale * float(np.dot(step, query))
        alphas.append(alpha)
        query = query - (alpha * change)
    if changes:
        denominator = float(np.dot(changes[-1], changes[-1]))
        gamma = float(np.dot(changes[-1], steps[-1])) / denominator if denominator > 0 else 1.0
    else:
        gamma = 1.0
    direction = gamma * query
    for step, change, scale, alpha in zip(steps, changes, scales, reversed(alphas)):
        beta = scale * float(np.dot(change, direction))
        direction = direction + (step * (alpha - beta))
    return -direction


def fit_logistic_head(
    features: np.ndarray,
    labels: np.ndarray,
    class_names: tuple[str, ...],
    *,
    seed: int,
    l2_penalty: float = 1e-4,
    max_iterations: int = 80,
    history: int = 8,
    cancel: threading.Event | None = None,
) -> TrainedHead:
    """Fit one head. The same seed and rows produce the same weights.

    The penalty is light because embeddings are unit length and a common
    subclass would otherwise drown a smaller one.
    """

    matrix = np.stack([l2_normalize(row) for row in np.asarray(features, dtype=np.float64)])
    targets = np.asarray(labels, dtype=np.int64).reshape(-1)
    class_count = len(class_names)
    dimensions = int(matrix.shape[1])
    if targets.shape[0] != matrix.shape[0]:
        raise ValueError("features and labels have different lengths")
    if class_count < 2:
        raise ValueError("training needs at least two subclasses")
    if int(targets.max()) >= class_count or int(targets.min()) < 0:
        raise ValueError("label index is outside the subclass list")
    generator = np.random.default_rng(seed)
    theta = generator.normal(scale=1e-3, size=(class_count * dimensions) + class_count)
    steps: list[np.ndarray] = []
    changes: list[np.ndarray] = []
    scales: list[float] = []

    def objective(candidate: np.ndarray) -> tuple[float, np.ndarray]:
        return _loss_and_gradient(candidate, matrix, targets, class_count, dimensions, l2_penalty)

    value, gradient = objective(theta)
    for _iteration in range(max_iterations):
        if cancel is not None and cancel.is_set():
            raise TrainingCancelled("classification training was cancelled")
        if float(np.linalg.norm(gradient)) < 1e-6:
            break
        direction = _two_loop_direction(gradient, steps, changes, scales)
        directional = float(np.dot(gradient, direction))
        if directional >= 0:
            direction = -gradient
            directional = float(np.dot(gradient, direction))
        step_size = 1.0
        accepted: tuple[np.ndarray, float, np.ndarray] | None = None
        for _halving in range(12):
            candidate = theta + (step_size * direction)
            candidate_value, candidate_gradient = objective(candidate)
            if candidate_value <= value + (1e-4 * step_size * directional):
                accepted = (candidate, candidate_value, candidate_gradient)
                break
            step_size *= 0.5
        if accepted is None:
            break
        new_theta, new_value, new_gradient = accepted
        step = new_theta - theta
        change = new_gradient - gradient
        curvature = float(np.dot(change, step))
        if curvature > 1e-10:
            if len(steps) == history:
                steps.pop(0)
                changes.pop(0)
                scales.pop(0)
            steps.append(step)
            changes.append(change)
            scales.append(1.0 / curvature)
        theta, value, gradient = new_theta, new_value, new_gradient
    weights = theta[: class_count * dimensions].reshape(class_count, dimensions)
    bias = theta[class_count * dimensions :]
    prototypes = np.zeros((class_count, dimensions), dtype=np.float64)
    for class_index in range(class_count):
        members = matrix[targets == class_index]
        if members.size == 0:
            raise ValueError(f"subclass {class_names[class_index]} has no training rows")
        prototypes[class_index] = l2_normalize(members.mean(axis=0))
    return TrainedHead(
        class_names=class_names,
        weights=np.ascontiguousarray(weights, dtype=np.float32),
        bias=np.ascontiguousarray(bias, dtype=np.float32),
        prototypes=np.ascontiguousarray(prototypes, dtype=np.float32),
        temperature=1.0,
    )


def predict_embedding(
    head: TrainedHead,
    embedding: np.ndarray,
    *,
    parent_label: str,
    thresholds: Thresholds,
    advisory_subclasses: frozenset[str],
    model_id: str,
) -> Prediction:
    """Score one embedding. A failed or advisory decision keeps the parent label."""

    vector = l2_normalize(embedding).astype(np.float64)
    weights = np.asarray(head.weights, dtype=np.float64)
    bias = np.asarray(head.bias, dtype=np.float64)
    prototypes = np.asarray(head.prototypes, dtype=np.float64)
    temperature = head.temperature if head.temperature > 0 else 1.0
    logits = ((weights @ vector) + bias) / temperature
    shifted = logits - float(logits.max())
    probabilities = np.exp(shifted)
    probabilities /= float(probabilities.sum())
    order = np.argsort(probabilities)
    top = int(order[-1])
    second = int(order[-2]) if probabilities.size > 1 else top
    score = float(probabilities[top])
    margin = float(score - probabilities[second])
    cosine = float(np.dot(prototypes[top], vector))
    subclass = head.class_names[top]
    accepted = (
        score >= thresholds.minimum_score
        and margin >= thresholds.minimum_margin
        and cosine >= thresholds.minimum_prototype_cosine
    )
    advisory = subclass in advisory_subclasses
    if accepted and not advisory:
        effective = subclass
    else:
        effective = parent_label
    named = {name: float(probabilities[index]) for index, name in enumerate(head.class_names)}
    return Prediction(
        parent_label=parent_label,
        subclass=subclass,
        accepted=accepted,
        advisory=accepted and advisory,
        effective_label=effective,
        probabilities=named,
        margin=margin,
        prototype_cosine=cosine,
        model_id=model_id,
    )
