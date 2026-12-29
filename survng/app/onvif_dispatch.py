"""Thread-safe ready list for ordered Push callback batches."""
from __future__ import annotations

import asyncio
import threading
import time
from collections import OrderedDict
from collections.abc import Callable

from .onvif_push_consumer import PushConsumer, record_push_count


class DispatchPool:
    """The ready list contains cameras, never their events. One turn per batch."""

    capacity = 2

    def __init__(self) -> None:
        self.lock = threading.Condition()
        self.ready: OrderedDict[OrderedDelivery, float] = OrderedDict()
        self.busy = 0
        self.wait_max_ms: float | None = None
        self.closing = False
        self.threads: list[threading.Thread] = []

    def start(self) -> None:
        # Started by the coordinator before routing callbacks.
        while len(self.threads) < self.capacity:
            thread = threading.Thread(target=self._run, name="onvif-dispatch", daemon=True)
            thread.start()
            self.threads.append(thread)

    def _run(self) -> None:
        while True:
            with self.lock:
                self.lock.wait_for(lambda: self.ready or self.closing)
                if not self.ready:
                    return
                owner, ready_at = self.ready.popitem(last=False)
                self.busy += 1
                self.wait_max_ms = max(self.wait_max_ms or 0, (time.monotonic() - ready_at) * 1000)
                owner.running = True
            owner.turn()
            del owner

    def close(self) -> None:
        with self.lock:
            self.closing = True
            self.lock.notify_all()


class OrderedDelivery:
    """Receiver threads wake a dispatcher directly. Only completion wakes the timer loop."""

    def __init__(
        self, consumer: PushConsumer, pool: DispatchPool, deliver: Callable,
        generation: int, stop: threading.Event, stopped: asyncio.Event,
    ) -> None:
        self.consumer = consumer
        self.pool = pool
        self.deliver = deliver
        self.generation = generation
        self.stop = stop
        self.stopped = stopped
        self.loop = asyncio.get_running_loop()
        self.finished = asyncio.Event()
        self.running = False
        self.closing = False
        self.done = False
        self.error: Exception | None = None

    def start(self) -> None:
        self.pool.start()
        self.consumer.set_wakeup(self.wake)
        self._watcher = asyncio.create_task(self._watch_stop())

    async def _watch_stop(self) -> None:
        # A failed or detached receiver cannot guarantee a second wakeup.
        await self.stopped.wait()
        self.wake()

    def _complete(self) -> None:
        self.done = True
        self.pool.ready.pop(self, None)
        self.loop.call_soon_threadsafe(self.finished.set)

    def wake(self) -> None:
        with self.pool.lock:
            if self.running or self.done:
                return
            if self.stop.is_set():
                self._complete()
            else:
                self.pool.ready.setdefault(self, time.monotonic())
                self.pool.lock.notify()

    def turn(self) -> None:
        try:
            if not self.stop.is_set():
                batch = self.consumer.receive(0)
                if batch:
                    self.deliver(batch, self.generation, self.stop)
        except Exception as exc:
            self.error = exc
            record_push_count("dispatch_errors")
        finally:
            # A concurrent arrival during the turn has already entered the
            # bounded consumer queue. Recheck it under the same lock as wake.
            with self.pool.lock:
                self.pool.busy -= 1
                self.running = False
                if self.stop.is_set():
                    self._complete()
                elif self.consumer.has_pending():
                    self.pool.ready[self] = time.monotonic()
                    self.pool.lock.notify()
                elif self.closing or self.error is not None or self.consumer.closed:
                    self._complete()

    async def finish(self) -> None:
        self.consumer.set_deadline(float("-inf"))
        with self.pool.lock:
            self.closing = True
            if not self.done and not self.running and not self.consumer.has_pending():
                self._complete()
        await self.finished.wait()
        self._watcher.cancel()
        self.consumer.set_wakeup(None)
        if self.error is not None:
            raise self.error
