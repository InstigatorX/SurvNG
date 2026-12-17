"""Event imagery and cross-camera appearance HTTP boundary."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import cv2
import numpy as np
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from .camera_routes import match_camera_route
from .cross_camera_trace import appearance_family
from .image_cache import revalidated_image_response
from .incident_utils import event_snapshot_path, snapshot_media_type
from .manager import AppManager
from .manager_access import ManagerAccessCoordinator


@dataclass(frozen=True, slots=True)
class AppearanceRouteDependencies:
    get_manager: Callable[[], AppManager]
    manager_lock: threading.RLock
    manager_access: ManagerAccessCoordinator | None = None
    resolve_incident: Callable[[AppManager, int], dict[str, Any] | None] | None = None


@dataclass(frozen=True, slots=True)
class AppearanceRouteBundle:
    router: APIRouter
    handlers: dict[str, Callable[..., Any]]


def _validate_evidence_revision(event: dict[str, Any], requested: str) -> None:
    # Old clients sent paths or the public "available" marker as v. Those
    # requests remain current-image aliases, with mandatory revalidation.
    if requested.isdecimal() and int(requested) != int(event.get("evidence_revision") or 0):
        raise HTTPException(
            status_code=409,
            detail="event evidence changed; refresh the incident",
            headers={"Cache-Control": "private, no-store"},
        )


_JPEG_FRAME_MARKERS = frozenset({0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF})


def _jpeg_dimensions(path: Any) -> tuple[int, int] | None:
    """Width and height from a JPEG's header, without decoding the picture."""
    try:
        with open(path, "rb") as stream:
            if stream.read(2) != b"\xff\xd8":
                return None
            while True:
                byte = stream.read(1)
                if not byte:
                    return None
                if byte != b"\xff":
                    continue
                marker = stream.read(1)
                while marker == b"\xff":
                    marker = stream.read(1)
                if not marker:
                    return None
                code = marker[0]
                if code in (0x00, 0x01, 0xD8) or 0xD0 <= code <= 0xD7:
                    continue
                if code in (0xD9, 0xDA):
                    return None
                size = stream.read(2)
                if len(size) < 2:
                    return None
                length = int.from_bytes(size, "big")
                if code in _JPEG_FRAME_MARKERS:
                    frame = stream.read(5)
                    if len(frame) < 5:
                        return None
                    return int.from_bytes(frame[3:5], "big"), int.from_bytes(frame[1:3], "big")
                stream.seek(max(0, length - 2), 1)
    except OSError:
        return None


def _read_frame_for_width(path: Any, width: int) -> np.ndarray | None:
    """Read a snapshot that will only be shown ``width`` pixels wide.

    A JPEG can be decoded at a half, quarter or eighth of its size for a
    fraction of the work. Use the smallest of those that is still at least as
    wide as the thumbnail, so the final resize only ever scales down.
    """
    dimensions = _jpeg_dimensions(path)
    if dimensions is not None:
        # A rotated picture swaps its sides when decoded; the shorter side is the safe bound.
        shortest = min(dimensions)
        for factor, flag in ((8, cv2.IMREAD_REDUCED_COLOR_8), (4, cv2.IMREAD_REDUCED_COLOR_4), (2, cv2.IMREAD_REDUCED_COLOR_2)):
            if shortest // factor >= width:
                frame = cv2.imread(str(path), flag)
                if frame is not None and frame.shape[1] >= width:
                    return frame
                break
    return cv2.imread(str(path))


def _jpeg_thumbnail(frame: np.ndarray, width: int, quality: int) -> bytes:
    frame_height, frame_width = frame.shape[:2]
    if frame_width > width:
        target_height = max(1, round(frame_height * width / frame_width))
        frame = cv2.resize(frame, (width, target_height), interpolation=cv2.INTER_AREA)
    ok, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise HTTPException(status_code=500, detail="failed to encode thumbnail")
    return encoded.tobytes()


