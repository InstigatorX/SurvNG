"""Bounded, owner-only timing for infrequent retention work."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager


class RetentionSample:
    """Accumulate fixed stages locally, including repeated probes within a batch."""

    def __init__(self, clock_ns: Callable[[], int]) -> None:
        self.clock_ns = clock_ns
        self.elapsed: dict[str, int] = {}
        self.invalid = False

    @contextmanager
    def stage(self, name: str) -> Iterator[None]:
        try:
            started = self.clock_ns() if not self.invalid else None
        except Exception:
            self.invalid = True
            started = None
        try:
            yield
        finally:
            if started is not None:
                try:
                    self.elapsed[name] = self.elapsed.get(name, 0) + (self.clock_ns() - started)
                except Exception:
                    self.invalid = True


class RetentionTiming:
    """Keep coherent last and peak samples across infrequent retention runs."""

    def __init__(self) -> None:
        self.clock_ns = time.perf_counter_ns
        self._lock = threading.Lock()
        self._counts = dict(attempts=0, failed=0, cancelled=0, metric_failures=0)
        self._samples: dict[str, dict[str, float]] = {}

    @contextmanager
    def run(
        self, cancelled: Callable[[BaseException | None], bool] | None = None,
    ) -> Iterator[RetentionSample]:
        sample = RetentionSample(self.clock_ns)
        try:
            with sample.stage("total_ms"):
                yield sample
        except BaseException as error:
            self._finish(sample, cancelled, error)
            raise
        else:
            self._finish(sample, cancelled, None)

    def _finish(
        self, sample: RetentionSample, cancelled: Callable[[BaseException | None], bool] | None,
        error: BaseException | None,
    ) -> None:
        # Never replace an operation's result or exception with a diagnostic failure.
        try:
            stopped = int(cancelled is not None and cancelled(error))
            failed = int(error is not None and not stopped)
            row = {k: round(v / 1_000_000, 3) for k, v in sample.elapsed.items()}
            row.update(at_epoch_seconds=time.time(), failed=failed, cancelled=stopped)
            with self._lock:
                self._counts["attempts"] += 1
                self._counts["failed"] += failed
                self._counts["cancelled"] += stopped
                if sample.invalid:
                    self._counts["metric_failures"] += 1
                    self._samples.pop("last", None)
                    return
                self._samples["last"] = row
                if "slowest" not in self._samples or row["total_ms"] > self._samples["slowest"]["total_ms"]:
                    self._samples["slowest"] = row
        except Exception:
            with self._lock:
                self._counts["metric_failures"] += 1
                self._samples.pop("last", None)

    def snapshot(self) -> dict:
        with self._lock:
            return {**self._counts, **{k: dict(row) for k, row in self._samples.items()}}
