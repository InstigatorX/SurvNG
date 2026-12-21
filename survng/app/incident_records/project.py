"""Records from what the shadow run already produced. Pure: no database here.

One shadow incident becomes one record incident for its first parts, plus
one record per follow-on part (``follow_on_of`` the first record), so a mark
on the first covers its follow-ons, present and future. A Movement stretch
(something moved, nothing recognised) becomes a record of its own, marked
``movement``.
"""

from __future__ import annotations

import json
from typing import Any, Iterable

from ..shadow_run.routes import cover_picture
from .keep import keep_spans
from .settings import RecordSettings

ROLES = {"before": "before", "first": "first", "middle": "middle", "last": "last", "after": "after"}
KIND_ORDER = ("person", "animal", "vehicle")


def _loads(text: Any, default: Any) -> Any:
    if isinstance(text, (dict, list)):
        return text
    try:
        return json.loads(text) if text else default
    except (TypeError, ValueError):
        return default


def follow_on_id(incident_id: str, stretch_id: str) -> str:
    return f"{incident_id}~{stretch_id}"


def stretch_flags(stretch: dict[str, Any], context: dict[str, Any], settings: RecordSettings) -> list[str]:
    """Flags on one camera's part, from what the shadow run recorded.

    ``context``: ``max_width`` (widest look in the part, None when unknown),
    ``waking`` (opened within camera_waking_s of a could-not-look gap ending
    or of an infrared/colour switch on that camera).
    """
    flags = []
    if stretch.get("end_reason") == "interrupted":
        flags.append("interrupted")
    if int(stretch.get("paused_looks") or 0) > 0:
        flags.append("partly_watched")
    if stretch.get("closed_t") is None or stretch.get("end_reason") == "bound":
        flags.append("still_going")
    if stretch.get("zone_not_checked"):
        flags.append("zone_not_checked")
    if context.get("waking"):
        flags.append("camera_waking")
    width = context.get("max_width")
    if width is not None and int(width) < settings.low_detail_width:
        flags.append("low_detail")
    return flags


def _kinds(stretch: dict[str, Any]) -> dict[str, Any]:
    return stretch.get("kinds") or {}


def project_stretch(stretch: dict[str, Any], record_id: str, context: dict[str, Any],
                    settings: RecordSettings) -> dict[str, Any]:
    kinds = _kinds(stretch)
    zones = sorted({zone for facts in kinds.values() for zone in facts.get("zones") or ()})
    return {
        "id": stretch["id"],
        "incident_id": record_id,
        "camera": stretch["camera"],
        # Dated from first sight of the opening kind (the shadow run's seen_t),
        # like the comparison page; the decision time stays in the shadow store.
        "start_t": float(stretch.get("seen_t") or stretch["opened_t"]),
        "end_t": stretch.get("closed_t"),
        "state": "open" if stretch.get("closed_t") is None else "closed",
        "kinds": {kind: int(facts.get("at_least") or 1) for kind, facts in kinds.items()},
        "start_facts": {kind: facts.get("start") or "" for kind, facts in kinds.items()},
        "end_facts": {kind: facts.get("end") or "" for kind, facts in kinds.items() if facts.get("end")},
        "zones": zones,
        "fact_line": stretch.get("fact_line") or "",
        "flags": stretch_flags(stretch, context, settings),
        "presses": int(stretch.get("presses") or 0),
        "follow_on": bool(stretch.get("follow_on")),
    }


def project_pictures(pictures: Iterable[dict[str, Any]], record_of_stretch: dict[str, str]) -> list[dict[str, Any]]:
    out = []
    by_stretch: dict[str, list[dict[str, Any]]] = {}
    for picture in pictures:
        by_stretch.setdefault(picture["stretch_id"], []).append(picture)
    for stretch_id, items in by_stretch.items():
        if stretch_id not in record_of_stretch:
            continue
        for n, picture in enumerate(sorted(items, key=lambda p: (p["t"], p["id"])), start=1):
            out.append({
                "id": int(picture["id"]),
                "stretch_id": stretch_id,
                "incident_id": record_of_stretch[stretch_id],
                "camera": picture["camera"],
                "n": n,
                "role": ROLES.get(picture["slot"], picture["slot"]),
                "t": float(picture["t"]),
                "width": int(picture["width"]),
                "height": int(picture["height"]),
                "light": picture["light"],
                "path": picture.get("path"),
                "detections": _loads(picture.get("detections_json"), []),
            })
    return out


