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
    max_workers = 4
    backlog_seconds = 0.010
    spare_idle_seconds = 1.0

    def __init__(self) -> None:
        self.lock = threading.Condition()
        self.ready: OrderedDict[OrderedDelivery, float] = OrderedDict()
        self.busy = 0
        self.wait_max_ms: float | None = None
        self.closing = False
        self.threads: list[threading.Thread] = []
        self._watching = False

    def start(self) -> None:
        # Started by the coordinator before routing callbacks.
        with self.lock:
            while len(self.threads) < self.capacity:
                self._spawn(spare=False)

    def _spawn(self, *, spare: bool) -> None:
        thread = threading.Thread(target=self._run, args=(spare,), name="onvif-dispatch", daemon=True)
        thread.start()
        self.threads.append(thread)

    def enqueue(self, owner: OrderedDelivery) -> bool:
        """Under the pool lock, queue a single turn and report worker contention."""
        if owner in self.ready:
            return False
        wait = self.busy + len(self.ready) >= len(self.threads)
        self.ready[owner] = time.monotonic()
        self.lock.notify()
        self._watch_backlog()
        return wait

    def _watch_backlog(self, retry: float = 0.0) -> None:
        # One pool-wide timer, armed only under pressure. Never attach a route
        # to the timer or create a thread on the HTTP receiver's event loop.
        if (
            self.closing or self._watching or not self.ready
            or self.busy < self.capacity or self.busy != len(self.threads)
            or self.busy >= self.max_workers
        ):
            return
        head = next(iter(self.ready))
        delay = max(retry, self.ready[head] + self.backlog_seconds - time.monotonic())
        head.loop.call_soon_threadsafe(head.loop.call_later, delay, self._check_backlog)
        self._watching = True

    def _check_backlog(self) -> None:
        with self.lock:
            self._watching = False
            if self.closing or not self.ready or self.busy < len(self.threads) or self.busy >= self.max_workers:
                return
            if time.monotonic() - next(iter(self.ready.values())) < self.backlog_seconds:
                self._watch_backlog()
                return
            # Lend one slot. If that callback also stalls, its worker re-arms
            # the check for the oldest remaining route before entering user code.
            try:
                self._spawn(spare=True)
            except RuntimeError:
                record_push_count("dispatch_spawn_errors")
                self._watch_backlog(retry=1.0)

    def _run(self, spare: bool) -> None:
        while True:
            with self.lock:
                self.lock.wait_for(
                    lambda: self.ready or self.closing,
                    timeout=self.spare_idle_seconds if spare else None,
                )
                if not self.ready:
                    self.threads.remove(threading.current_thread())
                    return
                owner, ready_at = self.ready.popitem(last=False)
                self.busy += 1
                self.wait_max_ms = max(self.wait_max_ms or 0, (time.monotonic() - ready_at) * 1000)
                owner.running = True
                self._watch_backlog()
            owner.turn()
            del owner

    def close(self) -> None:
        with self.lock:
            self.closing = True
            self.lock.notify_all()


class OrderedDelivery:
    """Receiver threads wake dispatchers directly, with scheduler assistance under pressure."""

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
                return
            wait = self.pool.enqueue(self)
        if wait:
            self.consumer.flow.worker_wait()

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
            wait = False
            with self.pool.lock:
                self.pool.busy -= 1
                self.running = False
                if self.stop.is_set():
                    self._complete()
                elif self.consumer.has_pending():
                    wait = self.pool.enqueue(self)
                elif self.closing or self.error is not None or self.consumer.closed:
                    self._complete()
            if wait:
                self.consumer.flow.worker_wait()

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
