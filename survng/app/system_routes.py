"""System status, capability, catalog, and server-event HTTP boundaries."""

from __future__ import annotations

import asyncio
import json
import platform
import queue
import shutil
import time
from collections.abc import Callable
from contextlib import aclosing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from . import process_exit
from .detector_labels import openvino_package_classes
from .motion_pipeline import MotionStageRegistry, motion_pipeline_catalog
from .security import authenticate_api_token, authenticate_session


SSE_HEARTBEAT_SECONDS = 15.0
SSE_DISCONNECT_POLL_SECONDS = 1.0
# Light system summary cadence on state=1 integration streams.
SYSTEM_STATE_STREAM_SECONDS = 30.0
DETECTOR_MODEL_SEARCH_BASES = (Path("models"), Path("/models"))


def detector_model_search_roots(
    active_model_path: str = "",
    bases: tuple[Path, ...] | None = None,
) -> list[Path]:
    """Return OpenVINO package directories to scan for Admin model metadata."""
    search_roots: set[Path] = set()
    for base in bases if bases is not None else DETECTOR_MODEL_SEARCH_BASES:
        if not base.exists():
            continue
        search_roots.add(base / "openvino_model")
        search_roots.update(base.glob("*_openvino_model"))
    search_roots.add(Path("openvino_model"))
    search_roots.update(Path(".").glob("*_openvino_model"))
    active_text = str(active_model_path or "").strip()
    if active_text:
        active_path = Path(active_text)
        if active_path.suffix.lower() == ".xml":
            search_roots.add(active_path.parent)
    return sorted(search_roots)


@dataclass(frozen=True, slots=True)
class SystemRouteDependencies:
    get_manager: Callable[[], Any]
    get_config: Callable[[], Any]
    system_telemetry: Any
    ffprobe_path: Callable[[], str]
    ffplay_path: Callable[[], str]
    ffmpeg_qsv_info: Callable[[], dict]
    ffmpeg_vaapi_info: Callable[[], dict]
    hardware_acceleration_mode: Callable[[], str]
    event_clip_window: Callable[[float | None, float | None], tuple[float, float]]
    recording_cache_status: Callable[[], dict]
    model_evaluation: Any
    motion_pipeline_registry: MotionStageRegistry


class ModelEvaluationRequest(BaseModel):
    baseline_path: str = Field(min_length=1, max_length=4096)
    candidate_path: str = Field(min_length=1, max_length=4096)
    sample_count: int = Field(default=200, ge=10, le=500)
    confidence: float = Field(default=0.25, ge=0.01, le=0.99)


@dataclass(frozen=True, slots=True)
class SystemRouteBundle:
    router: APIRouter
    handlers: dict[str, Callable[..., Any]]


def _sse_data(event_type: str, payload: object) -> str:
    encode = json.JSONEncoder(separators=(",", ":"), default=str).encode
    if event_type != "incident_notifications_state" or not isinstance(payload, dict):
        return encode(payload)

    # The native JSON encoder can hold the GIL through an entire recovery
    # snapshot, even on a worker thread. Give the loop a turn between
    # incidents while keeping one atomic SSE message for the subscriber.
    fields = []
    for key, value in payload.items():
        if key == "incidents" and isinstance(value, list):
            encoded = "[" + ",".join(map(encode, value)) + "]"
        else:
            encoded = encode(value)
        fields.append(f"{encode(key)}:{encoded}")
    return "{" + ",".join(fields) + "}"


def _sse_message(event_type: str, payload: object, event_id: str | None = None) -> str:
    lines = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event_type}")
    lines.append(f"data: {_sse_data(event_type, payload)}")
    return "\n".join(lines) + "\n\n"


class _EventStreamResponse(StreamingResponse):
    """Unsubscribe even if sending a yielded event raises or is cancelled."""

    async def stream_response(self, send) -> None:
        async with aclosing(self.body_iterator):
            await super().stream_response(send)


# Camera fields integrations display. camera_state also fires on ONVIF poll
# timestamps and counters (about 14 events/s here); forwarding only changes to
# these keeps a state=1 stream from overflowing its subscriber queue.
INTEGRATION_CAMERA_FIELDS = (
    "name", "running", "connected", "frame_fresh", "detection_enabled", "recording",
    "onvif_connected", "last_motion_at", "recording_enabled", "incident_notifications_enabled",
)


