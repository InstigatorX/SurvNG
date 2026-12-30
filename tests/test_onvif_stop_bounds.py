"""An ONVIF worker stops within a bound even when its camera does not answer."""

from __future__ import annotations

import socket
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import requests

from survng.app.config import CameraConfig
from survng.app.onvif_events import OnvifEventListener
from survng.app.onvif_transport import CancellableSession


@pytest.fixture(autouse=True)
def _fresh_abandoned_registry():
    """Abandoned-worker counts are per process; start each test from none."""
    from survng.app import onvif_events

    with onvif_events._ABANDONED_LOCK:
        onvif_events._ABANDONED.clear()
    yield
    with onvif_events._ABANDONED_LOCK:
        onvif_events._ABANDONED.clear()


def _camera(host: str = "example.invalid", port: int = 80) -> CameraConfig:
    return CameraConfig.model_validate({
        "id": "gate",
        "name": "Gate",
        "stream_url": "rtsp://example.invalid/main",
        "onvif": {"enabled": True, "host": host, "port": port, "username": "admin"},
    })


@contextmanager
def _blackhole():
    """A local port whose accept queue is full, so new connects hang (Linux)."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(0)
    port = server.getsockname()[1]
    fillers = []
    try:
        for _ in range(8):
            filler = socket.socket()
            filler.setblocking(False)
            try:
                filler.connect(("127.0.0.1", port))
            except BlockingIOError:
                pass
            fillers.append(filler)
        probe = socket.socket()
        probe.settimeout(0.3)
        try:
            probe.connect(("127.0.0.1", port))
            hanging = False
        except (socket.timeout, OSError):
            hanging = True
        finally:
            probe.close()
        if not hanging:
            pytest.skip("this kernel does not hold connects on a full accept queue")
        yield port
    finally:
        for filler in fillers:
            filler.close()
        server.close()


@contextmanager
def _silent_server():
    """Accepts connections and never replies; counts accepted connections."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(16)
    accepted: list[socket.socket] = []
    stop = threading.Event()

    def accept() -> None:
        server.settimeout(0.05)
        while not stop.is_set():
            try:
                accepted.append(server.accept()[0])
            except (socket.timeout, OSError):
                continue

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    try:
        yield server.getsockname()[1], accepted
    finally:
        stop.set()
        thread.join(1)
        for connection in accepted:
            connection.close()
        server.close()


def _post_in_thread(session, url, timeout):
    result: dict = {}

    def run() -> None:
        started = time.monotonic()
        try:
            session.post(url, data=b"x", timeout=timeout)
            result["error"] = None
        except Exception as error:  # noqa: BLE001 - the error type is asserted
            result["error"] = error
        result["seconds"] = time.monotonic() - started

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, result


def test_aborting_connects_interrupts_a_connect_that_never_completes():
    with _blackhole() as port:
        session = CancellableSession()
        thread, result = _post_in_thread(session, f"http://127.0.0.1:{port}/onvif/device_service", (10, 10))
        time.sleep(0.3)
        session.abort_connecting()
        thread.join(2)
        assert not thread.is_alive()
        assert result["seconds"] < 1.5
        assert isinstance(result["error"], requests.exceptions.ConnectionError)


def test_aborting_connects_leaves_an_established_request_alone_and_cancel_interrupts_it():
    with _silent_server() as (port, accepted):
        session = CancellableSession()
        thread, result = _post_in_thread(session, f"http://127.0.0.1:{port}/", (3, 10))
        deadline = time.monotonic() + 2
        while not accepted and time.monotonic() < deadline:
            time.sleep(0.02)
        assert accepted
        # Connected and waiting for a reply: a healthy camera's Unsubscribe
        # must not be cut off by the early abort.
        session.abort_connecting()
        thread.join(0.3)
        assert thread.is_alive()
        session.cancel()
        thread.join(2)
        assert not thread.is_alive()
        assert result["seconds"] < 1.5
        assert isinstance(result["error"], requests.exceptions.ConnectionError)


def test_an_interrupt_wakes_a_blocked_read_and_still_allows_a_new_connection():
    with _silent_server() as (port, accepted):
        session = CancellableSession()
        thread, result = _post_in_thread(session, f"http://127.0.0.1:{port}/", (3, 10))
        deadline = time.monotonic() + 2
        while not accepted and time.monotonic() < deadline:
            time.sleep(0.02)
        session.interrupt()
        thread.join(2)
        assert not thread.is_alive() and result["seconds"] < 1.5
        # The woken worker can still open a connection to send Unsubscribe.
        thread, result = _post_in_thread(session, f"http://127.0.0.1:{port}/", (3, 0.3))
        thread.join(2)
        assert len(accepted) == 2


def test_a_cancelled_session_refuses_new_connections():
    with _silent_server() as (port, accepted):
        session = CancellableSession()
        session.cancel()
        started = time.monotonic()
        with pytest.raises(requests.exceptions.ConnectionError):
            session.post(f"http://127.0.0.1:{port}/", data=b"x", timeout=(3, 3))
        assert time.monotonic() - started < 0.5
        time.sleep(0.1)
        assert accepted == []


def test_a_listener_stops_promptly_while_its_camera_does_not_answer(tmp_path):
    """End to end through python-onvif: the first SOAP call hangs in connect."""
    with _blackhole() as port:
        listener = OnvifEventListener(_camera("127.0.0.1", port), Mock(), cache_dir=tmp_path)
        listener.start()
        time.sleep(0.5)
        started = time.monotonic()
        listener.stop()
        assert time.monotonic() - started < 1.5
        assert not listener.running
        assert listener.abandoned_workers == 0


