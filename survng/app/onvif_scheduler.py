"""Process-local Push scheduler. No camera I/O runs on its deadline loop."""
from __future__ import annotations

import asyncio
import logging
import queue
import threading
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from typing import Any

from .onvif_dispatch import DispatchPool
from .onvif_push_consumer import receiver_snapshot

_LOG = logging.getLogger("uvicorn.error")


class NotStarted(Exception):
    """No worker received this operation before stop or lease expiry."""


class _Workers:
    """FIFO with one outstanding item per camera per lane, including queued work.

    Executors joined by Python on interpreter exit cannot safely own SDK calls
    which may outlive a bounded shutdown. Retain the listener's daemon policy.
    """

    def __init__(self, name: str, capacity: int) -> None:
        self._slots = asyncio.Semaphore(capacity)
        self._queue: queue.Queue = queue.Queue(maxsize=capacity)
        self._name = name
        self._capacity = capacity
        self._threads: list[threading.Thread] = []
        self._stats_lock = threading.Lock()
        self._busy = 0
        self._wait_max_ms: float | None = None

    def _work(self) -> None:
        while (job := self._queue.get()) is not None:
            future, fn, args, requested_at = job
            if not future.set_running_or_notify_cancel():
                continue
            with self._stats_lock:
                self._busy += 1
                self._wait_max_ms = max(self._wait_max_ms or 0, (time.monotonic() - requested_at) * 1000)
            try:
                future.set_result(fn(*args))
            except BaseException as exc:
                future.set_exception(exc)
            finally:
                with self._stats_lock:
                    self._busy -= 1
                # Do not keep a retired listener alive while waiting for work.
                del job, future, fn, args

    async def _admit(self, cancel: asyncio.Event | None, timeout: float | None) -> None:
        if cancel is not None and cancel.is_set():
            raise NotStarted()
        if not self._slots.locked() or cancel is None:
            await self._slots.acquire()
            return
        # Race only admission. Once handed to a worker, a camera operation
        # must finish before we can release its manager or reuse its slot.
        signal = asyncio.create_task(cancel.wait())
        slot = asyncio.create_task(self._slots.acquire())
        try:
            await asyncio.wait((signal, slot), timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if not slot.done():
                slot.cancel()
                raise NotStarted()
            if cancel.is_set():
                self._slots.release()
                raise NotStarted()
        finally:
            signal.cancel()

    async def run(
        self, fn: Callable, *args: Any, cancel: asyncio.Event | None = None,
        timeout: float | None = None,
    ) -> Any:
        requested_at = time.monotonic()
        await self._admit(cancel, timeout)
        try:
            if len(self._threads) < self._capacity:
                thread = threading.Thread(target=self._work, name=self._name, daemon=True)
                thread.start()
                self._threads.append(thread)
            future: Future = Future()
            self._queue.put_nowait((future, fn, args, requested_at))
            return await asyncio.wrap_future(future)
        finally:
            self._slots.release()

    def close(self) -> None:
        for _ in self._threads:
            self._queue.put(None)

    def utilization(self) -> tuple[int, int, float | None]:
        with self._stats_lock:
            return self._busy, self._capacity, self._wait_max_ms


class PushScheduler:
    """One monotonic timer heap and independent capacity for renewal and delivery."""

    def __init__(self) -> None:
        self.control = _Workers("onvif-control", 2)
        self.renew = _Workers("onvif-renew", 2)
        self.dispatch = DispatchPool()
        self.release = _Workers("onvif-release", 2)
        self.owners = 0

    def close(self) -> None:
        for pool in (self.control, self.renew, self.dispatch, self.release):
            pool.close()


_lock = threading.Lock()
_shared: _Coordinator | None = None


def shared_snapshot() -> dict[str, int | float | bool | None]:
    """Read existing resources only. Wait maxima cover started work on this scheduler."""
    snapshot = receiver_snapshot()
    with _lock:
        owner = _shared
        owners = owner.owners if owner else 0
    stats: dict[str, int | float | bool | None] = {
        **snapshot,
        "scheduler_running": bool(owner and owner.thread.is_alive() and owner.loop.is_running()),
        "scheduler_owners": owners,
        "ready_cameras": 0, "dispatch_busy": 0, "dispatch_capacity": 0, "dispatch_wait_max_ms": None,
        "dispatch_capacity_limit": DispatchPool.max_workers,
    }
    if owner:
        pool = owner.dispatch
        with pool.lock:
            stats.update(
                ready_cameras=len(pool.ready), dispatch_busy=pool.busy,
                dispatch_capacity=len(pool.threads), dispatch_wait_max_ms=pool.wait_max_ms,
            )
    for lane in ("control", "renew", "release"):
        busy, capacity, wait = getattr(owner, lane).utilization() if owner else (0, 0, None)
        stats[f"{lane}_busy"] = busy
        stats[f"{lane}_capacity"] = capacity
        stats[f"{lane}_wait_max_ms"] = wait
    return stats


class _Coordinator(PushScheduler):
    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run, name="onvif-scheduler", daemon=True)
        try:
            self.thread.start()
        except BaseException:
            self.loop.close()
            raise

    def _run(self) -> None:
        try:
            self.loop.run_forever()
        finally:
            self.close()
            self.loop.close()

    def retire(self) -> None:
        global _shared
        with _lock:
            self.owners -= 1
            if not self.owners:
                _shared = None
                self.loop.stop()


class PushJob:
    """Joinable generation, preserving the existing stop ticket and fencing API."""

    def __init__(self, target: Callable[[PushScheduler, asyncio.Event], Awaitable[None]]) -> None:
        self._target = target
        self._done = threading.Event()
        self._stop = asyncio.Event()

    def start(self) -> None:
        global _shared
        with _lock:
            if _shared is None:
                _shared = _Coordinator()
            self._owner = _shared
            self._owner.owners += 1
        self._owner.loop.call_soon_threadsafe(self._launch)

    def _launch(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        try:
            await self._target(self._owner, self._stop)
        except Exception as exc:
            _LOG.error("ONVIF Push generation stopped (%s)", type(exc).__name__)
        finally:
            self._owner.retire()
            self._done.set()

    def wake_stop(self) -> None:
        try:
            self._owner.loop.call_soon_threadsafe(self._stop.set)
        except RuntimeError:
            if not self._done.is_set():
                raise

    def is_alive(self) -> bool:
        return not self._done.is_set()

    def join(self, timeout: float) -> None:
        self._done.wait(timeout)


async def wait_until_signal(signal: asyncio.Event, delay: float) -> bool:
    if delay <= 0:
        return signal.is_set()
    try:
        async with asyncio.timeout(delay):
            await signal.wait()
        return True
    except TimeoutError:
        return False
