"""Classification metrics for one candidate head."""

from __future__ import annotations

from collections import Counter


def evaluate_labels(
    truth: list[str],
    predicted: list[str],
    class_names: tuple[str, ...] | list[str],
) -> dict[str, object]:
    """Score aligned labels. ``predicted`` may contain a parent label for a rejection."""

    if len(truth) != len(predicted):
        raise ValueError("truth and predicted labels have different lengths")
    names = tuple(class_names)
    matrix = {name: Counter() for name in names}
    for actual, guess in zip(truth, predicted):
        if actual not in matrix:
            continue
        matrix[actual][guess] += 1
    per_class: dict[str, dict[str, float | int]] = {}
    f1_scores: list[float] = []
    recalls: list[float] = []
    correct = 0
    considered = 0
    for name in names:
        support = sum(matrix[name].values())
        true_positive = matrix[name][name]
        predicted_positive = sum(matrix[other][name] for other in names)
        precision = true_positive / predicted_positive if predicted_positive else 0.0
        recall = true_positive / support if support else 0.0
        f1 = (2 * precision * recall / (precision + recall)) if precision + recall else 0.0
        per_class[name] = {
            "precision": precision,
            "recall": recall,
            "f1": f1,
            "support": support,
        }
        if support:
            f1_scores.append(f1)
            recalls.append(recall)
            correct += true_positive
            considered += support
    return {
        "accuracy": (correct / considered) if considered else 0.0,
        "balanced_accuracy": (sum(recalls) / len(recalls)) if recalls else 0.0,
        "macro_f1": (sum(f1_scores) / len(f1_scores)) if f1_scores else 0.0,
        "per_class": per_class,
        "confusion": {name: dict(counts) for name, counts in matrix.items()},
        "samples": considered,
    }