def test_a_worker_stuck_past_its_stop_is_abandoned_fenced_and_replaced():
    callback = Mock()
    listener = OnvifEventListener(_camera(), callback)
    release = threading.Event()
    calls = []
    notification = SimpleNamespace(Topic="motion", Message="motion")
    pullpoint = Mock()
    pullpoint.PullMessages.return_value = SimpleNamespace(NotificationMessage=[notification])
    old_manager, new_manager = Mock(), Mock()
    old_transport = SimpleNamespace(session=Mock())

    def subscribe(*_args, generation=None, stop_event=None, **_kwargs):
        calls.append(generation)
        with listener._lifecycle_lock:
            if len(calls) == 1:
                listener._transport, listener._transport_generation = old_transport, generation
                listener._subscription_manager = old_manager
            else:
                listener._subscription_manager = new_manager
            listener._subscription_generation = generation
        if len(calls) == 1:
            # I/O that neither the stop nor the transport close interrupts.
            release.wait(5)
        else:
            stop_event.wait(5)
        return pullpoint

    with (
        patch.object(listener, "_subscribe", side_effect=subscribe),
        patch("survng.app.onvif_events.STOP_GRACE_SECONDS", 0.01),
        patch("survng.app.onvif_events.STOP_FORCE_SECONDS", 0.1),
    ):
        listener.start()
        time.sleep(0.1)
        stuck = listener._thread
        started = time.monotonic()
        assert listener.wait_stopped(1.0, listener.request_stop()) is True
        assert time.monotonic() - started < 0.5
        assert not listener.running
        assert listener.abandoned_workers == 1
        # The count belongs to the camera, not this listener object, so it
        # survives a manager reload that replaces the listener.
        assert OnvifEventListener(_camera(), Mock()).abandoned_workers == 1

        # The camera can start a new worker while the old one is still blocked.
        listener.start()
        assert listener.running
        deadline = time.monotonic() + 2
        while len(calls) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(calls) == 2 and calls[1] != calls[0]

        # The old worker's late reply is fenced: no motion, no state changes.
        release.set()
        stuck.join(2)
        assert not stuck.is_alive()
        callback.assert_not_called()
        assert listener.notifications_received == 0
        assert listener.abandoned_workers == 0
        assert listener.running
        # It released its own subscription, not the new worker's.
        old_manager.Unsubscribe.assert_called_once_with()
        new_manager.Unsubscribe.assert_not_called()
        old_transport.session.close.assert_called()

        listener.stop()
        assert not listener.running


def test_unreachable_endpoints_are_told_apart_from_camera_faults():
    unreachable = RuntimeError(
        "Unknown error: HTTPConnectionPool(host='192.0.2.1', port=8000): Max retries "
        "exceeded with url: /onvif/device_service (Caused by ConnectTimeoutError(...))"
    )
    assert OnvifEventListener._is_unreachable_error(unreachable)
    from urllib3.exceptions import NewConnectionError

    try:
        try:
            raise NewConnectionError(None, "boom")
        except NewConnectionError as cause:
            raise RuntimeError("Unknown error") from cause
    except RuntimeError as wrapped:
        # The cause chain is examined, not only the outer message.
        assert OnvifEventListener._is_unreachable_error(wrapped)
    fault = RuntimeError("Sender not Authorized")
    assert not OnvifEventListener._is_unreachable_error(fault)


def test_speech_is_replaced_in_place_and_not_after_shutdown_claimed_it():
    from survng.app.manager import AppManager

    manager = AppManager.__new__(AppManager)
    manager._lifecycle_lock = threading.RLock()
    manager._stopping = False
    manager._closed = False
    manager._started = True
    manager._speech_swap_lock = threading.Lock()
    manager._speech_closed = False
    old, new = Mock(), Mock()
    manager.speech = old
    manager._mqtt_connected = Mock()
    with patch.object(AppManager, "_build_speech", return_value=new):
        manager.reconfigure_speech(Mock())
    old.stop.assert_called_once_with()
    new.start.assert_called_once_with()
    assert manager.speech is new
    manager._mqtt_connected.assert_called_once_with()

    manager._speech_closed = True
    with patch.object(AppManager, "_build_speech", return_value=Mock()), pytest.raises(RuntimeError):
        manager.reconfigure_speech(Mock())
    assert manager.speech is new


def test_an_environment_proxy_connection_can_be_interrupted_too():
    with _blackhole() as port:
        session = CancellableSession()
        session.proxies = {"http": f"http://127.0.0.1:{port}"}
        thread, result = _post_in_thread(session, "http://192.0.2.10/onvif/device_service", (10, 10))
        time.sleep(0.3)
        session.abort_connecting()
        thread.join(2)
        assert not thread.is_alive() and result["seconds"] < 1.5


def test_a_worker_woken_by_the_interrupt_is_not_abandoned_on_a_spent_budget(tmp_path):
    with _silent_server() as (port, _accepted):
        listener = OnvifEventListener(_camera(), Mock())

        def subscribe(*_args, generation=None, stop_event=None, **_kwargs):
            session = CancellableSession()
            with listener._lifecycle_lock:
                listener._transport = SimpleNamespace(session=session)
                listener._transport_generation = generation
            # Established and waiting on a reply: only the interrupt wakes it.
            session.post(f"http://127.0.0.1:{port}/", data=b"x", timeout=(3, 10))
            return Mock()

        with patch.object(listener, "_subscribe", side_effect=subscribe):
            listener.start()
            time.sleep(0.3)
            assert listener.wait_stopped(0.0, listener.request_stop()) is True
        assert listener.abandoned_workers == 0
        assert not listener.running


def test_settings_saves_are_refused_while_a_saved_change_waits_for_a_restart(monkeypatch):
    from fastapi import HTTPException

    from survng.app import main

    save = Mock()
    monkeypatch.setattr(main, "save_config_with_history", save)
    main.APPLICATION_STOPPING.set()
    try:
        with pytest.raises(HTTPException) as raised:
            main.save_settings_change(main.config, assign_ids=False)
        assert raised.value.status_code == 503
        save.assert_not_called()

        # A change waits for a restart only when no managed server is
        # attached, so SurvNG cannot restart itself: the Restart button
        # explains how to restart it and leaves the process frozen, because
        # the saved change has still not run.
        main.RESTART_REQUIRED.set()
        with pytest.raises(HTTPException) as raised:
            main.save_settings_change(main.config, assign_ids=False)
        assert "needs a restart" in raised.value.detail
        monkeypatch.setattr(main, "get_manager", Mock())
        monkeypatch.setattr(main, "_active_storage_tasks", lambda _manager: [])
        started = []
        monkeypatch.setattr(main.threading, "Thread", lambda target, **_kw: SimpleNamespace(start=lambda: started.append(target)))
        monkeypatch.setattr(main.process_exit, "managed_server_attached", lambda: False)
        with pytest.raises(RuntimeError, match="service manager"):
            main._request_server_restart()
        assert started == []
        assert main.APPLICATION_STOPPING.is_set()
        assert main.RESTART_REQUIRED.is_set()
        assert main.SERVER_RESTART_SCHEDULED is False
    finally:
        main.APPLICATION_STOPPING.clear()
        main.RESTART_REQUIRED.clear()
        main.SERVER_RESTART_SCHEDULED = False


