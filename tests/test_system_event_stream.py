import asyncio
import json
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import uvicorn
import pytest

import survng.app.system_routes as system_routes
from survng.app import process_exit
from survng.app.config import AppConfig
from survng.app.state_events import StateEventBroker
from survng.app.motion_pipeline import build_builtin_motion_registry
from survng.app.system_routes import SystemRouteDependencies, create_system_router


class StreamRequest:
    def __init__(self, *, header_cursor: str = "", query_cursor: str = "", types: str = "") -> None:
        self.headers = {"last-event-id": header_cursor} if header_cursor else {}
        self.query_params = {"last_event_id": query_cursor} if query_cursor else {}
        if types:
            self.query_params["types"] = types

    async def is_disconnected(self) -> bool:
        return False


def stream_handler(manager, telemetry, get_manager=None, config=None):
    dependencies = SystemRouteDependencies(
        get_manager=get_manager or Mock(return_value=manager),
        get_config=lambda: config or AppConfig(),
        system_telemetry=telemetry,
        ffprobe_path=Mock(),
        ffplay_path=Mock(),
        ffmpeg_qsv_info=Mock(),
        ffmpeg_vaapi_info=Mock(),
        hardware_acceleration_mode=Mock(),
        event_clip_window=Mock(),
        recording_cache_status=Mock(),
        model_evaluation=Mock(),
        motion_pipeline_registry=build_builtin_motion_registry(),
    )
    return create_system_router(dependencies).handlers["application_event_stream"]


async def read_chunks(handler, request, count):
    response = await handler(request)
    iterator = response.body_iterator
    try:
        return [await anext(iterator) for _ in range(count)]
    finally:
        await iterator.aclose()


def test_stream_resumes_from_query_cursor_without_full_snapshots() -> None:
    broker = StateEventBroker()
    first = broker.publish("camera_state", {"id": "gate", "running": False})
    second = broker.publish("camera_state", {"id": "gate", "running": True})
    manager = SimpleNamespace(state_events=broker, statuses=Mock(return_value=[]))
    telemetry = SimpleNamespace(system_status=Mock(return_value={}))

    chunks = asyncio.run(read_chunks(
        stream_handler(manager, telemetry),
        StreamRequest(query_cursor=first.id),
        3,
    ))

    assert chunks[0] == "retry: 3000\n\n"
    assert f"id: {second.id}" in chunks[1]
    assert "event: camera_state" in chunks[1]
    assert f"id: {second.id}" in chunks[2]
    assert "event: connected" in chunks[2]
    manager.statuses.assert_not_called()
    telemetry.system_status.assert_not_called()


def test_unconsumed_stream_does_not_subscribe_to_the_broker() -> None:
    async def create_without_consuming():
        broker = StateEventBroker()
        manager = SimpleNamespace(state_events=broker, statuses=Mock(return_value=[]))
        telemetry = SimpleNamespace(system_status=Mock(return_value={}))
        get_manager = Mock(return_value=manager)

        response = await stream_handler(manager, telemetry, get_manager)(StreamRequest())

        assert not broker._subscribers
        get_manager.assert_not_called()
        await response.body_iterator.aclose()
        assert not broker._subscribers

    asyncio.run(create_without_consuming())


def test_failed_sse_send_releases_subscription_before_response_is_discarded():
    async def run():
        broker = StateEventBroker()
        manager = SimpleNamespace(state_events=broker)
        response = await stream_handler(manager, Mock())(StreamRequest(types="incident"))

        async def fail_body(message):
            if message["type"] == "http.response.body":
                assert broker._subscribers
                raise RuntimeError("peer went away")

        with pytest.raises(RuntimeError, match="peer went away"):
            await response({"type": "http", "asgi": {"spec_version": "2.4"}}, asyncio.Event().wait, fail_body)
        assert not broker._subscribers

    asyncio.run(run())


@pytest.mark.parametrize("count", [0, 3])
def test_incident_snapshot_bounds_json_work_and_preserves_wire_format(monkeypatch, count):
    items = [
        {"id": number, "text": 'door "open"\n☃', "at": datetime(2026, 1, 1, tzinfo=timezone.utc)}
        for number in range(count)
    ]
    payload = {"schema_version": 3, "incidents": items}
    expected = json.dumps(payload, separators=(",", ":"), default=str)
    encode = json.JSONEncoder.encode

    def bounded(self, value):
        # A single native JSON call over the full roster holds the GIL
        # even when the recovery frame is produced on a worker thread.
        if items:
            assert value is not payload and value is not items
        return encode(self, value)

    monkeypatch.setattr(json.JSONEncoder, "encode", bounded)
    frame = system_routes._sse_message("incident_notifications_state", payload, "cursor")
    assert frame == f"id: cursor\nevent: incident_notifications_state\ndata: {expected}\n\n"


