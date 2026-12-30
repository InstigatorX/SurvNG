"""Camera media, debugging, and runtime-control HTTP boundary."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import AsyncIterable, Callable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import websockets
from fastapi import APIRouter, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from . import process_exit
from .go2rtc import Go2RtcError
from .incident_utils import event_snapshot_path, snapshot_media_type
from .manager import AppManager
from .manager_access import ManagerAccessCoordinator
from .stream_info import RecordingStreamInfo, runtime_stream
from .media_sessions import (
    MediaResourceClass,
    MediaSessionAdmissionError,
    MediaSessionKind,
    MediaSessionRequest,
)

LOGGER = logging.getLogger(__name__)


class CameraFeatureState(BaseModel):
    enabled: bool


@dataclass(frozen=True, slots=True)
class CameraApiDependencies:
    get_manager: Callable[[], AppManager]
    manager_lock: threading.RLock
    manager_access: ManagerAccessCoordinator | None = None


@dataclass(frozen=True, slots=True)
class CameraApiRouteBundle:
    router: APIRouter
    handlers: dict[str, Callable[..., Any]]


class _MjpegResponse(StreamingResponse):
    """Release the session even when sending headers fails before iteration."""

    def __init__(self, frames: AsyncIterable[bytes], cleanup: ExitStack) -> None:
        super().__init__(
            frames,
            media_type="multipart/x-mixed-replace; boundary=frame",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )
        self._cleanup = cleanup

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._cleanup.close()


def cached_camera_snapshot(
    worker: Any,
    camera: Any,
    source: str,
    status: dict[str, Any],
) -> tuple[bytes | None, bool]:
    normalized = camera.normalized_source(source)
    freshness_key = "main_frame_fresh" if normalized == "main" else "frame_fresh"
    freshness_known = freshness_key in status
    if freshness_known and not status.get(freshness_key):
        return None, True
    if status.get(freshness_key):
        return worker.snapshot(normalized), False
    return None, False


@dataclass(frozen=True, slots=True)
class _Go2RtcFrameRequest:
    """A go2rtc frame fetch resolved from one generation, run outside it."""

    go2rtc: Any
    camera: Any
    source: str


def _decoded_fallback_source(camera: Any, source: str) -> str:
    """Main falls back to the live decode when both are the same stream."""
    if source == "main" and camera.source_url("main") == camera.source_url("live"):
        return "live"
    return source


def _plan_live_jpeg(
    manager: AppManager,
    camera_id: str,
    source: str,
    *,
    powered_off_is_error: bool,
) -> bytes | _Go2RtcFrameRequest | None:
    """Resolve under the generation lease: a cached frame, a go2rtc fetch, or none."""
    worker = manager.workers.get(camera_id)
    camera = manager.camera(camera_id)
    if worker is None or camera is None:
        raise HTTPException(status_code=404, detail="camera not found")
    status = worker.status()
    running = bool(status.get("running"))
    if not running and powered_off_is_error:
        raise HTTPException(status_code=503, detail="camera is powered off")
    image, stale = cached_camera_snapshot(worker, camera, source, status)
    if image is not None:
        return image
    if stale or not running:
        return None
    return _Go2RtcFrameRequest(manager.go2rtc, camera, source)


def _current_worker_frame(manager: AppManager, camera_id: str, source: str) -> bytes | None:
    """The decoded frame of the generation current now (a reload may have run)."""
    worker = manager.workers.get(camera_id)
    camera = manager.camera(camera_id)
    if worker is None or camera is None:
        return None
    return worker.snapshot(_decoded_fallback_source(camera, source))


def fetch_live_camera_jpeg(
    with_lease: Callable[[Callable[[AppManager], Any]], Any],
    camera_id: str,
    source: str = "live",
    *,
    powered_off_is_error: bool = True,
) -> bytes | None:
    """Return one current JPEG, or None; the camera snapshot route's path.

    ``with_lease`` runs a callable with the active manager under a generation
    lease. The go2rtc request (up to 5 s for its stream list plus 12 s for
    the frame) runs outside that lease: a configuration reload waits for
    leased requests, and slow live-view images made saves time out. The
    go2rtc client is a plain HTTP client that a retired generation never
    closes, so finishing the request after a reload is harmless.
    """
    plan = with_lease(
        lambda manager: _plan_live_jpeg(
            manager, camera_id, source, powered_off_is_error=powered_off_is_error,
        )
    )
    if not isinstance(plan, _Go2RtcFrameRequest):
        return plan
    try:
        return plan.go2rtc.snapshot(plan.camera, plan.source)
    except Go2RtcError:
        # The decoded frame belongs to whichever generation is current now.
        return with_lease(
            lambda manager: _current_worker_frame(manager, camera_id, plan.source)
        )


RECORDING_STREAM_INFO = RecordingStreamInfo()


# Longest an MJPEG frame waits for a settings reload before skipping.
MJPEG_RELOAD_WAIT_SECONDS = 0.5

def create_camera_api_router(deps: CameraApiDependencies) -> CameraApiRouteBundle:
    router = APIRouter()

    def with_manager_lease(operation: Callable[[AppManager], Any]) -> Any:
        if deps.manager_access is None:
            with deps.manager_lock:
                return operation(deps.get_manager())
        with deps.manager_access.lease(deps.manager_lock, deps.get_manager) as active:
            return operation(active)

    def with_manager(operation: Callable[[AppManager], Any]) -> Any:
        with deps.manager_lock:
            return operation(deps.get_manager())

    @router.get("/api/cameras/{camera_id}/snapshot.jpg")
    def snapshot(camera_id: str, source: str = "live") -> Response:
        image = fetch_live_camera_jpeg(with_manager_lease, camera_id, source)
        if image is None:
            raise HTTPException(status_code=503, detail="no frame available")
        return Response(
            image,
            media_type="image/jpeg",
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/api/cameras/{camera_id}/zone-snapshot.jpg")
    def zone_snapshot(camera_id: str, source: str = "live") -> Response:
        image = fetch_live_camera_jpeg(
            with_manager_lease, camera_id, source, powered_off_is_error=False,
        )
        if image is not None:
            return Response(
                image,
                media_type="image/jpeg",
                headers={"Cache-Control": "no-store"},
            )

        def latest_event_image(active_manager: AppManager) -> Response:
            for event in active_manager.events.recent(1000):
                if event.get("camera_id") != camera_id:
                    continue
                try:
                    path = event_snapshot_path(
                        active_manager.storage_dir,
                        event,
                        getattr(active_manager, "media_storage", None),
                    )
                except (FileNotFoundError, PermissionError, OSError):
                    continue
                return FileResponse(
                    path,
                    media_type=snapshot_media_type(path),
                    headers={"Cache-Control": "no-store"},
                )
            raise HTTPException(
                status_code=503, detail="no camera or event snapshot available"
            )

        return with_manager_lease(latest_event_image)

    @router.get("/api/cameras/{camera_id}/live-info")
    def live_info(camera_id: str, response: Response, source: str = "live") -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"

        def info(active_manager: AppManager) -> dict[str, Any]:
            camera = active_manager.camera(camera_id)
            worker = active_manager.workers.get(camera_id)
            if camera is None or worker is None:
                raise HTTPException(status_code=404, detail="camera not found")
            if not worker.status().get("running"):
                raise HTTPException(status_code=503, detail="camera is powered off")
            try:
                return active_manager.go2rtc.stream_info(camera, source)
            except Go2RtcError as exc:
                return {
                    "available": False,
                    "video_codec": "",
                    "video_codecs": [],
                    "compatibility": "native",
                    "delivery": "native",
                    "transcoding": False,
                    "error": str(exc)[:160],
                }

        return with_manager_lease(info)

    @router.get("/api/cameras/{camera_id}/stream-info")
    def stream_info(camera_id: str, response: Response) -> dict[str, Any]:
        """Size and frame rate of the main and live streams for Admin."""
        response.headers["Cache-Control"] = "no-store"

        def current(active_manager: AppManager) -> tuple[dict[str, Any], Path | None, str]:
            worker = active_manager.workers.get(camera_id)
            if active_manager.camera(camera_id) is None or worker is None:
                raise HTTPException(status_code=404, detail="camera not found")
            status = worker.status()
            if runtime_stream(status, "main") is not None:
                return status, None, ""
            return status, worker.latest_closed_main_recording(), worker.recording_ffmpeg_path()

        status, recording, ffmpeg_path = with_manager_lease(current)
        main = runtime_stream(status, "main")
        if main is None:
            # The probe runs ffprobe; keep it outside the manager lease.
            main = RECORDING_STREAM_INFO.main(camera_id, recording, ffmpeg_path)
        return {"main": main, "live": runtime_stream(status, "live")}

    @router.get("/api/cameras/{camera_id}/stream-source")
    def stream_source(
        camera_id: str,
        response: Response,
        source: str = "live",
    ) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"

        def descriptor(active_manager: AppManager) -> dict[str, Any]:
            camera = active_manager.camera(camera_id)
            worker = active_manager.workers.get(camera_id)
            if camera is None or worker is None:
                raise HTTPException(status_code=404, detail="camera not found")
            if not worker.status().get("running"):
                raise HTTPException(status_code=503, detail="camera is powered off")
            try:
                return active_manager.go2rtc.stream_source(camera, source)
            except Go2RtcError as exc:
                raise HTTPException(status_code=503, detail=str(exc)[:160]) from exc

        return with_manager_lease(descriptor)

    @router.get("/api/cameras/{camera_id}/stream.mjpg")
    async def stream(
        camera_id: str,
        request: Request,
        source: str = "live",
        fps: float = 4.0,
    ) -> StreamingResponse:
        def select_worker():
            with deps.manager_lock:
                active_manager = deps.get_manager()
                worker = active_manager.workers.get(camera_id)
                if worker is None:
                    raise HTTPException(status_code=404, detail="camera not found")
                if not worker.status().get("running"):
                    raise HTTPException(status_code=503, detail="camera is powered off")
                return active_manager, worker

        # A settings reload holds the manager lock for seconds; taking it on
        # the event loop would stall every request until the reload ends.
        active_manager, worker = await asyncio.to_thread(select_worker)
        try:
            session = active_manager.media_sessions.acquire(
                MediaSessionRequest(
                    MediaSessionKind.MJPEG,
                    camera_id=camera_id,
                    source=source,
                    resources={MediaResourceClass.JPEG_ENCODER: 1},
                    owner_generation=active_manager.media_session_generation,
                ),
                blocking=False,
            )
        except MediaSessionAdmissionError as exc:
            raise HTTPException(
                status_code=429,
                detail=str(exc),
                headers={"Retry-After": "1"},
            ) from exc
        # The response and direct iterator consumers share one release callback.
        cleanup = ExitStack()
        cleanup.callback(session.close)
        frame_interval = 1.0 / max(0.5, min(4.0, fps))

        def next_image() -> bytes | None | bool:
            # During a reload, skip the frame instead of keeping an executor
            # thread waiting for the whole cutover: other to_thread work
            # shares that pool. False ends the stream (camera replaced).
            if not deps.manager_lock.acquire(timeout=MJPEG_RELOAD_WAIT_SECONDS):
                return None
            try:
                current = deps.get_manager().workers.get(camera_id) is worker
            finally:
                deps.manager_lock.release()
            if not current:
                return False
            return worker.snapshot(source)

        async def frames():
            try:
                while (
                    not process_exit.server_draining()
                    and not session.cancelled()
                    and not await request.is_disconnected()
                ):
                    image = await asyncio.to_thread(next_image)
                    if image is False or process_exit.server_draining() or session.cancelled():
                        return
                    if image is not None:
                        frame = (
                            b"--frame\r\n"
                            b"Content-Type: image/jpeg\r\n"
                            b"Cache-Control: no-cache\r\n\r\n"
                            + image
                            + b"\r\n"
                        )
                        session.add_usage(
                            bytes_out=len(frame),
                            frames=1,
                        )
                        yield frame
                    await asyncio.sleep(
                        frame_interval if image is not None else 0.1
                    )
            finally:
                cleanup.close()

        return _MjpegResponse(frames(), cleanup)

    async def relay_go2rtc_websocket(
        websocket: WebSocket, camera_id: str, transport: str
    ) -> None:
        def select_camera():
            with deps.manager_lock:
                active_manager = deps.get_manager()
                camera = active_manager.camera(camera_id)
                worker = active_manager.workers.get(camera_id)
                if camera is None or worker is None:
                    raise Go2RtcError("camera not found")
                if not worker.status().get("running"):
                    raise Go2RtcError("camera is powered off")
                return active_manager, camera

        try:
            active_manager, camera = await asyncio.to_thread(select_camera)
            upstream_url = await asyncio.to_thread(
                active_manager.go2rtc.websocket_url,
                camera,
                websocket.query_params.get("source", "live"),
            )
        except (Go2RtcError, OSError, RuntimeError):
            await websocket.close(code=1008)
            return
        accepted = False
        tasks: list[asyncio.Task] = []
        session = None
        try:
            kind = (
                MediaSessionKind.GO2RTC_WEBRTC
                if transport == "WebRTC signaling"
                else MediaSessionKind.GO2RTC_MSE
            )
            session = active_manager.media_sessions.acquire(
                MediaSessionRequest(
                    kind,
                    camera_id=camera_id,
                    source=websocket.query_params.get("source", "live"),
                    resources={MediaResourceClass.RELAY: 1},
                    owner_generation=active_manager.media_session_generation,
                ),
                blocking=False,
            )
            loop = asyncio.get_running_loop()
            cancellation = asyncio.Event()
            session.cancellation.add_callback(
                lambda _reason: loop.call_soon_threadsafe(cancellation.set)
            )
            async with websockets.connect(
                upstream_url,
                open_timeout=5,
                close_timeout=2,
                ping_interval=20,
                ping_timeout=10,
                max_size=8 * 1024 * 1024,
                max_queue=4,
                compression=None,
            ) as upstream:
                await websocket.accept()
                accepted = True

                async def browser_to_go2rtc() -> None:
                    while True:
                        message = await websocket.receive()
                        if message["type"] == "websocket.disconnect":
                            return
                        if message.get("text") is not None:
                            await upstream.send(message["text"])
                        elif message.get("bytes") is not None:
                            await upstream.send(message["bytes"])

                async def go2rtc_to_browser() -> None:
                    async for message in upstream:
                        if isinstance(message, bytes):
                            await websocket.send_bytes(message)
                        else:
                            await websocket.send_text(message)

                tasks = [
                    asyncio.create_task(browser_to_go2rtc()),
                    asyncio.create_task(go2rtc_to_browser()),
                    asyncio.create_task(cancellation.wait()),
                ]
                done, pending = await asyncio.wait(
                    tasks, return_when=asyncio.FIRST_COMPLETED
                )
                for task in pending:
                    task.cancel()
                await asyncio.gather(*done, *pending, return_exceptions=True)
        except MediaSessionAdmissionError:
            pass
        except (WebSocketDisconnect, websockets.ConnectionClosed):
            pass
        except Exception as exc:
            LOGGER.warning("%s relay failed for %s: %s", transport, camera_id, exc)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if session is not None:
                session.close()
            try:
                await websocket.close(code=1000 if accepted else 1013)
            except (RuntimeError, WebSocketDisconnect):
                pass

    @router.websocket("/api/cameras/{camera_id}/webrtc")
    async def webrtc_signaling(websocket: WebSocket, camera_id: str) -> None:
        await relay_go2rtc_websocket(websocket, camera_id, "WebRTC signaling")

    @router.websocket("/api/cameras/{camera_id}/mse")
    async def mse_stream(websocket: WebSocket, camera_id: str) -> None:
        await relay_go2rtc_websocket(websocket, camera_id, "MSE stream")

    def control(operation: Callable[[AppManager], bool]) -> dict[str, bool]:
        if not with_manager(operation):
            raise HTTPException(status_code=404, detail="camera not found")
        return {"ok": True}

    @router.post("/api/cameras/{camera_id}/camera/start")
    def start_camera(camera_id: str) -> dict[str, bool]:
        return control(lambda active: active.start_camera(camera_id))

    @router.post("/api/cameras/{camera_id}/camera/stop")
    def stop_camera(camera_id: str) -> dict[str, bool]:
        return control(lambda active: active.stop_camera(camera_id))

    @router.post("/api/cameras/{camera_id}/motion-test")
    def motion_test(camera_id: str) -> dict[str, bool]:
        def trigger(active_manager: AppManager) -> bool:
            worker = active_manager.workers.get(camera_id)
            if worker is None:
                return False
            worker.handle_motion_event("manual/test", "manual GUI trigger")
            return True

        return control(trigger)

    @router.get("/api/cameras/{camera_id}/motion-debug")
    def motion_debug_status(camera_id: str) -> dict[str, Any]:
        def status(active_manager: AppManager) -> dict[str, Any]:
            worker = active_manager.workers.get(camera_id)
            if worker is None:
                raise HTTPException(status_code=404, detail="camera not found")
            return worker.motion_debug_status()

        return with_manager(status)

    @router.put("/api/cameras/{camera_id}/motion-debug")
    def set_motion_debug(camera_id: str, state: CameraFeatureState) -> dict[str, Any]:
        def update(active_manager: AppManager) -> dict[str, Any]:
            worker = active_manager.workers.get(camera_id)
            if worker is None:
                raise HTTPException(status_code=404, detail="camera not found")
            worker.set_motion_debug_enabled(state.enabled)
            return worker.motion_debug_status()

        return with_manager(update)

    @router.get("/api/cameras/{camera_id}/motion-debug/{layer}.jpg")
    def motion_debug_image(camera_id: str, layer: str) -> Response:
        def response(active_manager: AppManager) -> Response:
            worker = active_manager.workers.get(camera_id)
            if worker is None:
                raise HTTPException(status_code=404, detail="camera not found")
            image = worker.motion_debug_image(layer)
            if image is None:
                raise HTTPException(
                    status_code=404, detail="motion debug layer not available"
                )
            return Response(
                content=image,
                media_type="image/jpeg",
                headers={"Cache-Control": "no-store"},
            )

        return with_manager(response)

    @router.post("/api/cameras/{camera_id}/recording/start")
    def start_recording(camera_id: str, source: str = "main") -> dict[str, Any]:
        del source
        if not with_manager_lease(lambda active: active.set_recording(camera_id, True)):
            raise HTTPException(status_code=404, detail="camera not found")
        return {"ok": True, "recording_enabled": True}

    @router.post("/api/cameras/{camera_id}/recording/stop")
    def stop_recording(camera_id: str, source: str | None = None) -> dict[str, Any]:
        del source
        if not with_manager_lease(lambda active: active.set_recording(camera_id, False)):
            raise HTTPException(status_code=404, detail="camera not found")
        return {"ok": True, "recording_enabled": False}

    @router.put("/api/cameras/{camera_id}/recording")
    def set_camera_recording(camera_id: str, state: CameraFeatureState) -> dict[str, Any]:
        if not with_manager_lease(
            lambda active: active.set_recording(camera_id, state.enabled)
        ):
            raise HTTPException(status_code=404, detail="camera not found")
        return {"ok": True, "recording_enabled": state.enabled}

    @router.put("/api/cameras/{camera_id}/detection")
    def set_camera_detection(camera_id: str, state: CameraFeatureState) -> dict[str, Any]:
        if not with_manager_lease(
            lambda active: active.set_detection(camera_id, state.enabled)
        ):
            raise HTTPException(status_code=404, detail="camera not found")
        return {"ok": True, "detection_enabled": state.enabled}

    handlers: dict[str, Callable[..., Any]] = {
        name: value
        for name, value in locals().copy().items()
        if callable(value) and name not in {"with_manager", "control"}
    }
    return CameraApiRouteBundle(router=router, handlers=handlers)