def _record(record_id: str, parts: list[dict[str, Any]], *, follow_on_of: str | None, movement: bool,
            pictures: list[dict[str, Any]], strong: float, floor: float) -> dict[str, Any]:
    cameras: list[dict[str, Any]] = []
    for part in sorted(parts, key=lambda p: p["start_t"]):
        entry = next((c for c in cameras if c["camera"] == part["camera"]), None)
        if entry is None:
            entry = {"camera": part["camera"], "kinds": []}
            cameras.append(entry)
        entry["kinds"] += [k for k in part["kinds"] if k not in entry["kinds"]]
    for entry in cameras:
        entry["kinds"].sort(key=lambda k: KIND_ORDER.index(k) if k in KIND_ORDER else 9)
    kinds = sorted({k for p in parts for k in p["kinds"]}, key=lambda k: KIND_ORDER.index(k) if k in KIND_ORDER else 9)
    open_ = any(p["end_t"] is None for p in parts)
    cover_candidates = [dict(p, available=bool(p.get("path")), slot=p["role"]) for p in pictures]
    cover = cover_picture(cover_candidates, strong, floor, set(kinds) or None)
    return {
        "id": record_id,
        "follow_on_of": follow_on_of,
        "movement": movement,
        "start_t": min(p["start_t"] for p in parts),
        "end_t": None if open_ else max(float(p["end_t"]) for p in parts),
        "state": "open" if open_ else "closed",
        "cameras": cameras,
        "kinds": kinds,
        "cover_picture_id": cover["id"] if cover else None,
        "presses": sum(p["presses"] for p in parts),
    }


def project_incident(
    incident: dict[str, Any],
    stretches: list[dict[str, Any]],
    pictures: list[dict[str, Any]],
    sounds: list[dict[str, Any]],
    contexts: dict[str, dict[str, Any]],
    settings: RecordSettings,
    *,
    strong: float = 0.45,
    floor: float = 0.25,
) -> dict[str, Any]:
    """One shadow incident: its records, parts, pictures, sounds and keep spans.

    Returns ``{"incidents": [...], "stretches": [...], "pictures": [...],
    "sounds": [...], "keep_spans": [...]}``; the first incident is the root.
    """
    root_id = incident["id"]
    record_of_stretch: dict[str, str] = {}
    for stretch in stretches:
        record_of_stretch[stretch["id"]] = (
            follow_on_id(root_id, stretch["id"]) if stretch.get("follow_on") else root_id
        )
    parts = [project_stretch(s, record_of_stretch[s["id"]], contexts.get(s["id"], {}), settings) for s in stretches]
    pics = project_pictures(pictures, record_of_stretch)
    incidents = []
    keep = []
    for record_id in dict.fromkeys([root_id] + [record_of_stretch[s["id"]] for s in stretches]):
        own = [p for p in parts if p["incident_id"] == record_id]
        if not own:
            continue
        record = _record(record_id, own, follow_on_of=None if record_id == root_id else root_id, movement=False,
                         pictures=[p for p in pics if p["incident_id"] == record_id], strong=strong, floor=floor)
        incidents.append(record)
        own_raw = [s for s in stretches if record_of_stretch[s["id"]] == record_id]
        keep += [dict(span, incident_id=record_id) for span in keep_spans(own_raw, settings)]
    ordered = sorted(sounds, key=lambda s: float(s["t"]))
    out_sounds = [{"incident_id": root_id, "n": n, "t": float(s["t"]), "causes": _loads(s.get("causes_json"), [])}
                  for n, s in enumerate(ordered, start=1)]
    if incidents:
        incidents[0]["last_sound_n"] = len(out_sounds)
    for record in incidents[1:]:
        record["last_sound_n"] = 0
    return {"incidents": incidents, "stretches": parts, "pictures": pics, "sounds": out_sounds, "keep_spans": keep}


def project_movement(stretch: dict[str, Any], pictures: list[dict[str, Any]], context: dict[str, Any],
                     settings: RecordSettings, *, strong: float = 0.45, floor: float = 0.25) -> dict[str, Any]:
    """A Movement stretch (something moved, nothing recognised): a record of its own."""
    record_id = stretch["id"]
    part = project_stretch(stretch, record_id, context, settings)
    pics = project_pictures(pictures, {stretch["id"]: record_id})
    record = _record(record_id, [part], follow_on_of=None, movement=True, pictures=pics, strong=strong, floor=floor)
    record["last_sound_n"] = 0
    return {"incidents": [record], "stretches": [part], "pictures": pics, "sounds": [], "keep_spans": []}


def staying_rows(spot_events: Iterable[dict[str, Any]], strong: float) -> list[dict[str, Any]]:
    """'Someone stayed at <camera>': a person spot that became staying, until forgotten.

    A place that never had a strong detection (a bush read as a faint
    person) is scenery, not someone staying, and is left out.
    """
    open_rows: dict[tuple[str, int], dict[str, Any]] = {}
    rows = []
    for event in sorted(spot_events, key=lambda e: float(e["t"])):
        spot = _loads(event.get("spot_json"), {})
        if spot.get("kind") != "person":
            continue
        key = (event["camera"], int(spot.get("id") or 0))
        if event["event"] == "promoted" and spot.get("status") == "staying":
            if float(spot.get("max_confidence") or 0.0) < strong:
                continue
            open_rows[key] = {"camera": event["camera"], "kind": "person",
                              "start_t": float(spot.get("first_seen_t") or event["t"]), "end_t": None}
        elif event["event"] in ("forgotten", "departed") and key in open_rows:
            row = open_rows.pop(key)
            row["end_t"] = float(spot.get("last_seen_t") or event["t"])
            rows.append(row)
    rows.extend(open_rows.values())
    return rows