def test_initial_sse_incident_projection_runs_off_the_loop(monkeypatch):
    loop_thread = threading.get_ident()
    called = []
    encode = system_routes._sse_message

    def checked_encode(name, *args, **kwargs):
        if name == "incident_notifications_state":
            called.append(threading.get_ident())
        return encode(name, *args, **kwargs)

    def project(item):
        called.append(threading.get_ident())
        return item

    monkeypatch.setattr(system_routes, "_sse_message", checked_encode)
    manager = SimpleNamespace(
        state_events=StateEventBroker(), incident_notification_allowed=lambda item: True,
        incident_notification_payload=project, incidents=SimpleNamespace(snapshot=lambda: [{"revision": 1}]),
    )
    request = StreamRequest()
    request.query_params["incidents_only"] = "1"
    chunks = asyncio.run(read_chunks(stream_handler(manager, Mock()), request, 3))
    assert '"revision":1' in chunks[1]
    assert len(called) == 2 and loop_thread not in called


def test_server_drain_finishes_idle_sse_before_lifespan_shutdown(monkeypatch):
    # Exercise Uvicorn's real drain with a Starlette response and an open peer.
    # The broker is not closed until lifespan shutdown, after the HTTP drain.
    async def run():
        broker = StateEventBroker()
        manager = SimpleNamespace(state_events=broker)
        response = await stream_handler(manager, Mock())(StreamRequest(types="incident"))
        server = uvicorn.Server(uvicorn.Config(app=response, log_config=None, timeout_graceful_shutdown=1))
        server.servers = []
        connected = asyncio.Event()
        order = []

        async def send(message):
            if b"event: connected" in message.get("body", b""):
                connected.set()
            if message["type"] == "http.response.body" and not message.get("more_body"):
                order.append("eof")

        async def shutdown():
            order.append("lifespan")
            assert not broker._subscribers

        server.lifespan = SimpleNamespace(shutdown=shutdown)
        monkeypatch.setattr(process_exit, "_server", server)
        monkeypatch.setattr(system_routes, "SSE_DISCONNECT_POLL_SECONDS", 0.01)
        scope = {"type": "http", "asgi": {"spec_version": "2.3"}}
        task = asyncio.create_task(response(scope, asyncio.Event().wait, send))
        server.server_state.tasks.add(task)
        task.add_done_callback(server.server_state.tasks.discard)
        await asyncio.wait_for(connected.wait(), 2)
        assert broker._subscribers
        server.should_exit = True
        await server.shutdown()
        assert order == ["eof", "lifespan"]
        await task

    asyncio.run(run())


def test_server_drain_ends_replay_but_keeps_the_broker_available(monkeypatch):
    async def run():
        server = SimpleNamespace(should_exit=False)
        monkeypatch.setattr(process_exit, "_server", server)
        broker = StateEventBroker()
        cursor = broker.publish("incident", {})
        event = broker.publish("incident", {})
        manager = SimpleNamespace(state_events=broker)
        handler = stream_handler(manager, Mock())
        response = await handler(StreamRequest(header_cursor=cursor.id))
        stream = response.body_iterator
        assert "retry:" in await anext(stream)
        server.should_exit = True
        assert await anext(stream, None) is None
        assert not broker._subscribers
        assert broker.events_after(cursor.id) == [event]

    asyncio.run(run())


def test_drain_skips_pending_sse_snapshot_work(monkeypatch):
    async def run():
        server = SimpleNamespace(should_exit=False)
        monkeypatch.setattr(process_exit, "_server", server)
        broker = StateEventBroker()
        manager = SimpleNamespace(state_events=broker, statuses=Mock(return_value=[]))
        telemetry = SimpleNamespace(system_status=Mock(return_value={}))
        response = await stream_handler(manager, telemetry)(StreamRequest())
        stream = response.body_iterator
        assert "retry:" in await anext(stream)
        server.should_exit = True
        assert await anext(stream, None) is None
        manager.statuses.assert_not_called()
        telemetry.system_status.assert_not_called()
        assert not broker._subscribers

    asyncio.run(run())


