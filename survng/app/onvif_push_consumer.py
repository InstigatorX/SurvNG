"""An isolated WS-BaseNotification callback for one ONVIF subscription."""
from __future__ import annotations

import io
import ipaddress
import re
import secrets
import socket
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler
from socketserver import TCPServer
from typing import TYPE_CHECKING
from xml.etree import ElementTree as ET

if TYPE_CHECKING:
    from .onvif_events import _RawOnvifNotification

_SOAP = "{http://www.w3.org/2003/05/soap-envelope}"
_WSN = "{http://docs.oasis-open.org/wsn/b-2}"
_TT = "{http://www.onvif.org/ver10/schema}"
_REQUEST_SECONDS = 3.0
_MAX_BYTES = 128 * 1024
_MAX_MESSAGES = 64
_MAX_BATCHES = 32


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
    from .onvif_events import OnvifEventListener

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
        notices.append(OnvifEventListener._raw_notification(node))
    return notices


class _RequestReader(io.RawIOBase):
    """A steady trickle of header or body bytes cannot monopolize the listener."""

    def __init__(self, connection: socket.socket) -> None:
        self._connection = connection
        self._deadline = time.monotonic() + _REQUEST_SECONDS

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("ONVIF Push request deadline")
        self._connection.settimeout(min(remaining, 2.0))
        return self._connection.recv_into(buffer)


class _Handler(BaseHTTPRequestHandler):
    server: PushConsumer

    def setup(self) -> None:
        super().setup()
        self.rfile.close()
        self.rfile = io.BufferedReader(_RequestReader(self.connection))

    def log_message(self, *args) -> None:
        # BaseHTTPRequestHandler logs the request target (a bearer secret).
        pass

    def _payload(self) -> bytes:
        lengths = self.headers.get_all("Content-Length", [])
        encodings = self.headers.get_all("Transfer-Encoding", [])
        if encodings:
            if lengths or len(encodings) != 1 or encodings[0].lower() != "chunked":
                raise ValueError("ambiguous request body")
            data = bytearray()
            for _ in range(256):
                line = self.rfile.readline(128)
                if not line.endswith(b"\r\n"):
                    break
                hex_size = line[:-2].split(b";", 1)[0]
                if not re.fullmatch(rb"[A-Fa-f0-9]{1,16}", hex_size):
                    break
                size = int(hex_size, 16)
                if size > _MAX_BYTES - len(data):
                    break
                if size == 0:
                    # No trailer fields are part of the callback protocol.
                    if self.rfile.read(2) == b"\r\n":
                        return bytes(data)
                    break
                data.extend(self.rfile.read(size))
                if self.rfile.read(2) != b"\r\n":
                    break
            raise ValueError("invalid chunk framing")
        if len(lengths) != 1 or not lengths[0].isdigit():
            raise ValueError("expected one content length")
        length = int(lengths[0])
        if not 0 < length <= _MAX_BYTES:
            raise ValueError("notification size")
        body = self.rfile.read(length)
        if len(body) != length:
            raise ValueError("short notification")
        return body

    def do_POST(self) -> None:
        if not secrets.compare_digest(self.path.encode("latin1"), self.server.path.encode("ascii")):
            self.send_error(404)
            return
        try:
            messages = _parse_notify(self._payload())
        except (ValueError, LookupError, ET.ParseError):
            self.send_error(400)
            return
        if not self.server.enqueue(messages):
            self.send_error(503)
            return
        self.send_response(202)
        self.send_header("Content-Length", "0")
        self.end_headers()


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
    return (address[0], 0, *address[2:])


class PushConsumer(TCPServer):
    """One source, randomized path and queue per lease. Only the owner drains it."""

    timeout = 0.1
    request_queue_size = 8

    def __init__(self, peer: tuple[int, tuple]) -> None:
        self.address_family, address = peer
        self.camera_ip = address[0]
        self._camera_scope = address[3] if self.address_family == socket.AF_INET6 else 0
        local = _route(self.address_family, address)
        self.path = "/" + secrets.token_urlsafe(32)
        self._ready = threading.Condition()
        self._closed = False
        self._accept_until = float("inf")
        self._active: socket.socket | None = None
        self._pending: deque[list[_RawOnvifNotification]] = deque()
        self._thread = threading.Thread(target=self._serve, name="onvif-push", daemon=True)
        super().__init__(local, _Handler)
        authority = f"[{local[0]}]" if self.address_family == socket.AF_INET6 else local[0]
        self.url = f"http://{authority}:{self.server_address[1]}{self.path}"

    def __enter__(self) -> PushConsumer:
        with self._ready:
            if self._closed or self._thread.ident is not None:
                raise OSError("ONVIF Push consumer is single-use")
            try:
                self._thread.start()
            except BaseException:
                self.server_close()
                raise
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def verify_request(self, request, client_address) -> bool:
        # Handle one POST at a time. A notifying camera cannot spawn workers.
        if client_address[0] != self.camera_ip:
            return False
        if self._camera_scope and client_address[3] != self._camera_scope:
            return False
        request.settimeout(2.0)
        with self._ready:
            if self._closed:
                return False
            self._active = request
        return True

    def handle_error(self, request, client_address) -> None:
        # Normal if a camera closes mid-request, or stop interrupts a client.
        # Unexpected errors fail this subscription without echoing HTTP data.
        if not isinstance(sys.exception(), OSError):
            raise OSError("ONVIF Push handler failed") from None

    def _serve(self) -> None:
        try:
            while True:
                with self._ready:
                    self._active = None
                    if self._closed:
                        break
                self.handle_request()
        except OSError:
            # receive() reports the failure to the subscription's retry loop.
            pass
        finally:
            with self._ready:
                self._closed = True
                self._ready.notify_all()
            self.server_close()

    def enqueue(self, batch: list[_RawOnvifNotification]) -> bool:
        with self._ready:
            if (
                self._closed
                or time.monotonic() >= self._accept_until
                or len(self._pending) >= _MAX_BATCHES
            ):
                return False
            self._pending.append(batch)
            self._ready.notify()
            return True

    def set_deadline(self, deadline: float) -> None:
        with self._ready:
            self._accept_until = deadline

    def seal(self) -> list[list[_RawOnvifNotification]]:
        """Stop accepting callbacks and hand already accepted batches to the owner."""
        with self._ready:
            self._accept_until = float("-inf")
            pending = list(self._pending)
            self._pending.clear()
            return pending

    def receive(self, timeout: float) -> list[_RawOnvifNotification]:
        with self._ready:
            self._ready.wait_for(lambda: self._pending or self._closed, timeout)
            if self._pending:
                return self._pending.popleft()
            if self._closed:
                raise OSError("ONVIF Push consumer stopped")
            return []

    def request_close(self) -> None:
        """Cancel delivery without waiting for the listener owner to unwind."""
        with self._ready:
            self._closed = True
            self._pending.clear()
            self._ready.notify_all()
            active = self._active
            if self._thread.ident is None:
                self.server_close()
        if active is not None:
            try:
                active.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # Already closed by the server.

    def close(self) -> None:
        self.request_close()
        if self._thread.ident is not None:
            self._thread.join(timeout=0.4)
