"""Downsize retained or live camera frames with byte and pixel limits before decoding."""

from pathlib import Path

import cv2
import numpy as np

_MAX_IMAGE_EDGE = 1280
MAX_SNAPSHOT_BYTES = 12 * 1024 * 1024
_MAX_SOURCE_EDGE = 8192
_MAX_SOURCE_PIXELS = 16_000_000
_JPEG_SOF = {
    0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
}


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return None
    index = 2
    while index + 8 < len(data):
        if data[index] != 0xFF:
            return None
        while index < len(data) and data[index] == 0xFF:
            index += 1
        if index >= len(data):
            return None
        marker = data[index]
        index += 1
        if marker in {0xD8, 0xD9}:
            continue
        if marker == 0xDA or index + 1 >= len(data):
            return None
        length = int.from_bytes(data[index:index + 2], "big")
        if length < 2 or index + length > len(data):
            return None
        if marker in _JPEG_SOF and length >= 7:
            height = int.from_bytes(data[index + 3:index + 5], "big")
            width = int.from_bytes(data[index + 5:index + 7], "big")
            return width, height
        index += length
    return None


def _png_size(data: bytes) -> tuple[int, int] | None:
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    return (
        int.from_bytes(data[16:20], "big"),
        int.from_bytes(data[20:24], "big"),
    )


def _webp_size(data: bytes) -> tuple[int, int] | None:
    if len(data) < 30 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    chunk = data[12:16]
    if chunk == b"VP8X":
        return (
            1 + int.from_bytes(data[24:27], "little"),
            1 + int.from_bytes(data[27:30], "little"),
        )
    if chunk == b"VP8L" and data[20] == 0x2F:
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if chunk == b"VP8 ":
        start = data.find(b"\x9d\x01\x2a", 20, 40)
        if start < 0 or start + 7 > len(data):
            return None
        width = int.from_bytes(data[start + 3:start + 5], "little") & 0x3FFF
        height = int.from_bytes(data[start + 5:start + 7], "little") & 0x3FFF
        return width, height
    return None


def _declared_image_size(data: bytes) -> tuple[int, int] | None:
    if data.startswith(b"\xff\xd8"):
        return _jpeg_size(data)
    if data.startswith(b"\x89PNG"):
        return _png_size(data)
    if data.startswith(b"RIFF"):
        return _webp_size(data)
    return None


def _source_dimensions_allowed(width: int, height: int) -> bool:
    if width <= 0 or height <= 0:
        return False
    if width > _MAX_SOURCE_EDGE or height > _MAX_SOURCE_EDGE:
        return False
    return width * height <= _MAX_SOURCE_PIXELS


def bounded_jpeg_bytes(data: bytes) -> bytes:
    if not data or len(data) > MAX_SNAPSHOT_BYTES:
        raise FileNotFoundError("event snapshot is unavailable")
    declared = _declared_image_size(data)
    if declared is None or not _source_dimensions_allowed(*declared):
        raise FileNotFoundError("event snapshot is unavailable")
    frame = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        raise FileNotFoundError("event snapshot is unavailable")
    height, width = frame.shape[:2]
    if not _source_dimensions_allowed(width, height):
        raise FileNotFoundError("event snapshot is unavailable")
    long_edge = max(height, width)
    if long_edge > _MAX_IMAGE_EDGE:
        scale = _MAX_IMAGE_EDGE / long_edge
        frame = cv2.resize(
            frame,
            (max(1, round(width * scale)), max(1, round(height * scale))),
            interpolation=cv2.INTER_AREA,
        )
    ok, encoded = cv2.imencode(
        ".jpg",
        frame,
        [int(cv2.IMWRITE_JPEG_QUALITY), 82],
    )
    if not ok:
        raise FileNotFoundError("event snapshot is unavailable")
    return encoded.tobytes()


def bounded_jpeg(path: Path) -> bytes:
    with path.open("rb") as handle:
        data = handle.read(MAX_SNAPSHOT_BYTES + 1)
    return bounded_jpeg_bytes(data)