def test_native_last_event_id_takes_precedence_over_query_cursor() -> None:
    broker = StateEventBroker()
    first = broker.publish("camera_state", {"id": "gate", "running": False})
    second = broker.publish("camera_state", {"id": "gate", "running": True})
    manager = SimpleNamespace(state_events=broker, statuses=Mock(return_value=[]))
    telemetry = SimpleNamespace(system_status=Mock(return_value={}))

    chunks = asyncio.run(read_chunks(
        stream_handler(manager, telemetry),
        StreamRequest(header_cursor=second.id, query_cursor=first.id),
        2,
    ))

    assert chunks[0] == "retry: 3000\n\n"
    assert f"id: {second.id}" in chunks[1]
    assert "event: connected" in chunks[1]
    manager.statuses.assert_not_called()
    telemetry.system_status.assert_not_called()


def test_fresh_stream_sends_one_snapshot_then_a_lightweight_heartbeat(monkeypatch) -> None:
    monkeypatch.setattr(system_routes, "SSE_HEARTBEAT_SECONDS", 0.0)
    broker = StateEventBroker()
    manager = SimpleNamespace(
        state_events=broker,
        statuses=Mock(return_value=[{"id": "gate", "running": True}]),
    )
    telemetry = SimpleNamespace(system_status=Mock(return_value={"cpu_percent": 12}))
    get_manager = Mock(return_value=manager)

    chunks = asyncio.run(read_chunks(
        stream_handler(manager, telemetry, get_manager),
        StreamRequest(),
        5,
    ))

    assert "event: cameras_state" in chunks[1]
    assert "event: system_state" in chunks[2]
    assert "event: connected" in chunks[3]
    assert chunks[4] == ": heartbeat\n\n"
    manager.statuses.assert_called_once_with()
    telemetry.system_status.assert_called_once_with(manager)
    get_manager.assert_called_once_with()


def test_native_incident_snapshot_avoids_camera_and_storage_telemetry():
    broker = StateEventBroker()
    incidents = [{"schema_version": 3, "alert_decisions": [{"event_id": 1, "objects": []}], "incident_id": "incident-gate-41", "revision": 3, "state": "complete"}]
    manager = SimpleNamespace(state_events=broker, statuses=Mock(),
                              incident_notification_allowed=lambda item: True,
                              incident_notification_payload=lambda item: {**item, "notifications_enabled": False},
                              incidents=SimpleNamespace(snapshot=Mock(return_value=incidents)))
    telemetry = SimpleNamespace(system_status=Mock())
    request = StreamRequest()
    request.query_params["incidents_only"] = "1"
    chunks = asyncio.run(read_chunks(stream_handler(manager, telemetry), request, 3))
    assert "event: incident_notifications_state" in chunks[1]
    assert '"schema_version":3' in chunks[1]
    assert '"revision":3' in chunks[1]
    assert '"notifications_enabled":false' in chunks[1]
    assert "event: connected" in chunks[2]
    manager.statuses.assert_not_called()
    telemetry.system_status.assert_not_called()


def test_slow_stream_disconnects_for_replay_instead_of_silently_skipping_events():
    async def run():
        broker = StateEventBroker(subscriber_queue_size=8)
        manager = SimpleNamespace(state_events=broker, incidents=SimpleNamespace(snapshot=lambda: []))
        request = StreamRequest()
        request.query_params["incidents_only"] = "1"
        response = await stream_handler(manager, Mock())(request)
        iterator = response.body_iterator
        for _ in range(3):
            await anext(iterator)
        for revision in range(12):
            broker.publish("incident_lifecycle", {"revision": revision})
        try:
            await anext(iterator)
        except StopAsyncIteration:
            pass
        else:
            raise AssertionError("stream silently skipped dropped revisions")
        assert not broker._subscribers
    asyncio.run(run())


def notification_manager():
    from survng.app.config import AppConfig
    from survng.app.manager import AppManager
    manager = object.__new__(AppManager)
    manager.config = AppConfig()
    manager.config.integration_notifications.exclude_motion = True
    manager.state_events = StateEventBroker()
    manager.incidents = SimpleNamespace(snapshot=lambda: [])
    return manager


def test_motion_filter_applies_to_recovery_snapshot():
    manager = notification_manager()
    manager.incidents.snapshot = lambda: [
        {"schema_version": 3, "alert_decisions": [{"event_id": 1, "objects": []}], "incident_id": "motion", "has_objects": False},
        {"schema_version": 3, "alert_decisions": [{"event_id": 1, "objects": [{"label": "person", "eligible": True, "zones": []}]}], "incident_id": "person", "classes": ["person"]},
    ]
    request = StreamRequest()
    request.query_params["incidents_only"] = "1"
    chunks = asyncio.run(read_chunks(stream_handler(manager, Mock()), request, 3))
    assert '"incident_id":"motion"' not in chunks[1]
    assert '"incident_id":"person"' in chunks[1]


