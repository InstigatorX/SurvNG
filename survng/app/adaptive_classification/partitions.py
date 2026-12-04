"""Group surveillance frames so a burst cannot leak across splits."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass


_WINDOW_SECONDS = 120
_CLASS_TOKENS = (
    "robot_lawnmower",
    "person",
    "face",
    "cat",
    "dog",
    "car",
)
_NOISE_TOKENS = (
    "negative_recording",
    "negative_motion_audit",
    "negative_waste_bin",
    "negative_squirrel",
    "negative_truck",
    "negative_bird",
    "delivery_truck",
    "waste_bin",
    "negative",
    "package",
    "squirrel",
    "animal",
    "speech",
    "truck",
    "bird",
)
_STRIP_TOKENS = tuple(sorted(_CLASS_TOKENS + _NOISE_TOKENS, key=len, reverse=True))


@dataclass(frozen=True)
class GroupAssignment:
    group_id: str
    camera: str
    timestamp: str


def _strip_head(head: str) -> str:
    changed = True
    while changed and head:
        changed = False
        for token in _STRIP_TOKENS:
            if head == token:
                return ""
            suffix = f"_{token}"
            if head.endswith(suffix):
                head = head[: -len(suffix)]
                changed = True
                break
    return head


def group_for_filename(filename: str, content_hash: str, *, window_seconds: int = _WINDOW_SECONDS) -> GroupAssignment:
    """Group a Frigate or SurvNG filename by camera and time.

    Names without a camera and timestamp fall back to the file content hash,
    so every box from that image still shares one group.
    """

    stem = filename.rsplit("/", 1)[-1]
    stem = stem.rsplit(".", 1)[0]
    if window_seconds < 1:
        raise ValueError("window_seconds must be positive")
    if stem.startswith("frigate_"):
        body = stem[len("frigate_"):]
        match = re.search(r"_(\d{9,})", body)
        if match:
            camera = _strip_head(body[: match.start()])
            epoch = int(match.group(1))
            if camera:
                bucket = epoch - (epoch % window_seconds)
                return GroupAssignment(f"camera:{camera}:{bucket}", camera, str(epoch))
    if stem.startswith("survng_"):
        body = stem[len("survng_"):]
        match = re.match(r"(.+?)_(\d{8})-(\d{6})", body)
        if match:
            camera = _strip_head(match.group(1).replace("-", "_"))
            if camera:
                clock = match.group(3)
                seconds = (int(clock[0:2]) * 3600) + (int(clock[2:4]) * 60) + int(clock[4:6])
                bucket = seconds - (seconds % window_seconds)
                timestamp = f"{match.group(2)}-{clock}"
                return GroupAssignment(
                    f"camera:{camera}:{match.group(2)}:{bucket}",
                    camera,
                    timestamp,
                )
    digest = content_hash or hashlib.sha256(stem.encode("utf-8")).hexdigest()
    return GroupAssignment(f"image:{digest}", "", "")


def flag_cross_split_groups(rows: list[dict[str, object]]) -> list[str]:
    """Return group ids that the source split placed on both sides."""

    splits: dict[str, set[str]] = {}
    for row in rows:
        group_id = str(row.get("group_id") or "")
        split = str(row.get("split") or "")
        if group_id and split:
            splits.setdefault(group_id, set()).add(split)
    crossed = sorted(group_id for group_id, seen in splits.items() if len(seen) > 1)
    for row in rows:
        row["flagged_cross_split"] = str(row.get("group_id") or "") in set(crossed)
    return crossed


def hold_out_calibration(
    rows: list[dict[str, object]],
    *,
    fraction: float,
    seed: int,
) -> list[dict[str, object]]:
    """Move whole training groups into calibration. Validation rows stay put."""

    if not 0.0 <= fraction < 1.0:
        raise ValueError("calibration fraction must be in [0, 1)")
    selected: set[str] = set()
    for group_id in sorted({str(row.get("group_id") or "") for row in rows if row.get("split") == "train"}):
        digest = hashlib.sha256(f"{seed}:{group_id}".encode("utf-8")).digest()
        if (digest[0] / 256.0) < fraction:
            selected.add(group_id)
    copied: list[dict[str, object]] = []
    for row in rows:
        item = dict(row)
        if item.get("split") == "train" and str(item.get("group_id") or "") in selected:
            item["split"] = "calibration"
        copied.append(item)
    return copied
