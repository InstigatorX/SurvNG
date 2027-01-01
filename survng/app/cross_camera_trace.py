"""Shared cross-camera incident investigation timeline builder."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .assistant_investigation import correlate_incident_timeline
from .manager import AppManager

TRACE_SCAN_LIMIT = 500

CROSS_CAMERA_TRACE_LIMITATIONS = (
    "Confirmed and automatic face matches are reported separately.",
    "Possible face matches remain uncertain.",
    "Shared person, vehicle, or animal labels plus nearby time provide context only.",
    "Only the strongest 12 candidates and at most 24 hours are returned.",
)

MATCH_EXPORT_KEYS = (
    "event_id",
    "camera_id",
    "start_at",
    "seconds_from_anchor",
    "match_strength",
    "confidence",
    "reasons",
)


def parse_trace_datetime(value: str, selected_zone: ZoneInfo) -> datetime | None:
    if not str(value or "").strip():
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=selected_zone)
    return parsed.astimezone(timezone.utc)


def _serialize_matches(matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{key: item.get(key) for key in MATCH_EXPORT_KEYS} for item in matches]


def build_cross_camera_trace(
    manager: AppManager,
    *,
    resolve_event: Callable[[AppManager, int], dict[str, Any] | None],
    hydrate: Callable[[AppManager, list[dict[str, Any]]], list[dict[str, Any]]],
    with_faces: Callable[[AppManager, list[dict[str, Any]]], list[dict[str, Any]]],
    event_id: int | None = None,
    object_label: str = "",
    face_name: str = "",
    start_at: str = "",
    end_at: str = "",
    time_zone: str = "America/New_York",
    limit: int = 12,
) -> dict[str, Any]:
    """Build a bounded cross-camera investigation timeline around the requested event."""
    wanted_label = str(object_label or "").strip().lower()
    wanted_face = str(face_name or "").strip()
    if not event_id and not wanted_face and not wanted_label:
        raise ValueError("event_id, face_name, or object_label is required")

    anchor = resolve_event(manager, int(event_id)) if event_id else None
    if event_id and anchor is None:
        raise LookupError("incident was not found")

    try:
        selected_zone = ZoneInfo(time_zone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("unknown timezone") from exc

    now = datetime.now(timezone.utc)
    # An incident may have started long before the requested sighting.
    # Keep both the search window and the displayed offsets on that clock.
    events = (anchor or {}).get("events") or ()
    event = next((item for item in events if item.get("id") == event_id), {})
    try:
        anchor_at = datetime.fromisoformat(
            str(event.get("created_at") or (anchor or {}).get("start_at") or "").replace("Z", "+00:00")
        )
    except ValueError:
        anchor_at = now
    if anchor_at.tzinfo is None:
        anchor_at = anchor_at.replace(tzinfo=timezone.utc)

    default_start = anchor_at - timedelta(minutes=15) if anchor else now - timedelta(hours=24)
    default_end = anchor_at + timedelta(minutes=15) if anchor else now
    start = parse_trace_datetime(start_at, selected_zone) or default_start
    end = parse_trace_datetime(end_at, selected_zone) or default_end
    if end <= start:
        start, end = end, start
    start = max(start, end - timedelta(hours=24))

    summaries = manager.events.list_scene_incidents(
        start_at=start.isoformat(), end_at=end.isoformat(), limit=TRACE_SCAN_LIMIT + 1,
    )
    scan_truncated = len(summaries) > TRACE_SCAN_LIMIT
    # A multi-camera incident can have a cover from a different event.
    anchor_camera = event.get("camera_id") or next((
        episode["camera_id"] for episode in (anchor or {}).get("episodes") or ()
        if event_id in (episode.get("event_ids") or ()) and episode.get("camera_id")
    ), (anchor or {}).get("camera_id"))
    anchor_labels = {
        str(label).strip().lower()
        for label in (anchor or {}).get("labels") or []
        if str(label).strip()
    }
    # Face hydration populates each event. A partial incident may expose
    # only a different person's face, even if just one event is present.
    anchor_faces = event.get("faces") or []
    # An accepted face can match despite different detector catalogs.
    # Explicit class filters remain authoritative.
    use_face = not wanted_label and any(
        face.get("status") in {"confirmed", "automatic"} for face in anchor_faces
        if isinstance(face, dict)
    )
    target_labels = {wanted_label} if wanted_label else anchor_labels
    candidate_summaries = [
        summary
        for summary in summaries[:TRACE_SCAN_LIMIT]
        # The link and thumbnail open the representative event. Do not
        # spend a result slot on another view from the anchor camera.
        if (not anchor_camera or summary.get("camera_id") != anchor_camera)
        and (not anchor or not anchor.get("id") or summary.get("id") != anchor["id"])
        and (not target_labels or use_face or (wanted_face and not wanted_label)
             or target_labels & {str(label).strip().lower() for label in summary.get("labels") or []})
    ]

    def distance_from_anchor(summary: dict[str, Any]) -> float:
        parsed = parse_trace_datetime(str(summary.get("start_at") or ""), selected_zone)
        return (
            abs(parsed.timestamp() - anchor_at.timestamp())
            if parsed is not None
            else float("inf")
        )

    candidate_summaries = sorted(candidate_summaries, key=distance_from_anchor)
    candidates = with_faces(manager, hydrate(manager, candidate_summaries))
    correlation_anchor = {**anchor, "start_at": anchor_at.isoformat(), "faces": anchor_faces} if anchor else {
        "representative_event_id": 0,
        "camera_id": "",
        "start_at": start.isoformat(),
        "labels": [wanted_label] if wanted_label else [],
        "faces": [],
    }
    bounded_limit = max(1, min(int(limit), 12))
    matches = correlate_incident_timeline(
        correlation_anchor,
        candidates,
        object_label=object_label,
        face_name=face_name,
        limit=bounded_limit,
    )

    counts = {
        strength: sum(item["match_strength"] == strength for item in matches)
        for strength in ("confirmed_identity", "automatic_identity", "possible_identity", "context_candidate")
    }
    return {
        "anchor_event_id": int(event_id) if event_id else None,
        "anchor_camera_id": anchor_camera,
        "scan_truncated": scan_truncated,
        "start_at": start.isoformat(),
        "end_at": end.isoformat(),
        "object_label": object_label,
        "face_name": face_name,
        "matches": _serialize_matches(matches),
        "counts": counts,
        "summary": (
            f"Found {len(matches)} bounded timeline candidate(s): "
            f"{counts['confirmed_identity']} confirmed identity, "
            f"{counts['automatic_identity']} automatic, "
            f"{counts['possible_identity']} possible identity, and "
            f"{counts['context_candidate']} context-only."
            + (f" Only the newest {TRACE_SCAN_LIMIT} incidents were searched." if scan_truncated else "")
        ),
        "limitations": list(CROSS_CAMERA_TRACE_LIMITATIONS),
    }