def test_native_zone_alert_uses_its_own_camera_mute_and_survives_snapshot_race():
    from survng.app.config import CameraConfig, DetectionZone

    manager = notification_manager()
    zone = DetectionZone(name="Driveway")
    manager.config.cameras = [
        CameraConfig(id="lower-garage", name="Lower Garage", stream_url="rtsp://example", zones=[zone]),
        CameraConfig(id="gate", name="Gate", stream_url="rtsp://example", incident_notifications_enabled=False),
    ]
    confirmed_at = datetime(2026, 11, 27, 16, 0, 1, tzinfo=timezone.utc)

    alert = {"alert_id": "alert-driveway", "camera_id": "lower-garage", "zone": "Driveway", "label": "car",
             "observed_at": confirmed_at.isoformat(), "confirmed_at": confirmed_at.isoformat(),
             "notifications_enabled": True}
    payload = {"schema_version": 3, "revision": 4, "state": "active", "camera_id": "gate",
               "incident_id": "new-driveway", "zone_alerts": [alert]}

    manager.incidents.snapshot = lambda: [{key: value for key, value in payload.items() if key != "zone_alerts"}]
    request = StreamRequest()
    request.query_params["incidents_only"] = "1"

    async def connect():
        response = await stream_handler(manager, Mock())(request)
        iterator = response.body_iterator
        try:
            retry = await anext(iterator)
            manager.state_events.publish("incident_lifecycle", payload)
            following = [await asyncio.wait_for(anext(iterator), 1) for _ in range(3)]
            return [retry, *following]
        finally:
            await iterator.aclose()

    chunks = asyncio.run(connect())
    assert '"incidents":[]' in chunks[1]
    assert "event: incident_lifecycle" in chunks[3]
    update = json.loads(chunks[3].split("data: ", 1)[1])
    assert update["notifications_enabled"] is False
    assert update["zone_alerts"] == [alert]

    manager.config.cameras[0].zones[0].notifications_enabled = False
    request.headers["last-event-id"] = f"{manager.state_events.instance_id}:0"
    chunks = asyncio.run(read_chunks(stream_handler(manager, Mock()), request, 2))
    assert "alert-driveway" not in "".join(chunks)


def test_native_stream_forwards_zone_occupancy_snapshots():
    manager = notification_manager()
    ignored = manager.state_events.publish("object", {
        "camera_id": "lower-garage",
        "timestamp": "2026-10-16T19:32:27+00:00",
        "zones": ["Driveway"],
    })
    occupied = manager.state_events.publish("zone_occupancy", {
        "camera_id": "lower-garage",
        "timestamp": "2026-10-16T19:32:27+00:00",
        "fail_safe_seconds": 240,
        "zones": [{"zone": "Driveway", "classes": ["car"]}],
    })
    cleared = manager.state_events.publish("zone_occupancy", {
        "camera_id": "lower-garage",
        "timestamp": "2026-10-16T19:34:27+00:00",
        "fail_safe_seconds": 240,
        "zones": [],
    })
    request = StreamRequest(header_cursor=ignored.id)
    request.query_params["incidents_only"] = "1"
    chunks = asyncio.run(read_chunks(stream_handler(manager, Mock()), request, 4))
    assert chunks[0] == "retry: 3000\n\n"
    assert "event: zone_occupancy" in chunks[1]
    assert "Driveway" in chunks[1]
    assert f"id: {occupied.id}" in chunks[1]
    assert "event: zone_object" not in "".join(chunks)
    assert "event: zone_occupancy" in chunks[2]
    assert f"id: {cleared.id}" in chunks[2]
    assert '"zones":[]' in chunks[2]
    assert "event: connected" in chunks[3]


