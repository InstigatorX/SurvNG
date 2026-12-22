"""Incident and event read/query application boundary."""

from __future__ import annotations

import json
import logging
import math
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException, Body, Query, Request
from .event_store.scenes import SceneConflict, filter_values
from .image_cache import image_version, revalidated_image_response
from .incident_utils import snapshot_media_type
from .incident_priority_routes import IncidentPriorityFilter, register_priority_rule_routes

from .audit_ai import ai_provider_configured, motion_audit_interpretation
from .cross_camera_trace import build_cross_camera_trace
from .incident_presenter import (
    _event_row,
    _incident_list_payload,
)
from .incident_utils import (
    DEFAULT_INCIDENT_GAP_SECONDS,
    event_snapshot_path,
)
from .identity_projection import apply_incident_identities
from .incident_title_images import IncidentEvidenceLoader, cross_camera_frames, title_frame_path
from .incident_titles import IncidentTitleGenerator
from .incident_ai_review import IncidentAIReviews
from .manager import AppManager
from .manager_access import ManagerAccessCoordinator, manager_generation_lease

# Object class filter values per search: each is a sizeable SQL clause, and
# past a few hundred SQLite refuses the query (a classifier has at most 64 classes).
MAX_OBJECT_CLASS_VALUES = 128


LOGGER = logging.getLogger(__name__)


def _motion_audit_row(row: dict[str, Any], storage_dir: Path, media_storage=None) -> dict[str, Any]:
    audit = dict(row)
    try:
        features = json.loads(str(audit.pop("features_json", "{}") or "{}"))
    except (json.JSONDecodeError, TypeError):
        features = {}
    audit["features"] = features if isinstance(features, dict) else {}
    snapshot_path = str(audit.pop("snapshot_path", "") or "")
    try:
        event_snapshot_path(storage_dir, {"snapshot_path": snapshot_path}, media_storage)
        audit["has_snapshot"] = True
    except (FileNotFoundError, PermissionError):
        audit["has_snapshot"] = False
    raw_outcome = audit.get("object_detected")
    audit["object_detected"] = None if raw_outcome is None else bool(raw_outcome)
    audit["interpretation"] = motion_audit_interpretation(
        reason=audit.get("reason"),
        event_id=audit.get("event_id"),
        object_detected=audit["object_detected"],
    )
    return audit


def _with_speech(manager: Any, incidents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Add speech counts when this manager supports speech (optional enrichment)."""
    attach = getattr(manager, "attach_incident_speech", None)
    return attach(incidents) if callable(attach) else incidents


def _with_image_versions(manager: Any, incidents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Name the version of each card's picture so the browser can keep it.

    The public snapshot_path is only a marker, so the file comes from the
    private _cover_file a card carries, or from the stored observation or event
    behind the cover. The version must be of the file the cover's URL serves.
    """
    storage_dir = getattr(manager, "storage_dir", None)
    media_storage = getattr(manager, "media_storage", None)
    for incident in incidents:
        known = "_cover_file" in incident
        raw_path = str(incident.pop("_cover_file", "") or "")
        if storage_dir is None or not incident.get("snapshot_path"):
            continue
        if not known:
            observation_id = incident.get("snapshot_observation_id")
            source = (manager.events.scene_observation(str(observation_id)) if observation_id
                      else manager.events.get(int(incident.get("representative_event_id") or 0)))
            raw_path = str((source or {}).get("snapshot_path") or "")
        if not raw_path:
            continue
        try:
            incident["image_version"] = image_version(
                event_snapshot_path(storage_dir, {"snapshot_path": raw_path}, media_storage))
        except (OSError, ValueError):
            # No readable file: the card goes without a version and its picture is revalidated.
            continue
    return incidents


def _filter_incidents_by_event_type(
    incidents: list[dict[str, Any]], event_type: str
) -> list[dict[str, Any]]:
    def is_object(item: dict[str, Any]) -> bool:
        kind = item.get("kind")
        return kind == "object" if kind else bool(item.get("has_objects"))

    if event_type == "object":
        return [item for item in incidents if is_object(item)]
    if event_type == "motion":
        return [item for item in incidents if not is_object(item)]
    return incidents


def _filter_incident_summaries(
    summaries: list[dict[str, Any]],
    event_type: str,
    camera_id: str = "",
    object_label: str = "",
    zone: str = "",
) -> list[dict[str, Any]]:
    filtered = _filter_incidents_by_event_type(summaries, event_type)
    cameras = set(filter_values(camera_id))
    if cameras:
        filtered = [item for item in filtered if cameras.intersection(item.get("camera_ids", [item.get("camera_id")]))]
    wanted = set(filter_values(object_label))
    if wanted:
        filtered = [item for item in filtered if wanted.intersection(item.get("labels", []))]
    zones = set(filter_values(zone))
    if zones:
        filtered = [item for item in filtered if zones.intersection(item.get("zones", []))]
    return filtered


def _filter_incidents_by_person(
    manager: AppManager,
    incidents: list[dict[str, Any]],
    person_id: int | set[int],
) -> list[dict[str, Any]]:
    wanted = {int(person_id)} if isinstance(person_id, int) else set(person_id)
    event_ids = [
        int(event["id"])
        for incident in incidents
        for event in incident.get("events", [])
        if str(event.get("id", "")).isdigit()
    ]
    matching_event_ids = {
        int(observation["event_id"])
        for observation in manager.face_identity_observations(event_ids)
        if int(observation.get("person_id") or 0) in wanted
    }
    return [
        incident
        for incident in incidents
        if any(
            int(event.get("id") or 0) in matching_event_ids
            for event in incident.get("events", [])
        )
    ]


def _person_ids(value: int | str) -> set[int]:
    ids: set[int] = set()
    for part in str(value or "").split(","):
        part = part.strip()
        if part.isdigit() and int(part) > 0:
            ids.add(int(part))
    return ids


# Activity covers two 30-day periods at most; the row cap bounds the payload
# (about 60 bytes an incident) on very busy sites.
ACTIVITY_MAX_DAYS = 62
ACTIVITY_MAX_INCIDENTS = 60000


def _local_day_start(day: str, time_zone: str) -> tuple[datetime, str]:
    try:
        selected_zone = ZoneInfo(time_zone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="unknown timezone") from exc
    if day:
        try:
            selected_date = datetime.strptime(day, "%Y-%m-%d").date()
        except ValueError as exc:
            raise HTTPException(
                status_code=422, detail="day must use YYYY-MM-DD"
            ) from exc
    else:
        selected_date = datetime.now(selected_zone).date()
        day = selected_date.isoformat()
    return datetime.combine(selected_date, datetime.min.time(), selected_zone), day


MAX_INCIDENT_RANGE_DAYS = 31
# Incidents scanned for the people who appear in them. Past this the list of
# people is not narrowed: every named person stays offered.
PEOPLE_FACET_SCAN_LIMIT = 2000


def _local_window(day: str, start_day: str, end_day: str, time_zone: str) -> tuple[datetime, datetime, str, str]:
    """The local days asked for: one day, or start_day through end_day inclusive.

    Returns the window's start and end (exclusive) and its first and last day.
    """
    if not start_day and not end_day:
        day_start, day = _local_day_start(day, time_zone)
        return day_start, day_start + timedelta(days=1), day, day
    first, first_day = _local_day_start(start_day or end_day, time_zone)
    last, last_day = _local_day_start(end_day or start_day, time_zone)
    if last < first:
        raise HTTPException(status_code=422, detail="start_day must not be after end_day")
    if (last.date() - first.date()).days + 1 > MAX_INCIDENT_RANGE_DAYS:
        raise HTTPException(status_code=422, detail=f"a range covers at most {MAX_INCIDENT_RANGE_DAYS} days")
    # The day after, at its own midnight: a daylight-saving change keeps its hours.
    after = datetime.combine(last.date() + timedelta(days=1), datetime.min.time(), last.tzinfo)
    return first, after, first_day, last_day


def _day_counts(epochs: list[float], window_start: datetime) -> dict[str, int]:
    """Incidents per local day, by the day each starts (or the window's first day)."""
    zone = window_start.tzinfo
    first = window_start.timestamp()
    counts: dict[str, int] = {}
    for epoch in epochs:
        key = datetime.fromtimestamp(max(epoch, first), zone).date().isoformat()
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items(), reverse=True))


