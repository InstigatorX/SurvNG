"""Semantic search HTTP boundary."""

from __future__ import annotations

import math
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

import cv2
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, model_validator

from .incident_priority_routes import IncidentPriorityFilter
from .manager_access import ManagerAccessCoordinator, manager_generation_lease
from .identity_projection import apply_event_identity
from .semantic_search import SemanticAttributeError, semantic_event_objects


class SemanticSearchRequest(BaseModel):
    # Empty only when person attributes are given (an attribute-only search).
    query: str = Field(default="", max_length=500)
    priority: IncidentPriorityFilter | None = None
    camera_ids: list[str] = Field(default_factory=list, max_length=100)
    object_labels: list[str] = Field(default_factory=list, max_length=100)
    classifier_key: str = Field(default="", max_length=48)
    attributes: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(
        default_factory=list, max_length=32,
    )
    start_at: str = Field(default="", max_length=64)
    end_at: str = Field(default="", max_length=64)
    limit: int = Field(default=50, ge=1, le=500)
    minimum_score: float = Field(default=-1.0, ge=-1.0, le=1.0)

    @model_validator(mode="after")
    def validate_query_or_attributes(self) -> "SemanticSearchRequest":
        self.attributes = list(dict.fromkeys(
            value.strip() for value in self.attributes if value.strip()
        ))
        if not self.query.strip() and not self.attributes:
            raise ValueError("describe what to find or choose a person attribute")
        return self


class SemanticVisualSearchRequest(BaseModel):
    event_id: int = Field(ge=1)
    object_index: int = Field(ge=0)
    camera_ids: list[str] = Field(default_factory=list, max_length=100)
    object_labels: list[str] = Field(default_factory=list, max_length=100)
    start_at: str = Field(default="", max_length=64)
    end_at: str = Field(default="", max_length=64)
    limit: int = Field(default=50, ge=1, le=500)
    minimum_score: float = Field(default=-1.0, ge=-1.0, le=1.0)
    source_kinds: list[str] = Field(default_factory=list, max_length=10)
    exclude_anchor: bool = True


class SemanticVisualFrameSearchRequest(BaseModel):
    camera_id: str = Field(min_length=1, max_length=128)
    epoch: float = Field(gt=0)
    source: str = Field(default="main", pattern=r"^(main|live)$")
    x: float = Field(ge=0, le=1)
    y: float = Field(ge=0, le=1)
    width: float = Field(gt=0, le=1)
    height: float = Field(gt=0, le=1)
    camera_ids: list[str] = Field(default_factory=list, max_length=100)
    object_labels: list[str] = Field(default_factory=list, max_length=100)
    start_at: str = Field(default="", max_length=64)
    end_at: str = Field(default="", max_length=64)
    limit: int = Field(default=50, ge=1, le=500)
    minimum_score: float = Field(default=-1.0, ge=-1.0, le=1.0)
    source_kinds: list[str] = Field(default_factory=list, max_length=10)
    exclude_event_id: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def validate_crop_bounds(self) -> "SemanticVisualFrameSearchRequest":
        epsilon = 1e-6
        values = (self.epoch, self.x, self.y, self.width, self.height)
        if not all(math.isfinite(value) for value in values):
            raise ValueError("frame crop values must be finite")
        if self.x + self.width > 1 + epsilon or self.y + self.height > 1 + epsilon:
            raise ValueError("frame crop must stay within the preview image")
        return self


def normalized_crop_bounds(
    image_width: int,
    image_height: int,
    *,
    x: float,
    y: float,
    width: float,
    height: float,
) -> tuple[int, int, int, int]:
    """Convert a normalized crop into clamped, non-empty pixel bounds."""
    x1 = max(0, min(image_width, math.floor(x * image_width)))
    y1 = max(0, min(image_height, math.floor(y * image_height)))
    x2 = max(0, min(image_width, math.ceil((x + width) * image_width)))
    y2 = max(0, min(image_height, math.ceil((y + height) * image_height)))
    if x2 <= x1 or y2 <= y1:
        raise ValueError("selected recording frame crop is empty")
    return x1, y1, x2, y2


