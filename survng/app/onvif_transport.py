"""An HTTP session for ONVIF whose blocking calls a stop can interrupt.

Closing a ``requests`` session only drops idle pooled connections. A thread
blocked in ``connect()`` or waiting on a reply keeps waiting until its own
timeout, so an unreachable camera could hold an ONVIF worker for the full
timeout after it was told to stop. This session registers every socket it
creates before connecting it; ``shutdown(SHUT_RDWR)`` on a registered socket
wakes a thread blocked on it in connect, send or receive (Linux).

Three levels of interruption:
- ``abort_connecting()`` aborts connects still in progress and leaves
  established connections alone, so a healthy camera can still be sent
  Unsubscribe while the worker winds down.
- ``interrupt()`` shuts every live socket, for a worker that did not wind
  down in its grace period, and still allows a new connection so that
  worker can release its subscription on the camera.
- ``cancel()`` interrupts, refuses new connections and closes the session,
  once the worker is done with it.

For HTTPS the TLS socket is registered once its handshake completes; the
handshake itself is bounded by the read timeout.
"""

from __future__ import annotations

import ipaddress
import socket
import threading
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, cast
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NameResolutionError, NewConnectionError
from urllib3.poolmanager import ProxyManager
from urllib3.util import connection as urllib3_connection


SocketAddress = tuple[str, int] | tuple[str, int, int, int]
PinnedPeer = tuple[socket.AddressFamily, SocketAddress]


def canonical_onvif_host(host: str) -> str:
    if "://" in host:
        host = urlsplit(host).hostname or ""
    host = host.strip("[]").rstrip(".")
    try:
        return ipaddress.ip_address(host).compressed
    except ValueError:
        return host.lower()


class OnvifTransportCancelled(OSError):
    """A connection attempt that a stop interrupted or refused."""


class SocketRegistry:
    """Sockets of one session, and whether that session was cancelled."""

    def __init__(self, pin_host: str | None = None) -> None:
        self._lock = threading.Lock()
        self._connecting: weakref.WeakSet[socket.socket] = weakref.WeakSet()
        self._open: weakref.WeakSet[socket.socket] = weakref.WeakSet()
        self._cancelled = False
        self._connect_aborts = 0
        self._protected = 0
        self.pin_host = pin_host
        self._pinned_peer: PinnedPeer | None = None

    @property
    def pinned_peer(self) -> PinnedPeer | None:
        with self._lock:
            return self._pinned_peer

    def addresses(self, host: str, port: int):
        if self.pin_host is not None:
            peer = self.pinned_peer
            allowed_hosts = {self.pin_host}
            if peer is not None:
                allowed_hosts.add(canonical_onvif_host(peer[1][0]))
            if canonical_onvif_host(host) not in allowed_hosts:
                raise OSError("ONVIF Push endpoint does not match the camera")
            if peer is not None:
                family, address = peer
                # Preserve the IPv6 interface scope and use the SOAP endpoint's port.
                return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "",
                         (address[0], port, *address[2:]))]
        family = urllib3_connection.allowed_gai_family()
        return socket.getaddrinfo(host, port, family, socket.SOCK_STREAM)

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def connect_aborts(self) -> int:
        with self._lock:
            return self._connect_aborts

    def begin(self, sock: socket.socket) -> int:
        """Register a socket about to connect; returns the abort count to compare."""
        with self._lock:
            if self._cancelled:
                raise OnvifTransportCancelled("ONVIF transport was cancelled")
            self._connecting.add(sock)
            self._open.add(sock)
            return self._connect_aborts

    def connected(self, sock: socket.socket, aborts: int) -> None:
        with self._lock:
            if self._cancelled or self._connect_aborts != aborts:
                raise OnvifTransportCancelled("ONVIF connect was aborted by a stop")
            if self.pin_host is not None:
                address = sock.getpeername()
                if self._pinned_peer is None:
                    self._pinned_peer = (sock.family, address)
                else:
                    family, pinned = self._pinned_peer
                    if sock.family != family or address[0] != pinned[0] or address[2:] != pinned[2:]:
                        raise OSError("ONVIF Push connection did not match the camera peer")
            self._connecting.discard(sock)

    def discard(self, sock: socket.socket) -> None:
        with self._lock:
            self._connecting.discard(sock)
            self._open.discard(sock)

    @contextmanager
    def protected(self) -> Iterator[None]:
        """Connects made inside are spared by abort_connecting (Unsubscribe)."""
        with self._lock:
            self._protected += 1
        try:
            yield
        finally:
            with self._lock:
                self._protected -= 1

    def abort_connecting(self) -> None:
        with self._lock:
            if self._protected:
                return
            self._connect_aborts += 1
            sockets = list(self._connecting)
        _shutdown(sockets)

    def add_open(self, sock: socket.socket) -> None:
        """Track a socket that wraps a registered one (TLS)."""
        with self._lock:
            self._open.add(sock)

    def interrupt(self) -> None:
        with self._lock:
            self._connect_aborts += 1
            sockets = list(self._open)
        _shutdown(sockets)

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
        self.interrupt()


def _shutdown(sockets: list[socket.socket]) -> None:
    for sock in sockets:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            # Already closed, or not connected yet on a platform that
            # refuses shutdown there; nothing else to wake.
            pass


