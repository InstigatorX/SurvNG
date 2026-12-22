"""Read-only API for the shadow run comparison page (administrators only).

Every route answers 404 while ``shadow_run.enabled`` is off and 503 while it
is on but the shadow run is not running. The prefix is administrator-only in
``security.required_api_scope``. Routes read the shadow database and, read-
only, today's incident windows for comparison. The one write is the owner's
verdict on a pair, stored in the shadow database.

Today's system does not record when it sent an alert, so there is nothing to
compare would-be sounds with; ``alerts_sent`` is always null and says why.
"""

from __future__ import annotations

import json
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ..image_cache import revalidated_image_response
from ..manager_access import ManagerAccessCoordinator, manager_generation_lease
from .missed import explain_missed
from .pairs import pair_incidents
from .pictures import KIND_RANK
from .report import build_report, day_bounds, read_real_incidents, summary

# The missed-pair panel's bounds: one camera, at most two hours, and at
# most this many rows of each kind (the newest are dropped, and it says so).
ACTIVITY_MAX_S = 2 * 3600.0
ACTIVITY_MAX_LOOKS = 600
ACTIVITY_MAX_ROWS = 200

ALERTS_NOTE = "Today's system does not record when it sent an alert, so only would-be sounds are shown."


class VerdictRequest(BaseModel):
    pair_key: str = Field(pattern=r"^[0-9a-f]{16}$")
    verdict: str = Field(pattern=r"^(shadow|today|unsure|clear)$")
    note: str = Field(default="", max_length=500)
    # The pair's member incident ids (today's and shadow), so the verdict
    # follows the pair when members join or leave.
    members: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(default_factory=list, max_length=64)


def attach_verdicts(pairs: list[dict[str, Any]], verdicts: list[dict[str, Any]]) -> None:
    """Give each pair the newest verdict sharing a member (or its key) with it."""
    for pair in pairs:
        members = {side["id"] for side in pair["today"]} | {side["id"] for side in pair["shadow"]}
        matches = [v for v in verdicts if v["pair_key"] == pair["key"] or members & set(v["members"])]
        if not matches:
            pair["verdict"] = None
            continue
        newest = max(matches, key=lambda v: v["updated_t"])
        pair["verdict"] = {
            "verdict": newest["verdict"], "note": newest["note"], "updated_t": newest["updated_t"],
            # The pair's shape changed since it was judged.
            "carried": newest["pair_key"] != pair["key"],
            # Older verdicts on pairs that have since merged into this one.
            "superseded": len(matches) - 1,
        }


@dataclass(frozen=True, slots=True)
class ShadowRunRouteDependencies:
    get_config: Callable[[], Any]
    get_manager: Callable[[], Any]
    manager_lock: threading.RLock | None = None
    manager_access: ManagerAccessCoordinator | None = None


def _zone(value: str | None):
    if not value:
        return None
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise HTTPException(status_code=422, detail="time_zone must be an IANA time zone") from error


def _day(value: str | None) -> date:
    if not value:
        return date.today()
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise HTTPException(status_code=422, detail="day must be YYYY-MM-DD") from error


def _loads(text: str | None, default: Any) -> Any:
    try:
        return json.loads(text) if text else default
    except (TypeError, ValueError):
        return default


def stretch_status(record: dict[str, Any]) -> str:
    """The design's words: "still going" or "incomplete" (or nothing)."""
    if record.get("closed_t") is None or record.get("end_reason") == "bound":
        return "still going"
    if record.get("end_reason") == "interrupted" or int(record.get("paused_looks") or 0) > 0:
        return "incomplete"
    return ""