@dataclass(frozen=True, slots=True)
class SemanticRouteDependencies:
    get_manager: Callable[[], Any]
    manager_lock: threading.RLock
    recording_preview_path: Callable[..., Path]
    manager_access: ManagerAccessCoordinator | None = None


@dataclass(frozen=True, slots=True)
class SemanticRouteBundle:
    router: APIRouter
    handlers: dict[str, Callable[..., Any]]


def create_semantic_router(deps: SemanticRouteDependencies) -> SemanticRouteBundle:
    router = APIRouter()

    def hydrate_results(
        active_manager: Any,
        hits: list[Any],
        maximum: int,
        *,
        exclude_event_id: int | None = None,
        classifier_matches: dict[str, bool] | None = None,
    ) -> list[dict[str, Any]]:
        best_by_event: dict[int, Any] = {}
        canonical_by_event: dict[int, dict] = {}
        seen_incidents: set[str] = set()
        metadata_resolver = getattr(
            active_manager.events, "scene_incident_metadata", None
        )
        canonical_metadata = (
            metadata_resolver([hit.event_id for hit in hits])
            if callable(metadata_resolver)
            else {}
        )
        scene_resolver = getattr(active_manager.events, "scene_incident", None)
        for hit in hits:
            if exclude_event_id is not None and hit.event_id == exclude_event_id:
                continue
            incident = canonical_metadata.get(hit.event_id)
            if incident is None and not callable(metadata_resolver):
                incident = (
                    scene_resolver(event_id=hit.event_id)
                    if callable(scene_resolver)
                    else None
                )
            if incident:
                incident_id = str(incident["incident_id"])
                if incident_id in seen_incidents:
                    continue
                seen_incidents.add(incident_id)
                canonical_by_event[hit.event_id] = incident
            best_by_event.setdefault(hit.event_id, hit)
            if len(best_by_event) >= maximum:
                break
        event_rows = {
            int(row["id"]): {
                "id": int(row["id"]),
                "camera_id": str(row.get("camera_id") or ""),
                "kind": str(row.get("kind") or ""),
                "created_at": str(row.get("created_at") or ""),
            }
            for row in active_manager.events.get_many(list(best_by_event))
        }
        observations_by_event: dict[int, list[dict[str, Any]]] = {}
        for_event_ids = getattr(active_manager, "face_identity_observations", None)
        if callable(for_event_ids):
            for observation in for_event_ids(list(best_by_event)):
                observations_by_event.setdefault(
                    int(observation["event_id"]), []
                ).append(observation)

        for event_id, event in event_rows.items():
            observations = observations_by_event.get(event_id, [])
            if not observations:
                continue
            faces: list[dict[str, Any]] = []
            for observation in observations:
                person_id = observation.get("person_id")
                if person_id is None:
                    continue
                faces.append({
                    "observation_id": int(observation.get("observation_id") or 0),
                    "identity_id": int(person_id),
                    "person_id": int(person_id),
                    "name": str(
                        observation.get("person_name")
                        or f"Person {int(person_id)}"
                    ),
                    "status": (
                        "automatic"
                        if bool(observation.get("auto_identified"))
                        or str(observation.get("review_status") or "")
                        == "auto_identified"
                        else "confirmed"
                    ),
                    "review_status": str(
                        observation.get("review_status") or "confirmed"
                    ),
                    "source": (
                        "automatic"
                        if bool(observation.get("auto_identified"))
                        or str(observation.get("review_status") or "")
                        == "auto_identified"
                        else "operator"
                    ),
                    "confidence": float(
                        observation.get("match_confidence") or 0.0
                    ),
                })
            if faces:
                event["faces"] = faces
                apply_event_identity(event)

        base_path = active_manager.config.base_path
        results = []
        for event_id, hit in best_by_event.items():
            event = event_rows.get(event_id)
            if event is None:
                continue
            thumbnail_url = f"{base_path}/api/events/{event_id}/thumbnail.jpg?width=320&quality=82&object_focus=true&aspect_w=16&aspect_h=11"
            snapshot_url = f"{base_path}/api/events/{event_id}/snapshot.jpg"
            bbox = hit.bbox
            if bbox and len(bbox) == 4:
                try:
                    bbox_values = ",".join(str(int(round(float(value)))) for value in bbox)
                    thumbnail_url = (
                        f"{base_path}/api/events/{event_id}/thumbnail.jpg"
                        f"?width=320&quality=82&focus_bbox={bbox_values}&aspect_w=16&aspect_h=11"
                    )
                except (TypeError, ValueError, OverflowError):
                    pass
            observation_id = str(getattr(hit, "observation_id", "") or "")
            if observation_id:
                from urllib.parse import quote
                snapshot_url = f"{base_path}/api/incidents/observations/{quote(observation_id, safe='')}/snapshot"
                if classifier_matches is not None:
                    snapshot_url = f"{base_path}/api/object-classifiers/crops/{quote(observation_id, safe='')}"
                thumbnail_url = snapshot_url
            canonical = canonical_by_event.get(event_id)
            results.append({
                "incident_id": canonical["incident_id"] if canonical else None,
                "establishment": canonical.get("establishment") if canonical else None,
                "score": round(hit.score, 6),
                "rank_score": round(
                    hit.rank_score if hit.rank_score is not None else hit.score,
                    6,
                ),
                "match_strength": hit.match_strength,
                "component_scores": dict(hit.component_scores or {}),
                "attributes": dict(getattr(hit, "attributes", None) or {}),
                "evidence": {
                    "source_kind": hit.source_kind,
                    "source_key": hit.source_key,
                    "object_label": hit.object_label,
                    "bbox": hit.bbox,
                    "observation_id": observation_id or None,
                    **({"alternate_match": classifier_matches[observation_id]} if classifier_matches is not None else {}),
                },
                "event": event,
                "snapshot_url": snapshot_url,
                "thumbnail_url": thumbnail_url,
            })
        return results

    @router.get("/api/semantic-search/status")
    def semantic_search_status() -> dict[str, Any]:
        with manager_generation_lease(
            deps.manager_access, deps.manager_lock, deps.get_manager
        ) as active_manager:
            return active_manager.semantic_search_status()

    @router.post("/api/semantic-search")
    def semantic_search(request: SemanticSearchRequest) -> dict[str, Any]:
        with manager_generation_lease(
            deps.manager_access, deps.manager_lock, deps.get_manager
        ) as active_manager:
            maximum = min(request.limit, active_manager.config.semantic_search.max_results)
            semantic_service = active_manager.semantic_search
            try:
                search_filters: dict[str, Any] = {}
                if request.priority:
                    search_filters["priority"] = request.priority
                if request.attributes:
                    search_filters["attributes"] = request.attributes
                if request.classifier_key:
                    search_filters["classifier_crops"] = True
                hits = semantic_service.search_text(
                    request.query,
                    camera_ids=request.camera_ids,
                    object_labels=request.object_labels,
                    start_at=request.start_at,
                    end_at=request.end_at,
                    limit=maximum * 4,
                    minimum_score=request.minimum_score,
                    **search_filters,
                )
            except SemanticAttributeError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except (RuntimeError, ValueError) as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            selected = None
            if request.classifier_key:
                hits = [hit for hit in hits if hit.observation_id and hit.bbox
                        and hit.bbox[2] > hit.bbox[0] and hit.bbox[3] > hit.bbox[1]]
                job = getattr(active_manager, "object_classes", None)
                selected = active_manager.events.classifier_search_observations(
                    request.classifier_key, [hit.observation_id for hit in hits],
                    generation=job.generation if job else None)
                if selected is None:
                    raise HTTPException(status_code=404, detail="classifier was not found")
                hits = [hit for hit in hits if hit.observation_id in selected]
            results = hydrate_results(active_manager, hits, maximum, classifier_matches=selected)
            return {
                "query": request.query.strip(),
                "attributes": request.attributes,
                "count": len(results),
                "results": results,
            }

    @router.post("/api/semantic-search/visual")
    def semantic_visual_search(
        request: SemanticVisualSearchRequest,
    ) -> dict[str, Any]:
        with manager_generation_lease(
            deps.manager_access, deps.manager_lock, deps.get_manager
        ) as active_manager:
            event = active_manager.events.get(request.event_id)
            if event is None:
                raise HTTPException(status_code=404, detail="event not found")
            maximum = min(
                request.limit,
                active_manager.config.semantic_search.max_results,
            )
            try:
                hits = active_manager.semantic_search.search_event_object(
                    event,
                    request.object_index,
                    camera_ids=request.camera_ids,
                    object_labels=request.object_labels,
                    source_kinds=request.source_kinds,
                    start_at=request.start_at,
                    end_at=request.end_at,
                    limit=maximum,
                    minimum_score=request.minimum_score,
                    exclude_event_ids=(
                        [request.event_id] if request.exclude_anchor else []
                    ),
                    unique_events=True,
                )
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            objects = semantic_event_objects(event)
            object_label = (
                str(objects[request.object_index].get("label") or "")
                if request.object_index < len(objects)
                else ""
            )
            results = hydrate_results(
                active_manager,
                hits,
                maximum,
                exclude_event_id=request.event_id if request.exclude_anchor else None,
            )
            return {
                "query_mode": "visual",
                "event_id": request.event_id,
                "object_index": request.object_index,
                "object_label": object_label,
                "count": len(results),
                "results": results,
            }

    @router.post("/api/semantic-search/visual-frame")
    def semantic_visual_frame_search(
        request: SemanticVisualFrameSearchRequest,
    ) -> dict[str, Any]:
        with manager_generation_lease(
            deps.manager_access, deps.manager_lock, deps.get_manager
        ) as active_manager:
            if active_manager.camera(request.camera_id) is None:
                raise HTTPException(status_code=404, detail="camera not found")
            rows = active_manager.recorder.recording_rows_between(
                request.camera_id,
                request.epoch - 0.001,
                request.epoch + 0.001,
                request.source,
                discover_missing=False,
            )
            row = next(
                (
                    candidate
                    for candidate in rows
                    if float(candidate.get("start_epoch") or 0) <= request.epoch
                    < float(candidate.get("end_epoch") or 0)
                ),
                None,
            )
            if row is None:
                raise HTTPException(
                    status_code=404,
                    detail="no recording exists at this time",
                )

            maximum = min(
                request.limit,
                active_manager.config.semantic_search.max_results,
            )
            try:
                preview_path = deps.recording_preview_path(
                    active_manager,
                    row,
                    request.epoch,
                    width=1280,
                    exact=True,
                )
                frame = cv2.imread(str(preview_path))
                if frame is None or frame.size == 0:
                    raise ValueError("recording frame preview is unavailable")
                image_height, image_width = frame.shape[:2]
                x1, y1, x2, y2 = normalized_crop_bounds(
                    image_width,
                    image_height,
                    x=request.x,
                    y=request.y,
                    width=request.width,
                    height=request.height,
                )
                crop = frame[y1:y2, x1:x2]
                if crop.size == 0:
                    raise ValueError("selected recording frame crop is empty")
                hits = active_manager.semantic_search.search_image(
                    crop,
                    camera_ids=request.camera_ids,
                    object_labels=request.object_labels,
                    source_kinds=request.source_kinds,
                    start_at=request.start_at,
                    end_at=request.end_at,
                    limit=maximum,
                    minimum_score=request.minimum_score,
                    exclude_event_ids=(
                        [request.exclude_event_id]
                        if request.exclude_event_id is not None
                        else []
                    ),
                    unique_events=True,
                )
            except HTTPException:
                raise
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc

            results = hydrate_results(
                active_manager,
                hits,
                maximum,
                exclude_event_id=request.exclude_event_id,
            )
            return {
                "query_mode": "visual",
                "camera_id": request.camera_id,
                "epoch": request.epoch,
                "crop": {
                    "x": request.x,
                    "y": request.y,
                    "width": request.width,
                    "height": request.height,
                },
                "count": len(results),
                "results": results,
            }

    return SemanticRouteBundle(
        router=router,
        handlers={
            "semantic_search_status": semantic_search_status,
            "semantic_search": semantic_search,
            "semantic_visual_search": semantic_visual_search,
            "semantic_visual_frame_search": semantic_visual_frame_search,
        },
    )