def _connect(registry: SocketRegistry, connection: HTTPConnection) -> socket.socket:
    """urllib3's create_connection, registering each socket before connecting."""
    host, port = connection._dns_host, connection.port
    if host.startswith("["):
        host = host.strip("[]")
    try:
        addresses = registry.addresses(host, port)
    except socket.gaierror as error:
        raise NameResolutionError(connection.host, connection, error) from error
    last_error: BaseException | None = None
    for af, socktype, proto, _name, address in addresses:
        sock = socket.socket(af, socktype, proto)
        try:
            aborts = registry.begin(sock)
        except OnvifTransportCancelled:
            sock.close()
            raise
        try:
            urllib3_connection._set_socket_options(sock, connection.socket_options)
            if connection.timeout is not None:
                sock.settimeout(connection.timeout)
            if connection.source_address:
                sock.bind(connection.source_address)
            sock.connect(address)
            registry.connected(sock, aborts)
            return sock
        except BaseException as error:
            registry.discard(sock)
            sock.close()
            if registry.connect_aborts() != aborts:
                # A shutdown during connect surfaces as a reset or a bad
                # descriptor; urllib3 mishandles both. Report it as what it is.
                raise OnvifTransportCancelled("ONVIF connect was aborted by a stop") from None
            if not isinstance(error, OSError):
                raise
            last_error = error
    if last_error is None:
        raise OSError("getaddrinfo returned no addresses")
    raise last_error


class _CancellableConnectionMixin:
    _survng_registry: SocketRegistry

    def connect(self) -> None:
        super().connect()  # type: ignore[misc]
        # TLS replaces the registered raw socket with a wrapper that owns the
        # descriptor; shutting the raw object down would do nothing.
        sock = getattr(self, "sock", None)
        if sock is not None:
            self._survng_registry.add_open(sock)

    def _new_conn(self) -> socket.socket:
        connection = cast(HTTPConnection, self)
        try:
            return _connect(self._survng_registry, connection)
        except NameResolutionError:
            raise
        except OnvifTransportCancelled as error:
            raise NewConnectionError(connection, f"Failed to establish a new connection: {error}") from None
        except socket.timeout as error:
            raise ConnectTimeoutError(
                connection,
                f"Connection to {connection.host} timed out. (connect timeout={connection.timeout})",
            ) from error
        except OSError as error:
            raise NewConnectionError(connection, f"Failed to establish a new connection: {error}") from error


def _pool_classes(registry: SocketRegistry) -> dict[str, type]:
    http_connection = type(
        "CancellableHTTPConnection",
        (_CancellableConnectionMixin, HTTPConnection),
        {"_survng_registry": registry},
    )
    https_connection = type(
        "CancellableHTTPSConnection",
        (_CancellableConnectionMixin, HTTPSConnection),
        {"_survng_registry": registry},
    )
    return {
        "http": type("CancellableHTTPConnectionPool", (HTTPConnectionPool,), {"ConnectionCls": http_connection}),
        "https": type("CancellableHTTPSConnectionPool", (HTTPSConnectionPool,), {"ConnectionCls": https_connection}),
    }


class _CancellableAdapter(HTTPAdapter):
    def __init__(self, registry: SocketRegistry, **kwargs: Any) -> None:
        self._survng_registry = registry
        super().__init__(**kwargs)

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = _pool_classes(self._survng_registry)
        self.poolmanager.key_fn_by_scheme = dict(self.poolmanager.key_fn_by_scheme)

    def proxy_manager_for(self, proxy: str, **proxy_kwargs: Any) -> Any:
        if self._survng_registry.pin_host is not None:
            raise requests.exceptions.ProxyError("ONVIF Push requires a direct camera connection")
        # An environment HTTP proxy (HTTP_PROXY) gets its own pool manager;
        # it must register its sockets too. A SOCKS manager keeps its own
        # connection classes (those connects are bounded by the timeout).
        manager = super().proxy_manager_for(proxy, **proxy_kwargs)
        if type(manager) is ProxyManager:
            manager.pool_classes_by_scheme = _pool_classes(self._survng_registry)
        return manager


class CancellableSession(requests.Session):
    """A requests session whose in-flight sockets a stop can interrupt."""

    def __init__(self, *, pin_host: str | None = None) -> None:
        super().__init__()
        if pin_host is not None:
            pin_host = canonical_onvif_host(pin_host)
            # A proxy connection cannot establish the camera's callback source.
            self.trust_env = False
        self.registry = SocketRegistry(pin_host)
        adapter = _CancellableAdapter(self.registry)
        self.mount("http://", adapter)
        self.mount("https://", adapter)

    @property
    def pinned_peer(self) -> PinnedPeer | None:
        """Numeric TCP peer selected for this session's ONVIF Push lease."""
        return self.registry.pinned_peer

    def abort_connecting(self) -> None:
        self.registry.abort_connecting()

    def interrupt(self) -> None:
        """Wake every blocked call; a new connection is still allowed."""
        self.registry.interrupt()

    def cancel(self) -> None:
        """Interrupt every blocking call on this session and refuse new ones."""
        self.registry.cancel()
        self.close()


def discovery_camera_class(ONVIFCamera: Any) -> Any:
    """Suppress python-onvif's automatic PullPoint during endpoint discovery.

    Discovery also runs for probes and before Push. Only an explicit listener
    request may allocate a subscription, including on single-slot cameras.
    """
    class SingleSubscriptionCamera(ONVIFCamera):
        def update_xaddrs(self) -> None:
            self._defer_pullpoint_subscription = True
            try:
                super().update_xaddrs()
            finally:
                self._defer_pullpoint_subscription = False

        def create_events_service(self, from_template: bool = True) -> Any:
            if getattr(self, "_defer_pullpoint_subscription", False):
                raise RuntimeError("PullPoint subscription is managed by SurvNG")
            return super().create_events_service(from_template)

    return SingleSubscriptionCamera
