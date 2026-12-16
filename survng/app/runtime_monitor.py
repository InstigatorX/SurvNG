from __future__ import annotations

import logging
from datetime import datetime, timezone
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator

from .inference_lifecycle import InferenceLifecycle
from .process_memory import (
    AllocatorMemoryTrimmer,
    process_memory_status,
    process_memory_status_for_pid,
)
from .state_events import StateEventBroker
from .telemetry_store import (
    CameraTelemetryBucket,
    SystemTelemetryBucket,
    TelemetryStore,
)
from .telemetry_diagnostics import DiagnosticTelemetryController


LOGGER = logging.getLogger("uvicorn.error")


class OperationalTelemetryCollector:
    """Convert cumulative runtime status into compact interval metrics."""

    def __init__(self) -> None:
        self._camera_counters: dict[str, dict[str, int]] = {}
        self._system_counters: dict[str, int] = {}
        self._system_initialized = False

    @staticmethod
    def _delta(current: int, previous: int | None) -> int:
        if previous is None:
            return 0
        return max(0, current - previous) if current >= previous else max(0, current)

    def collect(
        self,
        statuses: list[dict[str, Any]],
        *,
        sampled_at: datetime,
        process_memory: dict[str, Any],
        worker_memory: dict[str, Any],
        system_runtime: dict[str, Any],
        detector_runtime: dict[str, Any],
    ) -> tuple[SystemTelemetryBucket, list[CameraTelemetryBucket]]:
        detector_workers = detector_runtime.get("workers")
        worker_rows = detector_workers if isinstance(detector_workers, list) else []
        system_current: dict[str, int] = {}
        for position, worker in enumerate(worker_rows):
            if not isinstance(worker, dict):
                continue
            worker_id = str(worker.get("index") or position + 1)
            system_current[f"requests:{worker_id}"] = int(
                worker.get("total_inferences") or 0
            )
            system_current[f"failures:{worker_id}"] = int(
                worker.get("failed_inferences") or 0
            )
        if not system_current:
            system_current = {
                "requests:aggregate": int(
                    detector_runtime.get("total_inferences") or 0
                ),
                "failures:aggregate": int(
                    detector_runtime.get("failed_inferences") or 0
                ),
            }
        deltas = {
            key: (
                self._delta(value, self._system_counters.get(key))
                if key in self._system_counters or not self._system_initialized
                else max(0, value)
            )
            for key, value in system_current.items()
        }
        self._system_counters = system_current
        self._system_initialized = True
        system_deltas = {
            "detector_requests": sum(
                value for key, value in deltas.items() if key.startswith("requests:")
            ),
            "detector_failures": sum(
                value for key, value in deltas.items() if key.startswith("failures:")
            ),
        }
        system = SystemTelemetryBucket(
            sampled_at=sampled_at,
            cpu_load_percent=_finite_float(system_runtime.get("cpu_load_percent")),
            memory_used_percent=_finite_float(system_runtime.get("memory_used_percent")),
            application_rss_bytes=int(process_memory.get("rss_bytes") or 0),
            worker_rss_bytes=int(worker_memory.get("total_rss_bytes") or 0),
            inference_ms=_finite_float(system_runtime.get("inference_ms")),
            detection_fps=_finite_float(detector_runtime.get("detection_fps")),
            **system_deltas,
        )
        cameras: list[CameraTelemetryBucket] = []
        current_ids: set[str] = set()
        for status in statuses:
            camera_id = str(status.get("id") or "")
            if not camera_id:
                continue
            current_ids.add(camera_id)
            lifecycle = status.get("lifecycle") or {}
            capture = status.get("capture_stats") or {}
            live = capture.get("live") or {}
            main = capture.get("main") or {}
            motion = status.get("motion_qualification") or {}
            analysis = motion.get("analysis_runtime") or {}
            event_runtime = motion.get("event_runtime") or {}
            episode = event_runtime.get("episode") or {}
            decisions = episode.get("decision_counts") or {}
            tracking = status.get("object_tracking") or {}
            counters = {
                "capture_interruptions": int(live.get("read_failures") or 0)
                + int(live.get("open_failures") or 0)
                + int(main.get("read_failures") or 0)
                + int(main.get("open_failures") or 0),
                "ema_frames_sampled": int(analysis.get("frames_sampled") or 0),
                "ema_frames_superseded": int(motion.get("analysis_frames_dropped") or 0),
                "ema_credible_episodes": int(decisions.get("request_reserved") or 0),
                "object_checks_admitted": int(decisions.get("request_admitted") or 0),
                "object_checks_completed": int(decisions.get("request_completed") or 0),
                "object_check_failures": int(decisions.get("detector_failed") or 0),
                "tracking_requested": int(tracking.get("capacity_requests") or 0),
                "tracking_delayed": int(tracking.get("capacity_waits") or 0),
                "tracking_skipped": int(tracking.get("capacity_timeouts") or 0),
            }
            previous = self._camera_counters.get(camera_id, {})
            deltas = {
                key: self._delta(value, previous.get(key))
                for key, value in counters.items()
            }
            self._camera_counters[camera_id] = counters
            expected = bool(status.get("expected_enabled", lifecycle.get("enabled", True)))
            raw_frame_age = status.get("last_frame_age_seconds")
            frame_age = _finite_float(raw_frame_age)
            fresh = raw_frame_age is None or (frame_age is not None and frame_age <= 5.0)
            cameras.append(
                CameraTelemetryBucket(
                    sampled_at=sampled_at,
                    camera_id=camera_id,
                    expected=float(expected),
                    available=float(expected and bool(status.get("connected")) and fresh),
                    live_fps=float(live.get("fps") or 0.0),
                    main_fps=float(main.get("fps") or 0.0),
                    **deltas,
                )
            )
        self._camera_counters = {
            key: value for key, value in self._camera_counters.items() if key in current_ids
        }
        return system, cameras