class IncidentQueryService:
    """Read, hydrate, and present canonical incidents for one manager generation."""

    @staticmethod
    def events(manager: AppManager, limit: int = 100) -> list[dict[str, Any]]:
        events = [_event_row(row) for row in manager.events.recent(limit)]
        wrapped = [{"events": [event]} for event in events]
        IncidentQueryService.with_faces(manager, wrapped)
        return [
            incident["events"][0]
            for incident in wrapped
            if incident.get("events")
        ]

    @staticmethod
    def recent_summaries(
        manager: AppManager, limit: int, gap_seconds: int
    ) -> list[dict[str, Any]]:
        return manager.events.list_scene_incidents(limit=limit)

    @staticmethod
    def recent_filtered_summaries(
        manager: AppManager,
        *,
        limit: int,
        offset: int,
        gap_seconds: int,
        event_type: str,
        camera_id: str = "",
        priority: str = "",
        object_label: str = "",
        zone: str = "",
    ) -> tuple[list[dict[str, Any]], bool, list[dict[str, Any]]]:
        page = manager.events.list_scene_incident_cards(limit=limit+1, offset=offset,
            event_type=event_type, camera_id=camera_id, object_label=object_label, zone=zone, priority=priority)
        # Facets are scalar metadata; unmatched frame histories are never hydrated.
        facets = manager.events.scene_incident_facets()
        return page[:limit], len(page)>limit, [facets]

    @staticmethod
    def hydrate(
        manager: AppManager, summaries: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        # Membership and retained observations are already hydrated by the store.
        return summaries

    @staticmethod
    def with_faces(
        manager: AppManager, incidents: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        event_ids = [
            int(event["id"])
            for incident in incidents
            for event in incident.get("events", [])
            if str(event.get("id", "")).isdigit()
        ]
        observations_by_event: dict[int, list[dict[str, Any]]] = {}
        for observation in manager.face_identity_observations(event_ids):
            observations_by_event.setdefault(
                int(observation["event_id"]), []
            ).append(observation)

        status_rank = {"confirmed": 0, "automatic": 1, "possible": 2, "unknown": 3}

        def summarize(observations: list[dict[str, Any]]) -> list[dict[str, Any]]:
            summaries: dict[tuple[str, int], dict[str, Any]] = {}
            for observation in observations:
                person_id = observation.get("person_id")
                candidate_id = observation.get("candidate_person_id")
                if person_id is not None:
                    review_status = str(observation.get("review_status") or "")
                    automatic = bool(
                        observation.get("auto_identified")
                        or review_status == "auto_identified"
                    )
                    status = "automatic" if automatic else "confirmed"
                    identity_id = int(person_id)
                    name = str(observation.get("person_name") or "Unknown")
                    confidence = observation.get("match_confidence")
                elif candidate_id is not None:
                    status = "possible"
                    identity_id = int(candidate_id)
                    name = str(observation.get("candidate_person_name") or "Unknown")
                    confidence = observation.get("candidate_confidence")
                else:
                    status = "unknown"
                    unknown_cluster_id = int(observation.get("unknown_cluster_id") or 0)
                    identity_id = -unknown_cluster_id if unknown_cluster_id > 0 else 0
                    name = f"Unknown Person {unknown_cluster_id}" if unknown_cluster_id > 0 else "Unknown"
                    confidence = observation.get("candidate_confidence")
                    if confidence is None:
                        confidence = observation.get("confidence")
                try:
                    score = float(confidence or 0)
                except (TypeError, ValueError):
                    score = 0.0
                if not math.isfinite(score):
                    score = 0.0
                score = max(0.0, min(1.0, score))
                unknown_cluster_id = int(observation.get("unknown_cluster_id") or 0)
                key = (
                    status,
                    identity_id
                    if status != "unknown"
                    else (-unknown_cluster_id if unknown_cluster_id > 0 else int(observation["observation_id"])),
                )
                current = summaries.get(key)
                if current is None or score > current["confidence"]:
                    summaries[key] = {
                        "observation_id": int(observation["observation_id"]),
                        "identity_id": identity_id,
                        "unknown_cluster_id": observation.get("unknown_cluster_id"),
                        "name": name,
                        "status": status,
                        "review_status": (
                            review_status
                            if person_id is not None
                            else "suggested" if candidate_id is not None else "unknown"
                        ),
                        "source": (
                            "automatic" if status == "automatic"
                            else "operator" if status == "confirmed"
                            else "recognition" if status == "possible"
                            else "cluster"
                        ),
                        "confidence": round(score, 4),
                        "candidate_count": max(
                            1,
                            int((observation.get("consensus") or {}).get("candidate_count") or 1),
                        ),
                        "agreement_count": max(
                            0,
                            int((observation.get("consensus") or {}).get("agreement_count") or 0),
                        ),
                    }
            return sorted(
                summaries.values(),
                key=lambda face: (
                    status_rank[face["status"]],
                    -face["confidence"],
                    face["name"].lower(),
                ),
            )

        for incident in incidents:
            incident_observations: list[dict[str, Any]] = []
            for event in incident.get("events", []):
                event_observations = observations_by_event.get(
                    int(event.get("id") or 0), []
                )
                event["faces"] = summarize(event_observations)
                incident_observations.extend(event_observations)
            incident["faces"] = summarize(incident_observations)
        return apply_incident_identities(incidents)

    def incidents(
        self, manager: AppManager, limit: int = 200, gap_seconds: int = DEFAULT_INCIDENT_GAP_SECONDS
    ) -> list[dict[str, Any]]:
        bounded_limit = max(1, min(limit, 200))
        bounded_gap = max(5, min(gap_seconds, 300))
        summaries = self.recent_summaries(manager, bounded_limit, bounded_gap)
        return _with_speech(manager, self.with_faces(manager, self.hydrate(manager, summaries)))

    def feed(
        self,
        manager: AppManager,
        *,
        event_type: str = "object",
        camera_id: str = "",
        priority: str = "",
        object_label: str = "",
        zone: str = "",
        limit: int = 18,
        offset: int = 0,
        gap_seconds: int = DEFAULT_INCIDENT_GAP_SECONDS,
    ) -> dict[str, Any]:
        bounded_limit = max(1, min(limit, 100))
        bounded_offset = max(0, min(offset, 100_000))
        bounded_gap = max(5, min(gap_seconds, 300))
        page, has_more, scanned = self.recent_filtered_summaries(
            manager,
            limit=bounded_limit,
            offset=bounded_offset,
            gap_seconds=bounded_gap,
            event_type=event_type,
            camera_id=camera_id,
            object_label=object_label,
            zone=zone,
            priority=priority,
        )
        facets = {
            "camera_ids": sorted(
                {
                    str(camera)
                    for item in scanned
                    for camera in item.get("camera_ids", [item.get("camera_id")]) if camera
                }
            ),
            "labels": sorted(
                {
                    str(label)
                    for item in scanned
                    for label in item.get("labels", [])
                    if label
                }
            ),
            "zones": sorted(
                {
                    str(item_zone)
                    for item in scanned
                    for item_zone in item.get("zones", [])
                    if item_zone
                }
            ),
        }
        return {
            "items": _with_image_versions(manager, _with_speech(manager, [_incident_list_payload(item) for item in page])),
            "limit": bounded_limit,
            "offset": bounded_offset,
            "has_more": has_more,
            "facets": facets,
        }

    def detail(
        self,
        manager: AppManager,
        event_ids: str,
        gap_seconds: int = DEFAULT_INCIDENT_GAP_SECONDS,
    ) -> dict[str, Any]:
        try:
            requested_ids = list(
                dict.fromkeys(
                    int(value.strip())
                    for value in event_ids.split(",")
                    if value.strip()
                )
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=422, detail="event_ids must be comma-separated integers"
            ) from exc
        if (
            not requested_ids
            or len(requested_ids) > 200
            or any(event_id <= 0 for event_id in requested_ids)
        ):
            raise HTTPException(
                status_code=422,
                detail="event_ids must contain 1 to 200 positive integers",
            )

        incidents = [manager.events.scene_incident(event_id=event_id) for event_id in requested_ids]
        if any(item is None for item in incidents):
            raise HTTPException(status_code=404, detail="incident events were not found")
        ids = {item["id"] for item in incidents}
        if len(ids) != 1:
            raise HTTPException(status_code=422, detail={"message": "events belong to multiple incidents", "incident_ids": sorted(ids)})
        return _with_speech(manager, self.with_faces(manager, [incidents[0]]))[0]

    @staticmethod
    def search(
        manager: AppManager,
        *,
        day: str = "",
        time_zone: str = "America/New_York",
        camera_id: str = "",
        priority: str = "",
        event_type: str = "motion",
        object_label: str = "",
        zone: str = "",
        person_id: int | str = 0,
        limit: int = 18,
        offset: int = 0,
        gap_seconds: int = DEFAULT_INCIDENT_GAP_SECONDS,
        min_confidence: float = 0.0,
        compact: bool = False,
        review: str = "",
        object_class: str = "",
        start_day: str = "",
        end_day: str = "",
    ) -> dict[str, Any]:
        if review not in {"", "all", "reviewed", "unreviewed"}:
            raise HTTPException(status_code=422, detail="review must be reviewed, unreviewed or all")
        day_start, day_end, first_day, day = _local_window(day, start_day, end_day, time_zone)
        # A range of one day still answers as a range, with its count.
        ranged = bool(start_day or end_day)
        bounds = {"start_epoch":day_start.timestamp(), "end_epoch":day_end.timestamp()}
        filters = {**bounds, "event_type":event_type, "camera_id":camera_id, "object_label":object_label, "zone":zone}
        if priority:
            filters["priority"] = priority
        if math.isfinite(min_confidence) and min_confidence > 0:
            filters["min_confidence"] = min(float(min_confidence), 1.0)
        if review in {"reviewed", "unreviewed"}:
            filters["review"] = review
        if object_class:
            # classifier:class, several separated by commas (any matches). Each
            # value is a sizeable SQL clause: past a few hundred SQLite refuses
            # the query, so the list is bounded (a classifier has at most 64 classes).
            if len(filter_values(object_class)) > MAX_OBJECT_CLASS_VALUES:
                raise HTTPException(status_code=422, detail=f"at most {MAX_OBJECT_CLASS_VALUES} object_class values")
            filters["object_class"] = object_class
        facets = manager.events.scene_incident_facets(**bounds, camera_id=camera_id, object_label=object_label, object_class=filters.get("object_class", ""))
        # One id, or several separated by commas; an incident with any of them matches.
        selected_person_id = _person_ids(person_id)
        bounded_limit = max(1, min(limit, 100))
        bounded_offset = max(0, offset)
        if selected_person_id:
            # Face evidence may be supplied by a separate store. Scan bounded
            # ID-only pages and hydrate only the selected matching incidents.
            selected = []
            starts: list[float] = []
            total = cursor = 0
            while True:
                batch = manager.events.list_scene_incidents(**filters,limit=100,offset=cursor,summary_only=True)
                matches = _filter_incidents_by_person(manager,batch,selected_person_id)
                for match in matches:
                    if bounded_offset<=total<bounded_offset+bounded_limit:
                        selected.append(match["id"])
                    total += 1
                    if ranged:
                        starts.append(float(match.get("start_epoch") or day_start.timestamp()))
                if len(batch)<100:
                    break
                cursor += len(batch)
            # Full incidents do not carry the review mark that cards do.
            page_summaries = [
                {**incident, "review_verdict": manager.events.incident_review(incident["id"])["verdict"]}
                for incident in (manager.events.scene_incident(incident_id) for incident_id in selected)
            ]
        else:
            total = manager.events.count_scene_incidents(**filters)
            page_summaries = manager.events.list_scene_incident_cards(**filters,limit=bounded_limit,offset=bounded_offset)
            # Per-day counts head each day of a range; the first page carries them.
            starts = manager.events.scene_incident_start_epochs(**filters) if ranged and bounded_offset == 0 else []
        items = _with_image_versions(manager, _with_speech(manager, [_incident_list_payload(item) for item in page_summaries]))
        if compact:
            # A picture gallery shows the cover, labels and time. The per-event
            # list is most of a busy incident's card and none of it is drawn;
            # event_ids still says which events belong.
            for item in items:
                item.pop("events", None)
        result = {
            "items": items,
            "total": total,
            "limit": bounded_limit,
            "offset": bounded_offset,
            "day": day,
            "start_day": first_day,
            "end_day": day,
            "time_zone": time_zone,
            "start_at": day_start.astimezone(timezone.utc).isoformat(),
            "end_at": day_end.astimezone(timezone.utc).isoformat(),
            "facets": facets,
        }
        if ranged and (bounded_offset == 0 or selected_person_id):
            result["day_counts"] = _day_counts(starts, day_start)
        return result

    @staticmethod
    def people_facet(
        manager: AppManager,
        *,
        day: str = "",
        start_day: str = "",
        end_day: str = "",
        time_zone: str = "America/New_York",
        camera_id: str = "",
        priority: str = "",
        object_label: str = "",
        object_class: str = "",
    ) -> dict[str, Any]:
        """Named people seen in the window's incidents with these cameras, labels and classes.

        Uses the same face evidence as the person filter, so every person
        offered matches at least one incident. complete is false when the window
        holds more incidents than are scanned; then person_ids is partial.
        """
        day_start, day_end, first_day, last_day = _local_window(day, start_day, end_day, time_zone)
        if len(filter_values(object_class)) > MAX_OBJECT_CLASS_VALUES:
            raise HTTPException(status_code=422, detail=f"at most {MAX_OBJECT_CLASS_VALUES} object_class values")
        filters = {"start_epoch": day_start.timestamp(), "end_epoch": day_end.timestamp(),
                   "camera_id": camera_id, "object_label": object_label, "object_class": object_class}
        if priority:
            filters["priority"] = priority
        people: set[int] = set()
        cursor = 0
        complete = True
        while True:
            batch = manager.events.list_scene_incidents(**filters, limit=100, offset=cursor, summary_only=True)
            event_ids = [int(event["id"]) for incident in batch for event in incident.get("events", [])
                         if str(event.get("id", "")).isdigit()]
            if event_ids:
                people.update(int(observation.get("person_id") or 0)
                              for observation in manager.face_identity_observations(event_ids))
            cursor += len(batch)
            if len(batch) < 100:
                break
            if cursor >= PEOPLE_FACET_SCAN_LIMIT:
                # Incomplete only if there is more to see.
                complete = not manager.events.list_scene_incidents(**filters, limit=1, offset=cursor, summary_only=True)
                break
        people.discard(0)
        return {"person_ids": sorted(people), "complete": complete,
                "start_day": first_day, "end_day": last_day, "time_zone": time_zone}

    @staticmethod
    def review_queue(
        manager: AppManager,
        *,
        day: str = "",
        time_zone: str = "America/New_York",
        camera_id: str = "",
        priority: str = "",
        event_type: str = "object",
        object_label: str = "",
        zone: str = "",
    ) -> dict[str, Any]:
        """The day's listed incidents in list order, with review verdicts.

        Defaults match the incident list's own defaults (objects only)."""
        day_start, day = _local_day_start(day, time_zone)
        day_end = day_start + timedelta(days=1)
        queue = manager.events.incident_review_queue(
            start_epoch=day_start.timestamp(), end_epoch=day_end.timestamp(), camera_id=camera_id,
            event_type=event_type, object_label=object_label, zone=zone, priority=priority)
        return {**queue, "day": day, "time_zone": time_zone}

    @staticmethod
    def activity(manager: AppManager, *, days: int = 14, now: float | None = None) -> dict[str, Any]:
        """Compact incident rows for the Activity dashboard's current and previous period.

        The browser buckets them in the server's time zone, so ``days`` covers
        both periods plus a day of slack for time-zone edges.
        """
        span = max(1, min(int(days), ACTIVITY_MAX_DAYS))
        end = float(now if now is not None else datetime.now(timezone.utc).timestamp())
        start = end - (span + 1) * 86400
        digest = manager.events.scene_activity_digest(
            start_epoch=start, end_epoch=end + 1, limit=ACTIVITY_MAX_INCIDENTS)
        names: dict[str, dict[str, int]] = {"cameras": {}, "labels": {}, "zones": {}}

        def indexes(kind: str, values: list[str]) -> list[int]:
            table = names[kind]
            return [table.setdefault(value, len(table)) for value in values]

        # One row per incident: [start_epoch, reviewed, cameras, labels, zones],
        # the last three as indexes into the name lists.
        rows = [
            [round(item["start_epoch"], 3), int(item["reviewed"]), indexes("cameras", item["cameras"]),
             indexes("labels", item["labels"]), indexes("zones", item["zones"])]
            for item in digest["incidents"]
        ]
        return {
            "generated_at": end, "start_epoch": start, "end_epoch": end, "days": span,
            "truncated": digest["truncated"], **{kind: list(table) for kind, table in names.items()}, "rows": rows,
        }

    def resolve_event(
        self, manager: AppManager, event_id: int
    ) -> dict[str, Any] | None:
        incident = manager.events.scene_incident(event_id=event_id)
        return self.with_faces(manager, [incident])[0] if incident else None

    def notification_detail(self, manager: AppManager, incident_id: str) -> dict[str, Any]:
        detail = manager.events.scene_incident(incident_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="incident was not found")
        detail = _with_speech(manager, self.with_faces(manager, [detail]))[0]
        camera = next((camera for camera in manager.config.cameras if camera.id == detail.get("camera_id")), None)
        return {"incident": detail, "notification": manager.incidents.get(incident_id),
                "camera_name": camera.name if camera else detail.get("camera_id"), "incident_id": detail["id"]}

    @staticmethod
    def analysis(manager: AppManager, incident_id: str, *, request: bool = False, start: bool = False) -> dict[str, Any]:
        """Read progress or explicitly admit bounded, optional recorded work.

        This is deliberately separate from detail/search: polling and prefetch
        must never start inference. A manager lease fences configuration swaps.
        """
        try:
            status = manager.events.incident_analysis_status(incident_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="incident was not found") from exc
        tracking = manager.config.detector.tracking
        camera_ids = {episode["camera_id"] for episode in status["episodes"]}
        available_ids = set()
        for camera_id in camera_ids:
            worker = manager.workers.get(camera_id)
            if (tracking.enabled and worker is not None
                    and worker.tracking_lifecycle.enabled()
                    and (worker.tracking_lifecycle.accepting()
                         or worker.tracking_lifecycle.recorded_available())):
                available_ids.add(camera_id)
        def offered(current: dict[str, Any]) -> bool:
            return bool(available_ids) and (
                tracking.analysis_mode == "on_demand"
                or any(episode.get("admission") in {"deferred", "demand"}
                       and episode["camera_id"] in available_ids for episode in current["episodes"])
            )
        enabled = offered(status)
        # A person asking outright may also give a view that never had recorded
        # analysis its first job. It is made the way a new incident's would be,
        # deferred, and then admitted below like any waiting view.
        if request and start and available_ids:
            try:
                views = manager.events.incident_unanalyzed_views(incident_id, camera_ids=available_ids)
                made = False
                for view in views:
                    event = manager.events.get(int(view["event_id"]))
                    bookmark = getattr(manager.workers[view["camera_id"]].tracking_lifecycle, "bookmark_scene_view", None)
                    if event is None or not callable(bookmark):
                        continue
                    made = bool(bookmark(int(event["id"]), datetime.fromisoformat(str(event["created_at"]).replace("Z", "+00:00")),
                                         view.get("last_activity_epoch"))) or made
                # Read again: another request may have made a job since the first
                # read, before this one listed the views or while it bookmarked them.
                status = manager.events.incident_analysis_status(incident_id)
                enabled = made or offered(status)
            except LookupError as exc:
                # Removed between the reads above and these.
                raise HTTPException(status_code=404, detail="incident was not found") from exc
        if request and enabled:
            try:
                status = manager.events.request_incident_analysis(incident_id, camera_ids=available_ids)
            except LookupError as exc:
                raise HTTPException(status_code=404, detail="incident was not found") from exc
            # Commit happens before this advisory signal. The existing camera
            # worker remains the only owner that may claim, decode, or wait for
            # capacity; the HTTP request merely removes recovery-poll latency.
            for camera_id in available_ids:
                worker = manager.workers.get(camera_id)
                notify = getattr(
                    getattr(worker, "motion_incidents", None),
                    "notify_scene_analysis_requested",
                    None,
                )
                if callable(notify):
                    try:
                        notify()
                    except Exception:
                        # The request is already durable. An advisory wake must
                        # not turn successful admission into an HTTP failure;
                        # bounded recovery will still discover it.
                        LOGGER.exception(
                            "incident analysis wake failed for camera %s",
                            camera_id,
                        )
        # can_start: asking now would begin work for this view.
        status = {**status, "episodes": [
            {**episode, "can_start": episode["camera_id"] in available_ids
             and (bool(episode.get("startable")) or (enabled and episode["status"] == "deferred"))}
            for episode in status["episodes"]]}
        result = {**status, "mode": tracking.analysis_mode, "enabled": enabled}
        if any(episode["camera_id"] not in available_ids
               and episode["status"] not in {"complete", "partial"}
               for episode in status["episodes"]):
            episodes = [{**episode, "status": "unavailable"}
                        if episode["camera_id"] not in available_ids and episode["status"] not in {"complete", "partial"}
                        else episode for episode in status["episodes"]]
            states = {episode["status"] for episode in episodes}
            aggregate = next((state for state in ("running", "queued", "deferred", "partial") if state in states),
                             "partial" if "complete" in states and "unavailable" in states else
                             "complete" if states == {"complete"} else "unavailable")
            result.update(episodes=episodes, status=aggregate,
                          remaining=sum(episode["status"] == "deferred" for episode in episodes),
                          message="Extra analysis is currently unavailable because tracking is off or a camera worker is unavailable.")
        return result

    def cross_camera_trace(
        self,
        manager: AppManager,
        event_id: int,
        *,
        start_at: str = "",
        end_at: str = "",
        object_label: str = "",
        face_name: str = "",
        scene_object_id: str = "",
        track_id: int | None = None,
        time_zone: str = "America/New_York",
        limit: int = 12,
    ) -> dict[str, Any]:
        try:
            return build_cross_camera_trace(
                manager,
                resolve_event=self.resolve_event,
                hydrate=self.hydrate,
                with_faces=self.with_faces,
                event_id=event_id,
                object_label=object_label,
                face_name=face_name,
                scene_object_id=scene_object_id,
                track_id=track_id,
                start_at=start_at,
                end_at=end_at,
                time_zone=time_zone,
                limit=limit,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="incident was not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc


@dataclass(frozen=True, slots=True)
class IncidentQueryDependencies:
    get_manager: Callable[[], AppManager]
    manager_lock: threading.RLock
    manager_access: ManagerAccessCoordinator | None = None


@dataclass(frozen=True, slots=True)
class IncidentQueryRouteBundle:
    router: APIRouter
    handlers: dict[str, Callable[..., Any]]


def create_incident_query_router(
    dependencies: IncidentQueryDependencies,
    service: IncidentQueryService,
) -> IncidentQueryRouteBundle:
    router = APIRouter()

    def with_manager(operation: Callable[[AppManager], Any]) -> Any:
        with manager_generation_lease(
            dependencies.manager_access,
            dependencies.manager_lock,
            dependencies.get_manager,
        ) as active_manager:
            return operation(active_manager)

    register_priority_rule_routes(router, with_manager)

    @router.get("/api/events")
    def events(limit: int = 100) -> list[dict[str, Any]]:
        return with_manager(lambda active: service.events(active, limit))

    @router.get("/api/events/{event_id}")
    def event_evidence(event_id: int) -> dict[str, Any]:
        def resolve(active):
            event = active.events.get(event_id)
            if event is None:
                raise HTTPException(status_code=404, detail="event was not found")
            wrapped = service.with_faces(active, [{"events": [_event_row(event)]}])
            return wrapped[0]["events"][0]
        return with_manager(resolve)

    @router.get("/api/incidents")
    def incidents(
        limit: int = 200,
        gap_seconds: int = DEFAULT_INCIDENT_GAP_SECONDS,
    ) -> list[dict[str, Any]]:
        return with_manager(
            lambda active: service.incidents(active, limit, gap_seconds)
        )

    @router.get("/api/incidents/feed")
    def incident_feed(
        event_type: str = "object",
        camera_id: str = "",
        object_label: str = "",
        zone: str = "",
        limit: int = 18,
        offset: int = 0,
        gap_seconds: int = DEFAULT_INCIDENT_GAP_SECONDS,
        priority: IncidentPriorityFilter | None = None,
    ) -> dict[str, Any]:
        return with_manager(
            lambda active: service.feed(
                active,
                event_type=event_type,
                camera_id=camera_id,
                priority=priority or "",
                object_label=object_label,
                zone=zone,
                limit=limit,
                offset=offset,
                gap_seconds=gap_seconds,
            )
        )

    @router.get("/api/incidents/detail")
    def incident_detail(
        event_ids: str = "",
        gap_seconds: int = DEFAULT_INCIDENT_GAP_SECONDS,
        incident_id: str = "",
    ) -> dict[str, Any]:
        if incident_id:
            return canonical_incident(incident_id)
        return with_manager(
            lambda active: service.detail(active, event_ids, gap_seconds)
        )

    @router.get("/api/incidents/search")
    def incident_search(
        day: str = "",
        time_zone: str = "America/New_York",
        camera_id: str = "",
        event_type: str = "motion",
        object_label: str = "",
        zone: str = "",
        person_id: str = "",
        limit: int = 18,
        offset: int = 0,
        gap_seconds: int = DEFAULT_INCIDENT_GAP_SECONDS,
        min_confidence: float = 0.0,
        compact: bool = False,
        review: str = "",
        object_class: str = "",
        start_day: str = "",
        end_day: str = "",
        priority: IncidentPriorityFilter | None = None,
    ) -> dict[str, Any]:
        return with_manager(
            lambda active: service.search(
                active,
                day=day,
                start_day=start_day,
                end_day=end_day,
                time_zone=time_zone,
                camera_id=camera_id,
                priority=priority or "",
                event_type=event_type,
                object_label=object_label,
                zone=zone,
                person_id=person_id,
                limit=limit,
                offset=offset,
                gap_seconds=gap_seconds,
                min_confidence=min_confidence,
                compact=compact,
                review=review,
                object_class=object_class,
            )
        )

    @router.get("/api/incidents/people")
    def incident_people(
        day: str = "",
        start_day: str = "",
        end_day: str = "",
        time_zone: str = "America/New_York",
        camera_id: str = "",
        object_label: str = "",
        object_class: str = "",
        priority: IncidentPriorityFilter | None = None,
    ) -> dict[str, Any]:
        return with_manager(lambda active: service.people_facet(
            active, day=day, start_day=start_day, end_day=end_day, time_zone=time_zone,
            camera_id=camera_id, priority=priority or "", object_label=object_label, object_class=object_class))

    @router.get("/api/incidents/review-queue")
    def incident_review_queue(
        day: str = "",
        time_zone: str = "America/New_York",
        camera_id: str = "",
        event_type: str = "object",
        object_label: str = "",
        zone: str = "",
        priority: IncidentPriorityFilter | None = None,
    ) -> dict[str, Any]:
        return with_manager(lambda active: service.review_queue(
            active, day=day, time_zone=time_zone, camera_id=camera_id, priority=priority or "",
            event_type=event_type, object_label=object_label, zone=zone))

    @router.get("/api/incidents/activity")
    def incident_activity(days: int = 14) -> dict[str, Any]:
        return with_manager(lambda active: service.activity(active, days=days))

    @router.get("/api/incidents/notification/{incident_id}")
    def notification_incident(incident_id: str) -> dict[str, Any]:
        return with_manager(lambda active: service.notification_detail(active, incident_id))

    @router.get("/api/incidents/by-event/{event_id}")
    def incident_for_event(event_id: int) -> dict[str, Any]:
        incident = with_manager(lambda active: service.resolve_event(active, event_id))
        if incident is None:
            raise HTTPException(status_code=404, detail="incident was not found")
        return incident

    @router.get("/api/incidents/by-event/{event_id}/cross-camera-trace")
    def cross_camera_trace(
        event_id: int,
        start_at: str = "",
        end_at: str = "",
        object_label: str = "",
        face_name: str = "",
        scene_object_id: str = "",
        track_id: int | None = None,
        time_zone: str = "America/New_York",
        limit: int = 12,
    ) -> dict[str, Any]:
        return with_manager(
            lambda active: service.cross_camera_trace(
                active,
                event_id,
                start_at=start_at,
                end_at=end_at,
                object_label=object_label,
                face_name=face_name,
                scene_object_id=scene_object_id,
                track_id=track_id,
                time_zone=time_zone,
                limit=limit,
            )
        )

    @router.get("/api/observations")
    def observation_reviews(start_at: str = "", end_at: str = "", camera_id: str = "", status: str = "", limit: int = 25, offset: int = 0):
        if status not in {"", "pending", "not_established", "incomplete", "established"}:
            raise HTTPException(status_code=422, detail="unknown observation status")
        try:
            end = datetime.fromisoformat(end_at.replace("Z", "+00:00")) if end_at else datetime.now(timezone.utc)
            start = datetime.fromisoformat(start_at.replace("Z", "+00:00")) if start_at else end - timedelta(days=1)
            if start.tzinfo is None or end.tzinfo is None or not 0 < (end-start).total_seconds() <= 31*86400:
                raise ValueError("invalid window")
        except ValueError as error:
            raise HTTPException(status_code=422, detail="a timezone-aware observation window of at most 31 days is required") from error
        return with_manager(lambda active: active.events.scene_observation_reviews(
            start_epoch=start.timestamp(), end_epoch=end.timestamp(), camera_id=camera_id,
            status=status, limit=limit, offset=offset))

    @router.get("/api/observations/{sample_id}/snapshot")
    def observation_sample_snapshot(sample_id: str, request: Request = None):
        def resolve(active):
            sample = active.events.scene_sample(sample_id)
            if sample is None or not sample.get("snapshot_path"):
                raise HTTPException(status_code=404, detail="supporting image unavailable")
            try:
                path = event_snapshot_path(active.storage_dir, sample, active.media_storage)
            except (FileNotFoundError, PermissionError):
                raise HTTPException(status_code=404, detail="supporting image expired")
            return revalidated_image_response(path, snapshot_media_type(path), request)
        return with_manager(resolve)

    @router.get("/api/observations/{record_id}")
    def observation_review(record_id: str):
        result = with_manager(lambda active: active.events.scene_observation_review(record_id))
        if result is None:
            raise HTTPException(status_code=404, detail="observation review was not found")
        return result

    @router.get("/api/incidents/evidence/{observation_id}/snapshot")
    @router.get("/api/incidents/observations/{observation_id}/snapshot")
    def observation_snapshot(
        observation_id: str,
        width: int = 0,
        quality: int = 82,
        zoom: float = 1.0,
        aspect_w: float = 16.0,
        aspect_h: float = 9.0,
        focus_bbox: str = "",
        s: str = "",
        request: Request = None,
    ):
        def resolve(active):
            observation = (active.events.scene_evidence_image(observation_id)
                           if observation_id.startswith("gallery-")
                           else active.events.scene_observation(observation_id))
            if observation is None:
                observation = active.events.scene_acquired_observation(observation_id)
            if observation is None or not observation.get("snapshot_path"):
                raise HTTPException(status_code=404, detail="supporting image unavailable")
            try:
                path = event_snapshot_path(active.storage_dir, observation, active.media_storage)
            except (FileNotFoundError, PermissionError):
                raise HTTPException(status_code=404, detail="supporting image expired")
            from .appearance_routes import _parse_focus_bbox
            parsed_focus_bbox = _parse_focus_bbox(focus_bbox)
            if width or parsed_focus_bbox is not None:
                import cv2
                from .appearance_routes import (
                    _bbox_focus_thumbnail_frame,
                    _clamp_object_focus_zoom,
                    _jpeg_thumbnail,
                    _read_frame_for_width,
                )
                safe_width, safe_quality = max(160, min(2560, width or 960)), max(50, min(95, quality))
                focus_zoom = _clamp_object_focus_zoom(zoom)
                try:
                    focus_aspect_w = float(aspect_w)
                    focus_aspect_h = float(aspect_h)
                except (TypeError, ValueError):
                    focus_aspect_w, focus_aspect_h = 16.0, 9.0
                if (
                    not math.isfinite(focus_aspect_w) or not math.isfinite(focus_aspect_h)
                    or focus_aspect_w <= 0 or focus_aspect_h <= 0
                ):
                    focus_aspect_w, focus_aspect_h = 16.0, 9.0
                stat = path.stat()
                identity = (
                    f"{path}:{stat.st_mtime_ns}:{stat.st_size}:{safe_width}:{safe_quality}:"
                    f"{focus_bbox}:{focus_zoom:.3f}:{focus_aspect_w:.3f}:{focus_aspect_h:.3f}"
                )
                def build():
                    frame = _read_frame_for_width(path, safe_width) if parsed_focus_bbox is None else cv2.imread(str(path))
                    if frame is None:
                        raise HTTPException(status_code=404, detail="supporting image unavailable")
                    if parsed_focus_bbox is not None:
                        frame = _bbox_focus_thumbnail_frame(
                            frame,
                            parsed_focus_bbox,
                            focus_aspect_w,
                            focus_aspect_h,
                            focus_zoom,
                        )
                    return _jpeg_thumbnail(frame, safe_width, safe_quality)
                cached = active.image_cache.get_or_create("observations", identity, build)
                return revalidated_image_response(cached, "image/jpeg", request, version=s, source=path)
            return revalidated_image_response(path, snapshot_media_type(path), request, version=s)
        return with_manager(resolve)

    @router.get("/api/incidents/{incident_id}")
    def canonical_incident(incident_id: str):
        def resolve(active):
            incident = active.events.scene_incident(incident_id)
            if incident is None:
                raise HTTPException(status_code=404, detail="incident was not found")
            return _with_speech(active, service.with_faces(active, [incident]))[0]
        return with_manager(resolve)

    def with_optional_faces(active, incident):
        # The change is already saved, so a failed face lookup must not report
        # it as failed: the retry would conflict with it.
        try:
            return service.with_faces(active, [incident])[0]
        except Exception:
            LOGGER.exception("could not read the faces of a corrected incident")
            return incident

    @router.post("/api/incidents/{incident_id}/corrections")
    def correct_incident(incident_id: str, correction: dict[str, Any] = Body(...)):
        revision = correction.get("expected_revision")
        if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
            raise HTTPException(status_code=422, detail="expected_revision is required")
        def correct(active):
            try:
                result = active.events.correct_scene_incident(incident_id, revision, correction)
            except SceneConflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except LookupError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except (ValueError, TypeError) as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            active.state_events.publish("incident", {
                "incident_id": result["id"],
                "revision": result["revision"],
                "updated": True,
                "reason": "operator_correction",
            })
            return with_optional_faces(active, result)
        return with_manager(correct)

    def _object_class_tag(incident_id: str, object_id: str, classifier: str, class_key: str | None,
                          revision: Any, clear: bool) -> dict[str, Any]:
        from .object_classes.routes import tag_object_class

        if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
            raise HTTPException(status_code=422, detail="expected_revision is required")
        if not isinstance(classifier, str) or not classifier:
            raise HTTPException(status_code=422, detail="classifier is required")
        if class_key is not None and not isinstance(class_key, str):
            raise HTTPException(status_code=422, detail="class must be a class key or null")
        def tag(active):
            new_revision = tag_object_class(active, incident_id, object_id, classifier, class_key or None,
                                            revision, clear=clear)
            incident = None
            try:
                incident = active.events.scene_incident(incident_id)
            except Exception as exc:
                LOGGER.exception("could not read an incident after its object was tagged")
                # Like a conflict, this asks the page to reload the incident.
                raise HTTPException(
                    status_code=409, detail="the class was saved, but the incident could not be read; reload it",
                ) from exc
            finally:
                # The tag is already saved, so open pages must follow it.
                active.state_events.publish("incident", {
                    "incident_id": incident["id"] if incident else incident_id, "revision": new_revision,
                    "updated": True, "reason": "operator_correction",
                })
            if incident is None:
                raise HTTPException(status_code=404, detail="incident was not found")
            return with_optional_faces(active, incident)
        return with_manager(tag)

    @router.post("/api/incidents/{incident_id}/objects/{object_id}/class")
    def tag_object_class_route(incident_id: str, object_id: str, body: dict[str, Any] = Body(...)):
        # {"classifier", "class": key | null ("Not any of these"), "expected_revision"}
        if "class" not in body:
            # A missing or misnamed field must not train "Not any of these".
            raise HTTPException(status_code=422, detail="class is required: a class key, or null for Not any of these")
        return _object_class_tag(incident_id, object_id, body.get("classifier"), body.get("class"),
                                 body.get("expected_revision"), False)

    @router.delete("/api/incidents/{incident_id}/objects/{object_id}/class")
    def clear_object_class_route(incident_id: str, object_id: str, classifier: str = Query(...),
                                 expected_revision: int = Query(..., ge=0)):
        return _object_class_tag(incident_id, object_id, classifier, None, expected_revision, True)

    def make_incident_image_loader(active, incident, names):
        def locate(frame):
            return with_manager(lambda current: title_frame_path(current, frame) if current is active else None)

        def related(current):
            if current is not active:
                return None
            anchor = incident.get("representative_event_id") or next(
                (event["id"] for event in incident.get("events") or [] if event.get("id")), None)
            if not anchor:
                return None
            try:
                trace = service.cross_camera_trace(current, int(anchor), time_zone="UTC", limit=12)
            except HTTPException as exc:
                if exc.status_code != 404:
                    raise
                return None  # The anchor can expire after the incident snapshot.
            return cross_camera_frames(incident, trace, current.events.get)

        return IncidentEvidenceLoader(incident, names, locate, lambda: with_manager(related))

    # Generation throttles and in-flight results belong to the same database as
    # the incident. A manager reload can replace the site's entire event store.
    ai_store = None
    titles = None
    ai_reviews = None
    ai_lock = threading.Lock()

    def generators(store):
        nonlocal ai_store, titles, ai_reviews
        with ai_lock:
            if store is not ai_store:
                ai_store = store
                titles = IncidentTitleGenerator()
                ai_reviews = IncidentAIReviews()
            return titles, ai_reviews

    def stored_artifact(store, incident_id, kind):
        version = store.scene_incident_version(incident_id)
        if not version:
            raise HTTPException(status_code=404, detail="incident was not found")
        return version, store.incident_ai_artifact(version["id"], version["revision"], kind, True)

    def artifact_writer(store, kind):
        def save(result):
            def commit(active):
                if active.events is store:
                    return store.save_incident_ai_artifact(result["incident_id"], result["revision"], kind, result)
                return None
            saved = with_manager(commit)
            if saved is None:
                raise HTTPException(status_code=409, detail="Incident changed while generating the AI result")
            return saved
        return save

    def durable_result(store, kind, generated):
        # Another request can finish between the initial DB lookup and admission
        # to the generator. Its memory cache only coordinates work; the store
        # decides which completed result can still be returned.
        if generated["status"] != "ready" or generated.get("current") is False:
            return generated
        def read(active):
            if active.events is store:
                return store.incident_ai_artifact(generated["incident_id"], generated["revision"], kind)
            return None
        saved = with_manager(read)
        if saved is None or saved["incident_id"] != generated["incident_id"]:
            raise HTTPException(status_code=409, detail="Incident changed while generating the AI result")
        return saved

    def incident_ai_artifact(incident_id: str, kind: str, *, generate: bool):
        def snapshot(active):
            store = active.events
            version, saved = stored_artifact(store, incident_id, kind)
            canonical_id, revision = version["id"], version["revision"]
            if saved and (saved["revision"] == revision or (kind == "title" and not generate)):
                return saved
            previous = {"previous_review": saved} if saved and kind == "review" else {}
            state = {"incident_id": canonical_id, "revision": revision, "status": "available"}
            ai = active.config.audit_ai
            if kind == "title":
                if not generate:
                    return {**state, "title": None}
                if not (ai.enabled and ai.incident_titles_enabled):
                    return {"incident_id": canonical_id, "status": "disabled", "title": None}
            else:
                if not ai.enabled:
                    return {**state, **previous, "status": "disabled"}
                if not ai_provider_configured(ai):
                    return {**state, **previous, "status": "failed", "message": "Set up the AI provider to review this incident."}

            titles, reviews = generators(store)
            if kind == "review":
                status = reviews.status(canonical_id, revision)
                if status["status"] == "ready":
                    # A concurrent writer may have committed since our first lookup.
                    saved = store.incident_ai_artifact(canonical_id, revision, kind)
                    if saved and saved["incident_id"] == canonical_id:
                        return saved
                else:
                    state = status
                if not generate or state["status"] != "available":
                    return {**state, **previous, "auto_generate": ai.incident_reviews_enabled}

            incident = store.scene_incident(canonical_id)
            if not incident:
                raise HTTPException(status_code=404, detail="incident was not found")
            detector = getattr(active, "detector", None)
            incident["detector_labels"] = tuple(getattr(detector, "labels", ()))
            config = ai.model_copy()
            names = {camera.id: camera.name or camera.id for camera in active.config.cameras}
            images = make_incident_image_loader(active, incident, names)
            save = artifact_writer(store, kind)

            def generate_outside_lease():
                if kind == "title":
                    result = titles.title(incident, config, names, load_images=images, save_ready=save)
                else:
                    result = reviews.generate(incident, config, names, images, save_ready=save)
                if result["status"] != "ready":
                    return {**result, **previous}
                return durable_result(store, kind, result)
            return generate_outside_lease

        result = with_manager(snapshot)
        return result() if callable(result) else result

    @router.get("/api/incidents/{incident_id}/title/saved")
    def saved_incident_title(incident_id: str):
        return incident_ai_artifact(incident_id, "title", generate=False)

    @router.get("/api/incidents/{incident_id}/title")
    def incident_title(incident_id: str):
        return incident_ai_artifact(incident_id, "title", generate=True)

    @router.get("/api/incidents/{incident_id}/ai-review")
    def get_incident_ai_review(incident_id: str):
        return incident_ai_artifact(incident_id, "review", generate=False)

    @router.post("/api/incidents/{incident_id}/ai-review")
    def generate_incident_ai_review(incident_id: str):
        return incident_ai_artifact(incident_id, "review", generate=True)

    @router.put("/api/incidents/reviews")
    def review_incidents(review: dict[str, Any] = Body(...)):
        # One verdict for several incidents, saved together or not at all.
        if "verdict" not in review or not isinstance(review.get("incident_ids"), list):
            raise HTTPException(status_code=422, detail="verdict and incident_ids are required")
        def record(active):
            try:
                return active.events.set_incident_reviews(review["incident_ids"], review["verdict"])
            except LookupError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        return with_manager(record)

    @router.get("/api/incidents/{incident_id}/review")
    def incident_review(incident_id: str):
        def resolve(active):
            try:
                return active.events.incident_review(incident_id)
            except LookupError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
        return with_manager(resolve)

    @router.put("/api/incidents/{incident_id}/review")
    def review_incident(incident_id: str, review: dict[str, Any] = Body(...)):
        # A verdict is operator feedback, not evidence: it never changes the
        # scene, so it needs no expected revision. Admin scope (the default
        # for mutating routes) because it is shared household state.
        if "verdict" not in review:
            raise HTTPException(status_code=422, detail="verdict is required")
        def record(active):
            try:
                result = active.events.set_incident_review(incident_id, review["verdict"])
            except LookupError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            return result
        return with_manager(record)

    @router.get("/api/incidents/{incident_id}/analysis")
    def incident_analysis(incident_id: str):
        return with_manager(lambda active: service.analysis(active, incident_id))

    @router.post("/api/incidents/{incident_id}/analysis")
    def request_incident_analysis(incident_id: str, start: bool = False):
        return with_manager(lambda active: service.analysis(active, incident_id, request=True, start=start))

    return IncidentQueryRouteBundle(
        router=router,
        handlers={
            "events": events,
            "event_evidence": event_evidence,
            "incidents": incidents,
            "incident_feed": incident_feed,
            "incident_detail": incident_detail,
            "incident_search": incident_search,
            "incident_people": incident_people,
            "incident_for_event": incident_for_event,
            "cross_camera_trace": cross_camera_trace,
            "incident_analysis": incident_analysis,
            "request_incident_analysis": request_incident_analysis,
        },
    )
