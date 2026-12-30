from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass
from typing import Iterable, Mapping, Protocol

from .config import CameraTransitionRoute


@dataclass(frozen=True, slots=True)
class DetectionWatch:
    """A bounded opportunity to verify motion on the next camera in a route."""

    source_camera_id: str
    target_camera_id: str
    source_event_id: int
    source_event_at: float
    eligible_at: float
    expires_at: float
    route_name: str
    labels: tuple[str, ...]
    route_path: tuple[str, ...] = ()
    origin_camera_id: str = ""
    origin_event_id: int = 0

    def as_dict(self) -> dict[str, object]:
        return {
            "source_camera_id": self.source_camera_id,
            "target_camera_id": self.target_camera_id,
            "source_event_id": self.source_event_id,
            "source_event_at": self.source_event_at,
            "eligible_at": self.eligible_at,
            "expires_at": self.expires_at,
            "route_name": self.route_name,
            "labels": list(self.labels),
            # Keep the complete path, including this watch's target.  A
            # confirmation on that target can safely continue forward, but
            # must never re-enter a camera already visited by this occurrence.
            "route_path": list(self.route_path),
            "origin_camera_id": self.origin_camera_id,
            "origin_event_id": self.origin_event_id,
        }


class RouteWatchProvider(Protocol):
    def __call__(
        self, camera_id: str, captured_at: float, requested: DetectionWatch | None = None, /
    ) -> DetectionWatch | None: ...