def test_native_zone_recovery_restores_latest_state_and_only_missed_fresh_alerts():
    from survng.app.config import CameraConfig, DetectionZone

    manager = notification_manager()
    manager.config.cameras = [CameraConfig(
        id="gate", name="Gate", stream_url="rtsp://example", zones=[DetectionZone(name="Driveway")],
    )]
    broker = manager.state_events
    now = datetime.now(timezone.utc)
    old = (now - timedelta(seconds=300)).isoformat()
    occupied = {"camera_id": "gate", "timestamp": now.isoformat(), "fail_safe_seconds": 240,
                "zones": [{"zone": "Driveway", "classes": ["car"]}]}
    broker.publish("zone_occupancy", {**occupied, "zones": []})
    broker.publish("zone_occupancy", occupied)
    broker.publish("zone_occupancy", {**occupied, "camera_id": "expired", "timestamp": old})
    broker.publish("zone_occupancy", {**occupied, "camera_id": "other"})
    broker.publish("zone_occupancy", {**occupied, "camera_id": "other", "zones": []})
    alert = {"alert_id": "missed", "camera_id": "gate", "zone": "Driveway", "label": "car",
             "confirmed_at": now.isoformat(), "observed_at": now.isoformat(), "notifications_enabled": True}
    payload = {"schema_version": 3, "incident_id": "i1", "camera_id": "gate", "revision": 5,
               "state": "active", "objects": [{"label": "car"}]}
    cursor = broker.publish("incident_lifecycle", {**payload, "zone_alerts": [{**alert, "alert_id": "seen"}]}).id
    broker.publish("incident_lifecycle", {**payload, "zone_alerts": [
        alert, {**alert, "alert_id": "expired", "confirmed_at": old},
        {**alert, "alert_id": "muted", "notifications_enabled": False},
    ]})
    broker.publish("incident_lifecycle", {**payload, "historical": True, "zone_alerts": [alert]})
    for _ in range(513):
        broker.publish("unrelated", {})

    async def recover(after):
        request = StreamRequest(header_cursor=after)
        request.query_params["incidents_only"] = "1"
        response = await stream_handler(manager, Mock())(request)
        iterator = response.body_iterator
        try:
            await anext(iterator)
            assert "event: incident_notifications_state" in await anext(iterator)
            chunks = []
            while True:
                chunk = await asyncio.wait_for(anext(iterator), 1)
                if "event: connected" in chunk:
                    assert f"id: {broker.cursor}" in chunk
                    return chunks
                assert not chunk.startswith("id:")
                kind, raw = chunk.split("data: ", 1)
                chunks.append((kind.strip(), json.loads(raw)))
        finally:
            await iterator.aclose()

    baseline = [("event: zone_occupancy", occupied),
                ("event: zone_occupancy", {**occupied, "camera_id": "other", "zones": []})]
    for after in ("", "other-instance:0", f"{broker.instance_id}:99999"):
        assert asyncio.run(recover(after)) == baseline
    *state, (kind, recovered) = asyncio.run(recover(cursor))
    assert state == baseline
    assert kind == "event: zone_alert_replay"
    assert recovered["zone_alerts"] == [alert]
    assert recovered["incident_id"] == "i1"
    assert recovered["event_url"].endswith("/incidents/i1")
    assert "objects" not in recovered
    manager.config.cameras[0].zones[0].notifications_enabled = False
    assert asyncio.run(recover(cursor)) == baseline


def test_motion_filter_applies_to_replay_and_advances_past_skipped_events():
    manager = notification_manager()
    first = manager.state_events.publish("camera_state", {})
    manager.state_events.publish("incident_lifecycle", {"schema_version": 3, "alert_decisions": [{"event_id": 1, "objects": [{"label": "person", "eligible": True, "zones": []}]}], "incident_id": "person", "classes": ["person"]})
    last = manager.state_events.publish("incident_lifecycle", {"schema_version": 3, "alert_decisions": [{"event_id": 1, "objects": []}], "incident_id": "motion"})
    request = StreamRequest(header_cursor=first.id)
    request.query_params["incidents_only"] = "1"
    chunks = asyncio.run(read_chunks(stream_handler(manager, Mock()), request, 3))
    assert '"incident_id":"person"' in chunks[1]
    assert '"incident_id":"motion"' not in "".join(chunks)
    assert f"id: {last.id}" in chunks[2]


def test_live_motion_filter_keeps_sequence_and_allows_object_promotion():
    async def run():
        manager = notification_manager()
        request = StreamRequest()
        request.query_params["incidents_only"] = "1"
        response = await stream_handler(manager, Mock())(request)
        iterator = response.body_iterator
        try:
            for _ in range(3):
                await anext(iterator)
            manager.state_events.publish("incident_lifecycle", {"schema_version": 3, "alert_decisions": [{"event_id": 1, "objects": []}], "incident_id": "same", "state": "new"})
            manager.state_events.publish("camera_state", {"running": True})
            promoted = manager.state_events.publish("incident_lifecycle", {"schema_version": 3, "alert_decisions": [{"event_id": 1, "objects": [{"label": "person", "eligible": True, "zones": []}]}],
                "incident_id": "same", "state": "updated", "classes": ["person"],
            })
            chunk = await asyncio.wait_for(anext(iterator), 1)
            assert f"id: {promoted.id}" in chunk
            assert '"state":"updated"' in chunk
            complete = manager.state_events.publish("incident_lifecycle", {"schema_version": 3, "alert_decisions": [{"event_id": 1, "objects": [{"label": "person", "eligible": True, "zones": []}]}],
                "incident_id": "same", "state": "complete", "classes": ["person"],
            })
            assert f"id: {complete.id}" in await asyncio.wait_for(anext(iterator), 1)
            # A hot setting change permits subsequent motion-only notifications.
            manager.config.integration_notifications.exclude_motion = False
            motion = manager.state_events.publish("incident_lifecycle", {"schema_version": 3, "alert_decisions": [{"event_id": 1, "objects": []}], "incident_id": "motion"})
            assert f"id: {motion.id}" in await asyncio.wait_for(anext(iterator), 1)
        finally:
            await iterator.aclose()
    asyncio.run(run())


