"""Keeps incident records in step with the shadow run.

The shadow runtime calls ``sync_batch`` after each successful write of its
own store, with the engine records it just wrote; at start it calls
``rebuild``. Both read the shadow store's rows (the engine's output, as
written) and project them, so a rebuild and the incremental updates give the
same records. Neither ever overwrites a mark or deletes a record: records go
only through ``prune``, on the shadow run's daily schedule.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

from .project import project_incident, project_movement, staying_rows
from .settings import RecordSettings
from .store import RecordStore


def _row(row: Any) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


def _stretch(row: Any) -> dict[str, Any]:
    record = json.loads(row["record_json"] or "{}")
    record.update({key: row[key] for key in ("id", "camera", "incident_id", "opened_t", "closed_t",
                                              "last_presence_t", "end_reason", "fact_line")})
    record["movement"] = bool(row["movement"])
    record["follow_on"] = bool(row["follow_on"])
    record["zone_not_checked"] = bool(row["zone_not_checked"])
    return record


class IncidentRecords:
    def __init__(self, database_dir: Path | str, settings: RecordSettings | None = None, *,
                 shadow_settings: Any = None) -> None:
        self.settings = settings or RecordSettings()
        self.shadow_settings = shadow_settings
        self.store = RecordStore(database_dir)

    # ------------------------------------------------------------ helpers
    @property
    def _strong(self) -> float:
        return float(getattr(self.shadow_settings, "strong_confidence", 0.45))

    @property
    def _floor(self) -> float:
        return float(getattr(self.shadow_settings, "floor_confidence", 0.25))

    def keep_days(self) -> int:
        return int(self.settings.keep_days or getattr(self.shadow_settings, "store_keep_days", 30))

    def _contexts(self, shadow: Any, stretches: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Per part: the widest look, and whether the camera was waking when it opened."""
        out: dict[str, dict[str, Any]] = {}
        waking_s = self.settings.camera_waking_s
        for stretch in stretches:
            opened = float(stretch["opened_t"])
            until = stretch.get("closed_t")
            looks = shadow.rows(
                "select max(width) w from shadow_looks where camera=? and t >= ? and t <= ? and outcome='counted' "
                "and source != 'ring'",
                (stretch["camera"], opened, float(until) if until is not None else 1e18),
            )
            width = looks[0]["w"] if looks else None
            gap = shadow.rows(
                "select 1 from shadow_gaps where camera=? and end_t is not null and end_t <= ? and end_t >= ? limit 1",
                (stretch["camera"], opened, opened - waking_s),
            )
            lights = [row["light"] for row in shadow.rows(
                "select light from shadow_looks where camera=? and t >= ? and t <= ? and outcome='counted' order by t",
                (stretch["camera"], opened - waking_s, opened),
            )]
            switched = len(set(lights)) > 1
            out[stretch["id"]] = {"max_width": width, "waking": bool(gap) or switched}
        return out

    def _project_incident(self, shadow: Any, incident_id: str) -> dict[str, Any] | None:
        rows = shadow.rows("select * from shadow_incidents where id=?", (incident_id,))
        stretches = [_stretch(row) for row in shadow.rows(
            "select * from shadow_stretches where incident_id=? order by opened_t", (incident_id,))]
        stretches = [s for s in stretches if not s["movement"]]
        if not rows or not stretches:
            return None
        ids = [s["id"] for s in stretches]
        marks = ",".join("?" for _ in ids)
        pictures = [_row(row) for row in shadow.rows(
            f"select * from shadow_pictures where stretch_id in ({marks})", tuple(ids))]
        sounds = [_row(row) for row in shadow.rows(
            "select t, causes_json from shadow_sounds where incident_id=? order by t", (incident_id,))]
        return project_incident(_row(rows[0]), stretches, pictures, sounds, self._contexts(shadow, stretches),
                                self.settings, strong=self._strong, floor=self._floor)

    def _project_movement(self, shadow: Any, stretch_id: str) -> dict[str, Any] | None:
        rows = shadow.rows("select * from shadow_stretches where id=? and movement=1", (stretch_id,))
        if not rows:
            return None
        stretch = _stretch(rows[0])
        pictures = [_row(row) for row in shadow.rows("select * from shadow_pictures where stretch_id=?", (stretch_id,))]
        return project_movement(stretch, pictures, self._contexts(shadow, [stretch]).get(stretch_id, {}),
                                self.settings, strong=self._strong, floor=self._floor)

    def _gaps_and_staying(self, shadow: Any, since: float) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        gaps = [{"camera": row["camera"], "start_t": row["start_t"], "end_t": row["end_t"], "reason": row["reason"]}
                for row in shadow.rows("select * from shadow_gaps where coalesce(end_t, 1e18) >= ?", (since,))]
        events = [_row(row) for row in shadow.rows(
            "select camera, t, event, spot_json from shadow_spot_events where t >= ? order by t", (since,))]
        return gaps, staying_rows(events, self._strong)

    # ---------------------------------------------------------------- api
    def sync_batch(self, shadow: Any, records: Iterable[dict[str, Any]], now: float) -> int:
        """Project what this batch of engine records touched."""
        incident_ids: set[str] = set()
        stretch_ids: set[str] = set()
        movement_ids: set[str] = set()
        for record in records:
            kind = record.get("type")
            if kind == "incident":
                incident_ids.add(record["id"])
            elif kind == "stretch":
                if record.get("movement"):
                    movement_ids.add(record["id"])
                elif record.get("incident_id"):
                    incident_ids.add(record["incident_id"])
            elif kind == "sound" and record.get("incident_id"):
                incident_ids.add(record["incident_id"])
            elif kind == "picture":
                stretch_ids.add(record["stretch_id"])
        if stretch_ids:
            marks = ",".join("?" for _ in stretch_ids)
            for row in shadow.rows(
                f"select id, incident_id, movement from shadow_stretches where id in ({marks})", tuple(stretch_ids),
            ):
                if row["movement"]:
                    movement_ids.add(row["id"])
                elif row["incident_id"]:
                    incident_ids.add(row["incident_id"])
        return self._apply(shadow, incident_ids, movement_ids, since=now - self.settings.sync_lookback_s)

    def rebuild(self, shadow: Any) -> int:
        """Project everything the shadow store still holds. Upserts only: marks, Kept
        records, their picture links and keep spans are never removed."""
        incident_ids = {row["id"] for row in shadow.rows("select id from shadow_incidents")}
        movement_ids = {row["id"] for row in shadow.rows("select id from shadow_stretches where movement=1")}
        return self._apply(shadow, incident_ids, movement_ids, since=0.0)

    def _apply(self, shadow: Any, incident_ids: set[str], movement_ids: set[str], *, since: float) -> int:
        projected = [p for p in (self._project_incident(shadow, i) for i in sorted(incident_ids)) if p]
        projected += [p for p in (self._project_movement(shadow, s) for s in sorted(movement_ids)) if p]
        gaps, staying = self._gaps_and_staying(shadow, since)
        changed = self.store.upsert(projected, gaps=gaps, staying=staying)
        # A Kept incident's new pictures (a follow-on still going) are linked too.
        kept = {row["id"] for row in self.store.rows("select id from record_incidents where mark='keep'")}
        for batch in projected:
            root = batch["incidents"][0]
            root_id = root.get("follow_on_of") or root["id"]
            if root_id in kept:
                self.store.link_pictures(root_id)
        return changed

    def prune(self, now: float) -> int:
        """Called with the shadow run's daily prune: the same day boundary."""
        return self.store.prune(now - self.keep_days() * 86400, kept_stays=self.settings.kept_stays)
