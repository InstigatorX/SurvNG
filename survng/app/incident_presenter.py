"""Pure incident and recording presentation helpers.

These functions translate persisted event rows into stable public incident
payloads. They deliberately own no database, camera, or process lifecycle
state, so API routers and assistant services can reuse them without depending
on the application composition module.
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from pathlib import PurePath
from typing import Any

from .motion_topics import DOORBELL_TOPIC, SPEECH_TOPIC
from .scene_sample_refs import expand_scene_samples
from .incident_utils import (
    display_confidence,
    event_epoch,
    incident_subject,
    stable_incident_id,
    stable_incident_key,
)

# Snapshot writers name each file after the frame's capture time in UTC.
_SNAPSHOT_STAMP = re.compile(r"^(\d{8})-(\d{6})-(\d{6})(?:-|\.|$)")


def _finite_epoch(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) and value > 0 else None
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def snapshot_captured_epoch(
    created_at: object,
    objects: list[dict],
    snapshot_path: object,
) -> float | None:
    """When the event's cover frame was captured, which is not the trigger time.

    The cover is chosen from samples around the trigger, so it can be seconds
    earlier or later than ``created_at``. Objects drawn on the cover carry the
    frame time. A cover with no object on it is recovered from its file name.
    """
    cover_objects = [
        item for item in objects
        if item.get("label") and item.get("snapshot_visible") is not False
    ]
    for key in ("snapshot_captured_at", "frame_captured_at_epoch", "captured_at_epoch"):
        for item in cover_objects:
            epoch = _finite_epoch(item.get(key))
            if epoch is not None:
                return epoch
    trigger = _finite_epoch(created_at)
    if trigger is not None:
        for item in cover_objects:
            offset = item.get("temporal_sample_offset_seconds")
            if (
                isinstance(offset, (int, float))
                and not isinstance(offset, bool)
                and math.isfinite(offset)
            ):
                return trigger + float(offset)
    match = _SNAPSHOT_STAMP.match(PurePath(str(snapshot_path or "")).name)
    if match:
        try:
            stamp = datetime.strptime("".join(match.groups()), "%Y%m%d%H%M%S%f")
        except ValueError:
            return None
        return stamp.replace(tzinfo=timezone.utc).timestamp()
    return None


def _event_row(row: dict) -> dict:
    event = dict(row)
    event["evidence_revision"] = int(event.get("evidence_revision") or 0)
    stored_snapshot_path = event.get("snapshot_path")
    event["snapshot_path"] = "available" if event.get("snapshot_path") else ""
    event["recording_path"] = "available" if event.get("recording_path") else ""
    try:
        objects = json.loads(event.pop("objects_json", "[]") or "[]")
    except (json.JSONDecodeError, TypeError):
        objects = []
    if not isinstance(objects, list):
        objects = []
    # Clients keep seeing each scene sample's observations, as stored before
    # samples kept ids instead of copies. The samples share the batch's
    # observation dicts, so callers must not change them in place.
    objects = expand_scene_samples([item for item in objects if isinstance(item, dict)], share=True)
    qualification_entry = next(
        (
            item.get("motion_qualification")
            for item in reversed(objects)
            if item.get("status") == "motion_qualification"
            and isinstance(item.get("motion_qualification"), dict)
        ),
        None,
    )
    raw_trigger_source = str(
        (qualification_entry or {}).get("trigger_source")
        or event.get("topic")
        or "camera"
    ).lower()
    event["trigger_source"] = (
        "ema"
        if raw_trigger_source in {"adaptive", "visual_backup", "adaptive/visual_backup"}
        else "speech"
        if raw_trigger_source in {"speech", SPEECH_TOPIC}
        else "doorbell"
        if raw_trigger_source in {"doorbell", DOORBELL_TOPIC}
        else "camera"
    )
    tracking_entry = next(
        (
            item.get("object_tracking")
            for item in reversed(objects)
            if item.get("status") == "object_tracking"
            and isinstance(item.get("object_tracking"), dict)
        ),
        None,
    )
    event["object_tracking"] = tracking_entry
    event["camera_semantics"] = (
        qualification_entry.get("camera_semantics")
        if isinstance((qualification_entry or {}).get("camera_semantics"), dict)
        else {"reports": []}
    )

    def positive_confidence(item: dict) -> bool:
        try:
            confidence = float(item.get("confidence") or 0)
            return math.isfinite(confidence) and confidence > 0
        except (TypeError, ValueError):
            return False

    detected_objects = [
        item for item in objects
        if item.get("label")
        and positive_confidence(item)
    ]
    tracked_objects = (
        [item for item in tracking_entry.get("tracks", []) if isinstance(item, dict)]
        if isinstance(tracking_entry, dict)
        else []
    )
    event["objects"] = objects
    captured_epoch = (
        snapshot_captured_epoch(event.get("created_at"), objects, stored_snapshot_path)
        if stored_snapshot_path else None
    )
    if captured_epoch is not None:
        # Clients label and order cover images by this, not by created_at.
        event["snapshot_captured_at"] = datetime.fromtimestamp(
            captured_epoch, timezone.utc
        ).isoformat()
    event["has_objects"] = bool(detected_objects)
    event["labels"] = sorted({
        str(item["label"])
        for item in [*detected_objects, *tracked_objects]
        if item.get("label")
    })
    event["zones"] = sorted({
        str(zone_name)
        for item in [*detected_objects, *tracked_objects]
        for zone_name in (
            item.get("zones", [])
            if isinstance(item.get("zones", []), list)
            else []
        )
        if zone_name
    })
    return event


def _cover_detections(event: dict) -> list[dict]:
    """Detections a viewer sees on the event's own picture.

    An event also stores detections from frames other than its cover
    (``snapshot_visible`` false) and candidates below the display threshold.
    Neither is drawn, so a cover holding only those looks empty.
    """
    if not event.get("snapshot_path"):
        return []
    return [
        item for item in event.get("objects") or []
        if isinstance(item, dict)
        and item.get("label")
        and item.get("snapshot_visible") is not False
        and display_confidence(item)
    ]


def _best_incident_event(events: list[dict]) -> dict:
    object_events = [event for event in events if event.get("has_objects")]
    candidates = object_events or events

    def score(
        event: dict,
    ) -> tuple[int, int, int, int, int, int, float, float, int, float, int, float, int]:
        # Framing and quality describe the frame a detection was made on, so
        # only detections on the cover may rank the cover. An event whose
        # cover shows an incident subject ranks first, and an event with no
        # picture last. Between them, one that detected a subject on another
        # frame comes first, so a retained image of it can be the cover rather
        # than a picture of a bystander (such as a parked car); then a cover
        # showing any detection; then an empty cover, ranked by all its
        # detections.
        shown = _cover_detections(event)
        subject_shown = any(incident_subject(item) for item in shown)
        subject_detected = any(
            isinstance(item, dict) and item.get("label") and incident_subject(item)
            for item in event.get("objects") or []
        )
        objects = shown or event.get("objects") or []
        confidences: list[float] = []
        quality_scores: list[float] = []
        primary_clearances: list[float] = []
        primary_areas: list[float] = []
        eligible_objects = 0
        primary_objects = 0
        for item in objects:
            if not isinstance(item, dict):
                continue
            if not item.get("label"):
                continue
            try:
                confidence = float(item.get("confidence") or 0)
            except (TypeError, ValueError):
                confidence = 0.0
            if math.isfinite(confidence):
                confidences.append(confidence)
            try:
                quality = float(item.get("snapshot_quality_score"))
            except (TypeError, ValueError):
                quality = float("nan")
            if math.isfinite(quality):
                quality_scores.append(max(0.0, min(1.0, quality)))
            if item.get("snapshot_primary_subject") is True:
                primary_objects += 1
                for name, target in (
                    ("snapshot_edge_clearance_ratio", primary_clearances),
                    ("snapshot_subject_area_ratio", primary_areas),
                ):
                    try:
                        value = float(item.get(name))
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(value):
                        target.append(max(0.0, value))
            eligible_objects += 1
        best_confidence = max(confidences, default=0.0)
        best_quality = max(quality_scores, default=0.0)
        fully_framed_primary = any(
            clearance >= 0.01 for clearance in primary_clearances
        )
        return (
            int(subject_shown),
            int(bool(event.get("snapshot_path"))),
            int(subject_detected),
            int(bool(shown)),
            int(primary_objects > 0),
            int(fully_framed_primary),
            max(primary_areas, default=0.0),
            max(primary_clearances, default=0.0),
            int(bool(quality_scores)),
            best_quality,
            eligible_objects,
            best_confidence,
            int(event.get("id") or 0),
        )

    return max(candidates, key=score)


def _incident_event_payload(event: dict) -> dict:
    payload = dict(event)
    payload.pop("topic", None)
    payload.pop("message", None)
    payload["objects"] = [
        {
            key: item[key]
            for key in (
                "label",
                "confidence",
                "box",
                "zones",
                "mask_polygon",
                "detection_frame_width",
                "detection_frame_height",
                "incident_eligible",
                "confidence_threshold",
                "confidence_eligible",
                "temporal_consensus",
                "temporal_sample_offset_seconds",
                "temporal_requested_sample_offset_seconds",
                "temporal_sample_timestamp_source",
                "temporal_observations",
                "temporal_track_observations",
                "temporal_incident_observations",
                "temporal_required_observations",
                "temporal_samples",
                "temporal_peak_confidence",
                "temporal_label_votes",
                "temporal_center_displacement_ratio",
                "temporal_center_path_ratio",
                "temporal_motion",
                "temporal_first_observation_offset_seconds",
                "temporal_last_observation_offset_seconds",
                "temporal_newly_appeared",
                "snapshot_quality_score",
                "snapshot_sharpness_score",
                "snapshot_exposure_score",
                "snapshot_contrast_score",
                "snapshot_edge_detail_score",
                "snapshot_primary_subject",
                "snapshot_edge_clearance_ratio",
                "snapshot_subject_area_ratio",
                "snapshot_visible",
                "snapshot_source",
                "snapshot_captured_at",
                "snapshot_detection_confidence",
                "motion_correlated",
                "motion_correlation",
                "motion_correlation_threshold",
                "motion_temporal_evidence_available",
                "track_id",
                "track_state",
                "track_observations",
            )
            if key in item
        }
        for item in payload.get("objects", [])
        if isinstance(item, dict) and item.get("label")
    ]
    payload["object_tracking"] = event.get("object_tracking")
    return payload


def _incident_list_payload(incident: dict) -> dict:
    """Return the media-card data without expensive investigation details."""
    payload = dict(incident)
    payload.pop("priority_candidates", None)
    representative_id = int(payload.get("representative_event_id") or 0)
    representative_tracking = payload.get("object_tracking")
    payload.pop("object_tracking", None)
    payload.pop("motion_observations", None)
    payload.pop("faces", None)

    def compact_objects(objects: object) -> list[dict]:
        if not isinstance(objects, list):
            return []
        return [
            {
                key: item[key]
                for key in (
                    "label",
                    "confidence",
                    "box",
                    "zones",
                    "mask_polygon",
                    "detection_frame_width",
                    "detection_frame_height",
                    "incident_eligible",
                    "track_id",
                    "track_state",
                    "snapshot_visible",
                )
                if key in item
            }
            for item in objects
            if isinstance(item, dict) and item.get("label")
        ]

    payload["objects"] = compact_objects(payload.get("objects"))

    def compact_tracking_dimensions(tracking: object) -> dict[str, Any] | None:
        if not isinstance(tracking, dict):
            return None
        try:
            width = int(tracking.get("frame_width") or 0)
            height = int(tracking.get("frame_height") or 0)
        except (TypeError, ValueError, OverflowError):
            return None
        if width <= 0 or height <= 0:
            return None
        return {"frame_width": width, "frame_height": height,
                **{key: tracking[key] for key in ("window_start_epoch", "window_end_epoch") if key in tracking}}

    tracking_dimensions = compact_tracking_dimensions(representative_tracking)
    if tracking_dimensions:
        # The list view needs only the coordinate plane, not tracks or samples.
        # Supplying it with the first payload prevents annotations from briefly
        # scaling against the progressively resized thumbnail dimensions.
        payload["object_tracking"] = tracking_dimensions
    compact_events: list[dict] = []
    for event in payload.get("events", []):
        event_id = int(event.get("id") or 0)
        compact_event = {
            key: event[key]
            for key in (
                "id",
                "camera_id",
                "kind",
                "created_at",
                "snapshot_captured_at",
                "evidence_revision",
                "cover_requirement",
                "has_objects",
                "labels",
                "zones",
                "trigger_source",
                "camera_semantics",
            )
            if key in event
        }
        compact_event["objects"] = (
            compact_objects(event.get("objects")) if event_id == representative_id else []
        )
        event_tracking_dimensions = compact_tracking_dimensions(event.get("object_tracking"))
        if event_tracking_dimensions:
            compact_event["object_tracking"] = event_tracking_dimensions
        compact_events.append(compact_event)
    payload["events"] = compact_events
    return payload


def _recording_grid_incident_payload(incident: dict) -> dict:
    """Return only fields used by Recording History's timeline and thumbnail rail."""
    return {
        key: incident[key]
        for key in (
            "id",
            "representative_event_id",
            "camera_id",
            "snapshot_path",
            "snapshot_url",
            "snapshot_observation_id",
            "evidence_revision",
            "cover_requirement",
            "start_epoch",
            "last_epoch",
            "has_objects",
            "labels",
            "identities",
            "primary_identity",
        )
        if key in incident
    }


