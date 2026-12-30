"""Routes for user-trained object classifiers and tagging objects of incidents.

Reads use the read scope; every write uses the admin scope, the default for
mutating routes (``security.required_api_scope``).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..manager_access import ManagerAccessCoordinator, manager_generation_lease
from .model import MIN_VISITS, OTHER, spec_from_rows, visit_count
from .service import EDIT_REFRESH_DELAY_SECONDS, REFRESH_DELAY_SECONDS

LOGGER = logging.getLogger(__name__)
_KEY = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
# Tag samples per object, preferring recorded main crops, then larger area.
MAX_SAMPLES_PER_TAG = 8
# Classifier page: objects per bulk tag, visits per page.
MAX_BULK_OBJECTS = 100
MAX_PAGE = 100
# Pictures kept per object by a bulk tag: each is a full snapshot decode.
BULK_CROP_PICTURES = 2
# Seconds a classifier's per-class counts are reused: the status line polls.
NAMED_COUNTS_SECONDS = 60.0
# Class logos: uploaded by an administrator, shown on the Classifier page.
MAX_LOGO_BYTES = 256 * 1024
# An SVG logo opened on its own must not run anything: it is served sandboxed.
_LOGO_HEADERS = {"Content-Security-Policy": "default-src 'none'; img-src data:; style-src 'unsafe-inline'; sandbox",
                 "X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=86400"}


# What may come before an SVG's root element: an XML declaration, comments,
# processing instructions and a DOCTYPE (editors write all of these).
# No two parts may match the same text: an unterminated prolog then fails in
# linear time instead of retrying every split (a 256 KB upload took minutes).
_SVG_PROLOG = re.compile(rb"\s*(?:<\?.*?\?>|<!--.*?-->|<!doctype[^\[>]*(?:\[.*?\]\s*)?>)", re.DOTALL)


def _logo_type(data: bytes) -> str | None:
    """The image type of an uploaded logo, from its bytes; None if not an accepted image."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    text = data.removeprefix(b"\xef\xbb\xbf").lower()
    position = 0
    while match := _SVG_PROLOG.match(text, position):
        if match.end() == position:
            break
        position = match.end()
    if text[position:].lstrip().startswith(b"<svg"):
        return "image/svg+xml"
    return None


# Path segments under /api/object-classifiers that are not classifier keys.
_RESERVED_KEYS = frozenset({"crops"})


@dataclass(frozen=True, slots=True)
class ObjectClassRouteDependencies:
    get_manager: Callable[[], Any]
    manager_lock: threading.RLock
    manager_access: ManagerAccessCoordinator


def _key(value: str) -> str:
    value = str(value or "").strip().lower()
    if not _KEY.fullmatch(value):
        raise ValueError("keys use lowercase letters, digits, '-' and '_' (at most 48)")
    if value in _RESERVED_KEYS:
        raise ValueError(f"'{value}' is reserved")
    return value


def _texts(values: list[str] | None, limit: int) -> list[str]:
    cleaned = [str(value).strip() for value in values or [] if str(value).strip()]
    if len(cleaned) > limit or any(len(value) > 120 for value in cleaned):
        raise ValueError(f"at most {limit} prompts of up to 120 characters")
    return cleaned


class _Stripped(BaseModel):
    # A name or label of spaces only is empty: it would show as a blank tile,
    # summary and MQTT label.
    model_config = ConfigDict(str_strip_whitespace=True)


class ClassRequest(_Stripped):
    key: str
    label: str = Field(..., min_length=1, max_length=48)
    prompts: list[str] = Field(default_factory=list)

    _check_key = field_validator("key")(lambda cls, value: _key(value))
    _check_prompts = field_validator("prompts")(lambda cls, value: _texts(value, 12))


class ClassPatch(_Stripped):
    label: str | None = Field(default=None, min_length=1, max_length=48)
    prompts: list[str] | None = None
    position: int | None = Field(default=None, ge=0, le=1000)

    _check_prompts = field_validator("prompts")(lambda cls, value: None if value is None else _texts(value, 12))