def _integration_camera_view(status: dict) -> tuple:
    return tuple(status.get(key) for key in INTEGRATION_CAMERA_FIELDS)


def _native_incident_notification(manager, payload: dict) -> dict | None:
    incident_allowed = manager.incident_notification_allowed(payload)
    if not incident_allowed and not payload.get("zone_alerts"):
        return None
    result = manager.incident_notification_payload(payload)
    if incident_allowed or any(alert["notifications_enabled"] for alert in result.get("zone_alerts", [])):
        return result
    return None


def _zone_recovery_chunk(manager, event) -> str | None:
    """Send fresh occupancy and missed alerts independently of incident revisions."""
    now = datetime.now(timezone.utc)

    def fresh(timestamp, seconds) -> bool:
        try:
            observed = datetime.fromisoformat(timestamp)
            return observed.tzinfo is not None and 0 <= (now - observed).total_seconds() < float(seconds)
        except (TypeError, ValueError, OverflowError):
            return False

    if event.type == "zone_occupancy":
        if fresh(event.data.get("timestamp"), event.data.get("fail_safe_seconds")):
            return _sse_message(event.type, event.data)
        return None

    # The incident may be filtered or already reconciled. Recheck the
    # alert's own camera and zone, including mutes since confirmation.
    payload = manager.incident_notification_payload(event.data)
    alerts = [alert for alert in payload["zone_alerts"]
              if alert["notifications_enabled"] and fresh(alert["confirmed_at"], 120)]
    if not alerts:
        return None
    return _sse_message(event.type, {**payload, "zone_alerts": alerts})


def _incidents_stream_chunk(
    manager, event, *, camera_views: dict[str, tuple] | None = None,
) -> str | None:
    """Native HA events: incident lifecycle and zone occupancy snapshots.

    ``camera_views`` (``state=1``) also forwards per-camera status, but only
    when a field in INTEGRATION_CAMERA_FIELDS changed for that connection.
    """
    if event.type == "zone_occupancy" and isinstance(event.data, dict):
        return _sse_message("zone_occupancy", event.data, event.id)
    if camera_views is not None and event.type == "camera_state" and isinstance(event.data, dict):
        camera_id = str(event.data.get("id") or "")
        view = _integration_camera_view(event.data)
        if not camera_id or camera_views.get(camera_id) == view:
            return None
        camera_views[camera_id] = view
        return _sse_message("camera_state", event.data, event.id)
    if event.type != "incident_lifecycle":
        return None
    payload = _native_incident_notification(manager, event.data)
    return _sse_message(event.type, payload, event.id) if payload is not None else None


