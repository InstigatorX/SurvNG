"""Loopback-only ONVIF Push consumer checks."""
from __future__ import annotations

import select
import socket
import threading
import time
from contextlib import ExitStack
from datetime import datetime, timezone
from http.client import HTTPConnection
from urllib.parse import urlsplit
from unittest.mock import Mock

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


@pytest.mark.parametrize("seal", [False, True])
def test_receipt_precedes_dispatch_and_keeps_individual_camera_times(seal):
    payload = _notify("true", "false", "true").replace(
        b' UtcTime="2026-12-28T00:29:32Z"', b"", 1,
    ).replace(b"2026-12-28T00:29:32Z", b"2001-01-01T00:00:00Z", 1)
    with PushConsumer(_PEER) as consumer:
        before, started = datetime.now(timezone.utc), time.monotonic()
        assert _post(consumer, payload) == 202
        after, accepted = datetime.now(timezone.utc), time.monotonic()
        batch = consumer.seal()[0] if seal else consumer.receive(timeout=0)
    decoder = push.NotificationDecoder()
    events = [decoder.normalize_event("gate", "push", 1, None, raw) for raw in batch]
    assert [event.camera_timestamp for event in events] == [
        None, datetime(2001, 1, 1, tzinfo=timezone.utc), datetime(2026, 12, 28, 0, 29, 32, tzinfo=timezone.utc),
    ]
    assert before <= events[0].received_at <= after
    assert started <= events[0].received_monotonic <= accepted
    assert len({(event.received_at, event.received_monotonic) for event in events}) == 1


def test_callback_rejects_other_camera_and_retired_path_without_logging(capfd):
    with PushConsumer(_PEER) as old:
        previous = urlsplit(old.url)
        assert not old.matches(("127.0.0.2", 443))
    with PushConsumer(_PEER) as current:
        assert urlsplit(current.url).path != previous.path
        assert _post(current, _notify("true"), target=previous.path) == 404
        assert _post(current, b"invalid") == 400
        assert current.receive(timeout=0) == []
        out, err = capfd.readouterr()
        assert previous.path not in out + err
        assert urlsplit(current.url).path not in out + err


def test_bad_request_reasons_are_fixed_and_exclusive(capfd):
    from survng.app.onvif_scheduler import shared_snapshot

    with PushConsumer(_PEER) as consumer:
        post = f"POST {consumer.path} HTTP/1.1\r\n".encode()
        cases = (
            (b"", "empty_line_eof"),
            (b"POST /partial", "partial_line_eof"),
            (b"\r\n", "request_line"),
            (b"GET / HTTP/1.1\r\n", "request_line"),
            (b"POST /\xff HTTP/1.1\r\n", "request_line"),
            (post, "headers"),
            (post + b"invalid\r\n\r\n", "headers"),
            (post + b"Content-Length: 1\r\nContent-Length: 1\r\n\r\n", "headers"),
            (post + b"Content-Length: 2\r\n\r\nx", "payload"),
            (post + b"Transfer-Encoding: chunked\r\n\r\nwrong\r\n", "payload"),
            (post + b"Content-Length: 1\r\n\r\n<", "notify"),
            (post + b"Content-Length: 4\r\n\r\n<x/>", "notify"),
        )
        keys = {"rejected_400_" + reason for _, reason in cases}
        before = shared_snapshot()
        for data, reason in cases:
            with socket.create_connection(consumer.server_address, timeout=2) as client:
                client.sendall(data)
                client.shutdown(socket.SHUT_WR)
                assert client.recv(128).startswith(b"HTTP/1.0 400 ")
            after = shared_snapshot()
            assert after["rejected_requests"] == before["rejected_requests"] + 1
            assert {k for k in after if k.startswith("rejected_400_")} == keys
            for key in keys:
                assert after[key] - before[key] == int(key == "rejected_400_" + reason)
            before = after
        assert consumer.receive(0) == []
        assert _post(consumer, _notify("true"), target="/unknown") == 404
        assert _post(consumer, _notify("true")) == 202
        consumer.set_deadline(time.monotonic())
        assert _post(consumer, _notify("true")) == 503
        after = shared_snapshot()
        assert after["rejected_requests"] == before["rejected_requests"] + 2
        assert after["rejected_route_lookup"] == before["rejected_route_lookup"] + 1
        assert after["rejected_lease_closed"] == before["rejected_lease_closed"] + 1
        assert all(after[key] == before[key] for key in keys)
        out, err = capfd.readouterr()
        assert consumer.path not in out + err + str(after)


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
    assert consumer._receiver is None
    with pytest.raises(OSError, match="single-use"):
        consumer.__enter__()
    consumer.close()


