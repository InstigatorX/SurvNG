"""Crop geometry shared by face capture: the upper-body window searched for
faces and the padded copy of a person box."""
from __future__ import annotations

import math

import numpy as np


def upper_body_window(
    person_box: tuple[float, float, float, float],
    frame_width: int,
    frame_height: int,
) -> tuple[int, int, int, int] | None:
    """Return the inclusive-exclusive upper-body crop searched for faces.

    Padding is 8% of the person width on each side, 5% of the height above
    the box, and the window ends at 68% of the person height. Crops under
    24 pixels on either side are rejected.
    """
    if frame_width <= 0 or frame_height <= 0:
        return None
    x1, y1, x2, y2 = person_box
    person_width = x2 - x1
    person_height = y2 - y1
    if person_width <= 0 or person_height <= 0:
        return None
    left = max(0, min(frame_width, int(math.floor(x1 - person_width * 0.08))))
    right = max(left, min(frame_width, int(math.ceil(x2 + person_width * 0.08))))
    top = max(0, min(frame_height, int(math.floor(y1 - person_height * 0.05))))
    bottom = max(top, min(frame_height, int(math.ceil(y1 + person_height * 0.68))))
    if right - left < 24 or bottom - top < 24:
        return None
    return left, top, right, bottom


def padded_crop(
    frame: np.ndarray,
    box: tuple[float, float, float, float],
    *,
    padding: float = 0.2,
) -> tuple[np.ndarray, dict[str, float]] | None:
    """A read-only copy of ``box`` padded by ``padding`` of its size on each
    side, and the box in the crop's coordinates; None when nothing is left."""
    height, width = frame.shape[:2]
    x1, y1, x2, y2 = box
    pad_x = (x2 - x1) * padding
    pad_y = (y2 - y1) * padding
    left = max(0, min(width, int(math.floor(x1 - pad_x))))
    top = max(0, min(height, int(math.floor(y1 - pad_y))))
    right = max(left, min(width, int(math.ceil(x2 + pad_x))))
    bottom = max(top, min(height, int(math.ceil(y2 + pad_y))))
    if right <= left or bottom <= top:
        return None
    # The explicit copy establishes a small immutable ownership boundary and
    # allows the much larger decoded sample frame to be released immediately.
    crop = np.ascontiguousarray(frame[top:bottom, left:right]).copy()
    crop.setflags(write=False)
    return crop, {
        "x1": float(x1 - left),
        "y1": float(y1 - top),
        "x2": float(x2 - left),
        "y2": float(y2 - top),
    }