class ClassifierRequest(_Stripped):
    key: str
    name: str = Field(..., min_length=1, max_length=64)
    labels: list[str] = Field(..., min_length=1, max_length=8)
    noun: str = Field(default="", max_length=32)
    background: Literal["auto", "tagged"] = "tagged"
    other_prompts: list[str] = Field(default_factory=list)
    classes: list[ClassRequest] = Field(default_factory=list, max_length=64)
    min_side: int = Field(default=64, ge=16, le=1024)
    enabled: bool = True

    _check_key = field_validator("key")(lambda cls, value: _key(value))
    _check_other = field_validator("other_prompts")(lambda cls, value: _texts(value, 32))

    @field_validator("labels")
    @classmethod
    def _labels(cls, value: list[str]) -> list[str]:
        labels = list(dict.fromkeys(str(item).strip().lower() for item in value if str(item).strip()))
        if not labels:
            raise ValueError("at least one detector label is required")
        return labels


class SearchRequest(_Stripped):
    query: str = Field(..., min_length=1, max_length=500)
    start_at: str = Field(default="", max_length=64)
    limit: int = Field(default=MAX_PAGE, ge=1, le=500)


class BulkTagRequest(BaseModel):
    # class_key: a class, or null for "Not any of these"; clear removes the tags.
    class_key: str | None = Field(default=None, alias="class", max_length=48)
    clear: bool = False
    objects: list[str] = Field(..., min_length=1, max_length=MAX_BULK_OBJECTS)

    @model_validator(mode="after")
    def _class_is_sent(self) -> "BulkTagRequest":
        # Left out or misnamed ("class_key"), it would silently train "Not any of these".
        if not self.clear and "class_key" not in self.model_fields_set:
            raise ValueError("class is required: a class key, or null for Not any of these")
        return self


class IgnoreRequest(BaseModel):
    # ignored false stops ignoring the objects.
    ignored: bool = True
    objects: list[str] = Field(..., min_length=1, max_length=MAX_BULK_OBJECTS)


class ClassifierPatch(_Stripped):
    name: str | None = Field(default=None, min_length=1, max_length=64)
    enabled: bool | None = None
    labels: list[str] | None = Field(default=None, min_length=1, max_length=8)
    noun: str | None = Field(default=None, max_length=32)
    other_prompts: list[str] | None = None
    min_side: int | None = Field(default=None, ge=16, le=1024)

    _check_other = field_validator("other_prompts")(lambda cls, value: None if value is None else _texts(value, 32))
    _check_labels = field_validator("labels")(
        lambda cls, value: None if value is None else ClassifierRequest._labels(value))


