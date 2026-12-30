"""Push subscription continuity across application and camera generations."""
from __future__ import annotations

import inspect
import logging
import time
import weakref
import threading
from collections import deque
from typing import Any

from .onvif_inspector import ONVIF_INSPECTOR
from .onvif_push_consumer import PushFlow

LOGGER = logging.getLogger("uvicorn.error")


QUIESCE_SECONDS = 3.0


class PushHandoffBusy(RuntimeError):
    """A compatible callback did not finish before the reload deadline."""


class PushPreflightBusy(PushHandoffBusy):
    """The incumbent still owns every worker and may safely retry."""


class PushHandoff:
    """Fence dispatch to a retiring worker while continuing to receive Push."""

    def __init__(self) -> None:
        self.flow = PushFlow()
        self.stop_reason = "listener_stop"
        self._changed = threading.Condition()
        self._busy = 0
        self._fenced = False
        self.deadline: float | None = None
        self._timed: dict[str, tuple[weakref.ReferenceType, set[str]]] = {}
        self.retry_pending = False
        self._draining = False
        self.pending = False
        self.queue: deque[tuple[str, tuple, dict]] = deque()
        self.transfers = self.dropped = self.timeouts = 0

    def _invoke(self, listener, kind, args, kwargs) -> None:
        ticket = kwargs.pop("_admission", None)
        try:
            result = self._call(listener, kind, args, kwargs)
        except BaseException:
            self.flow.finish(ticket, "discarded_error")
            raise
        self.flow.finish(ticket, "filtered" if result is False else "delivered")

    def _call(self, listener, kind, args, kwargs):
        callback = getattr(listener, kind)
        # Older integrations have a fixed signature. Inspect once per binding,
        # never retry a callback that might already have produced side effects.
        cached = self._timed.get(kind)
        if cached is None or cached[0]() is not callback:
            unsupported = {"received_epoch", "received_monotonic"}
            try:
                parameters = inspect.signature(callback).parameters
                if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
                    unsupported.clear()
                else:
                    unsupported.difference_update(parameters)
            except (TypeError, ValueError):
                pass
            try:
                self._timed[kind] = weakref.ref(callback), unsupported
            except TypeError:
                pass
        else:
            unsupported = cached[1]
        for key in unsupported:
            kwargs.pop(key, None)
        return callback(*args, **kwargs)

    def deliver(self, listener, stop, received_at, kind: str, *args, admission=None, **kwargs) -> None:
        if listener.camera.onvif.transport != "push":
            getattr(listener, kind)(*args, **kwargs)
            return
        with self._changed:
            # During the finite replay the existing receiver queue supplies
            # backpressure. Never let arrivals prolong startup indefinitely.
            kwargs["received_epoch"] = received_at.timestamp()
            while (self._draining or self._fenced) and not stop.is_set():
                self._changed.wait(0.05)
            if stop.is_set():
                self.flow.finish(admission, "discarded_stopped")
                return
            kwargs["_admission"] = admission
            if self.pending:
                # Only normalized transitions and presses need buffering.
                if len(self.queue) >= self.flow.capacity:
                    self.dropped += 1
                    self.flow.finish(admission, "discarded_parked")
                else:
                    self.flow.park(admission)
                    self.queue.append((kind, args, kwargs))
                return
            self._busy += 1
        try:
            self._invoke(listener, kind, args, kwargs)
        finally:
            with self._changed:
                self._busy -= 1
                self._changed.notify_all()

    def pause(self, listener) -> bool:
        # Fence first so a sustained arrival stream cannot starve reload.
        deadline = self.deadline or time.monotonic() + QUIESCE_SECONDS
        with self._changed:
            self._fenced = True
            if not self._changed.wait_for(
                lambda: not self._busy and not self._draining,
                timeout=max(0.0, deadline - time.monotonic()),
            ):
                self.timeouts += 1
                self.release()
                raise PushHandoffBusy(listener.camera.id)
            return True

    def release(self, *, park: bool = False) -> None:
        with self._changed:
            if park:
                self.pending = True
                self.transfers += 1
            self._fenced = False
            self._changed.notify_all()

    def resume(self, listener) -> None:
        # Called by the serialized startup path after motion admission opens.
        # A callback can take worker locks. Never run one under the condition.
        stop = listener._stop
        with self._changed:
            self._draining = True
        try:
            while True:
                with self._changed:
                    if stop.is_set() or not self.queue:
                        return
                    kind, args, kwargs = self.queue.popleft()
                try:
                    self._invoke(listener, kind, args, kwargs)
                except Exception:
                    listener.callback_errors += 1
                    LOGGER.exception("ONVIF handoff callback failed for %s", listener.camera.id)
        finally:
            self.discard()

    def discard(self) -> None:
        with self._changed:
            self.dropped += len(self.queue)
            for _, _, kwargs in self.queue:
                self.flow.finish(kwargs.get("_admission"), "discarded_parked")
            self.queue.clear()
            self.retry_pending = False
            self.pending = False
            self._draining = False
            self._changed.notify_all()


def _bind(worker, listener) -> None:
    listener.camera = worker.camera
    listener.on_motion = worker.handle_motion_event
    listener.on_doorbell = worker.handle_doorbell_press
    worker.lifecycle.onvif = listener


