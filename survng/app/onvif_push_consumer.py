"""One asynchronous WS-BaseNotification receiver per LAN binding, isolated lease queues."""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import secrets
import socket
import threading
import time
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timezone
from http import HTTPStatus
from xml.etree import ElementTree as ET

from .onvif_normalization import NotificationDecoder, _RawOnvifNotification

_SOAP = "{http://www.w3.org/2003/05/soap-envelope}"
_WSN = "{http://docs.oasis-open.org/wsn/b-2}"
_TT = "{http://www.onvif.org/ver10/schema}"
_REQUEST_SECONDS = 3.0
_MAX_BYTES = 128 * 1024
_MAX_MESSAGES = 64
_MAX_BATCHES = 32
_MAX_HEADERS = 16 * 1024
_MAX_CLIENTS = 256
_CLIENTS_PER_CAMERA = 4
# Allow for initialization bursts while keeping the receiver bounded.
_BURST_SLOTS = 8
# Within the global connection limit, let shared sources identify overflow
# requests before a busy route can crowd out siblings in the same TCP burst.
_CLASSIFY_SLOTS = 32
_CLASSIFY_SECONDS = 0.25
_LOG = logging.getLogger(__name__)
_BAD_REQUEST_ERRORS = (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError, LookupError, ET.ParseError)


class _NotifyTree(ET.TreeBuilder):
    depth = 0

    def doctype(self, name, pubid, system):
        raise ValueError("DTD in notification")

    def start(self, tag, attrs):
        self.depth += 1
        if self.depth > 48:
            raise ValueError("deep notification")
        return super().start(tag, attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag)


def _parse_notify(payload: bytes) -> list[_RawOnvifNotification]:
    # Keep the Push and PullPoint paths identical after the SOAP wrappers.
    root = ET.fromstring(payload, parser=ET.XMLParser(target=_NotifyTree()))
    wrappers = tuple(child.tag for child in root)
    if root.tag != _SOAP + "Envelope" or wrappers not in (
        (_SOAP + "Body",),
        (_SOAP + "Header", _SOAP + "Body"),
    ):
        raise ValueError("expected SOAP envelope")
    body = root[-1]
    if len(body) != 1 or body[0].tag != _WSN + "Notify":
        raise ValueError("expected Notify")
    notify = body[0]
    if not 1 <= len(notify) <= _MAX_MESSAGES:
        raise ValueError("expected Notify batch")
    notices = []
    for node in notify:
        if node.tag != _WSN + "NotificationMessage":
            raise ValueError("expected WS-Notification message")
        # The shared parser tolerates vendor-specific namespace prefixes and
        # matches local names. Require unambiguous wrappers before calling it.
        children = {child.tag: child for child in node}
        if len(children) != len(node) or children.keys() - {
            _WSN + "Topic", _WSN + "Message",
            _WSN + "SubscriptionReference", _WSN + "ProducerReference",
        }:
            raise ValueError("unexpected notification wrapper")
        topic = children.get(_WSN + "Topic")
        if topic is None or len(topic) or not (topic.text or "").strip():
            raise ValueError("expected topic")
        message = children.get(_WSN + "Message")
        if message is None or len(message) != 1 or message[0].tag != _TT + "Message":
            raise ValueError("expected ONVIF message")
        for item in message[0].iter():
            local = item.tag.rsplit("}", 1)[-1]
            if local in {"Message", "Data", "Source", "Key", "SimpleItem"} and item.tag != _TT + local:
                raise ValueError("unexpected ONVIF namespace")
        notices.append(NotificationDecoder._raw_notification(node))
    return notices


def _route(family: int, peer: tuple) -> tuple:
    # Select a local address for the actual SOAP peer without sending a packet.
    camera = ipaddress.ip_address(peer[0])
    if camera.is_unspecified or camera.is_multicast or not camera.is_private:
        raise OSError("ONVIF Push requires a LAN peer")
    with socket.socket(family, socket.SOCK_DGRAM) as probe:
        probe.connect(peer)
        address = probe.getsockname()
    local = ipaddress.ip_address(address[0])
    if local.is_unspecified or not local.is_private or local.is_loopback != camera.is_loopback:
        raise OSError("no camera-facing LAN address available for ONVIF Push")
    port = int(os.environ.get("SURVNG_ONVIF_PUSH_PORT", "0"))
    if not 0 <= port <= 65535:
        raise ValueError("invalid ONVIF Push port")
    return (address[0], port, *address[2:])


