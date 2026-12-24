"""Pair today's incidents with shadow incidents, for the comparison page.

Pure. Two incidents are linked when one of their cameras agrees and their
windows on that camera overlap (with ``pair_slack_s``). Each connected group
of linked incidents is one pair, classed as:

- ``both``         one today incident and one shadow incident of similar length
- ``longer`` / ``shorter``  one-to-one, but the shadow incident lasts at least
  ``pair_duration_ratio`` times as long (or as short) and differs by at least
  ``pair_duration_min_diff_s`` seconds
- ``split``        one today incident, several shadow incidents
- ``merged``       several today incidents, one shadow incident
- ``mixed``        several of each
- ``only_today`` / ``only_shadow``  nothing on the other side

``longer``, ``shorter``, ``split``, ``merged`` and ``mixed`` are the
"different shape" classes.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable

from .settings import ShadowSettings

DIFFERENT_SHAPE = frozenset({"longer", "shorter", "split", "merged", "mixed"})


@dataclass
class Side:
    id: str
    windows: list[tuple[str, float, float]] = field(default_factory=list)  # (camera, start, end)

    @property
    def start(self) -> float:
        return min(w[1] for w in self.windows)

    @property
    def end(self) -> float:
        return max(w[2] for w in self.windows)

    @property
    def cameras(self) -> list[str]:
        return sorted({w[0] for w in self.windows})


def _group(rows: Iterable[tuple[str, str, float, float]]) -> dict[str, Side]:
    sides: dict[str, Side] = {}
    for incident_id, camera, start, end in rows:
        side = sides.setdefault(str(incident_id), Side(str(incident_id)))
        side.windows.append((str(camera), float(start), float(max(start, end))))
    return sides


def pair_key(today_ids: Iterable[str], shadow_ids: Iterable[str]) -> str:
    text = "t:" + ",".join(sorted(today_ids)) + "|s:" + ",".join(sorted(shadow_ids))
    return hashlib.sha1(text.encode()).hexdigest()[:16]


def classify(today: list[Side], shadow: list[Side], settings: ShadowSettings) -> str:
    if today and not shadow:
        return "only_today"
    if shadow and not today:
        return "only_shadow"
    if len(today) == 1 and len(shadow) == 1:
        a = max(1.0, today[0].end - today[0].start)
        b = max(1.0, shadow[0].end - shadow[0].start)
        if abs(b - a) >= settings.pair_duration_min_diff_s:
            if b >= a * settings.pair_duration_ratio:
                return "longer"
            if a >= b * settings.pair_duration_ratio:
                return "shorter"
        return "both"
    if len(today) == 1:
        return "split"
    if len(shadow) == 1:
        return "merged"
    return "mixed"


def pair_incidents(
    today_rows: Iterable[tuple[str, str, float, float]],
    shadow_rows: Iterable[tuple[str, str, float, float]],
    settings: ShadowSettings,
) -> list[dict[str, Any]]:
    """Rows are ``(incident_id, camera, start, end)`` per camera window."""
    today = _group(today_rows)
    shadow = _group(shadow_rows)
    slack = settings.pair_slack_s
    nodes = [("t", key) for key in today] + [("s", key) for key in shadow]
    parent: dict[tuple[str, str], tuple[str, str]] = {node: node for node in nodes}

    def find(node):
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    by_camera: dict[str, list[tuple[float, float, str]]] = defaultdict(list)
    for key, side in shadow.items():
        for camera, start, end in side.windows:
            by_camera[camera].append((start, end, key))
    for key, side in today.items():
        for camera, start, end in side.windows:
            for s_start, s_end, s_key in by_camera.get(camera, ()):
                if start - slack <= s_end and s_start - slack <= end:
                    parent[find(("t", key))] = find(("s", s_key))

    groups: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
    for node in nodes:
        groups[find(node)].append(node)
    pairs = []
    for members in groups.values():
        t_sides = sorted((today[k] for side, k in members if side == "t"), key=lambda s: s.start)
        s_sides = sorted((shadow[k] for side, k in members if side == "s"), key=lambda s: s.start)
        kind = classify(t_sides, s_sides, settings)
        everything = t_sides + s_sides
        pairs.append({
            "key": pair_key([s.id for s in t_sides], [s.id for s in s_sides]),
            "class": kind,
            "different_shape": kind in DIFFERENT_SHAPE,
            "start": min(s.start for s in everything),
            "end": max(s.end for s in everything),
            "cameras": sorted({c for s in everything for c in s.cameras}),
            "today": [{"id": s.id, "start": s.start, "end": s.end, "cameras": s.cameras,
                       "windows": [{"camera": c, "start": a, "end": b} for c, a, b in s.windows]} for s in t_sides],
            "shadow": [{"id": s.id, "start": s.start, "end": s.end, "cameras": s.cameras} for s in s_sides],
        })
    pairs.sort(key=lambda p: float(p["start"]))  # type: ignore[arg-type]
    return pairs