def test_an_unsubscribe_connect_is_spared_by_the_early_abort_but_not_the_interrupt():
    with _blackhole() as port:
        session = CancellableSession()
        result: dict = {}

        def unsubscribe() -> None:
            with session.registry.protected():
                try:
                    session.post(f"http://127.0.0.1:{port}/", data=b"x", timeout=(10, 10))
                except Exception as error:  # noqa: BLE001
                    result["error"] = error

        thread = threading.Thread(target=unsubscribe, daemon=True)
        thread.start()
        time.sleep(0.3)
        session.abort_connecting()
        thread.join(0.3)
        assert thread.is_alive()
        session.interrupt()
        thread.join(2)
        assert not thread.is_alive()
        assert isinstance(result["error"], requests.exceptions.ConnectionError)


def test_the_restart_button_gets_through_while_a_manual_restart_is_required(monkeypatch):
    from fastapi.testclient import TestClient

    from survng.app import main

    monkeypatch.setattr(main, "get_manager", Mock())
    monkeypatch.setattr(main, "_active_storage_tasks", lambda _manager: [])
    monkeypatch.setattr(main.threading, "Thread", lambda target, **_kw: SimpleNamespace(start=lambda: None))
    client = TestClient(main.app)
    main.APPLICATION_STOPPING.set()
    try:
        refused = client.post("/api/system/restart")
        assert refused.status_code == 503
        main.RESTART_REQUIRED.set()
        # The route, not the stopping middleware, answers: no managed server
        # is attached in this state, so it explains how to restart SurvNG.
        monkeypatch.setattr(main.process_exit, "managed_server_attached", lambda: False)
        guided = client.post("/api/system/restart")
        assert guided.status_code == 409
        assert "service manager" in guided.json()["detail"]
        assert main.SERVER_RESTART_SCHEDULED is False
        assert main.APPLICATION_STOPPING.is_set()
        frozen = client.put("/api/config/cameras/gate/zones", json=[])
        assert frozen.status_code == 503
        assert "needs a restart" in frozen.json()["detail"]
    finally:
        main.APPLICATION_STOPPING.clear()
        main.RESTART_REQUIRED.clear()
        main.SERVER_RESTART_SCHEDULED = False


# --- Dropped pull connections (Tapo): retry on the same subscription --------


class _ClockedStop:
    """Records each wait, advances a fake clock by it, stops after ``limit``."""

    def __init__(self, limit: int) -> None:
        self.waits: list[float] = []
        self.now = 1000.0
        self._limit = limit
        self._set = False

    def is_set(self) -> bool:
        return self._set

    def wait(self, seconds: float) -> bool:
        self.waits.append(seconds)
        self.now += seconds
        if len(self.waits) >= self._limit:
            self._set = True
        return self._set


def _dropped_pull() -> Exception:
    """What python-onvif raises: ONVIFError with the requests error as context."""
    import http.client

    from onvif.exceptions import ONVIFError

    try:
        try:
            raise http.client.RemoteDisconnected("Remote end closed connection without response")
        except http.client.RemoteDisconnected as error:
            raise requests.ConnectionError(("Connection aborted.", error)) from error
    except requests.ConnectionError as error:
        try:
            raise ONVIFError(error)
        except ONVIFError as wrapped:
            return wrapped


def _faulted_pull() -> Exception:
    from onvif.exceptions import ONVIFError
    from zeep.exceptions import Fault

    try:
        try:
            raise Fault("Invalid subscription")
        except Fault as error:
            raise ONVIFError(error)
    except ONVIFError as wrapped:
        return wrapped


def _run_pulls(outcomes, limit: int):
    listener = OnvifEventListener(_camera(), Mock())
    pullpoint = Mock()
    pullpoint.PullMessages.side_effect = list(outcomes)
    stop = _ClockedStop(limit)
    with (
        patch.object(listener, "_subscribe", return_value=pullpoint) as subscribe,
        patch.object(listener, "_unsubscribe") as unsubscribe,
        patch.object(listener, "_close_transport"),
        patch("survng.app.onvif_events._monotonic", side_effect=lambda: stop.now),
    ):
        listener._run_until_stopped(listener._generation, stop)
    return listener, stop, subscribe, unsubscribe


def test_a_dropped_pull_is_retried_on_the_same_subscription(caplog):
    answered = SimpleNamespace(NotificationMessage=[])
    with caplog.at_level("DEBUG", logger="uvicorn.error"):
        listener, stop, subscribe, unsubscribe = _run_pulls(
            [_dropped_pull(), _dropped_pull(), answered, _faulted_pull()],
            limit=4,
        )
    # Two short retries on one subscription; the instant empty answer pauses
    # the next pull; then the fault resubscribes.
    assert stop.waits == [0.25, 0.5, 0.5, 2.0]
    assert subscribe.call_count == 1
    assert listener.poll_connection_drops == 2
    assert listener.poll_drops_recovered == 1
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    # The one rate-limited drop report, then the fault's resubscribe.
    assert len(warnings) == 2
    assert "dropped 1 event pull connection" in warnings[0]
    assert "re-subscribing" in warnings[1]


def _run_never_delivering(limit: int):
    """Every pull drops; returns the fake-clock time of each subscribe."""
    listener = OnvifEventListener(_camera(), Mock())
    pullpoint = Mock()
    pullpoint.PullMessages.side_effect = lambda *_a, **_k: (_ for _ in ()).throw(_dropped_pull())
    stop = _ClockedStop(limit)
    subscribed_at: list[float] = []

    def subscribe(*_args, **_kwargs):
        subscribed_at.append(stop.now)
        return pullpoint

    with (
        patch.object(listener, "_subscribe", side_effect=subscribe),
        patch.object(listener, "_unsubscribe") as unsubscribe,
        patch.object(listener, "_close_transport"),
        patch("survng.app.onvif_events._monotonic", side_effect=lambda: stop.now),
    ):
        listener._run_until_stopped(listener._generation, stop)
    return listener, subscribed_at, unsubscribe