def _body_length(headers: list[bytes]) -> int | None:
    """Validate framing before the body read. None means chunked."""
    lengths = []
    encodings = []
    for line in headers:
        name, separator, value = line.partition(b":")
        if not separator or not name or name.strip() != name or line.startswith((b" ", b"\t")):
            raise ValueError("invalid header")
        if name.lower() == b"content-length":
            lengths.append(value.strip())
        if name.lower() == b"transfer-encoding":
            encodings.append(value.strip().lower())
    if encodings:
        if lengths or encodings != [b"chunked"]:
            raise ValueError("ambiguous request body")
        return None
    if len(lengths) != 1 or not lengths[0].isdigit():
        raise ValueError("expected one content length")
    length = int(lengths[0])
    if not 0 < length <= _MAX_BYTES:
        raise ValueError("notification size")
    return length


async def _payload(reader: asyncio.StreamReader, length: int | None) -> bytes:
    if length is None:
        data = bytearray()
        for _ in range(256):
            line = await reader.readuntil(b"\r\n")
            size_text = line[:-2].split(b";", 1)[0]
            if len(line) > 128 or not re.fullmatch(rb"[A-Fa-f0-9]{1,16}", size_text):
                break
            size = int(size_text, 16)
            if size > _MAX_BYTES - len(data):
                break
            if size == 0:
                if await reader.readexactly(2) == b"\r\n":
                    return bytes(data)
                break
            data.extend(await reader.readexactly(size))
            if await reader.readexactly(2) != b"\r\n":
                break
        raise ValueError("invalid chunk framing")
    return await reader.readexactly(length)


# Never join the receiver, invoke a wakeup, wait on a socket or acquire
# a lease condition while holding the registry lock.
_registry_lock = threading.Lock()
_receivers: dict[tuple, _Receiver] = {}

# Process counters survive replacement of the last route and its receiver.
# Keep these separate from the address-keyed connection quotas.
_counter_lock = threading.Lock()
_counts = dict.fromkeys((
    "routes_registered", "routes_removed", "receiver_errors", "request_errors",
    "rejected_connections", "rejected_requests", "rejected_notifications",
    "rejected_400_empty_line_eof", "rejected_400_partial_line_eof", "rejected_400_request_line",
    "rejected_400_headers", "rejected_400_payload", "rejected_400_notify",
    "rejected_no_route", "rejected_global_limit", "rejected_source_limit",
    "rejected_route_limit", "rejected_route_lookup",
    "rejected_queue_full", "rejected_handoff_full", "rejected_retiring", "rejected_lease_closed",
    "accepted_notices", "delivered_notices", "filtered_notices", "discarded_receiver",
    "discarded_parked", "discarded_stopped", "discarded_error", "worker_waits",
    "dispatch_spawn_errors", "dropped_notifications", "wakeup_errors", "dispatch_errors",
), 0)


def record_push_count(key: str, count: int = 1) -> None:
    with _counter_lock:
        _counts[key] += count


def _connection_rejection(reason: str) -> None:
    with _counter_lock:
        _counts["rejected_connections"] += 1
        _counts[reason] += 1


def _bad_request(reason: str) -> HTTPStatus:
    # Count the decision before the response write, even if the peer has gone.
    with _counter_lock:
        _counts["rejected_requests"] += 1
        _counts[reason] += 1
    return HTTPStatus.BAD_REQUEST


def receiver_snapshot() -> dict[str, int | bool]:
    """Only aggregate queue occupancy and health, never bindings or routes."""
    with _registry_lock:
        receivers = [r for r in _receivers.values() if r.routes]
        leases = [lease for receiver in receivers for lease in receiver.routes.values()]
        running = bool(receivers) and all(r.serving and r.thread.is_alive() for r in receivers)
        with _counter_lock:
            totals = _counts.copy()
    # An entering consumer already owns its condition when it registers.
    queued = 0
    for lease in leases:
        with lease._ready:
            queued += len(lease._pending)
    return {
        **totals, "receivers": len(receivers), "receiver_running": running,
        "routes": len(leases), "queued_batches": queued,
        "queue_capacity_batches": len(leases) * _MAX_BATCHES,
    }