def test_request_close_discards_queue_without_joining_owner(monkeypatch):
    with PushConsumer(_PEER) as consumer:
        assert _post(consumer, _notify("true")) == 202
        with monkeypatch.context() as patch:
            patch.setattr(consumer._receiver.thread, "join", lambda *a, **kw: pytest.fail("stop joined"))
            consumer.request_close()
            with pytest.raises(OSError, match="consumer stopped"):
                consumer.receive(0)
    assert consumer._receiver.sock.fileno() == -1


def test_request_budget_includes_header_and_body_time(monkeypatch):
    monkeypatch.setattr(push, "_REQUEST_SECONDS", 0.2)
    with PushConsumer(_PEER) as consumer:
        for suffix in ("", "\r\nContent-Length: 100\r\n\r\n<"):
            with socket.create_connection(consumer.server_address, timeout=1) as client:
                client.sendall(f"POST {consumer.path} HTTP/1.0{suffix}".encode())
                assert client.recv(1) == b""
        assert consumer.receive(0) == []
        assert _post(consumer, _notify("true")) == 202


def test_close_interrupts_both_pending_receive_and_partial_body(monkeypatch):
    reading = threading.Event()
    original = push._payload

    async def read(reader, length):
        reading.set()
        return await original(reader, length)

    monkeypatch.setattr(push, "_payload", read)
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
            assert not consumer._receiver.thread.is_alive()
    assert consumer._receiver.sock.fileno() == -1


def test_listener_failure_wakes_all_owners_and_preserves_accepted_data():
    before = push.receiver_snapshot()
    with PushConsumer(_PEER) as a, PushConsumer(_PEER) as b:
        assert a._receiver is b._receiver
        assert _post(a, _notify("true")) == 202
        wake = threading.Event()
        b.set_wakeup(wake.set)
        shared = a._receiver
        shared.loop.call_soon_threadsafe(shared.owner.cancel)
        assert wake.wait(1)
        after = push.receiver_snapshot()
        assert after["receiver_errors"] - before["receiver_errors"] == 1
        assert after["routes_removed"] - before["routes_removed"] == 2
        assert a.receive(0)[0].topic == _TOPIC
        for consumer in (a, b):
            with pytest.raises(OSError, match="consumer stopped"):
                consumer.receive(1)
        with PushConsumer(_PEER) as replacement:
            assert replacement._receiver is not shared
            assert _post(replacement, _notify("true")) == 202


def test_shared_binding_isolates_sources_queues_and_late_routes(monkeypatch):
    monkeypatch.setattr(push, "_MAX_BATCHES", 1)
    with PushConsumer(_PEER) as first, PushConsumer(_PEER) as other:
        assert first.server_address == other.server_address
        assert first.path != other.path and first._receiver.thread is other._receiver.thread
        assert _post(first, _notify("true")) == 202
        assert _post(first, _notify("false")) == 503
        assert _post(other, _notify("false")) == 202
        assert first.receive(0)[0].simple_items == (("ismotion", "true"),)
        assert other.receive(0)[0].simple_items == (("ismotion", "false"),)
        first.close()
        assert _post(other, _notify("true"), target=first.path) == 404
        assert _post(other, _notify("false")) == 202
        assert other._receiver.thread.is_alive()
    assert not other._receiver.thread.is_alive()


def test_consumer_wakeup_covers_early_data_late_arrivals_and_close():
    with PushConsumer(_PEER) as consumer:
        assert _post(consumer, _notify("true")) == 202
        wake = threading.Event()
        consumer.set_wakeup(wake.set)
        assert wake.is_set()
        assert consumer.receive(0)[0].topic == _TOPIC
        wake.clear()
        assert _post(consumer, _notify("false")) == 202
        assert wake.wait(1)
        wake.clear()
        consumer.request_close()
        assert wake.wait(1)
        wake.clear()
        consumer.set_wakeup(wake.set)
        assert wake.is_set()