def _stretch_payload(row: Any) -> dict[str, Any]:
    record = _loads(row["record_json"], {})
    return {
        "id": row["id"],
        "camera": row["camera"],
        "incident_id": row["incident_id"],
        "opened_t": row["opened_t"],
        # First sight of the opening kind (display and pairing only; rules use opened_t).
        "seen_t": float(record.get("seen_t") or row["opened_t"]),
        "closed_t": row["closed_t"],
        "last_presence_t": row["last_presence_t"],
        "movement": bool(row["movement"]),
        "follow_on": bool(row["follow_on"]),
        "chain_id": row["chain_id"],
        "end_reason": row["end_reason"],
        "would_describe": None if row["would_describe"] is None else bool(row["would_describe"]),
        "zone_not_checked": bool(row["zone_not_checked"]),
        "fact_line": row["fact_line"],
        "kinds": record.get("kinds") or {},
        "doorbell": bool(record.get("doorbell")),
        "open_rule": record.get("open_rule") or "",
        "opening_looks": record.get("opening_looks") or [],
        "joined_by": record.get("joined_by") or "",
        "facts": record.get("facts") or [],
        "looks": int(record.get("looks") or 0),
        "paused_looks": int(record.get("paused_looks") or 0),
        "status": stretch_status({**record, "closed_t": row["closed_t"], "end_reason": row["end_reason"]}),
    }


def _picture_payload(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "stretch_id": row["stretch_id"],
        "camera": row["camera"],
        "slot": row["slot"],
        "key": row["key"],
        "reason": row["reason"],
        "t": row["t"],
        "seq": row["seq"],
        "source": row["source"],
        "width": row["width"],
        "height": row["height"],
        "light": row["light"],
        "detections": _loads(row["detections_json"], []),
        "available": bool(row["path"]),
    }


def picture_rank(picture: dict[str, Any], strong: float = 0.45, floor: float = 0.25,
                 kinds: set[str] | None = None) -> tuple[int, int, int, float]:
    """Cover choice: strong detections first, then person, animal, vehicle (in zone, not at a spot).

    Only detections that counted: a crop-pass one no normal pass backed up
    never wins, and within a kind a normal-pass one beats a crop-pass one.

    A faint person must not outrank a clearly seen vehicle. With ``kinds``,
    only detections of the incident's kinds count, so a box of a kind that
    never joined (a still detector error) cannot win the cover.
    """
    if picture["slot"] in ("before", "after"):
        return (0, 0, 0, 0.0)
    best = (0, 0, 0, 0.0)
    for det in picture["detections"]:
        confidence = float(det.get("confidence") or 0)
        if det.get("ignored") or det.get("at_spot") or not det.get("in_zone", True) or confidence < floor:
            continue
        if kinds is not None and det.get("kind") not in kinds:
            continue
        box = det.get("box") or [0, 0, 0, 0]
        area = max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])
        best = max(best, (int(confidence >= strong), KIND_RANK.get(det.get("kind"), 0),
                          int(det.get("found_by") != "crop"), confidence * min(area, 0.1)))
    return best


def cover_picture(pictures: list[dict[str, Any]], strong: float = 0.45, floor: float = 0.25,
                  kinds: set[str] | None = None) -> dict[str, Any] | None:
    def rank(picture: dict[str, Any]) -> tuple[int, int, int, float]:
        return picture_rank(picture, strong, floor, kinds)

    ranked = [p for p in pictures if p["available"] and rank(p) > (0, 0, 0, 0.0)]
    return max(ranked, key=rank) if ranked else None


def _activity_look(row: Any, settings: Any) -> dict[str, Any]:
    raw = _loads(row["present_json"], {})
    present = raw if isinstance(raw, dict) else {"kinds": raw}
    spot_boxes = [box for box in present.get("spot_boxes") or () if isinstance(box, list) and len(box) == 4]

    def at_spot(box: Any) -> bool:
        if not isinstance(box, list) or len(box) != 4:
            return False
        return any(all(abs(float(a) - float(b)) < 0.002 for a, b in zip(box, spot)) for spot in spot_boxes)

    detections = []
    for det in _loads(row["detections_json"], []):
        detections.append({
            "label": det.get("label", ""),
            "kind": settings.kind_of(det.get("label", "")),
            "confidence": float(det.get("confidence") or 0.0),
            "out_of_zone": not det.get("reporting", True),
            "at_spot": at_spot(det.get("box")),
            "crop_unbacked": det.get("ignored") == "crop_unbacked",
        })
    return {
        "t": row["t"], "seq": row["seq"], "outcome": row["outcome"], "source": row["source"],
        "role": row["role"], "crop": bool(row["crop"]),
        "present": list(present.get("kinds") or []),
        "at_spot": int(present.get("at_spot") or 0),
        "weak_refused": bool(present.get("weak_refused")),
        "still": bool(present.get("still")),
        "detections": detections,
    }


