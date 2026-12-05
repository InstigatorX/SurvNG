"""Tracking-capacity history for Health, without rescanning a week per refresh.

Reading seven days of tracking attempts scans every event's objects_json in
that window; on a live system with ~13k events that read took 2.3 s alone and
~7.9 s under load. The attempts barely change once written, so this keeps the
window's samples in memory and re-reads only the most recent hours on each
refresh. A full re-scan, off the caller's thread, picks up late evidence
updates and retention deletes of older events.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Callable

from .event_store.store import (
    TrackingCapacitySample,
    _utc_now,
    tracking_capacity_series,
)

LOGGER = logging.getLogger(__name__)

SHORT_HOURS = 2
SHORT_BUCKET_MINUTES = 1
LONG_HOURS = 168
LONG_BUCKET_MINUTES = 15


class _SourceState:
    """Samples of one event store; its lock serializes that store's reads."""

    def __init__(self, source: object) -> None:
        self.source = source
        self.lock = threading.Lock()
        self.samples: list[TrackingCapacitySample] = []
        self.loaded = False
        self.rescan_due_at = 0.0
        self.rescan_running = False


class TrackingCapacityHistory:
    """Short and long tracking-capacity series for the current event store.

    Samples are partitioned by their created_at text, as the store's query
    filters them: each refresh drops the samples at or after the overlap
    cutoff and reads that range again, so a status written up to
    ``overlap_hours`` after its event was created is always current. Older
    changes appear after the next full re-scan, at most ``rescan_seconds``
    later. Replacing the event store starts a new state; a read still running
    for the replaced store never blocks or updates it.
    """

    def __init__(
        self,
        *,
        overlap_hours: float = 2.0,
        rescan_seconds: float = 3600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._overlap = timedelta(hours=float(overlap_hours))
        self._rescan_seconds = float(rescan_seconds)
        self._clock = clock
        self._lock = threading.Lock()  # guards _state and _closed only
        self._state: _SourceState | None = None
        self._closed = False

    def series(
        self, event_store: Any, *, camera_id: str = "", now: datetime | None = None
    ) -> dict[str, list[dict[str, Any]]]:
        current = _utc_now(now)
        window_start = (current - timedelta(hours=LONG_HOURS)).isoformat()
        with self._lock:
            if self._state is None or self._state.source is not event_store:
                self._state = _SourceState(event_store)
            state = self._state
        start_rescan = False
        # Concurrent camera scopes of one store share its initial scan.
        with state.lock:
            if not state.loaded:
                state.samples = list(
                    event_store.tracking_capacity_samples(since=window_start)
                )
                state.loaded = True
                state.rescan_due_at = self._clock() + self._rescan_seconds
            else:
                cutoff = (current - self._overlap).isoformat()
                recent = event_store.tracking_capacity_samples(since=cutoff)
                state.samples = [
                    sample
                    for sample in state.samples
                    if window_start <= sample.created_at < cutoff
                ] + list(recent)
                if (
                    not self._closed
                    and not state.rescan_running
                    and self._clock() >= state.rescan_due_at
                ):
                    state.rescan_running = True
                    start_rescan = True
            samples = state.samples
        if start_rescan:
            self._start_rescan(state, window_start)
        short_start = (current - timedelta(hours=SHORT_HOURS)).isoformat()
        scoped = [
            sample
            for sample in samples
            if sample.created_at >= window_start
            and (not camera_id or sample.camera_id == camera_id)
        ]
        return {
            "short": tracking_capacity_series(
                (sample for sample in scoped if sample.created_at >= short_start),
                hours=SHORT_HOURS,
                bucket_minutes=SHORT_BUCKET_MINUTES,
                now=current,
            ),
            "long": tracking_capacity_series(
                scoped,
                hours=LONG_HOURS,
                bucket_minutes=LONG_BUCKET_MINUTES,
                now=current,
            ),
        }

    def close(self) -> None:
        with self._lock:
            self._closed = True

    def reopen(self) -> None:
        with self._lock:
            self._closed = False

    def _start_rescan(self, state: _SourceState, window_start: str) -> None:
        try:
            threading.Thread(
                target=self._rescan,
                args=(state, window_start),
                name="survng-tracking-history-rescan",
                daemon=True,
            ).start()
        except BaseException:
            with state.lock:
                state.rescan_running = False
            raise

    def _rescan(self, state: _SourceState, window_start: str) -> None:
        try:
            samples: list[TrackingCapacitySample] | None = list(
                state.source.tracking_capacity_samples(since=window_start)  # type: ignore[attr-defined]
            )
        except Exception:
            LOGGER.exception(
                "could not re-scan tracking-capacity history; keeping the current samples"
            )
            samples = None
        with state.lock:
            state.rescan_running = False
            state.rescan_due_at = self._clock() + self._rescan_seconds
            if samples is None or self._closed:
                return
            # The scan is complete up to when it ran; the next refresh re-reads
            # the overlap window and adds anything written since. A replaced
            # store's state is simply no longer read.
            state.samples = samples