def test_drops_resubscribe_only_after_a_minute_without_a_successful_pull():
    listener, subscribed_at, unsubscribe = _run_never_delivering(limit=40)
    assert len(subscribed_at) == 2
    # ~60 s of same-subscription retries, then the 2 s resubscribe wait.
    assert 60.0 <= subscribed_at[1] - subscribed_at[0] <= 65.0
    assert unsubscribe.call_count == 1


def test_subscriptions_that_never_deliver_resubscribe_at_most_every_minute():
    listener, subscribed_at, unsubscribe = _run_never_delivering(limit=300)
    gaps = [b - a for a, b in zip(subscribed_at, subscribed_at[1:])]
    assert len(gaps) >= 3
    assert all(60.0 <= gap <= 65.0 for gap in gaps)


def test_a_fault_still_resubscribes_immediately():
    listener, stop, subscribe, unsubscribe = _run_pulls(
        [_faulted_pull(), _faulted_pull()], limit=2
    )
    # A successful subscribe resets the backoff, as before.
    assert stop.waits == [2.0, 2.0]
    assert subscribe.call_count == 2
    assert listener.poll_connection_drops == 0


def test_dropped_pull_warnings_are_rate_limited_per_camera(caplog):
    answered = SimpleNamespace(NotificationMessage=[])
    outcomes = []
    for _ in range(30):
        outcomes += [_dropped_pull(), answered]
    with caplog.at_level("WARNING", logger="uvicorn.error"):
        # Each drop retry and each instant empty answer waits: stop on the 30th drop.
        listener, stop, subscribe, unsubscribe = _run_pulls(outcomes, limit=59)
    warnings = [r.getMessage() for r in caplog.records if "dropped" in r.getMessage()]
    assert len(warnings) == 1
    assert listener.poll_connection_drops == 30
    assert listener.poll_drops_recovered == 29
    assert subscribe.call_count == 1


def test_connection_drops_are_told_apart_from_unreachable_and_faults():
    assert OnvifEventListener._is_dropped_connection_error(_dropped_pull())
    assert not OnvifEventListener._is_dropped_connection_error(_faulted_pull())
    refused = requests.ConnectionError(
        "Failed to establish a new connection: [Errno 111] Connection refused"
    )
    assert not OnvifEventListener._is_dropped_connection_error(refused)
    assert not OnvifEventListener._is_dropped_connection_error(requests.ReadTimeout("Read timed out"))


def test_a_long_drop_streak_resubscribes_when_the_renew_check_fails():
    listener = OnvifEventListener(_camera(), Mock())
    pullpoint = Mock()
    pullpoint.PullMessages.side_effect = lambda *_a, **_k: (_ for _ in ()).throw(_dropped_pull())
    stop = _ClockedStop(14)
    subscribed_at: list[float] = []

    def subscribe(*_args, generation=None, **_kwargs):
        subscribed_at.append(stop.now)
        with listener._lifecycle_lock:
            listener._subscription_manager = Mock()
            listener._subscription_generation = generation
        return pullpoint

    with (
        patch.object(listener, "_subscribe", side_effect=subscribe),
        patch.object(listener, "_unsubscribe"),
        patch.object(listener, "_close_transport"),
        patch.object(listener, "_subscription_renewal_due", return_value=False),
        patch.object(listener, "_renew_subscription_with_retries", return_value=False) as renew,
        patch("survng.app.onvif_events._monotonic", side_effect=lambda: stop.now),
    ):
        listener._run_until_stopped(listener._generation, stop)
    assert renew.call_count >= 1
    assert len(subscribed_at) >= 2
    # Resubscribed after the 10th drop (~11.75 s), long before the 60 s window.
    assert subscribed_at[1] - subscribed_at[0] < 20.0


def test_a_passing_renew_check_keeps_the_subscription():
    listener = OnvifEventListener(_camera(), Mock())
    pullpoint = Mock()
    pullpoint.PullMessages.side_effect = lambda *_a, **_k: (_ for _ in ()).throw(_dropped_pull())
    stop = _ClockedStop(25)

    def subscribe(*_args, generation=None, **_kwargs):
        with listener._lifecycle_lock:
            listener._subscription_manager = Mock()
            listener._subscription_generation = generation
        return pullpoint

    with (
        patch.object(listener, "_subscribe", side_effect=subscribe) as subscribe_mock,
        patch.object(listener, "_unsubscribe"),
        patch.object(listener, "_close_transport"),
        patch.object(listener, "_subscription_renewal_due", return_value=False),
        patch.object(listener, "_renew_subscription_with_retries", return_value=True) as renew,
        patch("survng.app.onvif_events._monotonic", side_effect=lambda: stop.now),
    ):
        listener._run_until_stopped(listener._generation, stop)
    assert renew.call_count == 2  # after drops 10 and 20
    assert subscribe_mock.call_count == 1


def test_connected_stays_true_while_drops_are_retried():
    states: list[bool] = []
    listener = OnvifEventListener(_camera(), Mock())
    pullpoint = Mock()

    def pull(*_args, **_kwargs):
        states.append(listener.connected)
        raise _dropped_pull()

    pullpoint.PullMessages.side_effect = pull
    stop = _ClockedStop(5)
    with (
        patch.object(listener, "_subscribe", return_value=pullpoint),
        patch.object(listener, "_unsubscribe"),
        patch.object(listener, "_close_transport"),
        patch("survng.app.onvif_events._monotonic", side_effect=lambda: stop.now),
    ):
        listener._run_until_stopped(listener._generation, stop)
        assert listener.connected is True
    assert states == [True] * 5
    assert "retrying on the same subscription" in listener.last_error