def _compatible(listener, camera, cache_dir) -> bool:
    """Use the same subscription inputs during preflight, transfer and rollback."""
    current = listener.camera
    return (
        current.id == camera.id
        and current.onvif.enabled
        and current.onvif.transport == "push"
        and current.onvif == camera.onvif
        # An alert preference does not change what the ONVIF listener recognizes.
        and current.doorbell.model_dump(exclude={"notify"}) == camera.doorbell.model_dump(exclude={"notify"})
        and listener._cache_dir == cache_dir
    )


class PushContinuity:
    """Own compatible Push listeners between quiesced workers.

    This object belongs to one serialized reload. Only a fully stopped
    generation can be succeeded. Unclaimed sessions stop on every exit.
    """

    def __init__(self, cameras) -> None:
        self.cameras = {camera.id: camera for camera in cameras}
        self._caches: dict[str, Any] = {}
        self.parked: dict[str, Any] = {}
        self._prepared: set[PushHandoff] = set()
        self._retiring: set[PushFlow] = set()
        self._history: dict[str, Any] = {}

    def target(self, cameras, manager) -> None:
        """A rollback must compare the candidate against the recovery config."""
        self.cameras = {camera.id: camera for camera in cameras}
        workers = getattr(manager, "workers", None)
        if isinstance(workers, dict):
            self._caches = {
                key: worker.onvif._cache_dir for key, worker in workers.items()
                if isinstance(getattr(getattr(worker, "onvif", None), "handoff", None), PushHandoff)
            }
        else:
            self._caches = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        for flow in self._retiring:
            flow.reopen()
        self._retiring.clear()
        for bridge in self._prepared:
            bridge.release()
        self._prepared.clear()
        tickets = [(listener, listener.request_stop()) for listener in self.parked.values()]
        for listener, ticket in tickets:
            listener.wait_stopped(1.0, ticket)
        self.parked.clear()

    def _eligible(self, worker):
        listener = getattr(worker, "onvif", None)
        if not isinstance(getattr(listener, "handoff", None), PushHandoff):
            return
        camera = listener.camera
        desired = self.cameras.get(camera.id)
        if desired is None or camera.id in self.parked:
            return
        if _compatible(listener, desired, self._caches.get(camera.id, listener._cache_dir)):
            return listener

    def _drain_replacement(self, worker, deadline: float) -> None:
        listener = getattr(worker, "onvif", None)
        if not isinstance(getattr(listener, "handoff", None), PushHandoff):
            return
        camera = listener.camera
        target = self.cameras.get(camera.id)
        # Removal and explicit disable revoke admission immediately. Only
        # planned edits with a continuing camera can drain to the old target.
        if (
            camera.onvif.transport != "push" or not camera.onvif.enabled
            or target is None or not target.onvif.enabled
            or camera.id in self.parked
        ):
            return
        flow = listener.handoff.flow
        if flow not in self._retiring:
            if not flow.retire(deadline):
                raise PushPreflightBusy(camera.id)
            self._retiring.add(flow)

    def prepare(self, workers) -> None:
        """Before any shutdown, fence the fleet under one common deadline."""
        deadline = time.monotonic() + QUIESCE_SECONDS
        # Drain before fencing compatible sources so their waiting turns
        # cannot consume the workers needed for retirement.
        workers = tuple(workers)
        for worker in workers:
            if self._eligible(worker) is None:
                self._drain_replacement(worker, deadline)
        # Include idle listeners. Startup and MQTT admission are still open
        # until shutdown quiesces both producers.
        for worker in workers:
            listener = self._eligible(worker)
            if listener is None:
                continue
            bridge = listener.handoff
            bridge.deadline = deadline
            try:
                bridge.pause(listener)
                self._prepared.add(bridge)
            except PushHandoffBusy as error:
                raise PushPreflightBusy(listener.camera.id) from error
            finally:
                bridge.deadline = None

    def park(self, worker) -> None:
        listener = self._eligible(worker)
        if listener is None:
            self._drain_replacement(worker, time.monotonic() + QUIESCE_SECONDS)
            original = getattr(worker, "onvif", None)
            if isinstance(getattr(original, "handoff", None), PushHandoff):
                original.handoff.stop_reason = (
                    "planned_edit" if original.handoff.flow in self._retiring else "removed_or_disabled"
                )
            return
        if not listener.running or listener._stop.is_set():
            return
        idle = listener.idle_copy()
        bridge = listener.handoff
        if bridge not in self._prepared:
            bridge.pause(listener)
        self._prepared.discard(bridge)
        bridge.release(park=True)
        camera_id = listener.camera.id
        self.parked[camera_id] = listener
        ingress = getattr(getattr(worker, "motion_runtime", None), "ingress", None)
        if callable(getattr(ingress, "push_history", None)):
            self._history[camera_id] = ingress.push_history()
        _bind(worker, idle)

    def adopt(self, worker) -> None:
        if not self.parked:
            return
        listener = self.parked.get(worker.camera.id)
        if listener is not None and not worker.onvif.running and _compatible(
            listener, worker.onvif.camera, worker.onvif._cache_dir
        ):
            history = self._history.pop(worker.camera.id, None)
            if history is not None:
                worker.motion_runtime.ingress.restore_push_history(history)
            _bind(worker, listener)
            ONVIF_INSPECTOR.register_listener(worker.camera.id, listener)
            del self.parked[worker.camera.id]

    def adopt_all(self, manager, preferences) -> None:
        for camera_id in list(self.parked):
            if not (
                preferences.get("camera_enabled", {}).get(camera_id, True)
                and preferences.get("detection_enabled", {}).get(camera_id, True)
            ):
                continue
            worker = manager.workers.get(camera_id)
            if worker is not None:
                self.adopt(worker)