def test_slow_post_serializes_only_its_own_route(monkeypatch):
    reading = threading.Event()
    original = push._payload

    async def read(reader, length):
        reading.set()
        return await original(reader, length)

    monkeypatch.setattr(push, "_payload", read)
    with PushConsumer(_PEER) as a, PushConsumer(_PEER) as b:
        with socket.create_connection(a.server_address, timeout=1) as client:
            data = _notify("true")
            client.sendall(f"POST {a.path} HTTP/1.0\r\nContent-Length: {len(data)}\r\n\r\n".encode())
            assert reading.wait(1)
            with socket.create_connection(a.server_address, timeout=1) as second:
                end = _notify("false")
                second.sendall(f"POST {a.path} HTTP/1.0\r\nContent-Length: {len(end)}\r\n\r\n".encode() + end)
                assert _post(b, _notify("true")) == 202
                assert b.receive(0)[0].topic == _TOPIC
                assert a.receive(0) == []
                client.sendall(data)
                assert b"202 Accepted" in client.recv(128)
                assert b"202 Accepted" in second.recv(128)
                assert a.receive(0)[0].simple_items == (("ismotion", "true"),)
                assert a.receive(0)[0].simple_items == (("ismotion", "false"),)


@pytest.mark.parametrize("partial", [b"", b"Content-Length: 100\r\n\r\n<"])
def test_same_ip_flood_cannot_consume_another_routes_slots(partial):
    with PushConsumer(_PEER) as busy, PushConsumer(_PEER) as peer, ExitStack() as sockets:
        clients = []
        for _ in range(8):
            client = sockets.enter_context(socket.create_connection(busy.server_address, timeout=1))
            client.sendall(f"POST {busy.path} HTTP/1.1\r\n".encode() + partial)
            clients.append(client)

        # Reject excess requests even if their headers or body never finish.
        for _ in range(4):
            ready, _, _ = select.select(clients, [], [], 1)
            assert ready
            client = ready[0]
            clients.remove(client)
            assert b"503 Service Unavailable" in client.recv(128)
        assert len(busy.inflight) == 4
        assert _post(peer, _notify("true")) == 202
        assert peer.receive(0)[0].topic == _TOPIC
        assert not busy.receive(0)


def test_retiring_one_route_cancels_its_stalled_body_only(monkeypatch):
    reading = threading.Event()
    original = push._payload

    async def read(reader, length):
        reading.set()
        return await original(reader, length)

    monkeypatch.setattr(push, "_payload", read)
    with PushConsumer(_PEER) as a, PushConsumer(_PEER) as b:
        with socket.create_connection(a.server_address, timeout=1) as client:
            client.sendall(f"POST {a.path} HTTP/1.0\r\nContent-Length: 100\r\n\r\n<".encode())
            assert reading.wait(1)
            a.request_close()
            assert client.recv(1) == b""
            assert _post(b, _notify("false")) == 202


def test_failed_scheduler_wakeup_does_not_strand_peer_on_receiver_failure(caplog):
    def stopped():
        raise RuntimeError("private details")

    with PushConsumer(_PEER) as first, PushConsumer(_PEER) as other:
        first.set_wakeup(stopped)
        assert _post(first, _notify("true")) == 202
        assert first.receive(0)[0].topic == _TOPIC
        ready = threading.Event()
        other.set_wakeup(ready.set)
        shared = first._receiver
        shared.loop.call_soon_threadsafe(shared.owner.cancel)
        assert ready.wait(1)
        assert "private details" not in caplog.text


def test_configured_port_rebinds_after_last_close(monkeypatch):
    with PushConsumer(_PEER) as first:
        port = first.server_address[1]
        assert _post(first, _notify("true")) == 202
    monkeypatch.setenv("SURVNG_ONVIF_PUSH_PORT", str(port))
    with PushConsumer(_PEER) as second:
        assert second.server_address[1] == port
        assert _post(second, _notify("true")) == 202
    monkeypatch.setenv("SURVNG_ONVIF_PUSH_PORT", "65536")
    with pytest.raises(ValueError, match="port"):
        PushConsumer(_PEER)


@pytest.mark.parametrize("host", ["0.0.0.0", "8.8.8.8", "224.0.0.1", "::"])
def test_refuses_unspecified_multicast_and_public_hosts(host):
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    address = (host, 2020, 0, 0) if family == socket.AF_INET6 else (host, 2020)
    with pytest.raises(OSError, match="LAN peer"):
        PushConsumer((family, address))