def test_a_drop_streak_past_thirty_seconds_reports_disconnected():
    states: list[bool] = []
    listener = OnvifEventListener(_camera(), Mock())
    pullpoint = Mock()
    recovered_at = None
    stop = _ClockedStop(30)

    def pull(*_args, **_kwargs):
        nonlocal recovered_at
        states.append(listener.connected)
        if recovered_at is not None:
            raise _faulted_pull()
        if stop.now - 1000.0 > 40.0:
            recovered_at = len(states)
            stop.now += 5.0  # a held empty pull: the camera answers again
            return SimpleNamespace(NotificationMessage=[])
        raise _dropped_pull()

    pullpoint.PullMessages.side_effect = pull
    with (
        patch.object(listener, "_subscribe", return_value=pullpoint),
        patch.object(listener, "_unsubscribe"),
        patch.object(listener, "_close_transport"),
        patch("survng.app.onvif_events._monotonic", side_effect=lambda: stop.now),
    ):
        listener._run_until_stopped(listener._generation, stop)
    first_false = states.index(False)
    assert first_false > 5 and all(states[:first_false])
    # The successful pull reports connected again before the next pull.
    assert recovered_at is not None
    assert states[recovered_at] is True
    # Later subscription faults cannot restore health by themselves.
    assert states[recovered_at + 1] is False
    assert listener.poll_drops_recovered == 1


def _observe_pull_health(outcomes, *, replace_after=None):
    """Sample health during each in-flight pull, before its outcome is known."""
    listener = OnvifEventListener(_camera(), Mock())
    stop = _ClockedStop(50)
    pending = iter(outcomes)
    states = []
    subscriptions = []

    def subscribe(*_args, **_kwargs):
        subscriptions.append(len(states))
        return pullpoint

    def pull(_request):
        delay, result = next(pending, (0, None))
        stop.now += delay
        states.append((
            listener.connected,
            listener.effectiveness_snapshot()["signal_effectiveness_status"],
        ))
        if result is None:
            stop._set = True
        if isinstance(result, Exception):
            raise result
        return result

    pullpoint = Mock()
    pullpoint.PullMessages.side_effect = pull
    with (
        patch.object(listener, "_subscribe", side_effect=subscribe),
        patch.object(listener, "_subscription_renewal_due",
                     side_effect=lambda: len(states) == replace_after and len(subscriptions) == 1),
        patch.object(listener, "_renew_subscription_with_retries", return_value=False),
        patch.object(listener, "_unsubscribe"),
        patch.object(listener, "_close_transport"),
        patch("survng.app.onvif_events._monotonic", side_effect=lambda: stop.now),
    ):
        listener._run_until_stopped(listener._generation, stop)
    return states, subscriptions


def test_pull_health_expires_while_blocked_and_recovers_on_empty_response():
    empty = SimpleNamespace(NotificationMessage=[])
    states, subscriptions = _observe_pull_health([
        *[(6, empty)] * 6,
        (30, requests.ReadTimeout("read timed out")),
        (5, empty),
    ])
    healthy = (True, "insufficient_data")
    stale = (False, "transport_unavailable")
    assert states == [healthy] * 6 + [stale, stale, healthy]
    assert subscriptions == [0]


def test_timeout_after_drops_cannot_restore_pull_health():
    states, subscriptions = _observe_pull_health([
        (31, _dropped_pull()),
        (45, requests.ReadTimeout("read timed out")),
        (5, SimpleNamespace(NotificationMessage=[])),
    ])
    assert [connected for connected, _ in states] == [False, False, False, True]
    assert subscriptions == [0]


def test_repeated_timeouts_preserve_retry_limit_without_refreshing_health():
    states, subscriptions = _observe_pull_health([
        *[(45, requests.ReadTimeout("read timed out")) for _ in range(6)],
        (5, SimpleNamespace(NotificationMessage=[])),
    ])
    assert [connected for connected, _ in states] == [False] * 7 + [True]
    assert subscriptions == [0, 6]


def test_overlap_replacement_cannot_restore_stale_pull_health():
    states, subscriptions = _observe_pull_health([
        (45, requests.ReadTimeout("read timed out")),
        (5, SimpleNamespace(NotificationMessage=[])),
    ], replace_after=1)
    assert subscriptions == [0, 1]
    assert [connected for connected, _ in states] == [False, False, True]


def test_a_stop_during_a_drop_wait_ends_the_worker_without_another_pull():
    listener, stop, subscribe, unsubscribe = _run_pulls([_dropped_pull(), _dropped_pull()], limit=1)
    assert stop.waits == [0.25]
    assert subscribe.call_count == 1


def test_the_dropped_pull_warning_returns_after_the_interval(caplog):
    listener = OnvifEventListener(_camera(), Mock())
    now = {"t": 1000.0}
    with (
        caplog.at_level("DEBUG", logger="uvicorn.error"),
        patch("survng.app.onvif_events._monotonic", side_effect=lambda: now["t"]),
    ):
        listener._log_dropped_poll(1, "first")
        now["t"] = 1100.0
        listener._log_dropped_poll(1, "suppressed")
        now["t"] = 1301.0
        listener._log_dropped_poll(1, "third")
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    debug = [r.getMessage() for r in caplog.records if r.levelname == "DEBUG"]
    assert len(warnings) == 2
    assert "dropped 1 event pull connection" in warnings[0]
    # The suppressed drop is counted in the next report.
    assert "dropped 2 event pull connection" in warnings[1]
    assert any("suppressed" in line for line in debug)


def test_a_truncated_response_is_a_dropped_connection_too():
    import http.client

    try:
        try:
            raise http.client.IncompleteRead(b"partial", 100)
        except http.client.IncompleteRead as error:
            raise requests.exceptions.ChunkedEncodingError(("Connection broken", error)) from error
    except requests.exceptions.ChunkedEncodingError as error:
        broken = error
    assert OnvifEventListener._is_dropped_connection_error(broken)


# --- Re-sent notifications (Tapo): deliver once, pace instant empty answers ---


_MOTION_TOPIC = "tns1:RuleEngine/CellMotionDetector/Motion"


def _motion_notice(active: bool, utc: str | None = "2026-11-30T02:46:48Z"):
    stamp = f' UtcTime="{utc}"' if utc else ""
    value = "true" if active else "false"
    return SimpleNamespace(
        Topic=_MOTION_TOPIC,
        Message=(
            f'<tt:Message{stamp} PropertyOperation="Changed"><tt:Data>'
            f'<tt:SimpleItem Name="IsMotion" Value="{value}"/></tt:Data></tt:Message>'
        ),
    )


