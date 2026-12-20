"""Drain scene subject repair jobs on a thread of their own.

A repair computes outside the events lock, in pure Python, so it competes
for the interpreter lock with transactions that hold the events lock. After
each job the worker waits at least as long as the job took, and it takes at
most one job a poll. See docs/engineering/subject-association-gate-and-split.md,
"Drain and its thread".
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

LOGGER = logging.getLogger("uvicorn.error")


class SceneRepairWorker:
    def __init__(
        self,
        events: Any,
        *,
        settings: Callable[[], Any] | None = None,
        poll_seconds: float = 1.0,
        gauge_seconds: float = 60.0,
    ) -> None:
        """``settings`` returns the tracking configuration, read on every poll
        for ``scene_repair_enabled`` and ``scene_repair_max_sightings``."""
        self.events = events
        self.settings = settings
        self.poll_seconds = max(.1, float(poll_seconds))
        self.gauge_seconds = max(1.0, float(gauge_seconds))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lifecycle_lock = threading.Lock()
        self._run_lock = threading.Lock()
        self._next_gauges = 0.0
        self._next_error_log = 0.0

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            thread = threading.Thread(target=self._run, name="survng-scene-repair", daemon=True)
            thread.start()
            self._thread = thread

    def stop(self) -> None:
        with self._lifecycle_lock:
            self._stop.set()
            thread = self._thread
        if thread is not None:
            thread.join(timeout=10.0)
            if thread.is_alive():
                raise RuntimeError("scene repair did not stop; dependencies must remain open")
        with self._lifecycle_lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None

    close = stop

    def run_once(self) -> float:
        """Take at most one due job; return the seconds it took (0 when none was due)."""
        with self._run_lock:
            now = time.monotonic()
            gauges = getattr(self.events, "refresh_scene_repair_gauges", None)
            if callable(gauges) and now >= self._next_gauges:
                self._next_gauges = now + self.gauge_seconds
                gauges()
            repair = getattr(self.events, "repair_pending_scene_subjects", None)
            if not callable(repair):
                return 0.0
            if not self._apply_settings():
                # Off: jobs keep being armed and wait in the table.
                return 0.0
            started = time.monotonic()
            result = repair()
            if not isinstance(result, dict):
                return 0.0
            return time.monotonic() - started

    def _apply_settings(self) -> bool:
        """Pass the current switch and size cap to the store; return whether to drain."""
        tracking = self.settings() if self.settings is not None else None
        enabled = bool(getattr(tracking, "scene_repair_enabled", True))
        configure = getattr(self.events, "configure_scene_repair", None)
        if callable(configure):
            limit = getattr(tracking, "scene_repair_max_sightings", None)
            configure(enabled=enabled,
                      max_sightings=limit if limit is not None else getattr(self.events, "_scene_repair_max_sightings", 5000))
        return enabled

    def _log_failure(self) -> None:
        now = time.monotonic()
        if now >= self._next_error_log:
            self._next_error_log = now + 60.0
            LOGGER.exception("scene subject repair failed; the job is retried with backoff")

    def _run(self) -> None:
        while not self._stop.is_set():
            busy = 0.0
            started = time.monotonic()
            try:
                busy = self.run_once()
            except Exception:
                busy = time.monotonic() - started
                self._log_failure()
            self._stop.wait(max(self.poll_seconds, busy))
