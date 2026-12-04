"""Crop geometry shared by dataset import and later runtime crops."""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np


@dataclass(frozen=True)
class PixelBox:
    x1: int
    y1: int
    x2: int
    y2: int

    @property
    def width(self) -> int:
        return self.x2 - self.x1

    @property
    def height(self) -> int:
        return self.y2 - self.y1

    def as_dict(self) -> dict[str, int]:
        return {"x1": self.x1, "y1": self.y1, "x2": self.x2, "y2": self.y2}


def yolo_box_to_pixels(
    cx: float,
    cy: float,
    width: float,
    height: float,
    image_width: int,
    image_height: int,
    *,
    pad_fraction: float,
    minimum_side: int,
) -> PixelBox | None:
    """Convert one normalized YOLO box into a clipped pixel crop.

    Returns None when the box is non-finite, empty, or still smaller than
    ``minimum_side`` after padding and clipping. A box that crosses the image
    border is clipped and kept when the remaining crop is large enough.
    """

    values = (cx, cy, width, height, pad_fraction)
    if not all(np.isfinite(value) for value in values):
        return None
    if image_width < 1 or image_height < 1 or width <= 0 or height <= 0:
        return None
    if pad_fraction < 0:
        return None
    box_width = width * image_width
    box_height = height * image_height
    x1 = (cx * image_width) - (box_width / 2.0)
    y1 = (cy * image_height) - (box_height / 2.0)
    x2 = x1 + box_width
    y2 = y1 + box_height
    x1 -= box_width * pad_fraction
    y1 -= box_height * pad_fraction
    x2 += box_width * pad_fraction
    y2 += box_height * pad_fraction
    x1 = min(max(x1, 0.0), float(image_width))
    y1 = min(max(y1, 0.0), float(image_height))
    x2 = min(max(x2, 0.0), float(image_width))
    y2 = min(max(y2, 0.0), float(image_height))
    left = int(np.floor(x1))
    top = int(np.floor(y1))
    right = int(np.ceil(x2))
    bottom = int(np.ceil(y2))
    right = min(max(right, left), image_width)
    bottom = min(max(bottom, top), image_height)
    box = PixelBox(left, top, right, bottom)
    if box.width < minimum_side or box.height < minimum_side:
        return None
    return box


def letterbox(image: np.ndarray, width: int, height: int, padding_value: int) -> np.ndarray:
    """Resize one BGR image into ``width`` by ``height`` without stretching it."""

    if image.ndim != 3 or image.shape[2] != 3:
        raise ValueError("a crop must be a three-channel image")
    source_height, source_width = image.shape[:2]
    if source_width < 1 or source_height < 1:
        raise ValueError("a crop must have a positive size")
    scale = min(width / source_width, height / source_height)
    resized_width = max(1, int(round(source_width * scale)))
    resized_height = max(1, int(round(source_height * scale)))
    resized = cv2.resize(image, (resized_width, resized_height), interpolation=cv2.INTER_AREA)
    canvas = np.full((height, width, 3), padding_value, dtype=np.uint8)
    left = (width - resized_width) // 2
    top = (height - resized_height) // 2
    canvas[top:top + resized_height, left:left + resized_width] = resized
    return canvas


def read_image(path, *, max_bytes: int, max_pixels: int) -> np.ndarray:
    """Decode one local image with a file-size and pixel ceiling."""

    size = path.stat().st_size
    if size > max_bytes:
        raise ValueError(f"image exceeds {max_bytes} bytes")
    encoded = path.read_bytes()
    image = cv2.imdecode(np.frombuffer(encoded, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("image could not be decoded")
    if int(image.shape[0]) * int(image.shape[1]) > max_pixels:
        raise ValueError(f"image exceeds {max_pixels} pixels")
    return image