def _pulled(*notices):
    return SimpleNamespace(NotificationMessage=list(notices))


def _run_notices(
    outcomes, limit: int, *, pull_seconds: float = 0.0, listener=None, raw: bool = False
):
    """Pulls answered after ``pull_seconds`` on the fake clock.

    With ``raw``, each outcome is a list of (topic, message XML) delivered as a
    raw SOAP response through the PullMessages capture, as on real cameras.
    """
    from survng.app.onvif_events import _PullMessagesResponseCapture

    on_motion = Mock()
    listener = listener or OnvifEventListener(_camera(), on_motion)
    on_motion = listener.on_motion
    pending = list(outcomes)
    stop = _ClockedStop(limit)
    capture = _PullMessagesResponseCapture()

    def pull(*_args, **_kwargs):
        stop.now += pull_seconds
        outcome = pending.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        if raw:
            capture._response = _soap(outcome)
            return SimpleNamespace(NotificationMessage=[])
        return outcome

    pullpoint = Mock()
    pullpoint._survng_pullmessages_capture = capture
    pullpoint.PullMessages.side_effect = pull
    with (
        patch.object(listener, "_subscribe", return_value=pullpoint),
        patch.object(listener, "_unsubscribe"),
        patch.object(listener, "_close_transport"),
        patch("survng.app.onvif_events._monotonic", side_effect=lambda: stop.now),
    ):
        listener._run_until_stopped(listener._generation, stop)
    return listener, stop, on_motion


def test_resent_copies_are_delivered_once_and_the_next_pull_is_paced():
    start, end = _motion_notice(True), _motion_notice(False, "2026-11-30T02:46:49Z")
    listener, stop, on_motion = _run_notices(
        [_pulled(start), _pulled(start), _pulled(start), _pulled(end),
         _pulled(end), _faulted_pull()],
        limit=4,
    )
    assert [call.kwargs["active"] for call in on_motion.call_args_list] == [True, False]
    assert listener.duplicate_notifications == 3
    assert listener.notifications_received == 2
    assert listener.motion_events_received == 1
    # Only the instant pulls that brought nothing new wait before the next pull.
    assert stop.waits == [0.5, 0.5, 0.5, 2.0]
    assert listener.prompt_empty_poll_pauses == 3


def test_a_new_motion_start_after_an_end_is_delivered():
    first = _motion_notice(True, "2026-11-30T02:46:48Z")
    end = _motion_notice(False, "2026-11-30T02:46:49Z")
    again = _motion_notice(True, "2026-11-30T02:46:50Z")
    listener, stop, on_motion = _run_notices(
        [_pulled(first, end), _pulled(again), _faulted_pull()], limit=1
    )
    assert [call.kwargs["active"] for call in on_motion.call_args_list] == [True, False, True]
    assert listener.duplicate_notifications == 0
    assert stop.waits == [2.0]


def test_untimestamped_repeats_are_still_delivered():
    notice = _motion_notice(True, utc=None)
    listener, stop, on_motion = _run_notices(
        [_pulled(notice), _pulled(notice), _faulted_pull()], limit=1
    )
    assert on_motion.call_count == 2
    assert listener.duplicate_notifications == 0


def test_copies_older_than_the_repeat_window_are_delivered_again():
    notice = _motion_notice(True)
    listener, stop, on_motion = _run_notices(
        [_pulled(notice), _pulled(notice), _faulted_pull()], limit=1, pull_seconds=31.0
    )
    assert on_motion.call_count == 2


def test_a_held_empty_pull_is_not_paced():
    # Spec-following cameras hold an empty pull for the whole timeout.
    listener, stop, on_motion = _run_notices(
        [_pulled(), _pulled(), _faulted_pull()], limit=1, pull_seconds=5.0
    )
    assert stop.waits == [2.0]
    assert listener.prompt_empty_poll_pauses == 0


def _soap(notices) -> str:
    body = "".join(
        '<wsnt:NotificationMessage><wsnt:Topic Dialect="http://www.onvif.org/ver10/'
        f'tev/topicExpression/ConcreteSet">{topic}</wsnt:Topic>'
        f"<wsnt:Message>{message}</wsnt:Message></wsnt:NotificationMessage>"
        for topic, message in notices
    )
    return (
        '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
        'xmlns:wsnt="http://docs.oasis-open.org/wsn/b-2" '
        'xmlns:tt="http://www.onvif.org/ver10/schema"><s:Body>'
        f"<tev:PullMessagesResponse xmlns:tev=\"http://www.onvif.org/ver10/events/wsdl\">{body}"
        "</tev:PullMessagesResponse></s:Body></s:Envelope>"
    )


def _tapo_xml(active: bool, utc: str = "2026-11-30T02:46:48Z") -> str:
    value = "true" if active else "false"
    return (
        f'<tt:Message UtcTime="{utc}" PropertyOperation="Changed">'
        '<tt:Source><tt:SimpleItem Name="Source" Value="VideoSourceToken"/></tt:Source>'
        f'<tt:Data><tt:SimpleItem Name="IsMotion" Value="{value}"/></tt:Data></tt:Message>'
    )


def test_raw_soap_copies_are_delivered_once():
    start, end = _tapo_xml(True), _tapo_xml(False, "2026-11-30T02:46:49Z")
    listener, stop, on_motion = _run_notices(
        [[(_MOTION_TOPIC, start)], [(_MOTION_TOPIC, start)], [(_MOTION_TOPIC, end)],
         [(_MOTION_TOPIC, end)], _faulted_pull()],
        limit=3,
        raw=True,
    )
    assert [call.kwargs["active"] for call in on_motion.call_args_list] == [True, False]
    assert listener.duplicate_notifications == 2
    assert stop.waits == [0.5, 0.5, 2.0]


