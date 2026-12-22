"""The recording spans Keep would pin. Nothing is pinned yet: SurvNG has no
way to hold a recording span that does not change today's systems, so the
spans are stored and shown, and the owner decides later.

Per camera: its first ``keep_first_s`` (10 minutes), plus ``keep_change_pad_s``
(30 s) either side of each point where the kinds changed (a kind joined after
the part opened, or one kind stopped while the part went on).
"""

from __future__ import annotations

from typing import Any

from .settings import RecordSettings


def keep_spans(stretches: list[dict[str, Any]], settings: RecordSettings) -> list[dict[str, Any]]:
    spans: dict[str, list[tuple[float, float, str]]] = {}
    first: dict[str, float] = {}
    def seen(stretch: dict[str, Any]) -> float:
        # From first sight (seen_t), so the subject's first seconds are kept too.
        return float(stretch.get("seen_t") or stretch["opened_t"])

    for stretch in stretches:
        camera = stretch["camera"]
        first[camera] = min(first.get(camera, seen(stretch)), seen(stretch))
    for stretch in stretches:
        camera = stretch["camera"]
        if seen(stretch) == first[camera]:
            spans.setdefault(camera, []).append((first[camera], first[camera] + settings.keep_first_s, "first 10 minutes"))
        opened = float(stretch["opened_t"])
        last_seen = stretch.get("last_presence_t")
        for kind, facts in (stretch.get("kinds") or {}).items():
            joined = facts.get("confirmed_t")
            if joined is not None and float(joined) > opened + 1.0:
                spans.setdefault(camera, []).append(
                    (float(joined) - settings.keep_change_pad_s, float(joined) + settings.keep_change_pad_s,
                     f"{kind} came"))
            ceased = facts.get("last_presence_t")
            if ceased is not None and last_seen is not None and float(ceased) < float(last_seen) - 1.0:
                spans.setdefault(camera, []).append(
                    (float(ceased) - settings.keep_change_pad_s, float(ceased) + settings.keep_change_pad_s,
                     f"{kind} went"))
    out = []
    for camera, items in spans.items():
        merged: list[list[Any]] = []
        for start, end, why in sorted(items):
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
                if why not in merged[-1][2]:
                    merged[-1][2] += f", {why}"
            else:
                merged.append([start, end, why])
        out += [{"camera": camera, "start_t": s, "end_t": e, "why": w} for s, e, w in merged]
    return out
