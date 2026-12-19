"""Box overlap helpers. Boxes are ``(x1, y1, x2, y2)`` normalised to 0..1."""

from __future__ import annotations

from typing import Iterable, Sequence

Box = tuple[float, float, float, float]


def area(box: Box) -> float:
    return max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])


def intersection(a: Box, b: Box) -> float:
    width = min(a[2], b[2]) - max(a[0], b[0])
    height = min(a[3], b[3]) - max(a[1], b[1])
    if width <= 0 or height <= 0:
        return 0.0
    return width * height


def iou(a: Box, b: Box) -> float:
    inter = intersection(a, b)
    if inter <= 0:
        return 0.0
    union = area(a) + area(b) - inter
    return inter / union if union > 0 else 0.0


def containment(a: Box, b: Box) -> float:
    """Share of the smaller box that lies inside the other one."""
    smaller = min(area(a), area(b))
    if smaller <= 0:
        return 0.0
    return intersection(a, b) / smaller


def area_ratio(a: Box, b: Box) -> float:
    big = max(area(a), area(b))
    if big <= 0:
        return 0.0
    return min(area(a), area(b)) / big


def clamp_box(values: Sequence[float]) -> Box | None:
    """Return a valid normalised box, or None when the values cannot make one."""
    try:
        x1, y1, x2, y2 = (float(value) for value in values)
    except (TypeError, ValueError):
        return None
    x1, x2 = sorted((min(1.0, max(0.0, x1)), min(1.0, max(0.0, x2))))
    y1, y2 = sorted((min(1.0, max(0.0, y1)), min(1.0, max(0.0, y2))))
    if x2 - x1 <= 0 or y2 - y1 <= 0:
        return None
    return (x1, y1, x2, y2)


def merge_same_kind(items: Iterable, threshold: float) -> list:
    """Merge boxes of one kind that overlap at ``threshold`` IoU or more.

    ``items`` have ``kind``, ``confidence`` and ``box``. The most confident
    box of each overlapping group is kept; the others are dropped. Nothing
    is averaged, so every kept box is one the detector actually produced.
    """
    ordered = sorted(items, key=lambda item: -item.confidence)
    kept: list = []
    for item in ordered:
        if any(other.kind == item.kind and iou(other.box, item.box) >= threshold for other in kept):
            continue
        kept.append(item)
    return kept