def test_a_quick_flip_within_one_second_is_three_events():
    # Whole-second camera clocks: true, false, true can share a UtcTime.
    on, off = _tapo_xml(True), _tapo_xml(False)
    listener, stop, on_motion = _run_notices(
        [[(_MOTION_TOPIC, on)], [(_MOTION_TOPIC, off)], [(_MOTION_TOPIC, on)], _faulted_pull()],
        limit=1,
        raw=True,
    )
    assert [call.kwargs["active"] for call in on_motion.call_args_list] == [True, False, True]
    assert listener.duplicate_notifications == 0


@pytest.mark.parametrize("raw", [False, True], ids=["parsed", "raw-soap"])
def test_repeat_filter_forgets_only_the_topic_with_an_unstamped_end(raw):
    start = _motion_notice(True)
    end = _motion_notice(False, utc=None)
    other = _motion_notice(True)
    other.Topic = "tns1:VideoSource/MotionAlarm"

    def batch(*notices):
        if raw:
            return [(notice.Topic, notice.Message) for notice in notices]
        return _pulled(*notices)

    listener, _, on_motion = _run_notices(
        [batch(start, start, other), batch(end), batch(start, start, other), _faulted_pull()],
        limit=1, raw=raw,
    )
    calls = [call for call in on_motion.call_args_list if call.args[0] == _MOTION_TOPIC]
    assert [call.kwargs["active"] for call in calls] == [True, False, True]
    assert calls[0].args[2] == calls[2].args[2] is not None
    assert calls[1].args[2] is None
    assert listener.notifications_received == 4
    assert listener.duplicate_notifications == 3


@pytest.mark.parametrize("stamp", [None, "2026-11-30T02:46:49Z"])
def test_repeat_filter_retired_dispatch_cannot_change_replacement_history(stamp):
    on_motion = Mock()
    listener = OnvifEventListener(_camera(), on_motion)
    retired = listener._generation
    normalize = listener.normalize_event
    start = _motion_notice(True)

    def dispatch_start():
        return listener._dispatch_notifications([(start, None)], listener._generation, listener._stop)

    def replace_during_normalization(*args):
        assert not listener._lifecycle_lock.locked()
        event = normalize(*args)
        if event.generation == retired:
            # Let the new generation deliver its initial state before the
            # old dispatch resumes. Test the generation fence independently.
            with listener._lifecycle_lock:
                listener._generation += 1
                listener._stop = threading.Event()
                listener._last_delivered = {}
            assert dispatch_start() == 1
        return event

    with patch.object(listener, "normalize_event", side_effect=replace_during_normalization):
        stale = listener._dispatch_notifications(
            [(_motion_notice(False, utc=stamp), None)], retired, listener._stop,
        )
    assert dispatch_start() == 0
    assert stale == 0
    assert listener.notifications_received == listener.duplicate_notifications == 1
    on_motion.assert_called_once()


def test_repeat_filter_stop_during_normalization_leaves_history_untouched():
    listener = OnvifEventListener(_camera(), Mock())
    generation, stop = listener._generation, listener._stop
    listener._dispatch_notifications([(_motion_notice(True), None)], generation, stop)
    history = listener._last_delivered.copy()
    normalize = listener.normalize_event

    def stop_after_normalization(*args):
        event = normalize(*args)
        stop.set()
        return event

    with patch.object(listener, "normalize_event", side_effect=stop_after_normalization):
        delivered = listener._dispatch_notifications(
            [(_motion_notice(False, utc=None), None)], generation, stop,
        )
    assert listener._last_delivered == history
    assert delivered == 0
    listener.on_motion.assert_called_once()


def test_a_new_subscription_delivers_the_current_state_again():
    on = _tapo_xml(True)
    listener, stop, on_motion = _run_notices(
        [[(_MOTION_TOPIC, on)], _faulted_pull(), [(_MOTION_TOPIC, on)], _faulted_pull()],
        limit=2,
        raw=True,
    )
    assert on_motion.call_count == 2
    assert listener.duplicate_notifications == 0


def test_retired_doorbell_classification_cannot_hide_replacement_press():
    from survng.app import onvif_events

    camera = _camera()
    camera.doorbell.enabled = True
    on_doorbell = Mock(return_value=True)
    listener = OnvifEventListener(camera, Mock(), on_doorbell=on_doorbell)
    topic = "tns1:RuleEngine/MyRuleDetector/Visitor"
    classify = onvif_events.reported_notice_state

    def dispatch(value):
        xml = f'<tt:Message><tt:Data><tt:SimpleItem Name="State" Value="{value}"/></tt:Data></tt:Message>'
        raw = listener._raw_pullmessages_notifications(_soap([(topic, xml)]))
        listener._dispatch_notifications(listener._notification_inputs([], raw), listener._generation, listener._stop)

    def replace_during_classification(message, items):
        assert not listener._lifecycle_lock.locked()
        state = classify(message, items)
        if state is True:
            # The old worker resumes after its successor receives a release.
            with listener._lifecycle_lock:
                listener._generation += 1
                listener._stop = threading.Event()
                listener._doorbell_states.clear()
                listener._last_delivered = {}
            dispatch("false")
        return state

    with patch.object(onvif_events, "reported_notice_state", side_effect=replace_during_classification):
        dispatch("true")
    on_doorbell.assert_not_called()
    dispatch("true")
    on_doorbell.assert_called_once()
    dispatch("true")
    on_doorbell.assert_called_once()
    assert listener.doorbell_presses == 1


def test_a_doorbell_press_after_a_resubscribe_is_not_lost():
    # A doorbell without PropertyOperation needs the re-reported release after a
    # resubscribe to count the next press.
    on_doorbell = Mock(return_value=True)
    listener = OnvifEventListener(
        CameraConfig.model_validate({
            "id": "front-door", "name": "Front door",
            "stream_url": "rtsp://example.invalid/main",
            "onvif": {"enabled": True, "host": "example.invalid", "username": "admin"},
            "doorbell": {"enabled": True},
        }),
        Mock(),
        on_doorbell=on_doorbell,
    )
    topic = "tns1:RuleEngine/MyRuleDetector/Visitor"

    def visitor(state: str, utc: str) -> str:
        return (
            f'<tt:Message UtcTime="{utc}"><tt:Source><tt:SimpleItem Name="Source" '
            f'Value="000"/></tt:Source><tt:Data><tt:SimpleItem Name="State" '
            f'Value="{state}"/></tt:Data></tt:Message>'
        )

    released = visitor("false", "2026-11-30T10:00:00Z")
    pressed = visitor("true", "2026-11-30T10:00:05Z")
    _run_notices(
        [[(topic, released)], _faulted_pull(), [(topic, released)], [(topic, pressed)],
         _faulted_pull()],
        limit=2,
        raw=True,
        listener=listener,
    )
    assert listener.doorbell_presses == 1
    assert on_doorbell.call_count == 1
    assert listener.doorbell_state_resets == 2
    assert listener.doorbell_parsed == listener.doorbell_notifications == 3
    assert listener.doorbell_inactive == 2
    assert listener.doorbell_duplicates == 0


