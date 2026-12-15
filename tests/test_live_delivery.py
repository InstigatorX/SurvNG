from __future__ import annotations

import asyncio
import unittest
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException
from starlette.responses import Response

from survng.app import process_exit
from survng.app.camera_api_routes import CameraApiDependencies, create_camera_api_router
from survng.app.manager_access import ManagerAccessCoordinator
from survng.app.main import _camera_api_route_bundle
from starlette.websockets import WebSocketDisconnect

live_info = _camera_api_route_bundle.handlers["live_info"]
relay_go2rtc_websocket = _camera_api_route_bundle.handlers["relay_go2rtc_websocket"]
stream = _camera_api_route_bundle.handlers["stream"]
stream_source = _camera_api_route_bundle.handlers["stream_source"]


def _to_thread_resolving(url: str) -> AsyncMock:
    """Run the relay's locked camera lookup; answer the go2rtc URL resolution."""

    async def to_thread(function, *args, **kwargs):
        if getattr(function, "__name__", "") == "select_camera":
            return function(*args, **kwargs)
        return url

    return AsyncMock(side_effect=to_thread)

class LiveDeliveryTest(unittest.IsolatedAsyncioTestCase):
    async def test_snapshot_releases_generation_lock_before_camera_io(self) -> None:
        class GenerationLock:
            held = False

            def __enter__(self):
                self.held = True

            def __exit__(self, *_args):
                self.held = False

        lock = GenerationLock()
        camera = Mock()
        camera.normalized_source.return_value = "live"
        worker = Mock()
        worker.status.return_value = {"running": True, "frame_fresh": True}

        def encode(_source: str) -> bytes:
            self.assertFalse(lock.held)
            return b"jpeg"

        worker.snapshot.side_effect = encode
        manager = SimpleNamespace(
            workers={"gate": worker},
            camera=Mock(return_value=camera),
            go2rtc=Mock(),
        )

        def get_manager():
            self.assertTrue(lock.held)
            return manager

        bundle = create_camera_api_router(
            CameraApiDependencies(
                get_manager=get_manager,
                manager_lock=lock,
                manager_access=ManagerAccessCoordinator(),
            )
        )
        response = bundle.handlers["snapshot"]("gate", "live")

        self.assertEqual(response.body, b"jpeg")
        manager.go2rtc.snapshot.assert_not_called()

    async def test_stale_snapshot_fails_without_blocking_go2rtc(self) -> None:
        camera = Mock()
        camera.normalized_source.return_value = "live"
        worker = Mock()
        worker.status.return_value = {"running": True, "frame_fresh": False}
        manager = SimpleNamespace(
            workers={"gate": worker},
            camera=Mock(return_value=camera),
            go2rtc=Mock(),
        )
        bundle = create_camera_api_router(
            CameraApiDependencies(
                get_manager=lambda: manager,
                manager_lock=threading.RLock(),
                manager_access=ManagerAccessCoordinator(),
            )
        )

        with self.assertRaises(HTTPException) as raised:
            bundle.handlers["snapshot"]("gate", "live")

        self.assertEqual(raised.exception.status_code, 503)
        manager.go2rtc.snapshot.assert_not_called()
        worker.snapshot.assert_not_called()

    async def test_live_metadata_and_mjpeg_disable_proxy_buffering_and_caching(self) -> None:
        response = Response()
        camera = Mock()
        worker = Mock()
        worker.status.return_value = {"running": True}
        with (
            patch("survng.app.main.manager.camera", return_value=camera),
            patch("survng.app.main.manager.workers", {"gate": worker}),
            patch(
                "survng.app.main.manager.go2rtc.stream_info",
                return_value={"available": True},
            ),
        ):
            self.assertEqual(live_info("gate", response), {"available": True})

        worker = Mock()
        with patch("survng.app.main.manager.workers", {"gate": worker}):
            mjpeg = await stream("gate", Mock())

        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(mjpeg.headers["cache-control"], "no-store")
        self.assertEqual(mjpeg.headers["x-accel-buffering"], "no")

    async def test_stream_source_returns_credential_safe_descriptor(self) -> None:
        response = Response()
        camera = Mock()
        worker = Mock()
        worker.status.return_value = {"running": True}
        descriptor = {
            "schema_version": 1,
            "camera_id": "gate",
            "source": "live",
            "transport": "rtsp",
            "url": "rtsp://go2rtc.local:8554/gate_ext",
            "credentials_embedded": False,
            "available": True,
            "video_codec": "H264",
            "video_codecs": ["H264"],
        }
        with (
            patch("survng.app.main.manager.camera", return_value=camera),
            patch("survng.app.main.manager.workers", {"gate": worker}),
            patch("survng.app.main.manager.go2rtc.stream_source", return_value=descriptor),
        ):
            self.assertEqual(stream_source("gate", response), descriptor)

        self.assertEqual(response.headers["cache-control"], "no-store")

    async def test_relay_resolves_blocking_go2rtc_url_off_the_event_loop(self) -> None:
        websocket = SimpleNamespace(
            query_params={"source": "main", "compat": "h264"},
            accept=AsyncMock(),
            close=AsyncMock(),
        )
        camera = Mock()
        worker = Mock()
        worker.status.return_value = {"running": True}
        with (
            patch("survng.app.main.manager.camera", return_value=camera),
            patch("survng.app.main.manager.workers", {"gate": worker}),
            patch("survng.app.main.manager.go2rtc.websocket_url") as websocket_url,
            patch(
                "survng.app.main.asyncio.to_thread",
                new=_to_thread_resolving("ws://go2rtc.invalid/api/ws"),
            ) as to_thread,
            patch("survng.app.camera_api_routes.websockets.connect", side_effect=OSError("offline")) as connect,
        ):
            await relay_go2rtc_websocket(websocket, "gate", "MSE stream")

        # Legacy compat parameters are deliberately ignored; relay ownership
        # stops at selecting the configured native go2rtc source.
        # Two worker-thread calls: the locked camera lookup, then the URL.
        self.assertEqual(to_thread.await_count, 2)
        to_thread.assert_awaited_with(websocket_url, camera, "main")
        websocket.accept.assert_not_awaited()
        self.assertEqual(connect.call_args.kwargs["max_size"], 8 * 1024 * 1024)
        self.assertEqual(connect.call_args.kwargs["max_queue"], 4)
        self.assertIsNone(connect.call_args.kwargs["compression"])
        websocket.close.assert_awaited_once_with(code=1013)

    async def test_relay_rejects_a_powered_off_camera_before_upstream_connect(self) -> None:
        websocket = SimpleNamespace(
            query_params={"source": "live"},
            accept=AsyncMock(),
            close=AsyncMock(),
        )
        worker = Mock()
        worker.status.return_value = {"running": False}
        with (
            patch("survng.app.main.manager.camera", return_value=Mock()),
            patch("survng.app.main.manager.workers", {"gate": worker}),
            patch("survng.app.camera_api_routes.websockets.connect") as connect,
        ):
            await relay_go2rtc_websocket(websocket, "gate", "MSE stream")

        connect.assert_not_called()
        websocket.accept.assert_not_awaited()
        websocket.close.assert_awaited_once_with(code=1008)

    async def test_relay_accepts_only_after_upstream_connection_succeeds(self) -> None:
        class Upstream:
            def __aiter__(self):
                return self

            async def __anext__(self):
                raise StopAsyncIteration

            async def send(self, _message):
                return None

        class Connection:
            async def __aenter__(self):
                return Upstream()

            async def __aexit__(self, _exc_type, _exc, _traceback):
                return False

        websocket = SimpleNamespace(
            query_params={"source": "live"},
            accept=AsyncMock(),
            close=AsyncMock(),
            receive=AsyncMock(return_value={"type": "websocket.disconnect"}),
            send_bytes=AsyncMock(),
            send_text=AsyncMock(),
        )
        worker = Mock()
        worker.status.return_value = {"running": True}
        with (
            patch("survng.app.main.manager.camera", return_value=Mock()),
            patch("survng.app.main.manager.workers", {"gate": worker}),
            patch(
                "survng.app.main.asyncio.to_thread",
                new=_to_thread_resolving("ws://go2rtc.invalid/api/ws"),
            ),
            patch("survng.app.camera_api_routes.websockets.connect", return_value=Connection()),
        ):
            await relay_go2rtc_websocket(websocket, "gate", "MSE stream")

        websocket.accept.assert_awaited_once_with()
        websocket.close.assert_awaited_once_with(code=1000)

    async def test_relay_ignores_disconnect_while_closing_completed_socket(self) -> None:
        websocket = SimpleNamespace(
            query_params={"source": "live"},
            accept=AsyncMock(),
            close=AsyncMock(side_effect=WebSocketDisconnect(code=1006)),
        )
        worker = Mock()
        worker.status.return_value = {"running": True}
        with (
            patch("survng.app.main.manager.camera", return_value=Mock()),
            patch("survng.app.main.manager.workers", {"gate": worker}),
            patch(
                "survng.app.main.asyncio.to_thread",
                new=_to_thread_resolving("ws://go2rtc.invalid/api/ws"),
            ),
            patch(
                "survng.app.camera_api_routes.websockets.connect",
                side_effect=OSError("offline"),
            ),
        ):
            await relay_go2rtc_websocket(websocket, "gate", "MSE stream")

        websocket.close.assert_awaited_once_with(code=1013)

    async def test_mjpeg_rejects_a_powered_off_camera_immediately(self) -> None:
        worker = Mock()
        worker.status.return_value = {"running": False}
        with patch("survng.app.main.manager.workers", {"gate": worker}):
            with self.assertRaisesRegex(HTTPException, "powered off"):
                await stream("gate", Mock())


    async def test_server_drain_or_peer_disconnect_releases_mjpeg_session(self) -> None:
        for stop in ("before_frame", "during_frame", "disconnect"):
            with self.subTest(stop=stop):
                server = SimpleNamespace(should_exit=stop == "before_frame")
                worker = Mock()
                worker.status.return_value = {"running": True}

                def snapshot(_source):
                    server.should_exit = stop == "during_frame"
                    return b"jpeg"

                worker.snapshot.side_effect = snapshot
                manager = Mock(workers={"gate": worker})
                session = manager.media_sessions.acquire.return_value
                session.cancelled.return_value = False
                route = create_camera_api_router(CameraApiDependencies(lambda: manager, threading.RLock()))
                request = Mock(is_disconnected=AsyncMock(side_effect=[False, True]))
                with patch.object(process_exit, "_server", server):
                    response = await route.handlers["stream"]("gate", request)
                    frames = [chunk async for chunk in response.body_iterator]
                self.assertEqual(len(frames), 1 if stop == "disconnect" else 0)
                self.assertEqual(worker.snapshot.call_count, 0 if stop == "before_frame" else 1)
                session.close.assert_called_once_with()

    async def _mjpeg_response(self):
        worker = Mock()
        worker.status.return_value = {"running": True}
        worker.snapshot.return_value = b"jpeg"
        manager = Mock(workers={"gate": worker})
        session = manager.media_sessions.acquire.return_value
        session.cancelled.return_value = False
        route = create_camera_api_router(CameraApiDependencies(lambda: manager, threading.RLock()))
        request = Mock(is_disconnected=AsyncMock(side_effect=[False, True]))
        return await route.handlers["stream"]("gate", request), worker, session

    async def test_drain_rechecks_session_cancelled_during_mjpeg_snapshot(self) -> None:
        response, worker, session = await self._mjpeg_response()

        def retiring_worker(_source):
            session.cancelled.return_value = True
            return b"jpeg"

        worker.snapshot.side_effect = retiring_worker
        with patch.object(process_exit, "_server", SimpleNamespace(should_exit=False)):
            self.assertEqual([frame async for frame in response.body_iterator], [])
        worker.snapshot.assert_called_once_with("live")
        session.add_usage.assert_not_called()
        session.close.assert_called_once_with()

    async def test_drain_releases_mjpeg_session_once_for_each_asgi_exit(self) -> None:
        for mode in ("fail_start", "cancel_start", "fail_frame", "complete"):
            with self.subTest(mode=mode):
                response, worker, session = await self._mjpeg_response()
                started = asyncio.Event()

                async def send(message):
                    if message["type"] == "http.response.start":
                        started.set()
                        if mode == "cancel_start":
                            await asyncio.Event().wait()
                        if mode == "fail_start":
                            raise RuntimeError("start failed")
                    elif mode == "fail_frame":
                        raise RuntimeError("frame failed")

                scope = {"type": "http", "asgi": {"spec_version": "2.3"}}
                task = asyncio.create_task(response(scope, asyncio.Event().wait, send))
                if mode == "cancel_start":
                    await asyncio.wait_for(started.wait(), 2)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                elif mode.startswith("fail_"):
                    with self.assertRaisesRegex(RuntimeError, "failed"):
                        await task
                else:
                    await task
                self.assertEqual(worker.snapshot.call_count, 0 if mode.endswith("_start") else 1)
                session.close.assert_called_once_with()
                # A failed body send leaves the generator suspended at yield.
                await response.body_iterator.aclose()
                session.close.assert_called_once_with()

    async def test_mjpeg_streams_frames_until_the_camera_worker_is_replaced(self) -> None:
        worker = Mock()
        worker.status.return_value = {"running": True}
        worker.snapshot.return_value = b"jpeg-bytes"
        workers = {"gate": worker}
        request = Mock()
        request.is_disconnected = AsyncMock(return_value=False)
        with patch("survng.app.main.manager.workers", workers):
            response = await stream("gate", request, fps=4.0)
            frames = response.body_iterator
            first = await frames.__anext__()
            workers["gate"] = Mock()  # a reload replaced the camera worker
            with self.assertRaises(StopAsyncIteration):
                await frames.__anext__()

        self.assertIn(b"jpeg-bytes", first)
        worker.snapshot.assert_called_once_with("live")

    async def test_mjpeg_skips_frames_while_a_reload_holds_the_manager_lock(self) -> None:
        from survng.app import main

        worker = Mock()
        worker.status.return_value = {"running": True}
        worker.snapshot.return_value = b"jpeg-bytes"
        request = Mock()
        request.is_disconnected = AsyncMock(side_effect=[False, False, True])
        with (
            patch("survng.app.main.manager.workers", {"gate": worker}),
            patch("survng.app.camera_api_routes.MJPEG_RELOAD_WAIT_SECONDS", 0.05),
        ):
            response = await stream("gate", request)
            holder_ready = threading.Event()
            release = threading.Event()

            def hold_lock() -> None:
                with main.MANAGER_RELOAD_LOCK:
                    holder_ready.set()
                    release.wait(5)

            holder = threading.Thread(target=hold_lock)
            holder.start()
            holder_ready.wait(5)
            try:
                chunks = [chunk async for chunk in response.body_iterator]
            finally:
                release.set()
                holder.join(5)

        self.assertEqual(chunks, [])
        worker.snapshot.assert_not_called()

if __name__ == "__main__":
    unittest.main()