def test_open_stream_stops_after_token_revocation_or_scope_reduction():
    from survng.app.config import ApiTokenConfig
    from survng.app.security import hash_api_token

    async def run(change, replay):
        config = AppConfig()
        config.api_auth.enabled = True
        config.api_auth.tokens = [ApiTokenConfig(id="ha", name="HA", token_hash=hash_api_token("secret"), scopes=["read"])]
        broker = StateEventBroker()
        first = broker.publish("camera_state", {})
        broker.publish("camera_state", {"private": "replay"})
        manager = SimpleNamespace(state_events=broker, statuses=lambda: [])
        request = StreamRequest(header_cursor=first.id if replay else "")
        request.headers["authorization"] = "Bearer secret"
        response = await stream_handler(manager, SimpleNamespace(system_status=lambda _: {}), config=config)(request)
        iterator = response.body_iterator
        for _ in range(1 if replay else 4):
            await anext(iterator)
        change(config)
        broker.publish("camera_state", {"private": "after revocation"})
        try:
            await asyncio.wait_for(anext(iterator), 1)
        except StopAsyncIteration:
            pass
        else:
            raise AssertionError("revoked stream delivered data")
        assert not broker._subscribers

    for change in (
        lambda config: config.api_auth.tokens.clear(),
        lambda config: setattr(config.api_auth.tokens[0], "scopes", ["camera:control"]),
        lambda config: setattr(config.api_auth, "enabled", False),
    ):
        for replay in (True, False):
            asyncio.run(run(change, replay))


def test_idle_stream_stops_after_session_revocation():
    from survng.app.config import WebUserConfig
    from survng.app.security import SESSION_COOKIE_NAME, encode_session

    async def run():
        config = AppConfig()
        config.web_auth.enabled = True
        config.web_auth.session_key = "a" * 64
        config.web_auth.users = [WebUserConfig(id="viewer", username="viewer", password_hash="__SURVNG_SECRET_SET__")]
        request = StreamRequest()
        request.headers["cookie"] = f"{SESSION_COOKIE_NAME}={encode_session('viewer', config.web_auth.session_key)}"
        broker = StateEventBroker()
        manager = SimpleNamespace(state_events=broker, statuses=lambda: [])
        response = await stream_handler(manager, SimpleNamespace(system_status=lambda _: {}), config=config)(request)
        iterator = response.body_iterator
        for _ in range(4):
            await anext(iterator)
        config.web_auth.users[0].session_epoch += 1
        try:
            await asyncio.wait_for(anext(iterator), 1)
        except StopAsyncIteration:
            pass
        else:
            raise AssertionError("revoked idle session remained open")
        assert not broker._subscribers
    asyncio.run(run())


def test_disabled_camera_is_filtered_from_snapshot_and_replay():
    from survng.app.config import CameraConfig
    manager = notification_manager()
    manager.config.cameras = [CameraConfig(id="gate", name="Gate", stream_url="rtsp://example", incident_notifications_enabled=False)]
    payload = {"schema_version": 3, "alert_decisions": [{"event_id": 1, "objects": [{"label": "person", "eligible": True, "zones": []}]}], "camera_id": "gate", "incident_id": "hidden", "classes": ["person"]}
    manager.incidents.snapshot = lambda: [payload]
    request = StreamRequest()
    request.query_params["incidents_only"] = "1"
    chunks = asyncio.run(read_chunks(stream_handler(manager, Mock()), request, 3))
    assert "hidden" not in "".join(chunks)
    first = manager.state_events.publish("camera_state", {})
    last = manager.state_events.publish("incident_lifecycle", payload)
    request.headers["last-event-id"] = first.id
    chunks = asyncio.run(read_chunks(stream_handler(manager, Mock()), request, 2))
    assert "hidden" not in "".join(chunks)
    assert f"id: {last.id}" in chunks[-1]