def _event_object_boxes(
    event: dict[str, Any],
    frame_width: int,
    frame_height: int,
    incident_eligible_only: bool = False,
) -> list[tuple[int, int, int, int]]:
    """Return incident-eligible object boxes mapped into snapshot pixel space."""
    try:
        objects = json.loads(str(event.get("objects_json") or "[]"))
    except (TypeError, ValueError, json.JSONDecodeError):
        objects = event.get("objects")
    if not isinstance(objects, list):
        return []
    boxes: list[tuple[int, int, int, int]] = []
    for item in objects:
        if not isinstance(item, dict):
            continue
        if incident_eligible_only and item.get("incident_eligible") is False:
            continue
        if item.get("snapshot_visible") is False:
            continue
        if not str(item.get("label") or "").strip():
            continue
        box = item.get("box")
        if not isinstance(box, dict):
            continue
        try:
            source_width = max(1, int(item.get("detection_frame_width") or frame_width))
            source_height = max(1, int(item.get("detection_frame_height") or frame_height))
            x1 = int(float(box["x1"]) * frame_width / source_width)
            y1 = int(float(box["y1"]) * frame_height / source_height)
            x2 = int(float(box["x2"]) * frame_width / source_width)
            y2 = int(float(box["y2"]) * frame_height / source_height)
        except (KeyError, TypeError, ValueError):
            continue
        x1 = max(0, min(frame_width, x1))
        y1 = max(0, min(frame_height, y1))
        x2 = max(0, min(frame_width, x2))
        y2 = max(0, min(frame_height, y2))
        if x2 > x1 and y2 > y1:
            boxes.append((x1, y1, x2, y2))
    return boxes


def _clamp_object_focus_zoom(zoom: float) -> float:
    try:
        value = float(zoom)
    except (TypeError, ValueError):
        return 1.0
    if not np.isfinite(value):
        return 1.0
    return float(min(5.5, max(0.25, value)))


def _fit_crop_to_aspect(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    frame_width: int,
    frame_height: int,
    aspect_width: float,
    aspect_height: float,
) -> tuple[int, int, int, int]:
    """Expand a subject crop with background until it matches the target aspect."""
    target_aspect = aspect_width / aspect_height
    crop_width = x2 - x1
    crop_height = y2 - y1
    center_x = (x1 + x2) * 0.5
    center_y = (y1 + y2) * 0.5
    if crop_width / crop_height > target_aspect:
        crop_height = crop_width / target_aspect
    else:
        crop_width = crop_height * target_aspect
    x1 = center_x - crop_width * 0.5
    x2 = center_x + crop_width * 0.5
    y1 = center_y - crop_height * 0.5
    y2 = center_y + crop_height * 0.5

    if x2 - x1 > frame_width:
        x1, x2 = 0.0, float(frame_width)
    elif x1 < 0:
        x2 -= x1
        x1 = 0.0
    elif x2 > frame_width:
        x1 -= x2 - frame_width
        x2 = float(frame_width)
        x1 = max(0.0, x1)

    if y2 - y1 > frame_height:
        y1, y2 = 0.0, float(frame_height)
    elif y1 < 0:
        y2 -= y1
        y1 = 0.0
    elif y2 > frame_height:
        y1 -= y2 - frame_height
        y2 = float(frame_height)
        y1 = max(0.0, y1)

    return int(np.floor(x1)), int(np.floor(y1)), int(np.ceil(x2)), int(np.ceil(y2))


