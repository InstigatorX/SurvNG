"""Loopback-only ONVIF Push consumer checks."""
from __future__ import annotations

import socket
import threading
import time
from http.client import HTTPConnection
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from survng.app import onvif_push_consumer as push
from survng.app.onvif_push_consumer import PushConsumer

_HOST = "127.0.0.1"
_PEER = (socket.AF_INET, (_HOST, 2020))
_TOPIC = "tns1:RuleEngine/CellMotionDetector/Motion"


def _notify(*values: str) -> bytes:
    messages = "".join(
        f'<n:NotificationMessage><n:Topic>{_TOPIC}</n:Topic>'
        '<n:Message><tt:Message UtcTime="2026-12-28T00:29:32Z" PropertyOperation="Changed">'
        f'<tt:Data><tt:SimpleItem Name="IsMotion" Value="{value}"/></tt:Data>'
        '</tt:Message></n:Message></n:NotificationMessage>'
        for value in values
    )
    return (
        '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
        'xmlns:n="http://docs.oasis-open.org/wsn/b-2" '
        'xmlns:tt="http://www.onvif.org/ver10/schema">'
        f'<s:Body><n:Notify>{messages}</n:Notify></s:Body></s:Envelope>'
    ).encode()


def _post(consumer, payload, *, target=None, chunked=False):
    url = urlsplit(consumer.url)
    client = HTTPConnection(url.hostname, url.port, timeout=2)
    try:
        data = [payload[:100], payload[100:]] if chunked else payload
        client.request("POST", target or url.path, data, {"Content-Type": "application/soap+xml"}, encode_chunked=chunked)
        response = client.getresponse()
        response.read()
        return response.status
    finally:
        client.close()


@pytest.mark.parametrize("chunked", [False, True])
def test_push_preserves_motion_order_and_camera_times(chunked):
    with PushConsumer(_PEER) as consumer:
        assert urlsplit(consumer.url).hostname == _HOST
        assert consumer.camera_ip == _HOST
        assert _post(consumer, _notify("true", "false"), chunked=chunked) == 202
        first, second = consumer.receive(timeout=1)
        assert first.topic == second.topic == _TOPIC
        assert first.normalized_topic == "ruleengine/cellmotiondetector/motion"
        assert first.simple_items == (("ismotion", "true"),)
        assert second.simple_items == (("ismotion", "false"),)
        assert 'UtcTime="2026-12-28T00:29:32Z"' in first.message_xml
        assert consumer.receive(timeout=0) == []


def test_callback_rejects_other_camera_and_retired_path_without_logging(capfd):
    with PushConsumer(_PEER) as old:
        previous = urlsplit(old.url)
        assert not old.verify_request(None, ("127.0.0.2", 443))
    with PushConsumer(_PEER) as current:
        assert urlsplit(current.url).path != previous.path
        assert _post(current, _notify("true"), target=previous.path) == 404
        assert _post(current, b"invalid") == 400
        assert current.receive(timeout=0) == []
        out, err = capfd.readouterr()
        assert previous.path not in out + err
        assert urlsplit(current.url).path not in out + err


def test_expired_lease_rejects_new_posts_and_seals_accepted_batch():
    with PushConsumer(_PEER) as consumer:
        assert _post(consumer, _notify("true")) == 202
        consumer.set_deadline(time.monotonic())
        assert _post(consumer, _notify("false")) == 503
        (batch,) = consumer.seal()
        assert batch[0].simple_items == (("ismotion", "true"),)
        assert _post(consumer, _notify("false")) == 503
        assert consumer.receive(0) == []


@pytest.mark.parametrize("bad", [
    _notify(),
    _notify("true").replace(b"<s:Body>", b"<s:Body/><s:Body>"),
    _notify("true").replace(b"<s:Body>", b"<s:Header/><s:Header/><s:Body>"),
    _notify("true").replace(f"<n:Topic>{_TOPIC}</n:Topic>".encode(), b""),
    _notify("true").replace(_TOPIC.encode(), b" "),
    _notify("true").replace(b"<n:Topic>", b"<n:Topic>fake</n:Topic><n:Topic>"),
    _notify("true").replace(b"<n:Topic>", b"<tt:Topic>fake</tt:Topic><n:Topic>"),
    _notify("true").replace(b"<n:Message>", b"<n:Message/><n:Message>"),
    _notify("true").replace(b"<n:Message>", b"<tt:Message/><n:Message>"),
    _notify("true").replace(b"tt:Message", b"n:Message"),
    _notify("true").replace(b"tt:SimpleItem", b"n:SimpleItem"),
    _notify("true").replace(b"wsn/b-2", b"wsn/wrong"),
    _notify("true").replace(b"Notify", b"PullMessagesResponse"),
    _notify("true").replace(b"n:Message", b"n:Missing"),
    _notify("true").replace(b"</n:Notify>", b"</n:Notify><n:Notify/>"),
    _notify("true").replace(b"<n:Message>", b"<n:Message><extra/>"),
    b'<!DOCTYPE foo [<!ENTITY t "false">]>' + _notify("&t;"),
    _notify("true").replace(b"<tt:Data>", b"<tt:Data>" + b"<a>" * 70).replace(b"</tt:Data>", b"</a>" * 70 + b"</tt:Data>"),
    _notify(*(["false"] * (push._MAX_MESSAGES + 1))),
    _notify("false").replace(b"false", b"a" * push._MAX_BYTES),
])
def test_rejects_invalid_or_unbounded_notify_and_keeps_listening(bad):
    with PushConsumer(_PEER) as consumer:
        assert _post(consumer, bad) == 400
        assert consumer.receive(timeout=0) == []
        assert _post(consumer, _notify("true")) == 202
        assert consumer.receive(timeout=0)[0].topic == _TOPIC