class _Receiver:
    def __init__(self, family: int, binding: tuple) -> None:
        self.binding = binding
        self.serving = False
        self.routes: dict[str, PushConsumer] = {}
        self.sources: Counter[str] = Counter()
        self.thread = threading.Thread(target=self._run, name="onvif-push-rx", daemon=True)
        self.loop: asyncio.AbstractEventLoop | None = None
        self.owner: asyncio.Task | None = None
        # Only the event loop touches client tasks and stream state.
        self.clients: dict[asyncio.Task, tuple[str, asyncio.StreamWriter]] = {}
        self.counts: Counter[str] = Counter()
        self.classifying: set[asyncio.Task] = set()
        self.sock = socket.create_server(binding, family=family, backlog=_MAX_CLIENTS)
        self.sock.setblocking(False)
        self.address = self.sock.getsockname()

    def _run(self) -> None:
        try:
            asyncio.run(self._listen())
        except asyncio.CancelledError:
            with _registry_lock:
                if self.routes:  # Expected only after the last lease detached.
                    record_push_count("receiver_errors")
        except Exception:
            record_push_count("receiver_errors")
            _LOG.exception("ONVIF Push receiver stopped")
        finally:
            self.sock.close()
            with _registry_lock:
                if _receivers.get(self.binding) is self:
                    del _receivers[self.binding]
                leases = list(self.routes.values())
                self.routes.clear()
                record_push_count("routes_removed", len(leases))
            for lease in leases:
                lease._failed()

    async def _listen(self) -> None:
        with _registry_lock:
            if not self.routes:
                return
            self.loop = asyncio.get_running_loop()
            self.owner = asyncio.current_task()
        server = await asyncio.start_server(
            self._accept, sock=self.sock, limit=_MAX_HEADERS, backlog=_MAX_CLIENTS,
        )
        self.serving = True
        try:
            await asyncio.Future()  # Cancelled by the last lease.
        finally:
            self.serving = False
            server.close()
            for task, (_, writer) in self.clients.items():
                writer.close()
                task.cancel()
            await server.wait_closed()

    def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        host = peer[0] if peer else ""
        with _registry_lock:
            routes = self.sources[host]
            # Limit *additional* burst slots to available per-route headroom.
            # Preserve the existing pre-routing allowance for shared NVRs:
            # the route is unknown until we have read the request line.
            share = _MAX_CLIENTS // max(1, len(self.routes))
            base = _CLIENTS_PER_CAMERA * routes
            minimum = base + (_CLIENTS_PER_CAMERA if routes > 1 else 0)
            limit = max(minimum, min(share * routes, base + _BURST_SLOTS))
        if not routes:
            _connection_rejection("rejected_no_route")
        elif len(self.clients) >= _MAX_CLIENTS:
            _connection_rejection("rejected_global_limit")
        else:
            overflow = self.counts[host] >= limit
            if not overflow or (routes > 1 and len(self.classifying) < _CLASSIFY_SLOTS):
                self._start_request(reader, writer, peer, host, overflow)
                return
            _connection_rejection("rejected_source_limit")
        writer.close()

    def _start_request(self, reader, writer, peer, host, overflow: bool) -> None:
        task = asyncio.create_task(self._request(reader, writer, peer))
        if overflow:
            self.classifying.add(task)
        self.clients[task] = (host, writer)
        self.counts[host] += 1
        task.add_done_callback(self._done)

    def _done(self, task: asyncio.Task) -> None:
        self.classifying.discard(task)
        host, writer = self.clients.pop(task)
        writer.close()
        self.counts[host] -= 1
        if self.counts[host] == 0:
            del self.counts[host]

    async def _post(self, reader: asyncio.StreamReader, peer: tuple) -> HTTPStatus:
        task = asyncio.current_task()
        assert task is not None
        if task in self.classifying:
            async with asyncio.timeout(_CLASSIFY_SECONDS):
                request = await reader.readuntil(b"\r\n")
            self.classifying.remove(task)
        else:
            request = await reader.readuntil(b"\r\n")
        method, path, version = request[:-2].split(b" ")
        if method != b"POST" or version not in (b"HTTP/1.0", b"HTTP/1.1"):
            return _bad_request("rejected_400_request_line")
        with _registry_lock:
            lease = self.routes.get(path.decode("ascii"))
            # Only a dedicated source may spend burst slots on one route.
            # An NVR with multiple routes keeps the strict per-camera cap.
            per_route = _CLIENTS_PER_CAMERA
            if self.sources[peer[0]] == 1:
                per_route += _BURST_SLOTS
            limit = max(1, min(per_route, _MAX_CLIENTS // max(1, len(self.routes))))
        if lease is None or not lease.matches(peer):
            record_push_count("rejected_route_lookup")
            return HTTPStatus.NOT_FOUND
        # Include incomplete headers and requests queued on the serial lock.
        if len(lease.inflight) >= limit:
            lease.flow.reject("route_limit")
            return HTTPStatus.SERVICE_UNAVAILABLE
        # Serialize same-lease POSTs in request line order. A stalled body
        # only occupies its own camera's budget and cannot stall other leases.
        lease.inflight.add(task)
        reason = "rejected_400_headers"
        try:
            async with lease.serial:
                fields = []
                remaining = _MAX_HEADERS - len(request)
                while True:
                    line = await reader.readuntil(b"\r\n")
                    remaining -= len(line)
                    if remaining < 0 or len(fields) > 100:
                        raise ValueError("headers too large")
                    if line == b"\r\n":
                        break
                    fields.append(line[:-2])
                length = _body_length(fields)
                reason = "rejected_400_payload"
                payload = await _payload(reader, length)
                reason = "rejected_400_notify"
                messages = _parse_notify(payload)
                return HTTPStatus.ACCEPTED if lease.enqueue(messages) else HTTPStatus.SERVICE_UNAVAILABLE
        except _BAD_REQUEST_ERRORS:
            return _bad_request(reason)
        finally:
            lease.inflight.discard(task)

    async def _request(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, peer: tuple) -> None:
        try:
            async with asyncio.timeout(_REQUEST_SECONDS):
                try:
                    status = await self._post(reader, peer)
                except asyncio.IncompleteReadError as exc:
                    status = _bad_request(
                        "rejected_400_partial_line_eof" if exc.partial else "rejected_400_empty_line_eof"
                    )
                except _BAD_REQUEST_ERRORS:
                    status = _bad_request("rejected_400_request_line")
                if status not in (HTTPStatus.ACCEPTED, HTTPStatus.BAD_REQUEST):
                    record_push_count("rejected_requests")
                writer.write(
                    f"HTTP/1.0 {status.value} {status.phrase}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode()
                )
                await writer.drain()
        except OSError:
            record_push_count("request_errors")  # Timeout or disconnect, possibly after enqueue.
        except Exception as exc:
            record_push_count("request_errors")
            # Never log a notification body or callback URL.
            _LOG.warning("ONVIF Push request failed (%s)", type(exc).__name__)
        finally:
            writer.close()

    def detach(self, lease: PushConsumer) -> None:
        with _registry_lock:
            if self.routes.pop(lease.path, None) is None:
                return
            record_push_count("routes_removed")
            self.sources[lease.camera_ip] -= 1
            if not self.sources[lease.camera_ip]:
                del self.sources[lease.camera_ip]
            if self.loop and self.owner and not self.loop.is_closed():
                try:
                    self.loop.call_soon_threadsafe(lease.cancel_posts if self.routes else self.owner.cancel)
                except RuntimeError:
                    # The loop finished between checking and signalling.
                    if not self.loop.is_closed():
                        raise


def _attach(lease: PushConsumer) -> _Receiver:
    while True:
        with _registry_lock:
            receiver = _receivers.get(lease.binding)
            if receiver is None:
                receiver = _Receiver(lease.family, lease.binding)
                try:
                    receiver.thread.start()
                except BaseException:
                    receiver.sock.close()
                    raise
                _receivers[lease.binding] = receiver
            elif not receiver.routes:
                # The last owner already asked this loop to exit.
                retiring = receiver.thread
                receiver = None
            if receiver is not None:
                receiver.routes[lease.path] = lease
                receiver.sources[lease.camera_ip] += 1
                record_push_count("routes_registered")
                return receiver
        retiring.join(timeout=0.4)
        if retiring.is_alive():
            raise OSError("previous ONVIF Push receiver is still closing")


class PushFlow:
    """One bounded notice budget per listener across all its leases and workers.

    Reserve the worst case (every notice is a transition). A dequeue is not
    completion. Only a terminal disposition frees the slot. Never invoke
    worker code or acquire a receiver or lifecycle lock under this condition.
    """

    capacity = 128

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._pending: dict[int, float] = {}
        self._parked: set[int] = set()
        self._retiring = False
        self._counts = dict.fromkeys((
            "accepted", "delivered", "filtered", "discarded", "discarded_receiver",
            "discarded_parked", "discarded_stopped", "discarded_error", "drained",
            "replayed", "high_water", "worker_waits", "drain_timeouts",
            "rejected_route_limit", "rejected_queue_full", "rejected_lease_closed",
            "rejected_handoff_full", "rejected_retiring",
        ), 0)
        self._blocked_since: float | None = None
        self._resume_ms: float | None = None

    def worker_wait(self) -> None:
        with self._changed:
            self._counts["worker_waits"] += 1
        record_push_count("worker_waits")

    def reject(self, reason: str) -> None:
        with self._changed:
            self._counts["rejected_" + reason] += 1
            if reason in ("queue_full", "handoff_full", "retiring") and self._blocked_since is None:
                self._blocked_since = time.monotonic()
        record_push_count("rejected_" + reason)

    def reserve(self, batch, receipt):
        with self._changed:
            if self._retiring:
                self.reject("retiring")
                return None
            if len(self._pending) + len(batch) > self.capacity:
                self.reject("handoff_full")
                return None
            first = self._counts["accepted"] + 1
            stamped = [replace(raw, receipt=receipt, admission=first + i) for i, raw in enumerate(batch)]
            self._pending.update(dict.fromkeys(range(first, first + len(batch)), receipt[1]))
            self._counts["accepted"] += len(batch)
            self._counts["high_water"] = max(self._counts["high_water"], len(self._pending))
            if self._blocked_since is not None:
                self._resume_ms = (receipt[1] - self._blocked_since) * 1000
                self._blocked_since = None
            record_push_count("accepted_notices", len(batch))
            return stamped

    def park(self, ticket: int | None) -> None:
        with self._changed:
            if ticket is not None and ticket in self._pending:
                self._parked.add(ticket)

    def finish(self, ticket: int | None, outcome: str, *, unclaimed: bool = False) -> None:
        if ticket is None:
            return
        with self._changed:
            if ticket not in self._pending or (unclaimed and ticket in self._parked):
                return
            del self._pending[ticket]
            if outcome == "delivered" and ticket in self._parked:
                self._counts["replayed"] += 1
            self._parked.discard(ticket)
            self._counts[outcome] += 1
            if outcome.startswith("discarded_"):
                self._counts["discarded"] += 1
                record_push_count(outcome)
            else:
                record_push_count(outcome + "_notices")
                if self._retiring:
                    self._counts["drained"] += 1
            if not self._pending:
                self._changed.notify_all()

    def retire(self, deadline: float) -> bool:
        with self._changed:
            self._retiring = True
            if self._changed.wait_for(lambda: not self._pending, max(0, deadline - time.monotonic())):
                return True
            self._counts["drain_timeouts"] += 1
            self._retiring = False
            return False

    def reopen(self) -> None:
        with self._changed:
            self._retiring = False

    def snapshot(self) -> dict:
        with self._changed:
            now = time.monotonic()
            return {
                **self._counts, "retiring": self._retiring, "pending": len(self._pending),
                "capacity": self.capacity, "last_resume_ms": self._resume_ms,
                "oldest_ms": max(0.0, now - next(iter(self._pending.values()), now)) * 1000,
            }


class PushConsumer:
    """One camera's route, deadline and bounded handoff on a shared listener."""

    def __init__(self, peer: tuple[int, tuple]) -> None:
        self.family, address = peer
        self.camera_ip = address[0]
        self._camera_scope = address[3] if self.family == socket.AF_INET6 else 0
        self.binding = _route(self.family, address)
        self.path = "/" + secrets.token_urlsafe(32)
        self.serial = asyncio.Lock()
        self.inflight: set[asyncio.Task] = set()
        # The listener replaces this flow before attachment. Standalone
        # consumers transfer ownership to the caller at receive/seal.
        self.flow = self._local_flow = PushFlow()
        self._ready = threading.Condition()
        self._closed = False
        self._accept_until = float("inf")
        self._pending: deque[list[_RawOnvifNotification]] = deque()
        self._wakeup: Callable[[], None] | None = None
        self._receiver: _Receiver | None = None
        self.server_address: tuple
        self.url: str

    def __enter__(self) -> PushConsumer:
        with self._ready:
            if self._closed or self._receiver is not None:
                raise OSError("ONVIF Push consumer is single-use")
            self._receiver = _attach(self)
            self.server_address = self._receiver.address
            host = self.server_address[0]
            authority = f"[{host}]" if self.family == socket.AF_INET6 else host
            self.url = f"http://{authority}:{self.server_address[1]}{self.path}"
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def matches(self, address: tuple) -> bool:
        return address[0] == self.camera_ip and (not self._camera_scope or address[3] == self._camera_scope)

    def cancel_posts(self) -> None:
        # Only the receiver loop may touch tasks or their lock.
        for task in self.inflight:
            task.cancel()

    @staticmethod
    def _signal(callback: Callable[[], None] | None) -> None:
        if callback is not None:
            try:
                callback()
            except Exception as exc:
                # An owner can retire its loop concurrently with a callback.
                # Its wakeup must never abort cleanup of the remaining routes.
                record_push_count("wakeup_errors")
                _LOG.warning("ONVIF Push wakeup failed (%s)", type(exc).__name__)

    def set_wakeup(self, callback: Callable[[], None] | None) -> None:
        """Register a nonblocking scheduler signal without losing an earlier arrival."""
        with self._ready:
            self._wakeup = callback
            ready = bool(self._pending) or self._closed
        if ready:
            self._signal(callback)

    def enqueue(self, batch: list[_RawOnvifNotification]) -> bool:
        with self._ready:
            stamped = None
            if self._closed or time.monotonic() >= self._accept_until:
                self.flow.reject("lease_closed")
            elif len(self._pending) >= _MAX_BATCHES:
                self.flow.reject("queue_full")
            else:
                stamped = self.flow.reserve(batch, (datetime.now(timezone.utc), time.monotonic()))
            if stamped is None:
                record_push_count("rejected_notifications", len(batch))
                return False
            self._pending.append(stamped)
            self._ready.notify()
            callback = self._wakeup
        self._signal(callback)
        return True

    def set_deadline(self, deadline: float) -> None:
        with self._ready:
            self._accept_until = deadline

    def _take(self, batch: list[_RawOnvifNotification]) -> list[_RawOnvifNotification]:
        if self.flow is self._local_flow:
            for notice in batch:
                self.flow.finish(notice.admission, "delivered")
            return [replace(notice, admission=None) for notice in batch]
        return batch

    def seal(self) -> list[list[_RawOnvifNotification]]:
        """Stop accepting callbacks and hand already accepted batches to the owner."""
        with self._ready:
            self._accept_until = float("-inf")
            pending = [self._take(batch) for batch in self._pending]
            self._pending.clear()
            return pending

    def has_pending(self) -> bool:
        with self._ready:
            return bool(self._pending)

    @property
    def closed(self) -> bool:
        with self._ready:
            return self._closed

    def receive(self, timeout: float) -> list[_RawOnvifNotification]:
        with self._ready:
            self._ready.wait_for(lambda: self._pending or self._closed, timeout)
            if self._pending:
                return self._take(self._pending.popleft())
            if self._closed:
                raise OSError("ONVIF Push consumer stopped")
            return []

    def _failed(self) -> None:
        # Preserve acknowledged batches for the owner on listener failure.
        with self._ready:
            self._closed = True
            self._ready.notify_all()
            callback = self._wakeup
        self._signal(callback)

    def request_close(self) -> None:
        """Cancel delivery without joining the listener or affecting peer leases."""
        with self._ready:
            if self._closed and not self._pending:
                return
            self._closed = True
            if self._pending:
                for batch in self._pending:
                    for notice in batch:
                        self.flow.finish(notice.admission, "discarded_receiver")
                record_push_count("dropped_notifications", sum(map(len, self._pending)))
            self._pending.clear()
            self._ready.notify_all()
            callback = self._wakeup
        if self._receiver is not None:
            self._receiver.detach(self)
        self._signal(callback)

    def close(self) -> None:
        self.request_close()
        receiver = self._receiver
        with _registry_lock:
            join = receiver is not None and not receiver.routes
        if join and receiver is not None and receiver.thread is not threading.current_thread():
            receiver.thread.join(timeout=0.4)