def object_focus_crop_rect(
    frame_width: int,
    frame_height: int,
    boxes: list[tuple[int, int, int, int]],
    zoom: float = 1.0,
    aspect_width: float = 0.0,
    aspect_height: float = 0.0,
) -> tuple[int, int, int, int] | None:
    """Union object boxes with zoom-scaled padding in snapshot pixel space.

    Zoom ``1`` matches the prior client fit padding. Values below ``1`` add
    context; values above ``1`` tighten toward the objects. The crop is taken
    from the full-resolution snapshot before any downscale, so object pixels
    are preserved the way a screen grab would preserve them.
    """
    if frame_width <= 0 or frame_height <= 0 or not boxes:
        return None
    zoom_factor = _clamp_object_focus_zoom(zoom)
    min_x = min(box[0] for box in boxes)
    min_y = min(box[1] for box in boxes)
    max_x = max(box[2] for box in boxes)
    max_y = max(box[3] for box in boxes)
    box_width = max(1, max_x - min_x)
    box_height = max(1, max_y - min_y)
    # Detection boxes often miss head/feet; bias vertical padding so compact
    # thumbs show the full subject even when that adds background.
    pad_x = max(frame_width * 0.06, box_width * 0.45) / zoom_factor
    pad_y = max(frame_height * 0.08, box_height * 0.65) / zoom_factor
    x1 = max(0, int(np.floor(min_x - pad_x)))
    y1 = max(0, int(np.floor(min_y - pad_y)))
    x2 = min(frame_width, int(np.ceil(max_x + pad_x)))
    y2 = min(frame_height, int(np.ceil(max_y + pad_y)))
    if x2 <= x1 or y2 <= y1:
        return None
    if aspect_width > 0 and aspect_height > 0:
        return _fit_crop_to_aspect(
            float(x1), float(y1), float(x2), float(y2),
            frame_width, frame_height, aspect_width, aspect_height,
        )
    return (x1, y1, x2, y2)


def _bbox_focus_thumbnail_frame(
    frame: np.ndarray,
    bbox: tuple[int, int, int, int],
    aspect_width: float = 16.0,
    aspect_height: float = 11.0,
    zoom: float = 1.0,
) -> np.ndarray:
    frame_height, frame_width = frame.shape[:2]
    x1, y1, x2, y2 = bbox
    x1 = max(0, min(frame_width, int(x1)))
    y1 = max(0, min(frame_height, int(y1)))
    x2 = max(0, min(frame_width, int(x2)))
    y2 = max(0, min(frame_height, int(y2)))
    if x2 <= x1 or y2 <= y1:
        return frame
    crop = object_focus_crop_rect(
        frame_width,
        frame_height,
        [(x1, y1, x2, y2)],
        zoom,
        aspect_width,
        aspect_height,
    )
    if crop is None:
        return frame
    cx1, cy1, cx2, cy2 = crop
    focused = frame[cy1:cy2, cx1:cx2]
    return focused if focused.size else frame


def _parse_focus_bbox(raw: str) -> tuple[int, int, int, int] | None:
    if not raw:
        return None
    parts = [part.strip() for part in str(raw).split(",")]
    if len(parts) != 4:
        return None
    try:
        coordinates = tuple(int(round(float(part))) for part in parts)
    except (TypeError, ValueError, OverflowError):
        return None
    x1, y1, x2, y2 = coordinates
    return coordinates if x2 > x1 and y2 > y1 else None


def _object_focus_thumbnail_frame(
    frame: np.ndarray,
    event: dict[str, Any],
    zoom: float = 1.0,
    aspect_width: float = 0.0,
    aspect_height: float = 0.0,
    incident_eligible_only: bool = False,
) -> np.ndarray:
    frame_height, frame_width = frame.shape[:2]
    boxes = _event_object_boxes(event, frame_width, frame_height, incident_eligible_only)
    crop = object_focus_crop_rect(
        frame_width, frame_height, boxes, zoom, aspect_width, aspect_height,
    )
    if crop is None:
        return frame
    x1, y1, x2, y2 = crop
    focused = frame[y1:y2, x1:x2]
    return focused if focused.size else frame


def _appearance_family_labels(event: dict[str, Any], tracking: Any) -> set[str]:
    try:
        objects = json.loads(str(event.get("objects_json") or "[]"))
    except (TypeError, ValueError, json.JSONDecodeError):
        return set()
    if not isinstance(objects, list):
        return set()
    labels = {
        str(item.get("label") or "").strip().lower()
        for item in objects
        if isinstance(item, dict) and item.get("label")
    }
    families: set[str] = set()
    if "person" in labels:
        families.add("person")
    vehicle_labels = set(getattr(tracking, "vehicle_reid_labels", []) or [])
    if labels & vehicle_labels:
        families.add("vehicle")
    return families