def create_object_class_router(deps: ObjectClassRouteDependencies) -> APIRouter:
    router = APIRouter()

    def manager() -> Any:
        return deps.get_manager()

    def service(active: Any) -> Any:
        return getattr(active, "object_classes", None)

    def refresh(active: Any) -> None:
        """A classifier edit: scoring under the old definition ends after a short settle."""
        job = service(active)
        if job is not None:
            job.request_refresh(delay=EDIT_REFRESH_DELAY_SECONDS)

    def describe(active: Any) -> list[dict[str, Any]]:
        job = service(active)
        generation = job.generation if job is not None else None
        smart_search = bool(active.config.semantic_search.enabled)
        switch = bool(active.config.semantic_search.object_classifiers)
        epochs = active.events.object_classifier_sample_counts()
        ignored = active.events.object_class_ignored_visits()
        examples = active.events.object_class_examples()
        logos = active.events.object_class_logo_versions()
        result = []
        for classifier, classes in active.events.object_classifier_rows():
            spec = spec_from_rows(classifier, classes)
            tags = epochs.get(int(classifier["id"]), {})
            probe = active.events.object_classifier_probe(spec.id, generation) if generation else None
            in_probe: list[str] = []
            if probe is not None and probe.get("classes_json"):
                in_probe = [key for key in json.loads(probe["classes_json"]).get("classes", []) if key]
            state = ("disabled" if not classifier["enabled"] else "smart_search_off" if not (smart_search and switch)
                     else "active")
            result.append({
                "key": spec.key, "name": spec.name, "enabled": spec.enabled, "labels": list(spec.labels),
                "noun": spec.noun, "background": spec.background, "other_prompts": list(spec.other_prompts),
                "min_side": spec.min_side, "revision": spec.revision, "state": state,
                "other_tags": {"samples": len(tags.get(OTHER, [])), "visits": visit_count(tags.get(OTHER, []))},
                "ignored": {"visits": ignored.get(spec.id, 0)},
                "other_example": examples.get(spec.id, {}).get(OTHER),
                "classes": [
                    {
                        "key": row["key"], "label": row["label"], "archived": bool(row["archived"]),
                        "prompts": json.loads(row["prompts_json"]),
                        "measured": bool(generation) and any(
                            item.key == row["key"] and spec.is_measured(item, generation) for item in spec.classes),
                        "samples": len(tags.get(row["key"], [])),
                        "visits": visit_count(tags.get(row["key"], [])),
                        "in_probe": row["key"] in in_probe,
                        "example": examples.get(spec.id, {}).get(row["key"]),
                        "logo": logos.get(spec.id, {}).get(row["key"]),
                    }
                    for row in classes
                ],
                "min_visits": MIN_VISITS,
            })
        return result

    # Classifier page ------------------------------------------------------

    @router.get("/api/object-classifiers/crops/{observation_id}")
    def crop_image(observation_id: str) -> Response:
        active = manager()
        job = service(active)
        source = active.events.object_crop_image_source(observation_id, generation=job.generation if job else None)
        jpeg = None
        if source is not None:
            jpeg = source.get("crop_jpeg")
            if jpeg is None and job is not None:
                jpeg = job.crop_jpeg(str(source["image_path"]), str(source["bbox_json"]))
        if not jpeg:
            raise HTTPException(status_code=404, detail="crop is not available")
        return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})

    @router.get("/api/object-classifiers/{key}/review")
    def review(key: str, limit: int = Query(24, ge=1, le=MAX_PAGE), offset: int = Query(0, ge=0)) -> dict[str, Any]:
        active = manager()
        job = service(active)
        result = active.events.object_class_review(key, limit, offset, generation=job.generation if job else None)
        if result is None:
            raise HTTPException(status_code=404, detail="classifier was not found")
        return result

    named_cache: dict[int, tuple[float, dict[str, int]]] = {}
    named_lock = threading.Lock()

    def named_counts(active: Any, classifier_id: int) -> dict[str, int]:
        now = time.monotonic()
        with named_lock:
            cached = named_cache.get(classifier_id)
        if cached is not None and now - cached[0] < NAMED_COUNTS_SECONDS:
            return cached[1]
        counts = active.events.object_class_named_counts(classifier_id)
        with named_lock:
            named_cache[classifier_id] = (now, counts)
        return counts

    @router.get("/api/object-classifiers/{key}/status")
    def training_status(key: str) -> dict[str, Any]:
        """The Classifier page's status line: retrain countdown, rescore progress,
        when the probe was last trained, and objects named per class."""
        active = manager()
        row = next((classifier for classifier, _ in active.events.object_classifier_rows() if classifier["key"] == key), None)
        if row is None:
            raise HTTPException(status_code=404, detail="classifier was not found")
        classifier_id = int(row["id"])
        job = service(active)
        progress = job.training_status(classifier_id) if job is not None else {"training_in": None, "scoring": None}
        generation = job.generation if job is not None else None
        probe = active.events.object_classifier_probe(classifier_id, generation) if generation else None
        return {
            "state": job.state if job is not None else "stopped",
            **progress,
            "training_delay": REFRESH_DELAY_SECONDS,
            "trained_at": probe["trained_at"] if probe else None,
            "named": named_counts(active, classifier_id),
        }

    @router.get("/api/object-classifiers/{key}/tagged")
    def tagged(key: str, class_key: str = Query("", alias="class", max_length=48),
               limit: int = Query(24, ge=1, le=MAX_PAGE), offset: int = Query(0, ge=0)) -> dict[str, Any]:
        result = manager().events.object_class_tagged(key, class_key, limit, offset)
        if result is None:
            raise HTTPException(status_code=404, detail="classifier was not found")
        return result

    @router.post("/api/object-classifiers/{key}/train")
    def train_now(key: str) -> dict[str, Any]:
        """Retrain on the tags now instead of after the pause (admin)."""
        active = manager()
        if key not in {row["key"] for row, _ in active.events.object_classifier_rows() if row["enabled"]}:
            raise HTTPException(status_code=404, detail="classifier was not found")
        job = service(active)
        if job is None:
            raise HTTPException(status_code=503, detail="object classification is not running")
        if not job.ready:
            # A refresh it cannot take would sit due, and the page would show
            # training that never starts.
            raise HTTPException(status_code=409, detail="training waits until Smart Search and object classifiers are on and loaded")
        job.request_refresh(delay=0.0)
        return training_status(key)

    @router.get("/api/object-classifiers/{key}/ignored")
    def ignored_visits(key: str, limit: int = Query(24, ge=1, le=MAX_PAGE), offset: int = Query(0, ge=0)) -> dict[str, Any]:
        result = manager().events.object_class_ignored(key, limit, offset)
        if result is None:
            raise HTTPException(status_code=404, detail="classifier was not found")
        return result

    @router.post("/api/object-classifiers/{key}/ignored")
    def ignore_objects(key: str, request: IgnoreRequest) -> dict[str, Any]:
        """Ignore objects ("can't tell"): out of the review queue and out of training.
        An ignored object's tags are removed, since it is no longer an answer."""
        active = manager()
        if key not in {row["key"] for row, _ in active.events.object_classifier_rows() if row["enabled"]}:
            raise HTTPException(status_code=404, detail="classifier was not found")
        done: list[str] = []
        failed: list[dict[str, str]] = []
        published: dict[str, int] = {}
        try:
            for object_id in dict.fromkeys(request.objects):
                try:
                    place = active.events.scene_object_incident(object_id)
                    if place is None:
                        raise HTTPException(status_code=404, detail="object was not found")
                    if request.ignored and active.events.object_class_tag(key, object_id) is not None:
                        published[place[0]] = tag_object_class(active, place[0], object_id, key, None, None, clear=True)
                    if not active.events.set_object_class_ignored(key, object_id, request.ignored):
                        raise HTTPException(status_code=409, detail="object or classifier changed; refresh and try again")
                    done.append(object_id)
                except HTTPException as exc:
                    failed.append({"object_id": object_id, "detail": str(exc.detail)})
                except Exception as exc:  # one object's failure must not lose the others' publications
                    LOGGER.warning("ignoring object %s for a classifier failed: %s", object_id, exc)
                    failed.append({"object_id": object_id, "detail": "could not be changed"})
        finally:
            for incident_id, revision in published.items():
                active.state_events.publish("incident", {
                    "incident_id": incident_id, "revision": revision, "updated": True, "reason": "operator_correction"})
        return {"tagged": done, "failed": failed, "classifier": _one(describe(active), key)}

    @router.post("/api/object-classifiers/{key}/search")
    def search(key: str, request: SearchRequest) -> dict[str, Any]:
        """Visits Smart Search finds for a description that still need an answer."""
        with manager_generation_lease(deps.manager_access, deps.manager_lock, deps.get_manager) as active:
            def search_labels(connection=None):
                labels = active.events.object_classifier_labels(key, connection=connection)
                if labels is None:
                    raise HTTPException(status_code=404, detail="classifier was not found")
                return labels

            # Reject unknown keys before encoding. A classifier can be edited
            # during encoding, so take the actual filter from the index read.
            search_labels()
            limit = min(request.limit, active.config.semantic_search.max_results)
            result = None

            def read_ranked(connection, generation, observation_ids):
                nonlocal result
                result = active.events.object_class_search(
                    key, observation_ids, limit, generation=generation, connection=connection)
                if result is None:
                    raise HTTPException(status_code=404, detail="classifier was not found")

            try:
                hits = active.semantic_search.search_text(
                    request.query, object_labels=search_labels, start_at=request.start_at,
                    limit=limit, classifier_crops=True, ranked_observations=read_ranked)
            except (RuntimeError, ValueError) as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            if result is None:
                # Providers returning an ordinary hit list have no index
                # snapshot to lend. Hydrate their hits in a store snapshot.
                job = service(active)
                result = active.events.object_class_search(
                    key, [hit.observation_id for hit in hits], limit, generation=job.generation if job else None)
            if result is None:
                raise HTTPException(status_code=404, detail="classifier was not found")
            return result

    @router.post("/api/object-classifiers/{key}/tags")
    def bulk_tag(key: str, request: BulkTagRequest) -> dict[str, Any]:
        """Tag (or clear) each object; a failed object is reported, the rest still apply."""
        active = manager()
        # Request-wide failures first; inside the loop every error is one object's.
        rows = {row["key"]: classes for row, classes in active.events.object_classifier_rows() if row["enabled"]}
        if key not in rows:
            raise HTTPException(status_code=404, detail="classifier was not found")
        if not request.clear and request.class_key and request.class_key not in {
                item["key"] for item in rows[key] if not item["archived"]}:
            raise HTTPException(status_code=404, detail="class was not found")
        job = service(active)
        if not request.clear and (job is None or job.generation is None):
            raise HTTPException(status_code=503, detail="Smart Search is not ready")
        done: list[str] = []
        failed: list[dict[str, str]] = []
        published: dict[str, int] = {}
        try:
            for object_id in dict.fromkeys(request.objects):
                try:
                    place = active.events.scene_object_incident(object_id)
                    if place is None:
                        raise HTTPException(status_code=404, detail="object was not found")
                    if place[1] == "unconfirmed":
                        raise HTTPException(status_code=422, detail="the incident is not confirmed")
                    published[place[0]] = tag_object_class(
                        active, place[0], object_id, key, request.class_key or None, None, clear=request.clear,
                        crop_pictures=BULK_CROP_PICTURES)
                    done.append(object_id)
                except HTTPException as exc:
                    failed.append({"object_id": object_id, "detail": str(exc.detail)})
                except Exception as exc:  # one object's failure must not lose the others' publications
                    LOGGER.warning("bulk object class tag failed for %s: %s", object_id, exc)
                    failed.append({"object_id": object_id, "detail": "could not be tagged"})
        finally:
            for incident_id, revision in published.items():
                active.state_events.publish("incident", {
                    "incident_id": incident_id, "revision": revision, "updated": True, "reason": "operator_correction"})
        return {"tagged": done, "failed": failed, "classifier": _one(describe(active), key)}

    @router.get("/api/object-classifiers")
    def list_classifiers() -> dict[str, Any]:
        active = manager()
        job = service(active)
        return {"job": job.status() if job is not None else {"state": "stopped"}, "classifiers": describe(active)}

    @router.post("/api/object-classifiers", status_code=201)
    def create_classifier(request: ClassifierRequest) -> dict[str, Any]:
        active = manager()
        definition = request.model_dump()
        definition["noun"] = definition["noun"] or definition["labels"][0]
        definition["classes"] = [item.model_dump() for item in request.classes]
        if len({item["key"] for item in definition["classes"]}) != len(definition["classes"]):
            raise HTTPException(status_code=422, detail="class keys must be unique")
        try:
            active.events.create_object_classifier(definition)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        refresh(active)
        return _one(describe(active), request.key)

    @router.patch("/api/object-classifiers/{key}")
    def update_classifier(key: str, request: ClassifierPatch) -> dict[str, Any]:
        active = manager()
        if not active.events.update_object_classifier(key, request.model_dump(exclude_unset=True)):
            raise HTTPException(status_code=404, detail="classifier was not found")
        refresh(active)
        return _one(describe(active), key)

    @router.delete("/api/object-classifiers/{key}")
    def delete_classifier(key: str) -> dict[str, Any]:
        active = manager()
        if not active.events.delete_object_classifier(key):
            raise HTTPException(status_code=404, detail="classifier was not found")
        refresh(active)
        return {"deleted": key}

    @router.post("/api/object-classifiers/{key}/classes", status_code=201)
    def add_class(key: str, request: ClassRequest) -> dict[str, Any]:
        active = manager()
        try:
            found = active.events.add_object_classifier_class(key, request.model_dump())
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not found:
            raise HTTPException(status_code=404, detail="classifier was not found")
        refresh(active)
        return _one(describe(active), key)

    @router.patch("/api/object-classifiers/{key}/classes/{class_key}")
    def update_class(key: str, class_key: str, request: ClassPatch) -> dict[str, Any]:
        active = manager()
        if not active.events.update_object_classifier_class(key, class_key, request.model_dump(exclude_unset=True)):
            raise HTTPException(status_code=404, detail="class was not found")
        refresh(active)
        return _one(describe(active), key)

    @router.get("/api/object-classifiers/{key}/classes/{class_key}/logo")
    def class_logo(key: str, class_key: str) -> Response:
        logo = manager().events.object_class_logo(key, class_key)
        if logo is None:
            raise HTTPException(status_code=404, detail="this class has no logo")
        content_type, image, updated_at = logo
        etag = '"' + hashlib.sha256(updated_at.encode() + image).hexdigest()[:16] + '"'
        return Response(image, media_type=content_type, headers={**_LOGO_HEADERS, "ETag": etag})

    @router.put("/api/object-classifiers/{key}/classes/{class_key}/logo")
    async def upload_class_logo(key: str, class_key: str, request: Request) -> dict[str, Any]:
        """The request body is the image itself (PNG, JPEG, WebP or SVG, up to 256 KB)."""
        too_large = HTTPException(status_code=413, detail="the logo must be 256 KB or smaller")
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > MAX_LOGO_BYTES:
            raise too_large
        # Counted as it arrives: a chunked body has no length to check first.
        received = bytearray()
        async for chunk in request.stream():
            received.extend(chunk)
            if len(received) > MAX_LOGO_BYTES:
                raise too_large
        data = bytes(received)
        if not data:
            raise HTTPException(status_code=422, detail="send the logo image as the request body")

        def store() -> dict[str, Any]:
            # Sniffing the bytes, the store's lock and SQLite wait, and describe()'s
            # reads belong off the event loop, like the sync routes in the threadpool.
            content_type = _logo_type(data)
            if content_type is None:
                raise HTTPException(status_code=415, detail="the logo must be a PNG, JPEG, WebP or SVG image")
            active = manager()
            if not active.events.set_object_class_logo(key, class_key, content_type, data):
                raise HTTPException(status_code=404, detail="class was not found")
            return _one(describe(active), key)

        return await asyncio.to_thread(store)

    @router.delete("/api/object-classifiers/{key}/classes/{class_key}/logo")
    def remove_class_logo(key: str, class_key: str) -> dict[str, Any]:
        active = manager()
        if not active.events.set_object_class_logo(key, class_key, None, None):
            raise HTTPException(status_code=404, detail="class was not found")
        return _one(describe(active), key)

    @router.delete("/api/object-classifiers/{key}/classes/{class_key}")
    def archive_class(key: str, class_key: str) -> dict[str, Any]:
        active = manager()
        if not active.events.update_object_classifier_class(key, class_key, {}, archive=True):
            raise HTTPException(status_code=404, detail="class was not found")
        refresh(active)
        return _one(describe(active), key)

    return router