def create_shadow_run_router(deps: ShadowRunRouteDependencies) -> APIRouter:
    router = APIRouter(prefix="/api/shadow-run")

    def runtime() -> tuple[Any, Any, dict[str, str]]:
        config = deps.get_config()
        if not getattr(getattr(config, "shadow_run", None), "enabled", False):
            raise HTTPException(status_code=404, detail="Shadow run is off")
        with manager_generation_lease(deps.manager_access, deps.manager_lock, deps.get_manager) as manager:
            active = getattr(manager, "shadow_run", None)
            main_db = getattr(getattr(manager, "events", None), "db_path", None)
        if active is None:
            raise HTTPException(status_code=503, detail="Shadow run is not running")
        names = {camera.id: camera.name for camera in getattr(config, "cameras", ()) or ()}
        return active, main_db, names

    def stretches_between(store, start: float, end: float) -> list[dict[str, Any]]:
        rows = store.rows(
            "select * from shadow_stretches where opened_t < ? and coalesce(closed_t, ?) >= ? order by opened_t",
            (end, time.time(), start),
        )
        return [_stretch_payload(row) for row in rows]

    def pictures_for(store, stretch_ids: list[str]) -> list[dict[str, Any]]:
        if not stretch_ids:
            return []
        marks = ",".join("?" for _ in stretch_ids)
        rows = store.rows(f"select * from shadow_pictures where stretch_id in ({marks}) order by t", tuple(stretch_ids))
        return [_picture_payload(row) for row in rows]

    def incident_cards(store, stretches: list[dict[str, Any]], names: dict[str, str],
                       settings: Any = None) -> dict[str, dict[str, Any]]:
        strong = float(getattr(settings, "strong_confidence", 0.45))
        floor = float(getattr(settings, "floor_confidence", 0.25))
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for stretch in stretches:
            if stretch["incident_id"] and not stretch["movement"]:
                grouped[stretch["incident_id"]].append(stretch)
        pictures = pictures_for(store, [s["id"] for s in stretches if s["incident_id"] in grouped])
        by_stretch: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for picture in pictures:
            by_stretch[picture["stretch_id"]].append(picture)
        cards = {}
        for incident_id, members in grouped.items():
            members.sort(key=lambda s: s["opened_t"])
            parts: list[dict[str, Any]] = []
            for stretch in members:
                kinds = [k for k in ("vehicle", "person", "animal") if k in stretch["kinds"]]
                existing = next((p for p in parts if p["camera"] == stretch["camera"]), None)
                if existing is None:
                    parts.append({"camera": stretch["camera"], "camera_name": names.get(stretch["camera"], stretch["camera"]),
                                  "kinds": kinds, "doorbell": stretch["doorbell"]})
                else:
                    existing["kinds"] += [k for k in kinds if k not in existing["kinds"]]
            closed = [s["closed_t"] for s in members if s["closed_t"] is not None]
            # The incident is still going only while one of its parts is open;
            # a part that reached 10 minutes handed over to its follow-on.
            if any(s["closed_t"] is None for s in members):
                status = "still going"
            elif any(s["status"] == "incomplete" for s in members):
                status = "incomplete"
            else:
                status = ""
            cover = cover_picture([p for s in members for p in by_stretch.get(s["id"], [])], strong, floor,
                                  {kind for s in members for kind in s["kinds"]})
            cards[incident_id] = {
                "id": incident_id,
                # Dated from first sight; the decision time is kept beside it.
                "start": min(s["seen_t"] for s in members),
                "decided": members[0]["opened_t"],
                "end": max(closed) if closed and status != "still going" else None,
                "parts": parts,
                "status": status,
                "stretch_ids": [s["id"] for s in members],
                "cover_picture_id": cover["id"] if cover else None,
                # The cover's stored size and detections, so the page can draw its boxes.
                "cover": {"id": cover["id"], "width": cover["width"], "height": cover["height"],
                          "detections": cover["detections"]} if cover else None,
                "follow_ons": sum(1 for s in members if s["follow_on"]),
            }
        return cards

    def parked_bands(store, start: float, end: float) -> list[dict[str, Any]]:
        rows = store.rows(
            "select camera, t, event, spot_json from shadow_spot_events where t < ? and t >= ? order by t",
            (end, start - 3 * 86400),
        )
        open_bands: dict[tuple[str, int], dict[str, Any]] = {}
        bands = []
        for row in rows:
            spot = _loads(row["spot_json"], {})
            if spot.get("kind") != "vehicle":
                continue
            key = (row["camera"], int(spot.get("id") or 0))
            if row["event"] == "promoted" and spot.get("status") == "standing":
                open_bands[key] = {"camera": row["camera"], "start": float(spot.get("became_t") or row["t"]),
                                   "end": None, "box": (spot.get("boxes") or {}).get("colour") or next(iter((spot.get("boxes") or {}).values()), None),
                                   "ended_by": None}
            elif row["event"] in ("departed", "forgotten") and key in open_bands:
                band = open_bands.pop(key)
                band["end"] = row["t"]
                band["ended_by"] = row["event"]
                bands.append(band)
        bands.extend(open_bands.values())
        return [b for b in bands if (b["end"] is None or b["end"] >= start) and b["start"] < end]

    @router.get("/day")
    def get_day(day: str | None = Query(default=None), time_zone: str | None = Query(default=None)) -> dict[str, Any]:
        active, main_db, names = runtime()
        selected = _day(day)
        tz = _zone(time_zone)
        start, end = day_bounds(selected, tz)
        store = active.store
        stretches = stretches_between(store, start, end)
        sounds = [
            {"t": row["t"], "incident_id": row["incident_id"], "causes": _loads(row["causes_json"], [])}
            for row in store.rows("select * from shadow_sounds where t>=? and t<? order by t", (start, end))
        ]
        gaps = [
            {"camera": row["camera"], "start": row["start_t"], "end": row["end_t"], "reason": row["reason"]}
            for row in store.rows(
                "select * from shadow_gaps where start_t < ? and coalesce(end_t, ?) >= ? order by start_t",
                (end, time.time(), start),
            )
        ]
        real = read_real_incidents(main_db, start, end)
        today = [{"incident_id": i, "camera": c, "start": s, "end": e} for i, c, s, e in (real or [])]
        report = build_report(store, selected, active.settings, real=real, tz=tz)
        cameras: list[str] = sorted(
            set(names) | {str(s["camera"]) for s in stretches} | {str(t["camera"]) for t in today}
            | {str(g["camera"]) for g in gaps}
        )
        return {
            "day": selected.isoformat(),
            "start": start,
            "end": end,
            "cameras": [{"id": camera, "name": names.get(camera, camera)} for camera in cameras],
            "stretches": stretches,
            "incidents": list(incident_cards(store, stretches, names, active.settings).values()),
            "sounds": sounds,
            "parked": parked_bands(store, start, end),
            "gaps": gaps,
            "today": today,
            "today_available": real is not None,
            "totals": {
                **summary(report),
                "today_incidents": report["comparison"].get("real_incidents") if report["comparison"].get("available") else None,
                "shadow_incidents": report["incidents"]["opened"],
                "alerts_sent": None,
                "alerts_note": ALERTS_NOTE,
                "pictures": report["pictures"],
            },
        }

    @router.get("/pairs")
    def get_pairs(day: str | None = Query(default=None), time_zone: str | None = Query(default=None)) -> dict[str, Any]:
        active, main_db, names = runtime()
        selected = _day(day)
        start, end = day_bounds(selected, _zone(time_zone))
        store = active.store
        stretches = stretches_between(store, start, end)
        now = time.time()
        shadow_rows = [
            # Paired from first sight, as the cards are dated.
            (s["incident_id"], s["camera"], s["seen_t"], s["closed_t"] or now)
            for s in stretches if s["incident_id"] and not s["movement"]
        ]
        real_or_none = read_real_incidents(main_db, start, end)
        real = real_or_none or []
        pairs = pair_incidents(real, shadow_rows, active.settings)
        cards = incident_cards(store, stretches, names, active.settings)
        attach_verdicts(pairs, store.verdicts())
        for pair in pairs:
            for side in pair["shadow"]:
                side["card"] = cards.get(side["id"])
        s = active.settings
        return {
            "day": selected.isoformat(),
            "pairs": pairs,
            "today_available": real_or_none is not None,
            "thresholds": {
                "pair_slack_s": s.pair_slack_s,
                "pair_duration_ratio": s.pair_duration_ratio,
                "pair_duration_min_diff_s": s.pair_duration_min_diff_s,
            },
        }

    @router.get("/stretches/{stretch_id}")
    def get_stretch(stretch_id: str) -> dict[str, Any]:
        active, _main_db, names = runtime()
        store = active.store
        rows = store.rows("select * from shadow_stretches where id=?", (stretch_id,))
        if not rows:
            raise HTTPException(status_code=404, detail="No such stretch")
        stretch = _stretch_payload(rows[0])
        until = stretch["closed_t"] or time.time()
        looks = [
            {
                "t": row["t"], "seq": row["seq"], "status": row["status"], "outcome": row["outcome"],
                "source": row["source"], "crop": bool(row["crop"]), "late": bool(row["late"]),
                "motion": bool(row["motion"]), "light": row["light"], "role": row["role"],
                "present": _loads(row["present_json"], {}).get("kinds", []) if row["present_json"].startswith("{") else _loads(row["present_json"], []),
                "at_spot": int(_loads(row["present_json"], {}).get("at_spot", 0)) if row["present_json"].startswith("{") else 0,
                "detections": _loads(row["detections_json"], []),
                "in_stretch": row["stretch_id"] == stretch_id,
                # Stored looks round t to 3 decimals; the stretch keeps it unrounded.
                "opening": any(
                    int(seq) == row["seq"] and abs(float(t) - row["t"]) < 0.002
                    for t, seq in stretch["opening_looks"]
                ),
            }
            for row in store.rows(
                "select * from shadow_looks where camera=? and t >= ? and t <= ? order by t, seq",
                (stretch["camera"], stretch["opened_t"] - 12.0, until + 2.0),
            )
        ]
        siblings = [
            _stretch_payload(row) for row in store.rows(
                "select * from shadow_stretches where incident_id=? and id != ? order by opened_t",
                (stretch["incident_id"], stretch_id),
            )
        ] if stretch["incident_id"] else []
        return {
            "stretch": stretch,
            "camera_name": names.get(stretch["camera"], stretch["camera"]),
            "looks": looks,
            "pictures": pictures_for(store, [stretch_id]),
            "siblings": siblings,
        }

    @router.get("/incidents/{incident_id}")
    def get_incident(incident_id: str) -> dict[str, Any]:
        active, _main_db, names = runtime()
        store = active.store
        rows = store.rows("select * from shadow_incidents where id=?", (incident_id,))
        if not rows:
            raise HTTPException(status_code=404, detail="No such incident")
        stretches = [
            _stretch_payload(row)
            for row in store.rows("select * from shadow_stretches where incident_id=? order by opened_t", (incident_id,))
        ]
        sounds = [
            {"t": row["t"], "causes": _loads(row["causes_json"], [])}
            for row in store.rows("select * from shadow_sounds where incident_id=? order by t", (incident_id,))
        ]
        return {
            "incident": {"id": rows[0]["id"], "start": rows[0]["start_t"], "closed": rows[0]["closed_t"],
                         "cameras": _loads(rows[0]["cameras_json"], [])},
            "card": incident_cards(store, stretches, names, active.settings).get(incident_id),
            "stretches": stretches,
            "sounds": sounds,
            "pictures": pictures_for(store, [s["id"] for s in stretches]),
        }

    @router.get("/cameras/{camera}/activity")
    def get_camera_activity(
        camera: str,
        start: float = Query(...),
        end: float = Query(...),
    ) -> dict[str, Any]:
        """What the shadow run recorded on one camera between start and end.

        For a pair only today's system has: its triggers, gaps, sweeps and
        looks, and one line saying why no stretch opened.
        """
        if not end > start:
            raise HTTPException(status_code=422, detail="end must be after start")
        if end - start > ACTIVITY_MAX_S:
            raise HTTPException(status_code=422, detail="At most two hours at a time")
        active, _main_db, names = runtime()
        store = active.store
        settings = active.settings
        look_rows = store.rows(
            "select * from shadow_looks where camera=? and t >= ? and t <= ? order by t, seq limit ?",
            (camera, start, end, ACTIVITY_MAX_LOOKS + 1),
        )
        trigger_rows = store.rows(
            "select t, source, absorbed from shadow_triggers where camera=? and t >= ? and t <= ? order by t limit ?",
            (camera, start, end, ACTIVITY_MAX_ROWS + 1),
        )
        sweep_rows = store.rows(
            "select t from shadow_windows where camera=? and outcome='sweep' and t >= ? and t <= ? order by t limit ?",
            (camera, start, end, ACTIVITY_MAX_ROWS + 1),
        )
        gap_rows = store.rows(
            "select start_t, end_t, reason from shadow_gaps where camera=? and start_t <= ? "
            "and coalesce(end_t, ?) >= ? order by start_t limit ?",
            (camera, end, time.time(), start, ACTIVITY_MAX_ROWS + 1),
        )
        looks = [_activity_look(row, settings) for row in look_rows[:ACTIVITY_MAX_LOOKS]]
        triggers = [{"t": row["t"], "source": row["source"], "absorbed": bool(row["absorbed"])}
                    for row in trigger_rows[:ACTIVITY_MAX_ROWS]]
        sweeps = [{"t": row["t"]} for row in sweep_rows[:ACTIVITY_MAX_ROWS]]
        gaps = [{"start": row["start_t"], "end": row["end_t"], "reason": row["reason"]}
                for row in gap_rows[:ACTIVITY_MAX_ROWS]]
        return {
            "camera": camera,
            "camera_name": names.get(camera, camera),
            "start": start,
            "end": end,
            "floor_confidence": settings.floor_confidence,
            "strong_confidence": settings.strong_confidence,
            "triggers": triggers,
            "gaps": gaps,
            "sweeps": sweeps,
            "looks": looks,
            "truncated": (len(look_rows) > ACTIVITY_MAX_LOOKS or len(trigger_rows) > ACTIVITY_MAX_ROWS
                          or len(sweep_rows) > ACTIVITY_MAX_ROWS or len(gap_rows) > ACTIVITY_MAX_ROWS),
            "reason": explain_missed(triggers, gaps, sweeps, looks, settings),
        }

    @router.get("/pictures/{picture_id}")
    def get_picture(picture_id: int, request: Request):
        active, _main_db, _names = runtime()
        row = active.store.picture(picture_id)
        if row is None or not row["path"]:
            raise HTTPException(status_code=404, detail="No such picture")
        root = Path(active.picture_dir).resolve()
        path = Path(row["path"]).resolve()
        if root not in path.parents or not path.is_file():
            raise HTTPException(status_code=404, detail="No such picture")
        return revalidated_image_response(path, "image/jpeg", request)

    @router.get("/live")
    def get_live() -> dict[str, Any]:
        active, _main_db, names = runtime()
        live = active.live()
        stretches = [dict(stretch) for stretch in live.get("stretches") or []]
        firsts = {}
        ids = [s["id"] for s in stretches]
        if ids:
            marks = ",".join("?" for _ in ids)
            for row in active.store.rows(
                f"select id, stretch_id from shadow_pictures where key='first' and path is not null and stretch_id in ({marks})",
                tuple(ids),
            ):
                firsts[row["stretch_id"]] = row["id"]
        for stretch in stretches:
            stretch["camera_name"] = names.get(stretch["camera"], stretch["camera"])
            stretch["first_picture_id"] = firsts.get(stretch["id"])
            stretch["status"] = stretch_status(stretch)
        return {"at": live.get("at"), "stretches": stretches, "incidents": live.get("incidents") or [],
                "running": bool(active.status().get("running"))}

    @router.post("/verdicts")
    def post_verdict(body: VerdictRequest) -> dict[str, Any]:
        active, _main_db, _names = runtime()
        active.store.set_verdict(body.pair_key, body.verdict, body.note.strip(), body.members)
        return {"pair_key": body.pair_key, "verdict": None if body.verdict == "clear" else body.verdict,
                "note": body.note.strip(), "updated_t": time.time(), "carried": False, "superseded": 0}

    return router


__all__ = ["create_shadow_run_router", "ShadowRunRouteDependencies", "stretch_status"]