def test_retired_push_during_normalization_is_not_counted_as_a_button_notice():
    camera = _camera()
    camera.doorbell.enabled = True
    camera.onvif.transport = "push"
    listener = OnvifEventListener(camera, Mock(), on_doorbell=Mock(), register=False)
    topic = "tns1:RuleEngine/MyRuleDetector/Visitor"
    xml = _tapo_xml(True).replace("IsMotion", "State")
    raw = listener._raw_pullmessages_notifications(_soap([(topic, xml)]))
    inputs = listener._notification_inputs([], raw)
    normalize = listener.normalize_event

    def retire(*args):
        event = normalize(*args)
        with listener._lifecycle_lock:
            listener._generation += 1
        return event

    with patch.object(listener, "normalize_event", side_effect=retire):
        assert listener._dispatch_notifications(inputs, listener._generation, listener._stop) == 0
    assert listener.doorbell_parsed == listener.doorbell_notifications == 0
    assert listener.doorbell_duplicates == listener.doorbell_handoff_attempts == 0
    listener.on_doorbell.assert_not_called()


def test_button_counters_track_configured_notices_through_push_handoff():
    camera = _camera()
    camera.onvif.transport = "push"
    camera.doorbell.enabled = True
    camera.doorbell.topics.append(_MOTION_TOPIC)
    callback = Mock(return_value=False)
    listener = OnvifEventListener(camera, Mock(), on_doorbell=callback, register=False)
    topic = "tns1:RuleEngine/MyRuleDetector/Visitor"
    high = _tapo_xml(True).replace("IsMotion", "State")
    low = high.replace('Value="true"', 'Value="false"')
    notices = listener._raw_pullmessages_notifications(_soap([
        ("tns1:Other", high),
        (topic, high.replace('Value="true"', 'Value="unknown"')),
        (topic, high.replace("Changed", "Initialized")),
        (topic, high),  # Already high, but a different notice.
        (topic, low),
        (topic, high),
        (topic, high),  # Exact duplicate.
        (_MOTION_TOPIC, _tapo_xml(True)),
    ]))
    inputs = listener._notification_inputs([], notices)
    listener.handoff.release(park=True)
    listener._dispatch_notifications(inputs, listener._generation + 1, listener._stop)
    assert listener.doorbell_parsed == 0
    listener._dispatch_notifications(inputs, listener._generation, listener._stop)
    assert listener.doorbell_parsed == 7
    assert listener.doorbell_duplicates == listener.duplicate_notifications == 1
    assert listener.doorbell_motion_priority == listener.motion_events_received == 1
    assert listener.doorbell_notifications == 5
    assert listener.doorbell_unknown_state == listener.doorbell_inactive == 1
    assert listener.doorbell_presses == listener.doorbell_handoff_attempts == 1
    callback.assert_not_called()
    listener.handoff.resume(listener)
    callback.assert_called_once()
    assert listener.doorbell_handoff_attempts == 1
    assert listener.idle_copy().doorbell_parsed == 0


@pytest.mark.parametrize("enabled", [False, True])
def test_button_counters_without_callback_or_enabled_topic(enabled):
    camera = _camera()
    camera.doorbell.enabled = enabled
    listener = OnvifEventListener(camera, Mock(), register=False)
    high = _tapo_xml(True).replace("IsMotion", "State")
    notice = ("tns1:RuleEngine/MyRuleDetector/Visitor", high)
    notices = listener._raw_pullmessages_notifications(_soap([notice, notice]))
    inputs = listener._notification_inputs([], notices)
    listener._dispatch_notifications(inputs, listener._generation, listener._stop)
    assert listener.duplicate_notifications == 1
    assert listener.doorbell_parsed == (2 if enabled else 0)
    assert listener.doorbell_duplicates == listener.doorbell_presses == int(enabled)
    assert listener.doorbell_handoff_attempts == 0


def test_a_timestamp_in_the_data_alone_does_not_enable_dedupe():
    # Without the camera's UtcTime, identical payloads can be separate events.
    message = (
        '<tt:Message><tt:Data><tt:SimpleItem Name="IsMotion" Value="true"/>'
        '<tt:SimpleItem Name="Since" Value="2026-01-01T00:00:00Z"/></tt:Data></tt:Message>'
    )
    listener, stop, on_motion = _run_notices(
        [[(_MOTION_TOPIC, message)], [(_MOTION_TOPIC, message)], _faulted_pull()],
        limit=1,
        raw=True,
    )
    assert on_motion.call_count == 2


def test_copies_are_matched_per_topic_when_topics_interleave():
    other = "tns1:VideoSource/MotionAlarm"
    a, b = _tapo_xml(True), _tapo_xml(True).replace("VideoSourceToken", "Other")
    listener, stop, on_motion = _run_notices(
        [[(_MOTION_TOPIC, a), (other, b)], [(_MOTION_TOPIC, a)], [(other, b)], _faulted_pull()],
        limit=3,
        raw=True,
    )
    assert listener.duplicate_notifications == 2
    assert listener.notifications_received == 2


def test_a_raw_copy_after_the_repeat_window_is_delivered_again():
    on = _tapo_xml(True)
    listener, stop, on_motion = _run_notices(
        [[(_MOTION_TOPIC, on)], [(_MOTION_TOPIC, on)], _faulted_pull()],
        limit=1,
        pull_seconds=31.0,
        raw=True,
    )
    assert on_motion.call_count == 2
    assert listener.duplicate_notifications == 0