def _incident_row(camera_id: str, events: list[dict]) -> dict:
    ordered = sorted(events, key=event_epoch)
    first = ordered[0]
    last = ordered[-1]
    representative = _best_incident_event(ordered)
    representative_payload = _incident_event_payload(representative)
    labels = sorted({label for event in ordered for label in event.get("labels", [])})
    zones = sorted({zone for event in ordered for zone in event.get("zones", [])})
    start_epoch = event_epoch(first)
    motion_observations = sorted(
        [
            observation
            for event in ordered
            for observation in event.get("motion_observations", [])
            if isinstance(observation, dict)
        ],
        key=event_epoch,
    )
    tracking_updates = [
        {"created_at": str(tracking.get("updated_at") or "")}
        for event in ordered
        if isinstance((tracking := event.get("object_tracking")), dict)
        and tracking.get("updated_at")
        and tracking.get("tracks")
    ]
    final_item = max([last, *motion_observations, *tracking_updates], key=event_epoch)
    last_epoch = event_epoch(final_item)
    object_count = sum(1 for event in ordered if event.get("has_objects"))
    semantic_reports = [
        {
            **report,
            "source_event_id": event.get("id"),
            "source_created_at": event.get("created_at"),
        }
        for event in ordered
        for report in (
            event.get("camera_semantics", {}).get("reports", [])
            if isinstance(event.get("camera_semantics"), dict)
            else []
        )
        if isinstance(report, dict)
    ]
    incident = {
        **representative_payload,
        "id": stable_incident_id(camera_id, first.get("id")),
        "incident_id": stable_incident_key(camera_id, first.get("id")),
        "representative_event_id": representative.get("id"),
        "camera_id": camera_id,
        "kind": "motion",
        "created_at": representative.get("created_at"),
        "start_at": first.get("created_at"),
        "end_at": final_item.get("created_at"),
        "start_epoch": start_epoch,
        "last_epoch": last_epoch,
        "duration_seconds": max(0.0, last_epoch - start_epoch),
        "event_count": len(ordered),
        "motion_observation_count": len(motion_observations),
        "object_event_count": object_count,
        # An incident's trigger is the source that opened it, even when later
        # events from another source are grouped into the same incident.
        "trigger_source": first.get("trigger_source", "camera"),
        "has_objects": bool(labels),
        "labels": labels,
        "zones": zones,
        "events": [_incident_event_payload(event) for event in reversed(ordered)],
        "motion_observations": list(reversed(motion_observations)),
        # Top-level incident media and objects come from the representative
        # event, so its tracking metadata must use the same temporal context.
        "object_tracking": representative.get("object_tracking"),
        "camera_semantics": {"reports": semantic_reports},
    }
    return incident


def _recording_event_row(event: dict, recordings: list[dict]) -> dict:
    event = _event_row(event)
    created_epoch = event_epoch(event)
    first_start = float(recordings[0]["start_epoch"])
    event["timeline_offset"] = max(0.0, created_epoch - first_start)
    return event