class RouteDetectionWatch:
    """Turns confirmed object incidents into short downstream verification windows.

    Watches are deliberately advisory.  A match may cause object analysis to run,
    but it never makes motion or an object eligible by itself.  A downstream
    incident opens the next set of windows, so configured routes naturally form a
    bounded chain without recursively predicting an entire path.
    """

    def __init__(
        self,
        routes: Iterable[CameraTransitionRoute] = (),
        *,
        maximum_watches: int = 4096,
        maximum_route_hops: int = 16,
    ) -> None:
        self._lock = threading.Lock()
        self._set_routes(routes)
        self._maximum_watches = max(16, int(maximum_watches))
        self._maximum_route_hops = max(1, int(maximum_route_hops))
        self._watches: list[DetectionWatch] = []
        self._consumed: deque[DetectionWatch] = deque(maxlen=self._maximum_watches)
        self._observed_events: set[tuple[str, int]] = set()
        self._observed_order: deque[tuple[str, int]] = deque()
        self._counters = {
            "opened": 0,
            "matched": 0,
            "consumed": 0,
            "expired": 0,
            "overflowed": 0,
            "lineage_blocked": 0,
            "hop_limit_reached": 0,
        }

    def _set_routes(self, routes: Iterable[CameraTransitionRoute]) -> None:
        self._routes = tuple(route for route in routes if route.enabled)
        self._inbound_targets = frozenset(
            {route.to_camera for route in self._routes}
            | {route.from_camera for route in self._routes if route.bidirectional}
        )

    def is_inbound_target(self, camera_id: str) -> bool:
        """Keep pre-roll for configured targets even before a watch opens."""
        with self._lock:
            return camera_id in self._inbound_targets

    def reconfigure(self, routes: Iterable[CameraTransitionRoute]) -> None:
        routes = tuple(routes)
        with self._lock:
            if tuple(route for route in routes if route.enabled) == self._routes:
                # Another detector setting changed: open watches stay valid.
                return
            self._set_routes(routes)
            self._watches.clear()
            self._consumed.clear()
            self._observed_events.clear()
            self._observed_order.clear()

    def _remember_source(self, key: tuple[str, int]) -> bool:
        if key in self._observed_events:
            return False
        self._observed_events.add(key)
        self._observed_order.append(key)
        while len(self._observed_order) > self._maximum_watches * 8:
            self._observed_events.discard(self._observed_order.popleft())
        return True

    def withdraw_source(self, camera_id: str, event_id: int) -> None:
        """Retire this hop even if publication is delayed or its target reopens."""
        key = (camera_id, event_id)
        with self._lock:
            self._remember_source(key)
            self._watches = [w for w in self._watches if (w.source_camera_id, w.source_event_id) != key]
            self._consumed = deque(
                (w for w in self._consumed if (w.source_camera_id, w.source_event_id) != key),
                maxlen=self._maximum_watches,
            )

    def observe_incident(
        self,
        *,
        camera_id: str,
        event_id: int,
        event_at: float,
        objects: Iterable[Mapping[str, object]],
        route_path: Iterable[str] = (),
        origin_camera_id: str = "",
        origin_event_id: int = 0,
    ) -> tuple[DetectionWatch, ...]:
        labels = tuple(sorted({
            str(item.get("label") or "").strip().lower()
            for item in objects
            if str(item.get("label") or "").strip()
        }))
        if not labels or not camera_id or event_id <= 0:
            return ()
        key = (camera_id, int(event_id))
        with self._lock:
            if not self._remember_source(key):
                return ()
            path = tuple(
                value
                for value in (str(item).strip() for item in route_path)
                if value
            )
            if len(path) != len(set(path)):
                # A repeated camera means the lineage is already cyclic.  Do
                # not let malformed or legacy provenance extend that loop.
                self._counters["lineage_blocked"] += 1
                return ()
            if path and camera_id in path and path[-1] != camera_id:
                # A malformed/restored path has already looped back to this
                # camera.  Do not let incomplete provenance restart a cycle.
                self._counters["lineage_blocked"] += 1
                return ()
            if not path or path[-1] != camera_id:
                path = (*path, camera_id)
            if len(path) >= self._maximum_route_hops:
                self._counters["hop_limit_reached"] += 1
                return ()
            origin_camera = str(origin_camera_id or camera_id).strip()
            origin_event = int(origin_event_id or event_id)
            created: list[DetectionWatch] = []
            for route in self._routes:
                target = ""
                if route.from_camera == camera_id:
                    target = route.to_camera
                elif route.bidirectional and route.to_camera == camera_id:
                    target = route.from_camera
                if not target:
                    continue
                if target in path:
                    self._counters["lineage_blocked"] += 1
                    continue
                created.append(DetectionWatch(
                    source_camera_id=camera_id,
                    target_camera_id=target,
                    source_event_id=int(event_id),
                    source_event_at=float(event_at),
                    eligible_at=float(event_at) + float(route.min_seconds),
                    expires_at=float(event_at) + float(route.max_seconds),
                    route_name=route.name or f"{camera_id} → {target}",
                    labels=labels,
                    route_path=(*path, target),
                    origin_camera_id=origin_camera,
                    origin_event_id=origin_event,
                ))
            self._watches.extend(created)
            self._counters["opened"] += len(created)
            self._trim(float(event_at))
            return tuple(created)

    def is_active(self, watch: DetectionWatch, now: float) -> bool:
        """A future window is retryable, a consumed or replaced instance is not."""
        with self._lock:
            return watch.expires_at >= now and any(item is watch for item in self._watches)

    def match(
        self,
        camera_id: str,
        captured_at: float,
        requested: DetectionWatch | None = None,
    ) -> DetectionWatch | None:
        """Match live motion or revalidate the exact watch that requested a replay."""
        when = float(captured_at)
        with self._lock:
            self._trim(when)
            matches = [
                watch
                for watch in self._watches
                if watch.target_camera_id == camera_id
                and watch.eligible_at <= when <= watch.expires_at
                and (requested is None or watch is requested)
            ]
            if not matches:
                return None
            # Prefer the most recent confirmed upstream evidence.  Matching is
            # intentionally non-consuming because EMA persistence spans samples.
            self._counters["matched"] += 1
            return max(matches, key=lambda watch: watch.source_event_at)

    def consume(self, camera_id: str, source_event_id: int) -> bool:
        """Consume one target/event watch after its verification is reserved."""
        with self._lock:
            before = len(self._watches)
            self._watches = [
                watch
                for watch in self._watches
                if not (
                    watch.target_camera_id == camera_id
                    and watch.source_event_id == int(source_event_id)
                )
            ]
            consumed = len(self._watches) < before
            if consumed:
                self._counters["consumed"] += 1
            return consumed

    def consume_origin(
        self,
        target_camera_id: str,
        origin_camera_id: str,
        origin_event_id: int,
    ) -> tuple[DetectionWatch, ...]:
        """Consume every alternate path after one target incident is admitted."""
        target = str(target_camera_id)
        origin_camera = str(origin_camera_id)
        origin_event = int(origin_event_id)
        with self._lock:
            consumed = tuple(
                watch
                for watch in self._watches
                if watch.target_camera_id == target
                and watch.origin_camera_id == origin_camera
                and watch.origin_event_id == origin_event
            )
            if not consumed:
                return ()
            consumed_ids = {id(watch) for watch in consumed}
            self._watches = [
                watch for watch in self._watches if id(watch) not in consumed_ids
            ]
            self._counters["consumed"] += len(consumed)
            self._consumed.extend(consumed)
            return consumed

    def reopen_origin(
        self, target_camera_id: str, origin_camera_id: str, origin_event_id: int, *, now: float,
    ) -> tuple[DetectionWatch, ...]:
        """A withdrawn provisional decision releases only its original, still-live windows."""
        with self._lock:
            restored = []
            for _ in range(len(self._consumed)):
                watch = self._consumed.popleft()
                if watch.expires_at < now:
                    continue
                if (watch.target_camera_id, watch.origin_camera_id, watch.origin_event_id) == (
                    target_camera_id, origin_camera_id, origin_event_id,
                ):
                    restored.append(watch)
                else:
                    self._consumed.append(watch)
            self._watches.extend(restored)
            self._trim(now)
            return tuple(restored)

    def snapshot(self, now: float) -> tuple[dict[str, object], ...]:
        with self._lock:
            self._trim(float(now))
            return tuple(watch.as_dict() for watch in self._watches)

    def status(self, now: float) -> dict[str, object]:
        with self._lock:
            self._trim(float(now))
            return {
                **self._counters,
                "active": len(self._watches),
                "watches": tuple(watch.as_dict() for watch in self._watches),
            }

    def _trim(self, now: float) -> None:
        before = len(self._watches)
        self._watches = [watch for watch in self._watches if watch.expires_at >= now]
        self._counters["expired"] += before - len(self._watches)
        if len(self._watches) > self._maximum_watches:
            self._counters["overflowed"] += len(self._watches) - self._maximum_watches
            self._watches = self._watches[-self._maximum_watches :]
