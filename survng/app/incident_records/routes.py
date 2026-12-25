"""The review page's API (administrators only, behind ``incident_records.enabled``).

Every route answers 404 while incident records are off and 503 while they
are on but not running. Reads only, except the owner's marks (Done, Keep,
"Done to here"), which are stored in the records file. Days follow the time
zone the page sends (SurvNG's configured zone, as on the comparison page).
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ..image_cache import revalidated_image_response
from ..manager_access import ManagerAccessCoordinator, manager_generation_lease


class MarkRequest(BaseModel):
    mark: str = Field(pattern=r"^(done|keep|clear)$")


class DoneToRequest(BaseModel):
    t: float = Field(gt=0)


@dataclass
class IncidentRecordsRouteDependencies:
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


def day_of(t: float, zone) -> str:
    return datetime.fromtimestamp(float(t), zone).date().isoformat()


def day_start(day: str, zone) -> float:
    return datetime.fromisoformat(day).replace(tzinfo=zone).timestamp() if zone else \
        datetime.fromisoformat(day).timestamp()


def _loads(text: Any, default: Any) -> Any:
    try:
        return json.loads(text) if text else default
    except (TypeError, ValueError):
        return default


def _same_parts(a: list[dict[str, Any]], b: list[dict[str, Any]]) -> bool:
    def shape(parts):
        return sorted((p["camera"], tuple(sorted(p["kinds"])), tuple(p["zones"])) for p in parts)
    return shape(a) == shape(b)


def create_incident_records_router(deps: IncidentRecordsRouteDependencies) -> APIRouter:
    router = APIRouter(prefix="/api/incident-records")

    def records() -> tuple[Any, dict[str, str], Path]:
        config = deps.get_config()
        if not getattr(getattr(config, "incident_records", None), "enabled", False):
            raise HTTPException(status_code=404, detail="Incident records are off")
        with manager_generation_lease(deps.manager_access, deps.manager_lock, deps.get_manager) as manager:
            shadow = getattr(manager, "shadow_run", None)
            active = getattr(shadow, "records", None)
            shadow_pictures = Path(getattr(shadow, "picture_dir", "") or "")
        if active is None:
            raise HTTPException(status_code=503, detail="Incident records are not running")
        names = {camera.id: camera.name for camera in getattr(config, "cameras", ()) or ()}
        return active, names, shadow_pictures

    def parts_of(store, ids: list[str]) -> dict[str, list[dict[str, Any]]]:
        if not ids:
            return {}
        marks = ",".join("?" for _ in ids)
        out: dict[str, list[dict[str, Any]]] = {}
        for row in store.rows(f"select * from record_stretches where incident_id in ({marks}) order by start_t", tuple(ids)):
            out.setdefault(row["incident_id"], []).append({
                "id": row["id"], "camera": row["camera"], "start_t": row["start_t"], "end_t": row["end_t"],
                "state": row["state"], "kinds": _loads(row["kinds_json"], {}),
                "start_facts": _loads(row["start_facts_json"], {}), "end_facts": _loads(row["end_facts_json"], {}),
                "zones": _loads(row["zones_json"], []), "fact_line": row["fact_line"],
                "flags": _loads(row["flags_json"], []), "presses": row["presses"], "follow_on": bool(row["follow_on"]),
            })
        return out

    def covers_of(store, ids: list[int]) -> dict[int, dict[str, Any]]:
        """Each cover's stored size and detections, so the page can draw its boxes."""
        ids = [int(i) for i in ids if i is not None]
        if not ids:
            return {}
        marks = ",".join("?" for _ in ids)
        out = {}
        for row in store.rows(f"select id, width, height, path, kept_path, detections_json from record_pictures "
                              f"where id in ({marks})", tuple(ids)):
            out[int(row["id"])] = {"id": int(row["id"]), "width": row["width"], "height": row["height"],
                                   "detections": _loads(row["detections_json"], [])}
        return out

    def card(root, follow_ons: list, parts: dict[str, list[dict[str, Any]]], names: dict[str, str], zone,
             covers: dict[int, dict[str, Any]] | None = None) -> dict[str, Any]:
        chain = [root] + follow_ons
        cameras: list[dict[str, Any]] = []
        for record in chain:
            for entry in _loads(record["cameras_json"], []):
                found = next((c for c in cameras if c["camera"] == entry["camera"]), None)
                if found is None:
                    cameras.append({"camera": entry["camera"], "name": names.get(entry["camera"], entry["camera"]),
                                    "kinds": list(entry["kinds"])})
                else:
                    found["kinds"] += [k for k in entry["kinds"] if k not in found["kinds"]]
        open_ = any(record["state"] == "open" for record in chain)
        ends = [record["end_t"] for record in chain if record["end_t"] is not None]
        same_since = None
        if follow_ons and all(_same_parts(parts.get(f["id"], []), [p for p in parts.get(root["id"], [])
                                                                   if p["camera"] in {q["camera"] for q in parts.get(f["id"], [])}])
                              for f in follow_ons):
            same_since = follow_ons[0]["start_t"]
        last = max([record["start_t"] for record in chain] + ends)
        return {
            "type": "incident", "id": root["id"], "t": root["start_t"], "day": day_of(root["start_t"], zone),
            "start_t": root["start_t"], "end_t": None if open_ else (max(ends) if ends else None),
            "last_t": last, "still_going": open_, "cameras": cameras,
            "kinds": _loads(root["kinds_json"], []), "follow_ons": len(follow_ons), "same_kinds_since": same_since,
            "cover_picture_id": root["cover_picture_id"], "mark": root["mark"], "presses": root["presses"],
            "cover": (covers or {}).get(root["cover_picture_id"]),
            "sounds": root["last_sound_n"], "movement": bool(root["movement"]),
        }

    @router.get("/list")
    def get_list(
        before: float | None = Query(default=None),
        limit: int = Query(default=60, ge=1, le=500),
        movement: bool = Query(default=False),
        time_zone: str | None = Query(default=None),
    ) -> dict[str, Any]:
        active, names, _ = records()
        store = active.store
        zone = _zone(time_zone)
        limit = min(limit, active.settings.list_limit_max)
        edge = float(before) if before is not None else 1e18
        movement_clause = "" if movement else "and movement=0"
        roots = store.rows(
            f"select * from record_incidents where follow_on_of is null {movement_clause} and start_t < ? "
            "order by start_t desc limit ?", (edge, limit),
        )
        root_ids = [row["id"] for row in roots]
        follow: dict[str, list] = {}
        if root_ids:
            marks = ",".join("?" for _ in root_ids)
            for row in store.rows(
                f"select * from record_incidents where follow_on_of in ({marks}) order by start_t", tuple(root_ids)
            ):
                follow.setdefault(row["follow_on_of"], []).append(row)
        parts = parts_of(store, root_ids + [r["id"] for rows in follow.values() for r in rows])
        covers = covers_of(store, [root["cover_picture_id"] for root in roots])
        rows = [card(root, follow.get(root["id"], []), parts, names, zone, covers) for root in roots]
        for row in store.rows("select * from record_gaps where start_t < ? order by start_t desc limit ?", (edge, limit)):
            rows.append({"type": "gap", "t": row["start_t"], "day": day_of(row["start_t"], zone),
                         "camera": row["camera"], "name": names.get(row["camera"], row["camera"]),
                         "start_t": row["start_t"], "end_t": row["end_t"], "reason": row["reason"]})
        for row in store.rows("select * from record_staying where start_t < ? order by start_t desc limit ?", (edge, limit)):
            rows.append({"type": "staying", "t": row["start_t"], "day": day_of(row["start_t"], zone),
                         "camera": row["camera"], "name": names.get(row["camera"], row["camera"]),
                         "start_t": row["start_t"], "end_t": row["end_t"]})
        rows.sort(key=lambda r: r["t"], reverse=True)
        more = len(rows) > limit
        rows = rows[:limit]
        now = time.time()
        today = day_of(now, zone)
        not_done = store.rows(
            "select count(*) n, sum(case when start_t >= ? then 1 else 0 end) today from record_incidents "
            "where follow_on_of is null and movement=0 and mark=''", (day_start(today, zone),),
        )[0]
        return {
            "revision": store.revision(), "now": now, "today": today,
            "done_to_t": store.state("done_to_t"),
            "not_done": int(not_done["n"] or 0), "not_done_today": int(not_done["today"] or 0),
            "rows": rows, "next_before": rows[-1]["t"] if more and rows else None,
        }

    @router.get("/incidents/{incident_id}")
    def get_incident(incident_id: str) -> dict[str, Any]:
        active, names, _ = records()
        store = active.store
        found = store.rows("select id, follow_on_of from record_incidents where id=?", (incident_id,))
        if not found:
            raise HTTPException(status_code=404, detail="No such incident")
        root_id = found[0]["follow_on_of"] or found[0]["id"]
        chain = store.rows(
            "select * from record_incidents where id=? or follow_on_of=? order by start_t", (root_id, root_id))
        ids = [row["id"] for row in chain]
        parts = parts_of(store, ids)
        marks = ",".join("?" for _ in ids)
        pictures: dict[str, list[dict[str, Any]]] = {}
        for row in store.rows(f"select * from record_pictures where incident_id in ({marks}) order by t, n", tuple(ids)):
            available = bool((row["kept_path"] and Path(row["kept_path"]).is_file()) or (row["path"] and Path(row["path"]).is_file()))
            pictures.setdefault(row["stretch_id"], []).append({
                "id": row["id"], "role": row["role"], "n": row["n"], "t": row["t"], "width": row["width"],
                "height": row["height"], "light": row["light"], "available": available, "kept": bool(row["kept_path"]),
                "detections": _loads(row["detections_json"], []),
            })
        cameras: dict[str, dict[str, Any]] = {}
        for record in chain:
            for part in parts.get(record["id"], []):
                entry = cameras.setdefault(part["camera"], {"camera": part["camera"],
                                                            "name": names.get(part["camera"], part["camera"]), "parts": []})
                entry["parts"].append(dict(part, pictures=pictures.get(part["id"], [])))
        root = next(row for row in chain if row["id"] == root_id)
        return {
            "id": root_id, "start_t": root["start_t"],
            "end_t": None if any(r["state"] == "open" for r in chain) else max(r["end_t"] or 0 for r in chain),
            "still_going": any(r["state"] == "open" for r in chain), "movement": bool(root["movement"]),
            "kinds": _loads(root["kinds_json"], []), "mark": root["mark"], "marked_t": root["marked_t"],
            "revision": root["revision"], "follow_ons": [r["id"] for r in chain if r["id"] != root_id],
            "cameras": sorted(cameras.values(), key=lambda c: c["parts"][0]["start_t"]),
            "sounds": [{"n": row["n"], "t": row["t"]} for row in store.rows(
                "select n, t from record_sounds where incident_id=? order by n", (root_id,))],
            "keep_spans": [{"camera": row["camera"], "name": names.get(row["camera"], row["camera"]),
                            "start_t": row["start_t"], "end_t": row["end_t"], "why": row["why"]}
                           for row in store.rows(f"select * from record_keep_spans where incident_id in ({marks}) "
                                                 "order by camera, start_t", tuple(ids))],
            "keep_pins_nothing": True,
        }

    @router.get("/pictures/{picture_id}")
    def get_picture(picture_id: int, request: Request):
        active, _names, shadow_pictures = records()
        rows = active.store.rows("select path, kept_path from record_pictures where id=?", (int(picture_id),))
        if not rows:
            raise HTTPException(status_code=404, detail="No such picture")
        roots = [Path(active.store.picture_dir).resolve()]
        if str(shadow_pictures):
            roots.append(shadow_pictures.resolve())
        for candidate in (rows[0]["kept_path"], rows[0]["path"]):
            if not candidate:
                continue
            path = Path(candidate).resolve()
            if any(root in path.parents for root in roots) and path.is_file():
                return revalidated_image_response(path, "image/jpeg", request)
        raise HTTPException(status_code=404, detail="No such picture")

    @router.post("/incidents/{incident_id}/mark")
    def post_mark(incident_id: str, body: MarkRequest) -> dict[str, Any]:
        active, _names, _ = records()
        result = active.store.set_mark(incident_id, "" if body.mark == "clear" else body.mark)
        if result is None:
            raise HTTPException(status_code=404, detail="No such incident")
        return result

    @router.post("/done-to-here")
    def post_done_to(body: DoneToRequest) -> dict[str, Any]:
        active, _names, _ = records()
        changed = active.store.done_to(body.t)
        return {"done": changed, "done_to_t": active.store.state("done_to_t")}

    return router


__all__ = ["create_incident_records_router", "IncidentRecordsRouteDependencies"]