def create_system_router(deps: SystemRouteDependencies) -> SystemRouteBundle:
    router = APIRouter()

    @router.get("/api/cameras")
    def cameras() -> list[dict]:
        return deps.get_manager().statuses()

    @router.get("/api/integrations/home-assistant")
    def home_assistant_metadata() -> dict[str, Any]:
        """Expose credential-safe, read-scoped entity metadata for HA."""
        config = deps.get_config()
        return {
            "schema_version": 1,
            "base_path": config.base_path,
            "incident_notifications": {"enabled": config.integration_notifications.enabled, "schema_version": 3, "transport": "sse", "mqtt_required": False},
            "mqtt": {
                "enabled": config.mqtt.enabled,
                "topic_prefix": config.mqtt.topic_prefix,
                "discovery_enabled": config.mqtt.discovery_enabled,
                "incident_events_enabled": config.mqtt.incident_events_enabled,
            },
            "cameras": [{
                "id": camera.id,
                "name": camera.name,
                "zones": [
                    {
                        "name": zone.name,
                        "object_classes": list(zone.object_classes),
                        "notifications_enabled": zone.notifications_enabled,
                    }
                    for zone in camera.zones
                    if zone.enabled
                ],
            } for camera in config.cameras],
        }

    @router.get("/api/events/stream")
    async def application_event_stream(request: Request) -> StreamingResponse:
        initial_config = deps.get_config()
        authorization = request.headers.get("authorization", "")
        cookie = request.headers.get("cookie", "")
        token = authenticate_api_token(authorization, initial_config.api_auth) if initial_config.api_auth.enabled else None
        session = authenticate_session(cookie, initial_config.web_auth) if initial_config.web_auth.enabled and token is None else None

        def authorized() -> bool:
            current = deps.get_config()
            if token is not None:
                principal = authenticate_api_token(authorization, current.api_auth) if current.api_auth.enabled else None
            elif session is not None:
                principal = authenticate_session(cookie, current.web_auth) if current.web_auth.enabled else None
            else:
                return not (current.api_auth.enabled or current.web_auth.enabled)
            return principal is not None and principal.permits("read")

        async def generate():
            active_manager = deps.get_manager()
            subscriber, subscription_cursor = active_manager.state_events.subscribe_with_cursor()
            try:
                yield "retry: 3000\n\n"
                query_params = getattr(request, "query_params", {})
                incidents_only = query_params.get("incidents_only") == "1"
                # Opt-in for integrations: camera snapshots and changes plus a
                # light periodic system summary, so they need not poll.
                include_state = incidents_only and query_params.get("state") == "1"
                # Web pages may name the event types they read (?types=a,b);
                # others are not sent. "connected" is always sent.
                wanted_types = {
                    item.strip() for item in str(query_params.get("types") or "").split(",") if item.strip()
                } if not incidents_only else set()

                def wanted(event_type: str) -> bool:
                    return not wanted_types or event_type in wanted_types
                camera_views: dict[str, tuple] | None = {} if include_state else None

                async def system_state() -> str:
                    return _sse_message("system_state", await asyncio.to_thread(
                        deps.system_telemetry.system_status, active_manager,
                        include_runtime_details=False,
                    ))
                last_event_id = (
                    request.headers.get("last-event-id", "")
                    or query_params.get("last_event_id", "")
                )
                replay = active_manager.state_events.events_after(last_event_id)
                replayed_ids: set[str] = set()
                snapshot_sequence: int | None = None
                if replay is None:
                    # A native snapshot reconciles state without delivering
                    # zone alerts. Keep events queued since subscription.
                    connection_cursor = subscription_cursor if incidents_only else active_manager.state_events.cursor
                    snapshot_sequence = active_manager.state_events.sequence(connection_cursor)
                    if incidents_only:
                        # Projection and encoding can touch the entire roster
                        # for hundreds of incidents on an initial connection.
                        def initial_incidents() -> str:
                            return _sse_message("incident_notifications_state", {
                                "schema_version": 3,
                                "incidents": [active_manager.incident_notification_payload(item)
                                              for item in active_manager.incidents.snapshot()
                                              if active_manager.incident_notification_allowed(item)],
                            })

                        yield await asyncio.to_thread(initial_incidents)
                        for event in active_manager.state_events.zone_recovery(last_event_id, subscription_cursor):
                            chunk = _zone_recovery_chunk(active_manager, event)
                            if chunk is not None:
                                yield chunk
                    else:
                        if wanted("cameras_state"):
                            yield _sse_message("cameras_state", await asyncio.to_thread(active_manager.statuses))
                        if wanted("system_state"):
                            yield _sse_message(
                                "system_state",
                                await asyncio.to_thread(deps.system_telemetry.system_status, active_manager),
                            )
                else:
                    for event in replay:
                        replayed_ids.add(event.id)
                        if incidents_only:
                            chunk = _incidents_stream_chunk(
                                active_manager, event, camera_views=camera_views,
                            )
                            if chunk is not None:
                                yield chunk
                            continue
                        if not wanted(event.type):
                            continue
                        yield _sse_message(event.type, (
                            active_manager.incident_notification_payload(event.data)
                            if event.type == "incident_lifecycle" else event.data
                        ), event.id)
                    connection_cursor = replay[-1].id if replay else last_event_id
                if include_state:
                    # Snapshots carry no id: they never move the replay cursor.
                    cameras = await asyncio.to_thread(active_manager.statuses)
                    camera_views.update({
                        str(item.get("id")): _integration_camera_view(item)
                        for item in cameras if isinstance(item, dict) and item.get("id")
                    })
                    yield _sse_message("cameras_state", cameras)
                    yield await system_state()
                yield _sse_message(
                    "connected",
                    {"instance": active_manager.state_events.instance_id},
                    connection_cursor,
                )
                last_sequence = active_manager.state_events.sequence(connection_cursor)
                next_heartbeat = time.monotonic() + SSE_HEARTBEAT_SECONDS
                next_system_state = time.monotonic() + SYSTEM_STATE_STREAM_SECONDS
                # Idle streams may have no chunks to check until the next heartbeat.
                while not process_exit.server_draining():
                    if not authorized() or await request.is_disconnected():
                        return
                    if include_state and time.monotonic() >= next_system_state:
                        # Checked before the queue so a busy stream still
                        # refreshes the summary.
                        yield await system_state()
                        next_system_state = time.monotonic() + SYSTEM_STATE_STREAM_SECONDS
                        continue
                    try:
                        event = subscriber.get_nowait()
                    except queue.Empty:
                        now = time.monotonic()
                        if now >= next_heartbeat:
                            yield ": heartbeat\n\n"
                            next_heartbeat = time.monotonic() + SSE_HEARTBEAT_SECONDS
                            continue
                        await asyncio.sleep(min(
                            SSE_DISCONNECT_POLL_SECONDS,
                            max(0.0, next_heartbeat - now),
                            max(0.0, next_system_state - now) if include_state else SSE_DISCONNECT_POLL_SECONDS,
                        ))
                        continue
                    if event is None:
                        return
                    if event.id in replayed_ids:
                        continue
                    event_sequence = active_manager.state_events.sequence(event.id)
                    if (
                        snapshot_sequence is not None
                        and event_sequence is not None
                        and event_sequence <= snapshot_sequence
                    ):
                        continue
                    if last_sequence is not None and event_sequence != last_sequence + 1:
                        # A slow subscriber lost queued events. Reconnect/replay
                        # from the last delivered cursor instead of skipping data.
                        return
                    last_sequence = event_sequence
                    if incidents_only:
                        chunk = _incidents_stream_chunk(
                            active_manager, event, camera_views=camera_views,
                        )
                        if chunk is not None:
                            yield chunk
                        continue
                    if not wanted(event.type):
                        continue
                    yield _sse_message(event.type, (
                        active_manager.incident_notification_payload(event.data)
                        if event.type == "incident_lifecycle" else event.data
                    ), event.id)
            finally:
                active_manager.state_events.unsubscribe(subscriber)

        async def authorized_chunks():
            source = generate()
            try:
                # Advancing the source can start a fresh snapshot or replay.
                while not process_exit.server_draining():
                    chunk = await anext(source, None)
                    # Recheck after awaited snapshot work and before every replay,
                    # live event, and heartbeat leaves the server.
                    if chunk is None or process_exit.server_draining() or not authorized():
                        return
                    yield chunk
            finally:
                await source.aclose()

        return _EventStreamResponse(
            authorized_chunks(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @router.get("/api/motion/pipeline/catalog")
    def get_motion_pipeline_catalog() -> dict:
        return motion_pipeline_catalog(deps.motion_pipeline_registry)

    @router.get("/api/accelerator")
    def accelerator() -> dict:
        active_manager = deps.get_manager()
        active_config = deps.get_config()
        system = platform.system()
        machine = platform.machine()
        is_macos = system == "Darwin"
        is_apple_silicon = is_macos and machine in {"arm64", "aarch64"}
        openvino_probe = active_manager.detector.probe_devices()
        openvino_devices = list(openvino_probe.get("devices") or [])
        openvino_error = str(openvino_probe.get("error") or "")
        coreml_available = False
        coreml_error = ""
        if is_macos:
            try:
                import coremltools  # noqa: F401
                coreml_available = True
            except Exception as exc:
                coreml_error = str(exc) or "Core ML probe failed"
        recommended_backend = "coreml" if is_apple_silicon and coreml_available else "openvino"
        vaapi_info = deps.ffmpeg_vaapi_info()
        qsv_info = deps.ffmpeg_qsv_info()
        return {
            "system": system,
            "machine": machine,
            "is_macos": is_macos,
            "is_apple_silicon": is_apple_silicon,
            "has_nvidia": shutil.which("nvidia-smi") is not None,
            "ffmpeg_path": active_config.ffmpeg_path,
            "ffprobe_path": deps.ffprobe_path(),
            "ffplay_path": deps.ffplay_path(),
            "openvino_devices": openvino_devices,
            "openvino_error": openvino_error,
            "coreml_available": coreml_available,
            "coreml_error": coreml_error,
            "recommended_openvino_device": "GPU" if "GPU" in openvino_devices else "CPU",
            "recommended_detector_backend": recommended_backend,
            "ffmpeg_hardware_acceleration": {
                "configured": deps.hardware_acceleration_mode(),
                "ffmpeg_path": active_config.ffmpeg_path,
                "ffprobe_path": deps.ffprobe_path(),
                "ffplay_path": deps.ffplay_path(),
                "vaapi": vaapi_info,
                "qsv": qsv_info,
            },
        }

    @router.get("/api/detector/status")
    def detector_status() -> dict:
        return deps.get_manager().detector_status()

    @router.get("/api/object-tracking/catalog")
    def object_tracking_catalog() -> dict:
        return {
            "active": "survng_sparse_identity",
            "implementations": [
                {
                    "id": "survng_sparse_identity",
                    "name": "SurvNG Sparse Identity",
                    "available": True,
                    "description": (
                        "Production identity-retention tracker with cascaded "
                        "association, quality-gated ReID galleries, and entity relink."
                    ),
                },
                {
                    "id": "survng_hybrid",
                    "name": "SurvNG Hybrid",
                    "available": True,
                    "description": "Lightweight geometry tracking with SurvNG appearance recovery.",
                },
            ],
        }

    @router.get("/api/detector/models")
    def detector_models() -> dict:
        active_manager = deps.get_manager()
        active_config = deps.get_config()
        models: list[dict] = []
        seen_paths: set[str] = set()
        labels_override = Path(active_config.detector.labels_path) if active_config.detector.labels_path else None
        active_path = active_config.detector.resolved_model_path()
        for root in detector_model_search_roots(active_path):
            if not root.exists():
                continue
            for xml_path in sorted(root.rglob("*.xml")):
                path_text = str(xml_path)
                if path_text in seen_paths:
                    continue
                seen_paths.add(path_text)
                bin_path = xml_path.with_suffix(".bin")
                metadata_path = xml_path.parent / "metadata.yaml"
                classes, task, class_error = openvino_package_classes(xml_path)
                if (
                    not classes
                    and labels_override
                    and path_text == active_path
                    and labels_override.exists()
                ):
                    classes = [
                        line.strip()
                        for line in labels_override.read_text(encoding="utf-8").splitlines()
                        if line.strip()
                    ]
                item = {
                    "path": path_text, "name": xml_path.stem,
                    "bin_path": str(bin_path), "bin_present": bin_path.exists(),
                    "metadata_path": str(metadata_path) if metadata_path.exists() else "",
                    "task": task, "classes": classes, "input_shape": [],
                    "output_shapes": [], "valid": False, "error": class_error,
                }
                inspection = active_manager.detector.inspect_model(path_text)
                item["input_shape"] = list(inspection.get("input_shape") or [])
                item["output_shapes"] = list(inspection.get("output_shapes") or [])
                if inspection.get("error"):
                    item["error"] = str(inspection["error"])
                else:
                    item["valid"] = bin_path.exists()
                models.append(item)
        return {"models": models, "active_path": active_path}

    @router.get("/api/detector/model-evaluation")
    def model_evaluation_status() -> dict:
        return deps.model_evaluation.status()

    @router.post("/api/detector/model-evaluation", status_code=202)
    def start_model_evaluation(request: ModelEvaluationRequest) -> dict:
        try:
            return deps.model_evaluation.start(
                baseline_path=request.baseline_path,
                candidate_path=request.candidate_path,
                sample_count=request.sample_count,
                confidence=request.confidence,
            )
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        except RuntimeError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @router.delete("/api/detector/model-evaluation", status_code=202)
    def cancel_model_evaluation() -> dict:
        try:
            return deps.model_evaluation.cancel()
        except RuntimeError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @router.get("/api/event-clip/settings")
    def event_clip_settings() -> dict:
        before, after = deps.event_clip_window(None, None)
        return {"before_seconds": before, "after_seconds": after}

    @router.get("/api/recordings/cache/status")
    def recording_cache_status() -> dict:
        return deps.recording_cache_status()

    handlers = {
        name: value
        for name, value in locals().items()
        if callable(value) and name in {
            "cameras", "home_assistant_metadata", "application_event_stream", "get_motion_pipeline_catalog",
            "accelerator", "detector_status", "object_tracking_catalog",
            "detector_models", "event_clip_settings", "recording_cache_status",
        }
    }
    return SystemRouteBundle(router=router, handlers=handlers)