def test_shared_snapshot_preserves_counters_across_receiver_replacement(monkeypatch):
    from survng.app.onvif_scheduler import shared_snapshot

    monkeypatch.setattr(push, "_MAX_BATCHES", 1)
    baseline = shared_snapshot()
    assert not baseline["receiver_running"] and not baseline["scheduler_running"]
    assert baseline["routes"] == 0 and not push._receivers
    with PushConsumer(_PEER) as a, PushConsumer(_PEER) as b:
        assert _post(a, _notify("true", "false")) == 202
        assert _post(a, _notify("true", "false", "true")) == 503
        assert _post(b, b"invalid") == 400
        active = shared_snapshot()
        assert active["receiver_running"] and active["receivers"] == 1
        assert active["routes"] == active["queue_capacity_batches"] == 2
        assert active["queued_batches"] == 1
        assert active["rejected_requests"] - baseline["rejected_requests"] == 2
        assert active["rejected_notifications"] - baseline["rejected_notifications"] == 3
        assert active["dropped_notifications"] == baseline["dropped_notifications"]
        assert all(v is None or type(v) in (bool, int, float) for v in active.values())
    with PushConsumer(_PEER):
        after = shared_snapshot()
        assert after["routes"] == 1 and after["queued_batches"] == 0
        assert after["routes_registered"] - baseline["routes_registered"] == 3
        assert after["routes_removed"] - baseline["routes_removed"] == 2
        assert after["rejected_requests"] == active["rejected_requests"]
        assert after["dropped_notifications"] - baseline["dropped_notifications"] == 2


def test_shared_snapshot_does_not_wait_for_busy_workers():
    import asyncio

    from survng.app.onvif_dispatch import OrderedDelivery
    from survng.app.onvif_scheduler import PushJob, shared_snapshot

    dispatching = threading.Event()
    renewing = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def deliver(*args):
        dispatching.set()
        release.wait(3)
        raise ValueError("private details")

    def renew():
        renewing.set()
        release.wait(3)

    async def exercise(scheduler, stopped):
        delivery = OrderedDelivery(consumer, scheduler.dispatch, deliver, 1, threading.Event(), stopped)
        delivery.start()
        await scheduler.renew.run(renew)
        with pytest.raises(ValueError, match="private details"):
            await delivery.finish()
        await asyncio.sleep(0)  # Let the cancelled stop watcher retire before the last job exits.
        finished.set()

    baseline = shared_snapshot()
    with PushConsumer(_PEER) as consumer:
        assert _post(consumer, _notify("true")) == 202
        job = PushJob(exercise)
        job.start()
        try:
            assert dispatching.wait(1) and renewing.wait(1)
            active = shared_snapshot()
            assert active["scheduler_running"] and active["scheduler_owners"] == 1
            assert active["dispatch_busy"] == active["renew_busy"] == 1
            assert active["dispatch_capacity"] == active["renew_capacity"] == 2
            assert active["dispatch_wait_max_ms"] >= 0 and active["renew_wait_max_ms"] >= 0
            assert active["ready_cameras"] == active["queued_batches"] == 0
        finally:
            release.set()
            job.join(2)
        assert finished.is_set()
        retired = shared_snapshot()
        assert not retired["scheduler_running"]
        assert retired["dispatch_wait_max_ms"] is retired["renew_wait_max_ms"] is None
        assert retired["dispatch_errors"] - baseline["dispatch_errors"] == 1
        assert "private details" not in str(retired)


def test_single_source_initialization_burst_is_bounded_and_ordered():
    with PushConsumer(_PEER) as lease, ExitStack() as stack:
        clients = []
        with_body = _notify("true")
        # Hold the first body back so the other complete requests overlap.
        for i in range(12):
            client = stack.enter_context(socket.create_connection(lease.server_address, timeout=2))
            body = _notify("false" if i else "true")
            header = f"POST {lease.path} HTTP/1.0\r\nContent-Length: {len(body)}\r\n\r\n".encode()
            client.sendall(header + (body if i else b""))
            clients.append(client)
            if i == 0:
                deadline = time.monotonic() + 1
                while not lease.serial.locked() and time.monotonic() < deadline:
                    time.sleep(0.001)
                assert lease.serial.locked()
        deadline = time.monotonic() + 1
        while len(lease.inflight) < 12 and time.monotonic() < deadline:
            time.sleep(0.001)
        assert len(lease.inflight) == 12
        before = push.receiver_snapshot()
        with socket.create_connection(lease.server_address, timeout=1) as overflow:
            assert overflow.recv(1) == b""
        after = push.receiver_snapshot()
        assert after["rejected_connections"] == before["rejected_connections"] + 1
        assert after["rejected_source_limit"] == before["rejected_source_limit"] + 1
        clients[0].sendall(with_body)
        assert all(b"202 Accepted" in client.recv(128) for client in clients)
        assert [lease.receive(0)[0].simple_items[0][1] for _ in clients] == ["true"] + ["false"] * 11
        assert lease.receive(0) == []