def tag_object_class(
    active: Any, incident_id: str, object_id: str, classifier_key: str, class_key: str | None,
    expected_revision: int | None, *, clear: bool, crop_pictures: int = MAX_SAMPLES_PER_TAG,
) -> int:
    """Tag one object of an incident for one classifier and return the new revision.

    ``class_key`` None (not clearing) is "Not any of these". Among eligible
    crops with vectors, take recorded main first, largest first within each group.
    """
    rows = {row["key"]: (row, classes) for row, classes in active.events.object_classifier_rows()}
    if classifier_key not in rows or not rows[classifier_key][0]["enabled"]:
        raise HTTPException(status_code=404, detail="classifier was not found")
    spec = spec_from_rows(*rows[classifier_key])
    job = getattr(active, "object_classes", None)
    generation = job.generation if job is not None else None
    samples: list[dict[str, Any]] = []
    if not clear:
        if generation is None:
            raise HTTPException(status_code=503, detail="Smart Search is not ready")
        crops = active.events.object_crops_for_tagging(object_id, spec.labels, generation)
        eligible = [crop for crop in crops if crop["min_side"] >= spec.min_side] or crops
        for position, crop in enumerate(eligible[:MAX_SAMPLES_PER_TAG]):
            jpeg = None
            try:
                if position < crop_pictures:
                    jpeg = job.crop_jpeg(str(crop["image_path"]), str(crop["bbox_json"]))
            except Exception as exc:  # the vector is the sample; the picture is optional
                LOGGER.debug("object class tag crop unavailable: %s", exc)
            samples.append({**crop, "crop_jpeg": jpeg})
        if not samples:
            raise HTTPException(status_code=422, detail="this object has no Smart Search crops yet")
    outcome, revision = active.events.tag_scene_object_class(
        incident_id, expected_revision, object_id, classifier_key,
        None if clear else (class_key or OTHER), samples, generation or ("", ""))
    if outcome == "conflict":
        raise HTTPException(status_code=409, detail="incident changed; reload it and try again")
    if outcome == "missing":
        raise HTTPException(status_code=404, detail="incident, object or class was not found")
    if outcome == "not_applicable":
        raise HTTPException(status_code=422, detail="this classifier does not apply to the object's label")
    if job is not None:
        # Tags settle into a retrain once the tagging session pauses; only this
        # classifier's page counts down to it.
        job.request_refresh(classifier_id=spec.id)
    return revision


def _one(items: list[dict[str, Any]], key: str) -> dict[str, Any]:
    for item in items:
        if item["key"] == key:
            return item
    raise HTTPException(status_code=404, detail="classifier was not found")
