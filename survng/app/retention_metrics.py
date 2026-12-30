"""Bounded, owner-only timing for infrequent retention work."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from copy import deepcopy
from typing import Any

LOGGER = logging.getLogger(__name__)


class DatabaseRetentionTiming:
    """Correlate the existing checkpoint worker with one retention run.

    Only the worker updates pass observations. The retention thread records
    batches after releasing the event and writer locks. Never hold this lock
    across SQLite work or a wait for the other thread.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._run: dict[str, Any] | None = None
        self._last_pass: dict[str, Any] | None = None
        self._started: float | None = None
        self._timed_out: threading.Event | None = None
        self._late_pass: dict[str, Any] | None = None
        self._warned = False

    def start_run(self) -> None:
        with self._lock:
            self._timed_out = None
            self._late_pass = None
            self._run = dict(
                requests=0, declined=0, interrupted_waits=0, wait_timeouts=0,
                max_wait_ms=0.0, last_timeout_at_epoch_seconds=None,
                passes=0, requested_passes=0, failed_passes=0, unknown_passes=0,
                incomplete_passes=0, max_backlog_frames=None, slowest_pass=None,
                stages={}, metric_failures=0,
            )

    def snapshot(self, *, finish: bool = False) -> dict[str, Any] | None:
        with self._lock:
            if finish:
                result, self._run = self._run, None
                return result
            return deepcopy(self._run)

    def late_pass(self) -> dict[str, Any] | None:
        with self._lock:
            return None if self._late_pass is None else dict(self._late_pass)

    @contextmanager
    def _record(self) -> Iterator[None]:
        # Neither a metrics fault nor a diagnostic clock failure may turn a
        # committed delete into a failure or disable the checkpoint worker.
        with self._lock:
            try:
                yield
            except Exception as error:
                if self._run is not None:
                    self._run["metric_failures"] += 1
                if not self._warned:
                    self._warned = True
                    LOGGER.warning("Retention timing unavailable (%s)", type(error).__name__)

    def start_pass(self) -> None:
        with self._record():
            self._started = time.monotonic()

    def end_pass(self, done: threading.Event | None, frames: tuple[int, int] | None) -> None:
        with self._record():
            started, self._started = self._started, None
            if started is None:
                return
            logged, copied = frames if frames is not None else (-1, -1)
            known = 0 <= copied <= logged
            sample = dict(
                at_epoch_seconds=time.time(), duration_ms=round((time.monotonic() - started) * 1000, 3),
                requested=int(done is not None), failed=int(frames is None),
                logged_frames=logged if known else None, copied_frames=copied if known else None,
                backlog_frames=logged - copied if known else None,
            )
            self._last_pass = sample
            run = self._run
            if done is not None and done is self._timed_out:
                # A final timeout can outlive the run. Preserve its result
                # separately without mutating the published run summary.
                self._timed_out = None
                if run is None:
                    self._late_pass = sample
            if run is None:
                return
            run["passes"] += 1
            run["requested_passes"] += int(done is not None)
            if frames is None:
                run["failed_passes"] += 1
            elif not known:
                run["unknown_passes"] += 1
            else:
                run["incomplete_passes"] += int(logged > copied)
                run["max_backlog_frames"] = max(run["max_backlog_frames"] or 0, logged - copied)
            if run["slowest_pass"] is None or sample["duration_ms"] > run["slowest_pass"]["duration_ms"]:
                run["slowest_pass"] = sample
            for stage in run["stages"].values():
                peak = stage.get("peak_commit")
                if peak is not None and peak["next_pass"] is None:
                    peak["next_pass"] = sample

    def request(self, outcome: str, started: float, done: threading.Event | None = None) -> None:
        with self._record():
            run = self._run
            if run is None:
                return
            run["requests"] += 1
            if outcome == "declined":
                run["declined"] += 1
                return
            elapsed = round((time.monotonic() - started) * 1000, 3)
            run["max_wait_ms"] = max(run["max_wait_ms"], elapsed)
            if outcome == "timeout":
                self._timed_out = done
                run["wait_timeouts"] += 1
                run["last_timeout_at_epoch_seconds"] = time.time()
            elif outcome == "interrupted":
                run["interrupted_waits"] += 1

    def batch(
        self, stage: str, changes: int, since_request: int, commit_ms: float,
        writer_hold_ms: float, statements_ms: float, slow_ms: float,
    ) -> None:
        with self._record():
            if self._run is None:
                return
            row = self._run["stages"].setdefault(stage, dict(batches=0, slow_holds=0, max_hold_ms=0.0))
            row["batches"] += 1
            row["slow_holds"] += int(writer_hold_ms >= slow_ms)
            row["max_hold_ms"] = max(row["max_hold_ms"], round(writer_hold_ms, 3))
            if "peak_commit" not in row or round(commit_ms, 3) > row["peak_commit"]["commit_ms"]:
                row["peak_commit"] = dict(
                    at_epoch_seconds=time.time(), commit_ms=round(commit_ms, 3),
                    writer_hold_ms=round(writer_hold_ms, 3), statements_ms=round(statements_ms, 3),
                    changes=changes, changes_since_request=since_request,
                    worker_active=int(self._started is not None), last_pass=self._last_pass, next_pass=None,
                )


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
