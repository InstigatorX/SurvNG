from __future__ import annotations

import queue
import threading
import uuid
from copy import deepcopy
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class StateEvent:
    id: str
    type: str
    data: Any


class StateEventBroker:
    def __init__(self, subscriber_queue_size: int = 256) -> None:
        self._subscriber_queue_size = max(8, int(subscriber_queue_size))
        self._subscribers: set[queue.Queue[StateEvent | None]] = set()
        self._history: deque[StateEvent] = deque(maxlen=512)
        # Busy camera/status traffic can exhaust general replay in seconds.
        # Keep only the most recent occupancy per camera and compact alert facts.
        self._occupancy: OrderedDict[str, StateEvent] = OrderedDict()
        self._zone_alerts: deque[StateEvent] = deque(maxlen=512)
        self._lock = threading.Lock()
        self._next_id = 1
        self.instance_id = uuid.uuid4().hex[:12]
        self._closed = False

    @property
    def cursor(self) -> str:
        with self._lock:
            return f"{self.instance_id}:{self._next_id - 1}"

    def sequence(self, event_id: str) -> int | None:
        prefix = f"{self.instance_id}:"
        value = str(event_id)
        if not value.startswith(prefix):
            return None
        try:
            sequence = int(value[len(prefix):])
        except ValueError:
            return None
        return sequence if sequence >= 0 else None

    def subscribe(self) -> queue.Queue[StateEvent | None]:
        return self.subscribe_with_cursor()[0]

    def subscribe_with_cursor(self) -> tuple[queue.Queue[StateEvent | None], str]:
        """Subscribe and capture the cursor before any events can enter the queue."""
        subscriber: queue.Queue[StateEvent | None] = queue.Queue(maxsize=self._subscriber_queue_size)
        with self._lock:
            if self._closed:
                subscriber.put_nowait(None)
            else:
                self._subscribers.add(subscriber)
            return subscriber, f"{self.instance_id}:{self._next_id - 1}"

    def unsubscribe(self, subscriber: queue.Queue[StateEvent | None]) -> None:
        with self._lock:
            self._subscribers.discard(subscriber)

    def publish(self, event_type: str, data: Any) -> StateEvent | None:
        with self._lock:
            if self._closed:
                return None
        # Potentially expensive or user-defined copying must not hold the
        # broker lifecycle lock and stall every subscriber or close().
        snapshot = deepcopy(data)
        with self._lock:
            if self._closed:
                return None
            event = StateEvent(
                f"{self.instance_id}:{self._next_id}",
                str(event_type),
                snapshot,
            )
            self._next_id += 1
            self._history.append(event)
            if event.type == "zone_occupancy" and isinstance(snapshot, dict) and snapshot.get("camera_id"):
                camera = str(snapshot["camera_id"])
                self._occupancy[camera] = event
                self._occupancy.move_to_end(camera)
                if len(self._occupancy) > 512:
                    self._occupancy.popitem(last=False)
            elif (event.type == "incident_lifecycle" and isinstance(snapshot, dict)
                  and snapshot.get("zone_alerts") and not snapshot.get("historical")):
                self._zone_alerts.append(StateEvent(event.id, "zone_alert_replay", {
                    key: snapshot[key] for key in (
                        "schema_version", "incident_id", "camera_id", "state", "revision", "zone_alerts",
                    ) if key in snapshot
                }))
            # Deliver while holding the lifecycle lock so close() cannot enqueue
            # its sentinel before an already accepted event.
            for subscriber in tuple(self._subscribers):
                try:
                    subscriber.put_nowait(event)
                except queue.Full:
                    try:
                        subscriber.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        subscriber.put_nowait(event)
                    except queue.Full:
                        pass
        return event

    def events_after(self, event_id: str) -> list[StateEvent] | None:
        sequence = self.sequence(event_id)
        if sequence is None:
            return None
        with self._lock:
            latest = self._next_id - 1
            if sequence > latest:
                return None
            history = list(self._history)
            if history:
                oldest = int(history[0].id.rsplit(":", 1)[1])
                if sequence < oldest - 1:
                    return None
            return [event for event in history if int(event.id.rsplit(":", 1)[1]) > sequence]

    def zone_recovery(self, after: str, through: str) -> list[StateEvent]:
        """Recover zone state at a full snapshot, without duplicating the subscriber queue."""
        start, end = self.sequence(after), self.sequence(through)
        if end is None:
            return []
        with self._lock:
            occupancy = tuple(self._occupancy.values())
            alerts = tuple(self._zone_alerts) if start is not None else ()
        # A newer occupancy for a camera replaces the old one and is already queued.
        result = [event for event in occupancy if int(event.id.rsplit(":", 1)[1]) <= end]
        if start is not None:
            result.extend(event for event in alerts if start < int(event.id.rsplit(":", 1)[1]) <= end)
        return result

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            subscribers = tuple(self._subscribers)
            self._subscribers.clear()
        for subscriber in subscribers:
            try:
                subscriber.put_nowait(None)
            except queue.Full:
                try:
                    subscriber.get_nowait()
                    subscriber.put_nowait(None)
                except (queue.Empty, queue.Full):
                    pass