def _collapse_related_route_observations(
    matches: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    retained: list[dict[str, Any]] = []
    seen: dict[tuple[str, str, str, str, str], datetime] = {}
    for match in matches:
        relation_type = str(match.get("relation_type") or "")
        recording_path = str(match.get("_recording_path") or "")
        created_at = match.get("_created_at")
        if (
            relation_type not in {"expected_route", "appearance_route"}
            or not recording_path
            or not isinstance(created_at, datetime)
        ):
            retained.append(match)
            continue
        key = (
            str(match.get("camera_id") or ""),
            str(match.get("model_kind") or ""),
            str(match.get("route_from_camera") or ""),
            str(match.get("route_to_camera") or ""),
            recording_path,
        )
        previous_at = seen.get(key)
        if previous_at is not None and abs((created_at - previous_at).total_seconds()) <= 2.0:
            continue
        seen[key] = created_at
        retained.append(match)
    return retained


def create_appearance_router(deps: AppearanceRouteDependencies) -> AppearanceRouteBundle:
    router = APIRouter()

    def with_manager(operation: Callable[[AppManager], Any]) -> Any:
        if deps.manager_access is None:
            with deps.manager_lock:
                return operation(deps.get_manager())
        with deps.manager_access.lease(deps.manager_lock, deps.get_manager) as active:
            return operation(active)

    @router.get("/api/events/{event_id}/snapshot.jpg")
    def event_snapshot(event_id: int, download: bool = False, v: str = "", request: Request = None) -> Response:
        def response(active_manager: AppManager) -> Response:
            event = active_manager.events.get(event_id)
            if event is None:
                raise HTTPException(status_code=404, detail="event not found")
            _validate_evidence_revision(event, v)
            try:
                snapshot_path = event_snapshot_path(
                    active_manager.storage_dir,
                    event,
                    getattr(active_manager, "media_storage", None),
                )
            except FileNotFoundError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except PermissionError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            return revalidated_image_response(
                snapshot_path,
                snapshot_media_type(snapshot_path),
                request,
                filename=snapshot_path.name if download else None,
            )

        return with_manager(response)

    @router.get("/api/events/{event_id}/thumbnail.jpg")
    def event_thumbnail(
        event_id: int,
        width: int = 640,
        quality: int = 82,
        object_focus: bool = False,
        incident_eligible_only: bool = False,
        zoom: float = 1.0,
        aspect_w: float = 0.0,
        aspect_h: float = 0.0,
        focus_bbox: str = "",
        v: str = "",
        s: str = "",
        request: Request = None,
    ) -> Response:
        safe_width = max(160, min(int(width), 2560))
        safe_quality = max(50, min(int(quality), 95))
        focus_enabled = bool(object_focus)
        focus_zoom = _clamp_object_focus_zoom(zoom)
        parsed_focus_bbox = _parse_focus_bbox(focus_bbox)
        try:
            raw_aspect_w = float(aspect_w)
            raw_aspect_h = float(aspect_h)
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=422,
                detail="aspect_w and aspect_h must be numeric",
            ) from exc
        if not np.isfinite(raw_aspect_w) or not np.isfinite(raw_aspect_h):
            raise HTTPException(
                status_code=422,
                detail="aspect_w and aspect_h must be finite",
            )
        focus_aspect_w = max(0.0, raw_aspect_w)
        focus_aspect_h = max(0.0, raw_aspect_h)
        if focus_enabled and (focus_aspect_w <= 0 or focus_aspect_h <= 0):
            focus_aspect_w, focus_aspect_h = 16.0, 9.0
        if parsed_focus_bbox is not None and (focus_aspect_w <= 0 or focus_aspect_h <= 0):
            focus_aspect_w, focus_aspect_h = 16.0, 11.0

        def response(active_manager: AppManager) -> Response:
            event = active_manager.events.get(event_id)
            if event is None:
                raise HTTPException(status_code=404, detail="event not found")
            _validate_evidence_revision(event, v)
            try:
                snapshot_path = event_snapshot_path(
                    active_manager.storage_dir,
                    event,
                    getattr(active_manager, "media_storage", None),
                )
                stat = snapshot_path.stat()
            except FileNotFoundError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except PermissionError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            identity = (
                f"{snapshot_path}:{stat.st_size}:{stat.st_mtime_ns}:"
                f"{int(event.get('evidence_revision') or 0)}:"
                f"{safe_width}:{safe_quality}:{int(focus_enabled)}:{focus_zoom:.3f}:"
                f"{focus_aspect_w:.3f}:{focus_aspect_h:.3f}:{int(incident_eligible_only)}:"
                f"{focus_bbox}"
            )

            def build() -> bytes:
                # A crop needs the full picture; a plain thumbnail does not.
                plain = parsed_focus_bbox is None and not focus_enabled
                frame = _read_frame_for_width(snapshot_path, safe_width) if plain else cv2.imread(str(snapshot_path))
                if frame is None:
                    raise HTTPException(
                        status_code=404, detail="snapshot is unavailable"
                    )
                if parsed_focus_bbox is not None:
                    frame = _bbox_focus_thumbnail_frame(
                        frame,
                        parsed_focus_bbox,
                        focus_aspect_w,
                        focus_aspect_h,
                        focus_zoom,
                    )
                elif focus_enabled:
                    frame = _object_focus_thumbnail_frame(
                        frame, event, focus_zoom, focus_aspect_w, focus_aspect_h,
                        incident_eligible_only,
                    )
                return _jpeg_thumbnail(frame, safe_width, safe_quality)

            cached = active_manager.image_cache.get_or_create(
                "events", identity, build
            )
            # An object crop is drawn from the event's annotations, which can change
            # while the file does not; only a checked revision may pin one.
            pinned = s if (not focus_enabled or v.isdecimal()) else ""
            return revalidated_image_response(cached, "image/jpeg", request, version=pinned, source=snapshot_path)

        return with_manager(response)

    @router.get("/api/events/{event_id}/appearance-matches")
    def event_appearance_matches(
        event_id: int,
        hours: float = 24.0,
        limit: int = 12,
        cross_camera_only: bool = True,
        track_id: int | None = None,
    ) -> dict[str, Any]:
        bounded_hours = max(0.25, min(float(hours), 24.0 * 30.0))
        bounded_limit = max(1, min(int(limit), 100))

        def matches(active_manager: AppManager) -> dict[str, Any]:
            event = active_manager.events.get(event_id)
            if event is None:
                raise HTTPException(status_code=404, detail="event not found")
            try:
                anchor_at = datetime.fromisoformat(
                    str(event.get("created_at") or "").replace("Z", "+00:00")
                )
            except ValueError as exc:
                raise HTTPException(
                    status_code=422, detail="event timestamp is invalid"
                ) from exc
            if anchor_at.tzinfo is None:
                anchor_at = anchor_at.replace(tzinfo=timezone.utc)
            result = active_manager.appearance_index.matches(
                event_id,
                start_at=(anchor_at - timedelta(hours=bounded_hours)).isoformat(),
                end_at=(anchor_at + timedelta(hours=bounded_hours)).isoformat(),
                cross_camera_only=bool(cross_camera_only),
                limit=bounded_limit,
                track_id=track_id,
            )
            response = {
                "event_id": event_id,
                "hours": bounded_hours,
                "cross_camera_only": bool(cross_camera_only),
                "matches": result,
            }
            if track_id is not None:
                response["track_id"] = int(track_id)
            return response

        return with_manager(matches)

    @router.get("/api/events/{event_id}/related-incidents")
    def event_related_incidents(
        event_id: int,
        hours: float = 24.0,
        sequence_seconds: float | None = None,
        limit: int = 16,
        scene_object_id: str = "",
        object_label: str = "",
        track_id: int | None = None,
    ) -> dict[str, Any]:
        bounded_hours = max(0.25, min(float(hours), 24.0 * 30.0))
        bounded_limit = max(1, min(int(limit), 100))

        def related(active_manager: AppManager) -> dict[str, Any]:
            event = active_manager.events.get(event_id)
            if event is None:
                raise HTTPException(status_code=404, detail="event not found")
            try:
                anchor_at = datetime.fromisoformat(
                    str(event.get("created_at") or "").replace("Z", "+00:00")
                )
            except ValueError as exc:
                raise HTTPException(
                    status_code=422, detail="event timestamp is invalid"
                ) from exc
            if anchor_at.tzinfo is None:
                anchor_at = anchor_at.replace(tzinfo=timezone.utc)
            tracking = active_manager.config.detector.tracking
            base_window = max(
                1.0,
                min(
                    float(
                        sequence_seconds
                        if sequence_seconds is not None
                        else tracking.related_sequence_window_seconds
                    ),
                    300.0,
                ),
            )
            route_window = max(
                (
                    route.max_seconds
                    for route in tracking.camera_transition_routes
                    if route.enabled
                ),
                default=0.0,
            )
            window = min(300.0, max(base_window, route_window))
            anchor_families = _appearance_family_labels(event, tracking)
            # One subject of the event: only its vectors and its family link.
            subject_id = str(scene_object_id or "").strip()
            family = appearance_family(object_label, tracking) if subject_id else ""
            if subject_id:
                anchor_families &= {family}
            visual_matches = active_manager.appearance_index.matches(
                event_id,
                start_at=(anchor_at - timedelta(hours=bounded_hours)).isoformat(),
                end_at=(anchor_at + timedelta(hours=bounded_hours)).isoformat(),
                cross_camera_only=True,
                limit=100,
                scene_object_id=subject_id,
                model_kind=family,
                subject_track_id=track_id if subject_id else None,
            )
            temporal = active_manager.events.between(
                (anchor_at - timedelta(seconds=window)).isoformat(),
                (anchor_at + timedelta(seconds=window, microseconds=1)).isoformat(),
                limit=500,
            )
            visual_by_event = {int(item["event_id"]): item for item in visual_matches}
            combined: dict[int, dict[str, Any]] = {
                int(match["event_id"]): {**match, "relation_type": "appearance"}
                for match in visual_matches
                if match.get("visually_similar")
            }
            for candidate in temporal:
                candidate_id = int(candidate.get("id") or 0)
                if (
                    candidate_id <= 0
                    or candidate_id == event_id
                    or str(candidate.get("camera_id") or "")
                    == str(event.get("camera_id") or "")
                ):
                    continue
                shared_families = sorted(
                    anchor_families & _appearance_family_labels(candidate, tracking)
                )
                if not shared_families:
                    continue
                try:
                    candidate_at = datetime.fromisoformat(
                        str(candidate.get("created_at") or "").replace("Z", "+00:00")
                    )
                    if candidate_at.tzinfo is None:
                        candidate_at = candidate_at.replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
                delta = abs((candidate_at - anchor_at).total_seconds())
                if candidate_at <= anchor_at:
                    route_from = str(candidate.get("camera_id") or "")
                    route_to = str(event.get("camera_id") or "")
                else:
                    route_from = str(event.get("camera_id") or "")
                    route_to = str(candidate.get("camera_id") or "")
                route = match_camera_route(
                    tracking.camera_transition_routes, route_from, route_to, delta
                )
                visual = visual_by_event.get(candidate_id)
                similar = bool(visual and visual.get("visually_similar"))
                relation_type = (
                    "appearance_route"
                    if route is not None and similar
                    else "expected_route"
                    if route is not None
                    else "appearance_sequence"
                    if similar
                    else "sequence_candidate"
                )
                combined[candidate_id] = {
                    **(visual or {}),
                    "event_id": candidate_id,
                    "camera_id": str(candidate.get("camera_id") or ""),
                    "created_at": str(candidate.get("created_at") or ""),
                    "_created_at": candidate_at,
                    "_recording_path": str(candidate.get("recording_path") or ""),
                    "model_kind": shared_families[0],
                    "sequence_delta_seconds": round(delta, 3),
                    "relation_type": relation_type,
                    "visually_similar": similar,
                    **(route.as_dict() if route is not None else {}),
                }
            ordered = sorted(
                combined.values(),
                key=lambda item: (
                    0
                    if item.get("relation_type") == "appearance_route"
                    else 1
                    if item.get("relation_type") == "appearance_sequence"
                    else 2
                    if item.get("relation_type") == "expected_route"
                    else 3
                    if item.get("relation_type") == "appearance"
                    else 4,
                    float(item.get("sequence_delta_seconds") or 1e12),
                    -float(item.get("similarity") or 0.0),
                ),
            )
            resolved: dict[str, dict[str, Any]] = {}
            for item in _collapse_related_route_observations(ordered):
                candidate_id = int(item["event_id"])
                incident = (
                    deps.resolve_incident(active_manager, candidate_id)
                    if deps.resolve_incident is not None
                    else None
                )
                if incident is None:
                    incident_id = f"event:{candidate_id}"
                    representative_event_id = candidate_id
                else:
                    incident_id = str(incident.get("id") or f"event:{candidate_id}")
                    representative_event_id = int(
                        incident.get("representative_event_id") or candidate_id
                    )
                existing = resolved.get(incident_id)
                if existing is not None:
                    continue
                resolved[incident_id] = {
                    **item,
                    "event_id": representative_event_id,
                    "incident_id": incident_id,
                }
            ordered = [
                {
                    key: value
                    for key, value in item.items()
                    if not key.startswith("_")
                }
                for item in list(resolved.values())[:bounded_limit]
            ]
            return {
                "event_id": event_id,
                "hours": bounded_hours,
                "sequence_seconds": window,
                "configured_routes": sum(
                    1 for route in tracking.camera_transition_routes if route.enabled
                ),
                "matches": ordered,
                "identity_notice": (
                    "Time proximity alone is a sequence candidate, not identity proof."
                ),
            }

        return with_manager(related)

    @router.get("/api/appearance-index/status")
    def appearance_index_status() -> dict[str, Any]:
        return with_manager(lambda active: active.appearance_index.status())

    @router.post("/api/appearance-index/backfill")
    def queue_appearance_backfill(start_at: str, end_at: str) -> dict[str, Any]:
        try:
            start = datetime.fromisoformat(str(start_at).replace("Z", "+00:00"))
            end = datetime.fromisoformat(str(end_at).replace("Z", "+00:00"))
        except ValueError as exc:
            raise HTTPException(
                status_code=422, detail="backfill timestamps are invalid"
            ) from exc
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        if end <= start or (end - start) > timedelta(days=1):
            raise HTTPException(
                status_code=422,
                detail="backfill window must be between 0 and 24 hours",
            )

        def queue(active_manager: AppManager) -> dict[str, Any]:
            events = active_manager.events.between(
                start.isoformat(), end.isoformat(), limit=10_000
            )
            queued = [
                int(event["id"])
                for event in events
                if _appearance_family_labels(
                    event, active_manager.config.detector.tracking
                )
                and active_manager.appearance_backfill.enqueue(
                    int(event["id"]),
                    str(event.get("camera_id") or ""),
                    delay_seconds=0,
                )
            ]
            return {
                "queued": len(queued),
                "event_ids": sorted(queued),
                "start_at": start.isoformat(),
                "end_at": end.isoformat(),
            }

        return with_manager(queue)

    handlers: dict[str, Callable[..., Any]] = {
        name: value
        for name, value in locals().copy().items()
        if callable(value) and name not in {"with_manager"}
    }
    return AppearanceRouteBundle(router=router, handlers=handlers)