def test_global_notifications_off_filters_recovery_and_replay():
    manager = notification_manager()
    manager.config.integration_notifications.enabled = False
    payload = {"schema_version": 3, "alert_decisions": [{"event_id": 1, "objects": [{"label": "person", "eligible": True, "zones": []}]}], "camera_id": "gate", "incident_id": "suppressed", "classes": ["person"]}
    manager.incidents.snapshot = lambda: [payload]
    request = StreamRequest()
    request.query_params["incidents_only"] = "1"
    chunks = asyncio.run(read_chunks(stream_handler(manager, Mock()), request, 3))
    assert "suppressed" not in "".join(chunks)
    first = manager.state_events.publish("camera_state", {})
    last = manager.state_events.publish("incident_lifecycle", payload)
    request.headers["last-event-id"] = first.id
    chunks = asyncio.run(read_chunks(stream_handler(manager, Mock()), request, 2))
    assert "suppressed" not in "".join(chunks)
    assert f"id: {last.id}" in chunks[-1]


def _state_manager(broker):
    return SimpleNamespace(
        state_events=broker,
        statuses=Mock(return_value=[{"id": "gate", "running": True}]),
        incident_notification_allowed=lambda item: True,
        incident_notification_payload=lambda item: item,
        incidents=SimpleNamespace(snapshot=Mock(return_value=[])),
    )


def _state_request(**params):
    request = StreamRequest(**params)
    request.query_params.update({"incidents_only": "1", "state": "1"})
    return request


def test_state_stream_sends_camera_and_light_system_snapshots_before_connected():
    broker = StateEventBroker()
    manager = _state_manager(broker)
    telemetry = SimpleNamespace(system_status=Mock(return_value={"instance_id": "i", "uptime_seconds": 5}))

    chunks = asyncio.run(read_chunks(stream_handler(manager, telemetry), _state_request(), 5))

    assert "event: incident_notifications_state" in chunks[1]
    assert '"schema_version":3' in chunks[1]
    assert "event: cameras_state" in chunks[2] and '"id":"gate"' in chunks[2]
    assert "event: system_state" in chunks[3] and "id:" not in chunks[3]
    assert "event: connected" in chunks[4]
    telemetry.system_status.assert_called_once_with(manager, include_runtime_details=False)


def test_state_stream_replays_camera_state_and_default_stream_does_not():
    broker = StateEventBroker()
    first = broker.publish("camera_state", {"id": "gate", "recording": False})
    changed = broker.publish("camera_state", {"id": "gate", "recording": True})
    telemetry = SimpleNamespace(system_status=Mock(return_value={"instance_id": "i"}))

    chunks = asyncio.run(read_chunks(
        stream_handler(_state_manager(broker), telemetry), _state_request(query_cursor=first.id), 5,
    ))
    assert "event: camera_state" in chunks[1] and f"id: {changed.id}" in chunks[1]
    assert "event: cameras_state" in chunks[2]
    assert "event: system_state" in chunks[3]
    assert "event: connected" in chunks[4] and f"id: {changed.id}" in chunks[4]

    request = StreamRequest(query_cursor=first.id)
    request.query_params["incidents_only"] = "1"
    plain = asyncio.run(read_chunks(stream_handler(_state_manager(broker), telemetry), request, 2))
    assert "event: connected" in plain[1]  # camera_state is not forwarded without state=1


def test_state_stream_refreshes_system_state_periodically(monkeypatch):
    monkeypatch.setattr(system_routes, "SYSTEM_STATE_STREAM_SECONDS", 0.01)
    broker = StateEventBroker()
    telemetry = SimpleNamespace(system_status=Mock(return_value={"instance_id": "i"}))

    chunks = asyncio.run(read_chunks(stream_handler(_state_manager(broker), telemetry), _state_request(), 6))

    assert "event: connected" in chunks[4]
    assert "event: system_state" in chunks[5]
    assert telemetry.system_status.call_count == 2


def test_state_stream_drops_camera_churn_that_integrations_do_not_display():
    broker = StateEventBroker()
    seed = broker.publish("activity", {"camera_id": "gate"})
    first = broker.publish("camera_state", {"id": "gate", "recording": True, "onvif_renewals": 1})
    churn = broker.publish("camera_state", {"id": "gate", "recording": True, "onvif_renewals": 2})
    changed = broker.publish("camera_state", {"id": "gate", "recording": False, "onvif_renewals": 3})
    telemetry = SimpleNamespace(system_status=Mock(return_value={"instance_id": "i"}))
    manager = _state_manager(broker)
    manager.statuses.return_value = []

    chunks = asyncio.run(read_chunks(
        stream_handler(manager, telemetry), _state_request(query_cursor=seed.id), 5,
    ))

    assert f"id: {first.id}" in chunks[1]  # first sighting sets the baseline
    assert f"id: {changed.id}" in chunks[2] and '"recording":false' in chunks[2]
    assert f"id: {churn.id}" not in "".join(chunks)  # counter-only churn
    assert "event: cameras_state" in chunks[3]
    assert "event: system_state" in chunks[4]