def test_connection_reasons_distinguish_global_capacity_and_unknown_source(monkeypatch):
    with PushConsumer(_PEER) as lease:
        receiver = lease._receiver
        writer = Mock()
        before = push.receiver_snapshot()
        writer.get_extra_info.return_value = ("192.0.2.1", 8080)
        receiver._accept(None, writer)
        monkeypatch.setattr(push, "_MAX_CLIENTS", 0)
        writer.get_extra_info.return_value = _PEER[1]
        receiver._accept(None, writer)
        assert writer.close.call_count == 2
        after = push.receiver_snapshot()
        assert after["rejected_connections"] - before["rejected_connections"] == 2
        for key in ("rejected_no_route", "rejected_global_limit"):
            assert after[key] - before[key] == 1


def test_pre_routing_reserves_shared_source_slack_at_64_routes():
    # Eight outstanding requests have not identified their route yet.
    # Four sibling requests must still reach the per-route check.
    receiver = Mock()
    receiver.routes = range(64)
    receiver.clients = range(8)
    receiver.sources = {_HOST: 2}
    writer = Mock()
    writer.get_extra_info.return_value = _PEER[1]
    for pending in range(8, 12):
        receiver.counts = {_HOST: pending}
        push._Receiver._accept(receiver, None, writer)
    assert receiver._start_request.call_count == 4
    writer.close.assert_not_called()


@pytest.mark.parametrize("leading", [16, 32])
def test_shared_source_overflow_classifies_siblings_before_rejecting(leading):
    with PushConsumer(_PEER) as busy, PushConsumer(_PEER) as peer, ExitStack() as sockets:
        receiver = busy._receiver
        stop = time.monotonic() + 2
        while not receiver.serving and time.monotonic() < stop:
            time.sleep(0.001)
        assert receiver.serving
        paused, resume = threading.Event(), threading.Event()

        def pause():
            paused.set()
            resume.wait(2)

        # Queue a full burst in the TCP backlog before accepting any sockets.
        receiver.loop.call_soon_threadsafe(pause)
        assert paused.wait(2)
        clients = []
        try:
            for i in range(leading + 4):
                client = sockets.enter_context(socket.create_connection(busy.server_address, timeout=2))
                route = busy if i < leading else peer
                body = _notify("true")
                header = f"POST {route.path} HTTP/1.1\r\nContent-Length: {len(body)}\r\n\r\n".encode()
                client.sendall(header if route is busy else header + body)
                clients.append(client)
        finally:
            resume.set()
        assert all(b"202 Accepted" in client.recv(128) for client in clients[leading:])
        assert all(peer.receive(0) for _ in range(4))
        assert all(b"503 Service Unavailable" in client.recv(128) for client in clients[4:leading])
        assert len(busy.inflight) == 4


def test_shared_source_overflow_slots_are_bounded_and_recovered(monkeypatch):
    monkeypatch.setattr(push, "_CLASSIFY_SLOTS", 1)
    monkeypatch.setattr(push, "_CLASSIFY_SECONDS", 0.5)
    with PushConsumer(_PEER) as a, PushConsumer(_PEER) as b, ExitStack() as sockets:
        # Fill the ordinary shared allowance with unidentified clients.
        for _ in range(16):
            sockets.enter_context(socket.create_connection(a.server_address, timeout=2))
        extra = sockets.enter_context(socket.create_connection(a.server_address, timeout=2))
        before = push.receiver_snapshot()
        with socket.create_connection(a.server_address, timeout=2) as rejected:
            assert rejected.recv(1) == b""
        assert push.receiver_snapshot()["rejected_source_limit"] == before["rejected_source_limit"] + 1
        assert extra.recv(1) == b""  # The incomplete line expires before the 3-second request timeout.
        deadline = time.monotonic() + 1
        while a._receiver.classifying and time.monotonic() < deadline:
            time.sleep(0.001)
        assert not a._receiver.classifying
        assert _post(b, _notify("true")) == 202