def test_backpressure_does_not_evict_accepted_events(monkeypatch):
    monkeypatch.setattr(push, "_MAX_BATCHES", 1)
    with PushConsumer(_PEER) as consumer:
        assert _post(consumer, _notify("true")) == 202
        assert _post(consumer, _notify("false")) == 503
        assert consumer.receive(0)[0].simple_items == (("ismotion", "true"),)
        assert consumer.receive(0) == []


@pytest.mark.parametrize("framing", [
    b"Content-Length: 1\r\nContent-Length: 2\r\n\r\n!",
    b"Content-Length: 3\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
    b"Transfer-Encoding: chunked\r\n\r\n10000000\r\n",
])
def test_invalid_http_framing_is_rejected_before_reading_a_body(framing):
    with PushConsumer(_PEER) as consumer:
        with socket.create_connection(consumer.server_address, timeout=1) as client:
            client.sendall(f"POST {consumer.path} HTTP/1.1\r\n".encode() + framing)
            assert client.recv(128).startswith(b"HTTP/1.0 400 ")
        assert consumer.receive(0) == []


@pytest.mark.parametrize("ending", [b"0\r\n", b"0\r\nxx", b"0\r\nContent-Length: 1\r\n\r\n"])
def test_malformed_last_chunk_does_not_acknowledge_valid_xml(ending):
    with PushConsumer(_PEER) as consumer:
        data = _notify("true")
        with socket.create_connection(consumer.server_address, timeout=1) as client:
            client.sendall(
                f"POST {consumer.path} HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n{len(data):x}\r\n".encode()
                + data + b"\r\n" + ending
            )
            client.shutdown(socket.SHUT_WR)
            assert client.recv(128).startswith(b"HTTP/1.0 400 ")
        assert consumer.receive(0) == []


def test_request_close_before_enter_releases_port_and_prevents_late_start():
    consumer = PushConsumer(_PEER)
    consumer.request_close()
    assert consumer.fileno() == -1
    with pytest.raises(OSError, match="single-use"):
        consumer.__enter__()
    consumer.close()


def test_request_close_discards_queue_without_joining_owner(monkeypatch):
    with PushConsumer(_PEER) as consumer:
        assert _post(consumer, _notify("true")) == 202
        with monkeypatch.context() as patch:
            patch.setattr(consumer._thread, "join", lambda *a, **kw: pytest.fail("stop joined"))
            consumer.request_close()
            with pytest.raises(OSError, match="consumer stopped"):
                consumer.receive(0)
    assert consumer.fileno() == -1


def test_request_budget_includes_header_and_body_time(monkeypatch):
    # Advance a local clock after reading headers. Even a client keeping its
    # socket alive with partial data must yield to the next valid notification.
    clock = SimpleNamespace(monotonic=lambda: 0.0)
    monkeypatch.setattr(push, "time", clock)
    deadline = threading.Event()
    original = push._Handler._payload

    def read(handler):
        clock.monotonic = lambda: push._REQUEST_SECONDS + 1
        deadline.set()
        return original(handler)

    with PushConsumer(_PEER) as consumer:
        with monkeypatch.context() as patch:
            patch.setattr(push._Handler, "_payload", read)
            with socket.create_connection(consumer.server_address, timeout=1) as client:
                client.sendall(f"POST {consumer.path} HTTP/1.0\r\nContent-Length: 100\r\n\r\n".encode())
                assert deadline.wait(1)
                assert client.recv(1) == b""
        assert consumer.receive(0) == []
        assert _post(consumer, _notify("true")) == 202


def test_close_interrupts_both_pending_receive_and_partial_body(monkeypatch):
    reading = threading.Event()
    original = push._Handler._payload

    def read(handler):
        reading.set()
        return original(handler)

    monkeypatch.setattr(push._Handler, "_payload", read)
    stopped = threading.Event()
    with PushConsumer(_PEER) as consumer:
        def wait():
            try:
                consumer.receive(30)
            except OSError:
                stopped.set()

        receiver = threading.Thread(target=wait, daemon=True)
        receiver.start()
        with socket.create_connection(consumer.server_address, timeout=1) as client:
            client.sendall(f"POST {consumer.path} HTTP/1.0\r\nContent-Length: 100\r\n\r\n<".encode())
            assert reading.wait(2)
            consumer.close()
            assert stopped.wait(1)
            receiver.join(1)
            assert not consumer._thread.is_alive()
    assert consumer.fileno() == -1


def test_listener_failure_wakes_owner(monkeypatch):
    def fail(consumer):
        raise OSError("bind lost")

    monkeypatch.setattr(PushConsumer, "handle_request", fail)
    with PushConsumer(_PEER) as consumer, pytest.raises(OSError, match="consumer stopped"):
        consumer.receive(1)


@pytest.mark.parametrize("host", ["0.0.0.0", "8.8.8.8", "224.0.0.1", "::"])
def test_refuses_unspecified_multicast_and_public_hosts(host):
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    address = (host, 2020, 0, 0) if family == socket.AF_INET6 else (host, 2020)
    with pytest.raises(OSError, match="LAN peer"):
        PushConsumer((family, address))