def test_type_filter_skips_unrequested_snapshots_replay_and_live_events(monkeypatch) -> None:
    # A page that reads only incidents gets no camera/system snapshots and no
    # motion or object traffic, live or replayed; the cursor still advances.
    monkeypatch.setattr(system_routes, "SSE_HEARTBEAT_SECONDS", 60.0)
    broker = StateEventBroker()
    manager = SimpleNamespace(state_events=broker, statuses=Mock(return_value=[]))
    telemetry = SimpleNamespace(system_status=Mock(return_value={}))
    handler = stream_handler(manager, telemetry)

    fresh = asyncio.run(read_chunks(handler, StreamRequest(types="incident"), 2))
    assert fresh[0] == "retry: 3000\n\n" and "event: connected" in fresh[1]
    manager.statuses.assert_not_called()
    telemetry.system_status.assert_not_called()

    first = broker.publish("motion", {"camera_id": "gate"})
    broker.publish("object", {"camera_id": "gate"})
    incident = broker.publish("incident", {"event_id": 7})
    last = broker.publish("motion", {"camera_id": "gate"})
    replay = asyncio.run(read_chunks(handler, StreamRequest(query_cursor=first.id, types="incident"), 3))
    assert "event: incident" in replay[1] and f"id: {incident.id}" in replay[1]
    assert "event: connected" in replay[2] and f"id: {last.id}" in replay[2]

    async def live() -> list[str]:
        response = await handler(StreamRequest(query_cursor=last.id, types="incident,camera_state"))
        iterator = response.body_iterator
        try:
            chunks = [await anext(iterator), await anext(iterator)]
            broker.publish("motion", {"camera_id": "gate"})
            broker.publish("camera_state", {"id": "gate", "running": True})
            broker.publish("object", {"camera_id": "gate"})
            broker.publish("incident", {"event_id": 8})
            chunks += [await anext(iterator), await anext(iterator)]
            return chunks
        finally:
            await iterator.aclose()

    chunks = asyncio.run(live())
    assert "event: connected" in chunks[1]
    assert "event: camera_state" in chunks[2]
    assert "event: incident" in chunks[3]


def test_unfiltered_web_stream_still_sends_every_type() -> None:
    broker = StateEventBroker()
    first = broker.publish("motion", {"camera_id": "gate"})
    broker.publish("object", {"camera_id": "gate"})
    manager = SimpleNamespace(state_events=broker, statuses=Mock(return_value=[]))
    telemetry = SimpleNamespace(system_status=Mock(return_value={}))
    chunks = asyncio.run(read_chunks(stream_handler(manager, telemetry), StreamRequest(query_cursor=first.id), 2))
    assert "event: object" in chunks[1]


@pytest.mark.parametrize("opt_in", [False, True])
def test_native_doorbells_are_live_only_even_during_resume(opt_in):
    async def run():
        broker = StateEventBroker()
        seed = broker.publish("activity", {})
        historical = broker.publish("doorbell", {"camera_id": "gate", "event_type": "press"})
        telemetry = SimpleNamespace(system_status=Mock(return_value={}))
        request = _state_request(query_cursor=seed.id)
        if opt_in:
            request.query_params["doorbells"] = "1"
        response = await stream_handler(_state_manager(broker), telemetry)(request)
        iterator = response.body_iterator
        try:
            assert "retry:" in await anext(iterator)
            # Already subscribed, but the server has not read replay history yet.
            first = broker.publish("doorbell", {"camera_id": "gate", "event_type": "press"})
            assert "event: cameras_state" in await anext(iterator)
            assert "event: system_state" in await anext(iterator)
            connected = await anext(iterator)
            assert "event: connected" in connected
            if opt_in:
                assert f"id: {historical.id}" in connected
            second = broker.publish("doorbell", {
                "camera_id": "gate", "event_type": "press", "incident_check_queued": False,
            })
            broker.publish("camera_state", {"id": "gate", "running": True, "doorbell_enabled": True})
            broker.publish("zone_occupancy", {"camera_id": "gate"})
            if opt_in:
                press = await anext(iterator)
                assert "event: doorbell" in press and f"id: {first.id}" in press
                press = await anext(iterator)
                assert f"id: {second.id}" in press and '"incident_check_queued":false' in press
            assert "event: camera_state" in await anext(iterator)
            assert "event: zone_occupancy" in await anext(iterator)
        finally:
            await iterator.aclose()

    asyncio.run(asyncio.wait_for(run(), 2))