def test_atomic_notice_budget_includes_parked_and_queued_work(tmp_path):
    from survng.app.onvif_handoff import PushContinuity
    from tests.test_onvif_push import LocalTransport, BASE, _handoff_worker, _wait_push, service

    first, second = _handoff_worker(tmp_path), _handoff_worker(tmp_path)
    source = first.onvif
    source._open_events = lambda *args: (Mock(), service(LocalTransport(BASE, "")))
    first.lifecycle.start()
    try:
        _wait_push(lambda: source.last_connected_at)
        route = source._push_consumer
        with PushContinuity([second.camera]) as transfer:
            transfer.park(first)
            first.lifecycle.stop()
            values = ["true", "false"] * 32
            assert _post(route, _notify(*values)) == 202
            assert _post(route, _notify(*values[:-1])) == 202
            _wait_push(lambda: len(source.handoff.queue) == 127)
            assert _post(route, _notify("false", "true")) == 503
            assert _post(route, _notify("false")) == 202
            assert _post(route, _notify("true")) == 503
            transfer.adopt(second)
            second.lifecycle.start()
        _wait_push(lambda: second.handle_motion_event.call_count == 128)
        assert _post(route, _notify("true")) == 202
        _wait_push(lambda: second.handle_motion_event.call_count == 129)
        state = source.lease_diagnostics()["push_flow"]
        assert state["accepted"] == state["delivered"] == 129
        assert state["high_water"] == 128
        assert state["rejected_handoff_full"] == 2
        assert state["discarded"] == state["pending"] == 0
        assert [c.kwargs["active"] for c in second.handle_motion_event.call_args_list] == [True, False] * 64 + [True]
        second.lifecycle.stop()
    finally:
        source.stop()


@pytest.mark.parametrize("timeout", [False, True])
def test_planned_retirement_fences_new_posts_and_drains_or_refuses(tmp_path, monkeypatch, timeout):
    from survng.app import onvif_handoff as handoff
    from tests.test_onvif_push import LocalTransport, BASE, _handoff_worker, _wait_push, service

    old, new = (_handoff_worker(tmp_path, f"retire-{timeout}") for _ in range(2))
    new.camera.onvif.port += 1
    source = old.onvif
    entered, release = threading.Event(), threading.Event()
    calls = []

    def slow(*args, active, **kwargs):
        calls.append(active)
        entered.set()
        release.wait(3)

    source.on_motion = slow
    source._open_events = lambda *args: (Mock(), service(LocalTransport(BASE, "")))
    old.lifecycle.start()
    try:
        _wait_push(lambda: source.last_connected_at)
        route = source._push_consumer
        assert _post(route, _notify("true")) == 202 and entered.wait(1)
        assert _post(route, _notify("false")) == 202
        if timeout:
            monkeypatch.setattr(handoff, "QUIESCE_SECONDS", 0.05)
            with pytest.raises(handoff.PushPreflightBusy), handoff.PushContinuity([new.camera]) as transfer:
                transfer.prepare([old])
            assert source.running and _post(route, _notify("true")) == 202
            release.set()
            _wait_push(lambda: len(calls) == 3)
        else:
            with handoff.PushContinuity([new.camera]) as transfer:
                thread = threading.Thread(target=transfer.prepare, args=([old],))
                thread.start()
                _wait_push(lambda: route.flow.snapshot()["retiring"])
                assert _post(route, _notify("true")) == 503
                release.set()
                thread.join(2)
                assert not thread.is_alive() and calls == [True, False]
                assert route.flow.snapshot()["drained"] == 2
                old.lifecycle.stop()
        assert not new.handle_motion_event.called
    finally:
        release.set()
        old.lifecycle.stop()


def test_stop_mid_batch_preserves_prior_duplicate_disposition(tmp_path):
    from tests.test_onvif_push import listener

    stop = threading.Event()
    worker = listener(tmp_path, lambda *args, active: None if active else stop.set())
    route = PushConsumer(_PEER)
    route.flow = worker.handoff.flow
    assert route.enqueue(push._parse_notify(_notify("true", "true", "false", "true")))
    worker._deliver_push_batch(route.receive(0), worker._generation, stop)
    counts = route.flow.snapshot()
    assert counts["accepted"] == 4
    assert counts["filtered"] == counts["discarded_stopped"] == 1
    assert counts["delivered"] == 2 and counts["pending"] == 0


def test_standalone_consumption_releases_notice_budget():
    with PushConsumer(_PEER) as route:
        batch = push._parse_notify(_notify(*(["true"] * 64)))
        for _ in range(3):
            assert route.enqueue(batch)
            assert len(route.receive(0)) == 64
        assert route.flow.snapshot()["pending"] == 0
