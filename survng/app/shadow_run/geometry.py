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


def shift_heights(a: Box, b: Box) -> float:
    """How far the centre moved from a to b, in box heights (the larger of the two)."""
    height = max(a[3] - a[1], b[3] - b[1], 1e-6)
    dx = (a[0] + a[2] - b[0] - b[2]) / 2.0
    dy = (a[1] + a[3] - b[1] - b[3]) / 2.0
    return (dx * dx + dy * dy) ** 0.5 / height


def track_anchors(
    anchors: list[list], boxes: Sequence[Box], t: float, *, min_heights: float, forget_s: float,
    size_ratio_max: float = 2.0, min_size_change: float | None = None,
) -> bool:
    """Update one kind's anchors with this look's boxes; True when a box moved.

    Each anchor is ``[box, last_seen_t]``. Boxes and anchors are matched
    nearest first, one box per anchor. A matched box at least ``min_heights``
    from its anchor has moved, and the anchor moves to it; a smaller shift
    leaves the anchor where it is, so jitter around one place never adds up
    to movement. A box and an anchor whose heights differ by more than
    ``size_ratio_max`` are never paired (a different subject, not the same
    one moving). With ``min_size_change``, a paired box whose height differs
    from its anchor's by at least that share of the larger height has moved
    too (someone walking toward or away from the camera: the box grows or
    shrinks while its centre barely shifts). A box with no anchor left starts a new one (it has not
    moved yet). Anchors not seen for ``forget_s`` are dropped. Mutates
    ``anchors`` in place.
    """
    def height(box: Box) -> float:
        return max(box[3] - box[1], 1e-6)

    pairs = sorted(
        (shift_heights(anchor[0], box), a, b)
        for a, anchor in enumerate(anchors) for b, box in enumerate(boxes)
        if max(height(anchor[0]), height(box)) / min(height(anchor[0]), height(box)) <= size_ratio_max
    )
    used_anchors: set[int] = set()
    used_boxes: set[int] = set()
    moved = False
    for distance, a, b in pairs:
        if a in used_anchors or b in used_boxes:
            continue
        used_anchors.add(a)
        used_boxes.add(b)
        h_anchor, h_box = height(anchors[a][0]), height(boxes[b])
        resized = min_size_change is not None and abs(h_anchor - h_box) / max(h_anchor, h_box) >= min_size_change
        if distance >= min_heights or resized:
            moved = True
            anchors[a][0] = boxes[b]
        anchors[a][1] = t
    for b, box in enumerate(boxes):
        if b not in used_boxes:
            anchors.append([box, t])
    anchors[:] = [anchor for anchor in anchors if t - anchor[1] <= forget_s]
    return moved
