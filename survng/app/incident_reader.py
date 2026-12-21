"""One read-only interpreter for expensive incident outbox snapshots."""
from __future__ import annotations

import logging
import multiprocessing
import pickle
import socket
import threading
import time
import traceback
from collections import deque
from collections.abc import Iterator
from pathlib import Path

from .database_polling import polling_connection
from .event_store.object_classes import EventStoreObjectClassMixin
from .event_store.scene_acquisition import EventStoreSceneAcquisitionMixin
from .event_store.scene_admission import EventStoreSceneAdmissionMixin
from .event_store.scenes import EventStoreSceneMixin
from .incident_payload import canonical_incident_payload

LOGGER = logging.getLogger(__name__)


class _SnapshotReader(EventStoreSceneAdmissionMixin, EventStoreSceneAcquisitionMixin,
                      EventStoreSceneMixin, EventStoreObjectClassMixin):
    """No EventStore initialization, migrations, write connection or media paths."""

    def __init__(self):
        self._pending: deque[str] = deque()

    def _next_entry(self, conn):
        while self._pending:
            incident_id = self._pending.popleft()
            row = conn.execute(
                "select incident_id, revision from scene_notification_outbox "
                "where incident_id=? and payload_json='' order by revision desc limit 1",
                (incident_id,),
            ).fetchone()
            if row and not self._scene_establishment_held(conn, incident_id):
                return self._pending_scene_entry(conn, row)
        return None

    def read(self, path: Path, *, new_page: bool):
        with polling_connection(path) as conn:
            conn.execute("begin")
            try:
                if new_page:
                    # Replacing two busy markers in the same order can keep
                    # one perpetually at the head. Give each ID one turn and
                    # recheck its current eligibility and revision on that turn.
                    rows = self._pending_scene_markers(conn, 100)
                    self._pending = deque(dict.fromkeys(str(row["incident_id"]) for row in rows))
                entry = self._next_entry(conn)
            finally:
                conn.rollback()
        # Close the WAL snapshot before copying, sending or awaiting delivery.
        if entry and entry["payload"] is not None:
            entry["payload"] = canonical_incident_payload(entry["payload"])
        return bool(self._pending), entry


def _serve(path: Path, channel: socket.socket) -> None:
    reader = _SnapshotReader()
    with channel:
        while request := channel.recv(1):
            try:
                response = pickle.dumps(reader.read(path, new_page=request == b"P"), protocol=pickle.HIGHEST_PROTOCOL)
            except Exception:
                response = pickle.dumps(traceback.format_exc())
            try:
                channel.sendall(len(response).to_bytes(8, "big"))
                channel.sendall(response)
            except (BrokenPipeError, ConnectionResetError):
                return
            del response


class IncidentNotificationReader:
    """The publication loop owns the worker and permits only one request at a time.

    A private socket pair lets shutdown interrupt a partial multi-MB response.
    Only the spawned child has the sending end. Never accept external clients.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._process = None
        self._channel = None

    def _start(self) -> None:
        parent, child = socket.socketpair()
        try:
            parent.settimeout(0.2)
            process = multiprocessing.get_context("spawn").Process(
                target=_serve, args=(self._path, child), name="incident-snapshot-reader", daemon=True,
            )
            process.start()
        except BaseException:
            parent.close()
            raise
        finally:
            child.close()
        self._process = process
        self._channel = parent

    def close(self) -> None:
        if self._channel is not None:
            self._channel.close()
            self._channel = None
        process = self._process
        if process is not None:
            process.join(0.3)
            if process.is_alive():
                process.terminate()
                process.join(1)
            if process.is_alive():
                process.kill()
                process.join(1)
            if process.is_alive():
                raise RuntimeError("incident snapshot reader did not stop")
            process.close()
            self._process = None

    def _receive(self, size: int, stop: threading.Event) -> bytearray:
        data = bytearray()
        warn_at = time.monotonic() + 60
        while len(data) < size:
            if stop.is_set():
                raise InterruptedError("incident publication stopped")
            if time.monotonic() >= warn_at:
                # A valid large historical incident must be allowed to finish.
                # Retrying the same marker on a deadline can block every alert.
                LOGGER.warning("still waiting for incident snapshot reader")
                warn_at = time.monotonic() + 300
            try:
                chunk = self._channel.recv(min(size - len(data), 256 * 1024))
            except socket.timeout:
                continue
            if not chunk:
                raise EOFError("incident snapshot reader exited")
            data.extend(chunk)
        return data

    def entries(self, stop: threading.Event) -> Iterator[dict]:
        # Always begin a fresh page after a failed publish or acknowledgement.
        request = b"P"
        while not stop.is_set():
            try:
                if self._process is None:
                    self._start()
                self._channel.sendall(request)
                size = int.from_bytes(self._receive(8, stop), "big")
                result = pickle.loads(self._receive(size, stop))
            except Exception:
                self.close()
                if stop.is_set():
                    return
                raise
            if isinstance(result, str):
                raise RuntimeError(f"incident snapshot failed\n{result}")
            more, entry = result
            if not entry:
                return
            yield entry
            if not more:
                return
            request = b"N"