def _finite_float(value: object) -> float | None:
    try:
        numeric = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return numeric if numeric == numeric and abs(numeric) != float("inf") else None


def system_memory_usage() -> tuple[int, int, float]:
    """Return host memory totals without coupling callers to /proc parsing."""
    values: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            key, raw = line.split(":", 1)
            values[key] = int(raw.strip().split()[0]) * 1024
    except (OSError, ValueError, IndexError):
        return 0, 0, 0.0
    total = values.get("MemTotal", 0)
    available = values.get("MemAvailable", values.get("MemFree", 0))
    used = max(0, total - available)
    return total, used, round((used / total) * 100.0, 1) if total else 0.0


def process_rss_bytes() -> int:
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


class ApplicationRuntimeMonitor:
    """Own periodic camera-state publication and runtime memory maintenance.

    The monitor is the sole owner of its thread and allocator-reclamation state.
    Camera status is supplied as a snapshot boundary so the monitor observes the
    application without taking ownership of camera or recorder lifecycles.
    """

    def __init__(
        self,
        *,
        inference: InferenceLifecycle,
        telemetry_store: TelemetryStore | None = None,
        sample_database_sizes: Callable[[float], None] | None = None,
        state_events: StateEventBroker,
        camera_statuses: Callable[[], list[dict[str, Any]]],
        reap_detection_stops: Callable[[], None] | None = None,
        storage_status: Callable[[], dict[str, Any]] | None = None,
        camera_startup_status: Callable[[], dict[str, Any]] | None = None,
        sample_interval_seconds: float = 60.0,
        poll_interval_seconds: float = 1.0,
        memory_trimmer: AllocatorMemoryTrimmer | None = None,
    ) -> None:
        self._inference = inference
        self._telemetry_store = telemetry_store
        self._sample_database_sizes = sample_database_sizes
        self._telemetry_collector = OperationalTelemetryCollector()
        self._diagnostics = (
            DiagnosticTelemetryController(telemetry_store)
            if telemetry_store is not None
            else None
        )
        self._state_events = state_events
        self._camera_statuses = camera_statuses
        self._reap_detection_stops = reap_detection_stops
        self._storage_status = storage_status or (lambda: {})
        self._camera_startup_status = camera_startup_status or (lambda: {"complete": True})
        self._sample_interval_seconds = max(0.01, float(sample_interval_seconds))
        self._poll_interval_seconds = max(0.01, float(poll_interval_seconds))
        self._memory_trimmer = memory_trimmer or AllocatorMemoryTrimmer()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lifecycle_lock = threading.Lock()
        self._last_diagnostic_error_log = 0.0

    @property
    def running(self) -> bool:
        thread = self._thread
        return bool(thread is not None and thread.is_alive())

    def start(self) -> None:
        with self._lifecycle_lock:
            if self.running:
                return
            self._stop.clear()
            thread = threading.Thread(
                target=self._run,
                name="survng-runtime-monitor",
                daemon=False,
            )
            self._thread = thread
            thread.start()

    def stop(self) -> None:
        with self._lifecycle_lock:
            self._stop.set()
            thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        if thread is not None and thread.is_alive():
            raise RuntimeError("application runtime monitor did not stop")
        with self._lifecycle_lock:
            if self._thread is thread:
                self._thread = None

    def publish_camera_status(self, camera_id: str) -> None:
        status = next(
            (item for item in self._camera_statuses() if item.get("id") == camera_id),
            None,
        )
        if status is not None:
            self._state_events.publish("camera_state", status)

    def memory_maintenance_status(self) -> dict[str, Any]:
        return self._memory_trimmer.status()

    def worker_memory_status(
        self,
        *,
        detector_status: dict[str, Any] | None = None,
        semantic_status: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return current isolated-inference worker memory without shelling out.

        Reuse supplied status snapshots. Periodic memory sampling only needs
        the ready worker PID and must not count the embeddings table.
        """
        detector = detector_status or self._detector_status()
        workers = dict(detector.get("workers") or {})
        if semantic_status is None:
            semantic_pid = self._inference.semantic_search.ready_worker_pid()
        else:
            semantic_pid = semantic_status.get("worker_pid") if semantic_status.get("state") == "ready" else None
        workers["semantic"] = {
            "worker_pid": semantic_pid,
            "worker_alive": semantic_pid is not None,
        }
        result: dict[str, dict[str, Any]] = {}
        total_rss = 0
        total_pss = 0
        seen_pids: set[int] = set()
        for role, worker in workers.items():
            if not isinstance(worker, dict) or not worker.get("worker_alive"):
                continue
            pids = worker.get("worker_pids") or [worker.get("worker_pid")]
            for index, raw_pid in enumerate(pids):
                pid = int(raw_pid or 0)
                if pid <= 0 or pid in seen_pids:
                    continue
                seen_pids.add(pid)
                memory = process_memory_status_for_pid(pid)
                rss = int(memory.get("rss_bytes") or 0)
                pss = int(memory.get("pss_bytes") or 0)
                key = str(role) if len(pids) == 1 else f"{role}-{index + 1}"
                result[key] = {
                    "pid": pid,
                    "rss_bytes": rss,
                    "pss_bytes": pss,
                    "threads": int(memory.get("threads") or 0),
                    "file_descriptors": int(memory.get("file_descriptors") or 0),
                }
                total_rss += rss
                total_pss += pss
        return {
            "total_rss_bytes": total_rss,
            "total_pss_bytes": total_pss,
            "workers": result,
        }

    def _detector_status(self) -> dict[str, Any]:
        return {
            **self._inference.detector.status(),
            "lifecycle": self._inference.status(),
        }

    def _run(self) -> None:
        previous: dict[str, tuple[Any, ...]] = {}
        telemetry_sample_at = 0.0
        while not self._stop.is_set():
            try:
                if self._reap_detection_stops is not None:
                    self._reap_detection_stops()
                statuses = self._camera_statuses()
                for status in statuses:
                    camera_id = str(status.get("id") or "")
                    fingerprint = self.camera_state_fingerprint(status)
                    if camera_id and previous.get(camera_id) != fingerprint:
                        previous[camera_id] = fingerprint
                        self._state_events.publish("camera_state", status)
                now = time.monotonic()
                detector_status = self._detector_status()
                detector_runtime = dict(detector_status.get("runtime") or {})
                if self._diagnostics is not None:
                    try:
                        self._diagnostics.observe(
                            statuses,
                            detector_runtime=detector_runtime,
                            storage_status=self._storage_status(),
                            camera_startup_status=self._camera_startup_status(),
                            now_monotonic=now,
                        )
                    except Exception:
                        if now - self._last_diagnostic_error_log >= 60.0:
                            LOGGER.exception("diagnostic telemetry sampling failed")
                            self._last_diagnostic_error_log = now
                allocator_idle = self.allocator_trim_safe(statuses, detector_runtime)
                self._memory_trimmer.observe_idle(allocator_idle, now=now)
                if now - telemetry_sample_at >= self._sample_interval_seconds:
                    # A telemetry-store failure must not turn into a one-second
                    # retry loop that competes with cameras and inference.
                    telemetry_sample_at = now
                    self._inference.maintain()
                    process_memory = process_memory_status()
                    self._memory_trimmer.maybe_trim(process_memory, now=now)
                    _memory_total, _memory_used, memory_used_percent = system_memory_usage()
                    try:
                        load_1m = os.getloadavg()[0]
                    except OSError:
                        load_1m = 0.0
                    worker_memory = self.worker_memory_status(
                        detector_status=detector_status,
                    )
                    system_runtime = {
                        "cpu_load_percent": round(
                            min(100.0, (load_1m / max(1, os.cpu_count() or 1)) * 100.0),
                            2,
                        ),
                        "memory_used_percent": memory_used_percent,
                        "inference_ms": detector_runtime.get("average_inference_ms"),
                    }
                    if self._telemetry_store is not None:
                        sampled_at = datetime.now(timezone.utc).replace(second=0, microsecond=0)
                        system_bucket, camera_buckets = self._telemetry_collector.collect(
                            statuses,
                            sampled_at=sampled_at,
                            process_memory=process_memory,
                            worker_memory=worker_memory,
                            system_runtime=system_runtime,
                            detector_runtime=detector_runtime,
                        )
                        self._telemetry_store.write_buckets(system_bucket, camera_buckets)
                        self._telemetry_store.refresh_rollups(sampled_at=sampled_at)
                        self._telemetry_store.enforce_retention(now=sampled_at)
                        self._telemetry_store.enforce_operational_budget()
                        if self._sample_database_sizes is not None:
                            self._sample_database_sizes(sampled_at.timestamp())
            except Exception:
                LOGGER.exception("application runtime monitor failed")
            self._stop.wait(self._poll_interval_seconds)

    def diagnostic_status(self) -> dict[str, Any]:
        return self._diagnostics.status() if self._diagnostics is not None else {
            "active": [],
            "supported_scopes": [],
            "supported_durations_seconds": [],
            "prebuffer_seconds": 0,
        }

    def start_diagnostics(
        self, *, scope: str, duration_seconds: int, camera_id: str = ""
    ) -> dict[str, Any]:
        if self._diagnostics is None:
            raise RuntimeError("diagnostic telemetry is unavailable")
        if scope == "camera" and camera_id not in {
            str(status.get("id") or "") for status in self._camera_statuses()
        }:
            raise ValueError("unknown diagnostic camera id")
        return self._diagnostics.start(
            scope=scope, duration_seconds=duration_seconds, camera_id=camera_id
        )

    def stop_diagnostics(self, session_id: str) -> bool:
        return bool(self._diagnostics and self._diagnostics.stop(session_id))

    def export_diagnostics_stream(self, session_id: str) -> Iterator[bytes] | None:
        return self._diagnostics.export_stream(session_id) if self._diagnostics else None

    @staticmethod
    def allocator_trim_safe(
        statuses: list[dict[str, Any]],
        detector_runtime: dict[str, Any],
    ) -> bool:
        """Allow arena reclamation outside inference and tracking work."""
        tracking_busy = any(
            bool((status.get("object_tracking") or {}).get("active"))
            or bool((status.get("object_tracking") or {}).get("worker_running"))
            for status in statuses
        )
        inference_busy = (
            int(detector_runtime.get("queue_depth") or 0) > 0
            or int(detector_runtime.get("pending_frames") or 0) > 0
            or int(detector_runtime.get("active_inferences") or 0) > 0
        )
        return not tracking_busy and not inference_busy

    @staticmethod
    def camera_state_fingerprint(status: dict[str, Any]) -> tuple[Any, ...]:
        keys = (
            "running", "connected", "capture_running", "capture_connectivity",
            "frame_fresh", "main_running",
            "main_frame_fresh", "last_error", "main_last_error", "onvif_connected",
            "onvif_last_event_at", "onvif_last_motion_event_at", "onvif_last_error",
            "onvif_last_poll_success_at", "onvif_last_poll_error_at",
            "onvif_notifications_received", "onvif_motion_events_received",
            "onvif_signal_effectiveness_status", "onvif_signal_degraded",
            "onvif_ema_window_observations", "onvif_ema_window_without_onvif",
            "onvif_renewals", "onvif_renewal_errors", "last_motion_at",
            "detection_enabled", "recording", "sub_recording", "recording_enabled",
            "recording_configured", "stream_dimensions",
            "incident_notifications_enabled",
        )
        motion = status.get("motion_qualification") or {}
        return tuple(status.get(key) for key in keys) + (
            motion.get("passed"),
            motion.get("audit_rejected"),
            motion.get("suppressed"),
            motion.get("last_decision_at"),
        )
