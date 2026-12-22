"""Host-only, read-only access to a deliberately small runtime snapshot."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import socket
import stat
import struct
import threading
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from .main_database import database_metrics_snapshot
from .perf_samples import ACQUISITION_PROFILE_FIELDS, SCENE_WORK_FIELDS
from .runtime_metrics import EventLoopLagMonitor
from .security import redact_secret_text
from .runtime_directory import SERVICE_RUNTIME_DIRECTORY, prepare_private_directory

if TYPE_CHECKING:
    from .config import AppConfig


LOGGER = logging.getLogger(__name__)
PROTOCOL_VERSION = 1
MAX_REQUEST_BYTES = 4096
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
DEFAULT_IO_TIMEOUT_SECONDS = 5.0
# Allow an interactive check alongside a sampler, including providers whose
# clients have timed out while the underlying thread still holds a lease.
MAX_STATUS_PROVIDERS = 2
SOCKET_ENVIRONMENT_VARIABLE = "SURVNG_OBSERVABILITY_SOCKET"
MAX_RECENT_LOG_ROWS = 100
MAX_RECENT_LOG_BYTES = 32 * 1024
MAX_RECENT_LOG_MESSAGE_CHARACTERS = 500
MAX_MOTION_STAGES = 64
MAX_HISTOGRAM_BUCKETS = 32
MAX_DATABASE_DOMAINS = 16
_LOG_URL_RE = re.compile(
    r"\b(?:rtsp|rtsps|rtmp|http|https)://[^\s\"'<>]+",
    re.IGNORECASE,
)


def default_socket_path() -> Path:
    """Return the deterministic per-service local socket path.

    ``SURVNG_OBSERVABILITY_SOCKET`` wins; the installed systemd unit sets it
    to ``/run/survng/observability.sock`` for its ``survng`` service user.
    Without it, a root process uses ``/run/survng`` and any other process
    gets a private directory in its runtime directory, or a UID-specific
    private directory under ``/tmp``.
    """
    configured = os.environ.get(SOCKET_ENVIRONMENT_VARIABLE, "").strip()
    if configured:
        return Path(configured).expanduser()
    if os.geteuid() == 0:
        return Path("/run/survng/observability.sock")
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if runtime_dir:
        return Path(runtime_dir) / "survng" / "observability.sock"
    return Path("/tmp") / f"survng-{os.geteuid()}" / "observability.sock"


def _number(value: object, default: int | float = 0) -> int | float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return value
    return default


def _optional_number(value: object) -> int | float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return value
    return None


def _optional_bool(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _motion_identifier(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", value):
        return value
    return None


def _numeric_fields(raw: object, names: Sequence[str]) -> dict[str, Any]:
    source = raw if isinstance(raw, dict) else {}
    return {name: _optional_number(source.get(name)) for name in names}


def _motion_pipeline_snapshot(raw: object) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    stages = raw.get("stages")
    if not isinstance(stages, dict):
        return None
    configuration = raw.get("configuration")
    implementations = {
        item.get("stage_id"): _motion_identifier(item.get("implementation"))
        for item in configuration[:MAX_MOTION_STAGES]
        if isinstance(item, dict) and isinstance(item.get("stage_id"), str)
    } if isinstance(configuration, list) else {}
    rows = []
    for stage_id, metrics in stages.items():
        if len(rows) >= MAX_MOTION_STAGES:
            break
        rows.append({
            "stage_id": _motion_identifier(stage_id),
            "implementation": implementations.get(stage_id),
            **_numeric_fields(metrics, ("calls", "failures", "total_ms", "last_ms", "max_ms")),
        })
    return {
        "metrics_instance_id": _motion_identifier(raw.get("metrics_instance_id")),
        "runtime_generation": _optional_number(raw.get("runtime_generation")),
        "stages": rows,
        "truncated": len(stages) > MAX_MOTION_STAGES,
    }


def _motion_snapshot(raw: object, incidents: dict[str, Any]) -> dict[str, Any] | None:
    """Project existing status only; never acquire frames or call runtime providers."""
    if not isinstance(raw, dict):
        return None
    analysis = raw.get("analysis_runtime")
    demand = raw.get("demand")
    demand = demand if isinstance(demand, dict) else {}
    debug = raw.get("debug")
    debug = debug if isinstance(debug, dict) else {}
    return {
        "metrics_instance_id": _motion_identifier(raw.get("metrics_instance_id")),
        "mode": raw.get("mode") if raw.get("mode") in (
            "adaptive", "camera_rescue", "camera", "enforce", "audit", "off",
        ) else None,
        "illumination_filter_enabled": _optional_bool(raw.get("illumination_filter_enabled")),
        **_numeric_fields(raw, (
            "frame_width", "sample_fps", "camera_mode_background_fps",
            "continuous_frames", "continuous_candidates", "analysis_queue_depth",
        )),
        "analysis_worker_running": _optional_bool(raw.get("analysis_worker_running")),
        "demand": {
            key: _optional_bool(demand.get(key)) for key in (
                "adaptive_analysis_required", "continuous_primary_required",
                "frame_observer_required", "frame_analysis_required",
            )
        },
        "debug": {
            "enabled": _optional_bool(debug.get("enabled")),
            "expires_in_seconds": _optional_number(debug.get("expires_in_seconds")),
        },
        "analysis": _numeric_fields(analysis, (
            "metrics_started_monotonic", "frames_sampled", "raw_frames_submitted",
            "mailbox_replacements", "analysis_slot_deferrals", "clock_discontinuity_resets",
            *(f"{prefix}_{suffix}" for prefix in (
                "preprocess", "qualification", "capture_to_analysis", "analysis_cycle",
            ) for suffix in ("count", "total_ms", "last_ms", "max_ms", "p95_ms", "p99_ms")),
        )),
        "limiter": _numeric_fields(raw, (
            "analysis_wait_ms_total", "analysis_wait_ms_max",
            "analysis_wait_ms_p95", "analysis_wait_ms_p99",
        )),
        "pipelines": {
            name: _motion_pipeline_snapshot(raw.get(key)) for name, key in (
                ("qualification", "pipeline"), ("observation", "observation_pipeline"),
                ("fusion", "fusion_pipeline"),
            )
        },
        "refinement": {
            **_numeric_fields(incidents, (
                "refinement_queue_depth", "refinement_pending_episodes", "oldest_refinement_age_ms",
                "refinements_completed", "refinements_resumed", "refinement_failures",
            )),
            "worker_stage_ms": _numeric_table(
                incidents.get("worker_stage_ms"), ("samples", "p50_ms", "p95_ms", "p99_ms"),
            ),
            "store_lock_wait": _numeric_table(
                incidents.get("store_lock_wait"),
                (
                    "acquisitions", "contended", "wait_total_ms",
                    "wait_p50_ms", "wait_p95_ms", "wait_p99_ms",
                    "hold_p50_ms", "hold_p95_ms", "hold_p99_ms",
                ),
            ),
            "scene_discovery": _numeric_fields(
                incidents.get("scene_discovery"),
                ("offered", "superseded", "stale", "completed", "failed"),
            ),
        },
    }


def _numeric_table(raw: object, names: Sequence[str]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    return {
        key: _numeric_fields(value, names)
        for key, value in list(raw.items())[:MAX_MOTION_STAGES]
        if _motion_identifier(key) is not None
    }


def _numeric_list(raw: object, limit: int) -> list[int | float]:
    if not isinstance(raw, (list, tuple)):
        return []
    return [_number(value) for value in raw[:limit]]


def _histogram_snapshot(raw: object) -> dict[str, Any] | None:
    """Project a runtime_metrics.LatencyHistogram snapshot (milliseconds)."""
    if not isinstance(raw, dict):
        return None
    return {
        **_numeric_fields(raw, ("count", "total_ms", "max_ms", "mean_ms")),
        "bucket_upper_bounds_ms": _numeric_list(
            raw.get("bucket_upper_bounds_ms"), MAX_HISTOGRAM_BUCKETS
        ),
        "bucket_counts": _numeric_list(raw.get("bucket_counts"), MAX_HISTOGRAM_BUCKETS + 1),
        "recent": _numeric_fields(raw.get("recent"), (
            "window_seconds", "count", "max_ms", "max_at_epoch_seconds",
            "p50_ms", "p95_ms", "p99_ms",
        )),
    }


def _event_loop_lag_snapshot(raw: object) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    return {
        "running": bool(raw.get("running")),
        "interval_ms": _optional_number(raw.get("interval_ms")),
        **(_histogram_snapshot(raw) or {}),
    }


MAX_SLOW_SITES = 32
_SLOW_SITE_RE = re.compile(r"[A-Za-z0-9_./:<> -]{1,160}")
_SLOW_SITE_FIELDS = (
    "count", "total_ms", "max_ms", "last_ms", "last_at_epoch_seconds",
    "max_write_lock_ms", "last_write_lock_ms",
    "max_write_lock_wait_ms", "last_write_lock_wait_ms",
    "max_statements_ms", "last_statements_ms",
    "max_statement_calls", "last_statement_calls",
    "max_episode_lookup_calls", "last_episode_lookup_calls",
    "max_episode_lookup_ms", "last_episode_lookup_ms",
    "max_association_lookup_calls", "last_association_lookup_calls",
    "max_association_lookup_ms", "last_association_lookup_ms",
    "max_scene_ingest_ms", "last_scene_ingest_ms",
    "max_scene_ingest_sql_ms", "last_scene_ingest_sql_ms",
    "max_scene_project_ms", "last_scene_project_ms",
    "max_scene_project_sql_ms", "last_scene_project_sql_ms",
    "max_alert_refresh_ms", "last_alert_refresh_ms",
    "max_sample_load_ms", "last_sample_load_ms",
    "max_sample_load_sql_ms", "last_sample_load_sql_ms",
    *(prefix + field for field in ACQUISITION_PROFILE_FIELDS for prefix in ("last_", "max_")),
    "max_loaded_samples_count", "last_loaded_samples_count",
    *(prefix + field for field in SCENE_WORK_FIELDS for prefix in ("last_", "max_")),
    "max_slowest_statement_ms", "last_slowest_statement_ms",
    "max_commit_ms", "last_commit_ms",
    "max_sample_recheck_ms", "last_sample_recheck_ms",
    "max_delete_measurements_ms", "last_delete_measurements_ms",
    "max_delete_sample_observations_ms", "last_delete_sample_observations_ms",
    "max_delete_samples_ms", "last_delete_samples_ms",
)


def _slow_sites_snapshot(raw: object) -> dict[str, Any] | None:
    """Project a SlowSiteTable snapshot: code locations and timings only."""
    if not isinstance(raw, dict):
        return None
    sites = raw.get("sites")
    rows = []
    for item in (sites if isinstance(sites, list) else [])[:MAX_SLOW_SITES]:
        if not isinstance(item, dict):
            continue
        site = item.get("site")
        if not isinstance(site, str) or not _SLOW_SITE_RE.fullmatch(site):
            continue
        rows.append({"site": site, **{
            name: value
            for name, value in _numeric_fields(item, _SLOW_SITE_FIELDS).items()
            if value is not None
        }})
        slowest = item.get("last_slowest_site")
        if isinstance(slowest, str) and _SLOW_SITE_RE.fullmatch(slowest):
            rows[-1]["last_slowest_site"] = slowest
    return {
        **_numeric_fields(raw, ("threshold_ms", "dropped")),
        "sites": rows,
    }


def _lock_histograms_snapshot(raw: object) -> dict[str, Any]:
    """Project a TimedLock.histograms() payload."""
    raw = raw if isinstance(raw, dict) else {}
    return {
        "available": True,
        **_numeric_fields(raw, ("acquisitions", "contended", "metric_failures")),
        "wait_ms": _histogram_snapshot(raw.get("wait")),
        "hold_ms": _histogram_snapshot(raw.get("hold")),
        "slow_holds": _slow_sites_snapshot(raw.get("slow_holds")),
    }


def _write_lock_snapshot(write_lock: object) -> dict[str, Any]:
    histograms = getattr(write_lock, "histograms", None)
    if not callable(histograms):
        return {"available": False}
    return _lock_histograms_snapshot(histograms())


def _event_store_locks_snapshot(event_store: object) -> dict[str, Any]:
    histograms = getattr(event_store, "lock_histograms", None)
    if not callable(histograms):
        return {}
    raw = histograms()
    raw = raw if isinstance(raw, dict) else {}
    return {name: _lock_histograms_snapshot(raw.get(name)) for name in ("events", "jobs")}


_SCENE_ASSOCIATION_FIELDS = (
    "joined",
    "refused_locked_attempts", "refused_locked_pairs",
    "refused_same_instant_attempts", "refused_same_instant_pairs",
    "refused_off_track_attempts", "refused_off_track_pairs",
    "refused_pair_resets",
    "refused_assignment_same_instant_attempts", "refused_assignment_off_track_attempts",
    "refused_move_locked_attempts",
    "alert_drain_failures",
    "repair_applied", "repair_moved_sightings", "repair_new_subjects", "repair_unplaced_sightings",
    "repair_guard_retries", "repair_given_up", "repair_pinned_decisions", "repair_errors",
    "repair_dropped_events", "repair_capped_events", "repair_rounds_max", "repair_wait_expired", "repair_too_large",
    "repair_jobs_queued", "repair_jobs_given_up", "repair_oldest_queued_seconds", "alert_dirty_events",
    "repair_enabled", "repair_max_sightings",
)


def _scene_association_snapshot(event_store: object) -> dict[str, Any]:
    """Subject joins made and refused, new sightings refused a subject, and refused moves, since the process started.

    Attempts count every refusal, pairs each pair of subjects once a reason.
    """
    counts = getattr(event_store, "scene_association_counts", None)
    if not callable(counts):
        return {}
    return _numeric_fields(counts(), _SCENE_ASSOCIATION_FIELDS)


def _database_snapshot(
    raw: object,
    write_lock: object,
    event_store: object = None,
) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    domains = raw.get("domains")
    domains = domains if isinstance(domains, dict) else {}
    holds = raw.get("scene_writer_holds")
    holds = holds if isinstance(holds, dict) else {}
    return {
        "metric_failures": _optional_number(raw.get("metric_failures")),
        "domains": {
            name: {
                **_numeric_fields(value, ("transactions_failed", "busy_errors")),
                **{
                    key: _histogram_snapshot(value.get(key) if isinstance(value, dict) else None)
                    for key in (
                        "transaction_ms", "statements_ms", "commit_ms",
                        "write_lock_wait_ms", "write_lock_hold_ms",
                    )
                },
            }
            for name, value in list(domains.items())[:MAX_DATABASE_DOMAINS]
            if _motion_identifier(name) is not None
        },
        "main_write_lock": _write_lock_snapshot(write_lock),
        "scene_writer_holds": {
            name: _histogram_snapshot(holds.get(name))
            for name in ("update_object_tracking", "_scene_repair_apply")
        },
        "slow_transactions": _slow_sites_snapshot(raw.get("slow_transactions")),
        "subsecond_transactions": _slow_sites_snapshot(raw.get("subsecond_transactions")),
        "event_store_locks": _event_store_locks_snapshot(event_store),
        "scene_association": _scene_association_snapshot(event_store),
    }


def _camera_snapshot(raw: dict[str, Any]) -> dict[str, Any]:
    tracking = raw.get("object_tracking")
    tracking = tracking if isinstance(tracking, dict) else {}
    lifecycle = raw.get("lifecycle")
    lifecycle = lifecycle if isinstance(lifecycle, dict) else {}
    alignment = raw.get("spatial_alignment")
    alignment = alignment if isinstance(alignment, dict) else {}
    return {
        "id": str(raw.get("id") or ""),
        "name": str(raw.get("name") or ""),
        "enabled": bool(raw.get("expected_enabled", lifecycle.get("enabled", True))),
        "running": bool(raw.get("running")),
        "connected": bool(raw.get("connected")),
        "connectivity": str(raw.get("capture_connectivity") or "unknown"),
        "last_frame_age_seconds": _optional_number(raw.get("last_frame_age_seconds")),
        "recording": bool(raw.get("recording")),
        "recording_enabled": bool(raw.get("recording_enabled", True)),
        "detection_enabled": bool(raw.get("detection_enabled")),
        "detection_cleanup_required": bool(lifecycle.get("detection_cleanup_required")),
        "onvif_connected": bool(raw.get("onvif_connected")),
        "onvif_unreachable": bool(raw.get("onvif_unreachable")),
        "onvif_abandoned_workers": int(_number(raw.get("onvif_abandoned_workers"))),
        "onvif_resubscriptions": int(_number(raw.get("onvif_resubscriptions"))),
        "onvif_poll_connection_drops": int(_number(raw.get("onvif_poll_connection_drops"))),
        "onvif_poll_drops_recovered": int(_number(raw.get("onvif_poll_drops_recovered"))),
        "onvif_notifications_received": int(_number(raw.get("onvif_notifications_received"))),
        "onvif_motion_events_received": int(_number(raw.get("onvif_motion_events_received"))),
        "onvif_duplicate_notifications": int(_number(raw.get("onvif_duplicate_notifications"))),
        "onvif_prompt_empty_poll_pauses": int(
            _number(raw.get("onvif_prompt_empty_poll_pauses"))
        ),
        "lifecycle_generation": _optional_number(lifecycle.get("generation")),
        "motion": _motion_snapshot(raw.get("motion_qualification"), tracking),
        "spatial_alignment": {
            "mode": str(alignment.get("mode") or "untrusted"),
            "reliable": bool(alignment.get("reliable")),
            "confidence": _number(alignment.get("confidence")),
            "scale_x": _number(alignment.get("scale_x"), 1.0),
            "scale_y": _number(alignment.get("scale_y"), 1.0),
            "offset_x": _number(alignment.get("offset_x")),
            "offset_y": _number(alignment.get("offset_y")),
            "stable_samples": int(_number(alignment.get("stable_samples"))),
            "failed_samples": int(_number(alignment.get("failed_samples"))),
            "last_attempt_seconds_ago": _optional_number(alignment.get("last_attempt_seconds_ago")),
        },
        "tracking": {
            "active": bool(tracking.get("active")),
            "running": bool(tracking.get("running")),
            "capacity_requests": int(_number(tracking.get("capacity_requests"))),
            "capacity_waits": int(_number(tracking.get("capacity_waits"))),
            "capacity_timeouts": int(_number(tracking.get("capacity_timeouts"))),
            "capacity_wait_seconds_last": float(
                _number(tracking.get("capacity_wait_seconds_last"))
            ),
            "coverage_gap_count": int(_number(tracking.get("coverage_gap_count"))),
            "coverage_interruption": tracking.get("coverage_interruption"),
            "coverage_interruption_counts": dict(
                tracking.get("coverage_interruption_counts") or {}
            ),
            "scene_context_entries": int(_number(
                (tracking.get("object_activity_attribution") or {}).get("scene_context_memory_entries")
                if isinstance(tracking.get("object_activity_attribution"), dict)
                else 0
            )),
            "scene_context_mode": str(
                (tracking.get("object_activity_attribution") or {}).get("mode") or ""
            ) if isinstance(tracking.get("object_activity_attribution"), dict) else "",
            "scene_context_enforced_suppressions": int(_number(
                (tracking.get("object_activity_attribution") or {}).get("enforced_suppressions")
                if isinstance(tracking.get("object_activity_attribution"), dict)
                else 0
            )),
        },
    }


def _detector_snapshot(config: AppConfig, raw: dict[str, Any]) -> dict[str, Any]:
    runtime = raw.get("runtime")
    runtime = runtime if isinstance(runtime, dict) else {}
    isolation = raw.get("isolation")
    isolation = isolation if isinstance(isolation, dict) else {}
    lifecycle = raw.get("lifecycle")
    lifecycle = lifecycle if isinstance(lifecycle, dict) else {}
    recorded_decode = raw.get("recorded_decode")
    recorded_decode = recorded_decode if isinstance(recorded_decode, dict) else {}
    ready_value = raw.get("ready")
    if ready_value is None:
        ready_value = bool(
            raw.get("loaded_backend")
            or raw.get("openvino_loaded")
            or raw.get("opencv_loaded")
            or raw.get("coreml_loaded")
        )
        if isolation.get("enabled"):
            ready_value = bool(ready_value and isolation.get("worker_alive"))
    return {
        "enabled": bool(config.detector.enabled),
        "backend": str(config.detector.backend),
        "device": str(raw.get("configured_device") or config.detector.device),
        "ready": bool(ready_value),
        "runtime": {
            "queue_depth": int(_number(runtime.get("queue_depth"))),
            "active_inferences": int(_number(runtime.get("active_inferences"))),
            "total_inferences": int(_number(runtime.get("total_inferences"))),
            "failed_inferences": int(_number(runtime.get("failed_inferences"))),
            "last_inference_ms": _number(runtime.get("last_inference_ms")),
            "average_inference_ms": _number(runtime.get("average_inference_ms")),
            "detection_fps": _number(runtime.get("detection_fps")),
        },
        "workers": {
            "configured": int(
                _number(
                    isolation.get("configured_workers"),
                    raw.get("object_worker_count") or 0,
                )
            ),
            "alive": int(
                _number(
                    isolation.get("alive_workers"),
                    int(bool(isolation.get("worker_alive"))),
                )
            ),
            "pending_requests": int(_number(isolation.get("pending_requests"))),
        },
        "recorded_decode": {
            "configured_processes": int(
                _number(recorded_decode.get("max_processes"))
            ),
            "active_processes": int(
                _number(recorded_decode.get("active_processes"))
            ),
            "active_workflows": int(
                _number(recorded_decode.get("active_workflows"))
            ),
            "memory_per_process_bytes": _optional_number(
                recorded_decode.get("memory_per_process_bytes")
            ),
            "observed_frame_bytes": _optional_number(
                recorded_decode.get("observed_frame_bytes")
            ),
            "memory_budget_bytes": int(
                _number(recorded_decode.get("memory_budget_bytes"))
            ),
            "reserved_bytes": int(_number(recorded_decode.get("reserved_bytes"))),
            "waiting": int(_number(recorded_decode.get("waiting"))),
            "process_timeouts": int(
                _number(recorded_decode.get("process_timeouts"))
            ),
            "memory_timeouts": int(
                _number(recorded_decode.get("memory_timeouts"))
            ),
        },
        "lifecycle": {
            "core_started": bool(lifecycle.get("core_started")),
            "core_ready": bool(lifecycle.get("core_ready")),
            "auxiliary_started": bool(lifecycle.get("auxiliary_started")),
            "closed": bool(lifecycle.get("closed")),
        },
        "device_gate": _device_gate_snapshot(runtime.get("workloads")),
        "reid": _reid_snapshot(raw.get("reid")),
    }


_DEVICE_GATE_COUNTS = (
    "security_waiting",
    "security_active",
    "initial_waiting",
    "initial_active",
    "refinement_active",
    "optional_active",
)
_OPTIONAL_OBJECT_QUEUE_COUNTS = (
    "waiting", "queued", "expired", "overflow", "cancelled", "fenced", "priority_deferred",
)
_DEVICE_GATE_CLASS_FIELDS = (
    "admitted",
    "completed",
    "shed",
    "timed_out",
    "max_wait_ms",
    "admission_wait_ms_p95",
)
MAX_DEVICE_GATE_CLASSES = 16


def _device_gate_snapshot(raw: object) -> dict[str, Any]:
    """Expose per-workload shedding so optional-work starvation is measurable."""
    if not isinstance(raw, dict):
        return {}
    classes = raw.get("classes")
    queue = raw.get("optional_object_queue")
    return {
        "accepting": bool(raw.get("accepting")),
        "optional_object_queue": {
            name: int(_number(queue.get(name))) for name in _OPTIONAL_OBJECT_QUEUE_COUNTS
        } if isinstance(queue, dict) else {},
        **{name: int(_number(raw.get(name))) for name in _DEVICE_GATE_COUNTS},
        "classes": {
            key: {
                name: _optional_number(value.get(name))
                for name in _DEVICE_GATE_CLASS_FIELDS
            }
            for key, value in (
                list(classes.items())[:MAX_DEVICE_GATE_CLASSES]
                if isinstance(classes, dict)
                else ()
            )
            if _motion_identifier(key) is not None and isinstance(value, dict)
        },
        "enrichment_sources": _enrichment_sources_snapshot(
            raw.get("enrichment_sources")
        ),
    }


def _enrichment_sources_snapshot(raw: object) -> dict[str, Any]:
    """Attribute the shared enrichment class to the jobs that used it."""
    if not isinstance(raw, dict):
        return {}
    return {
        key: {
            name: int(_number(value.get(name)))
            for name in ("admitted", "rejected")
        }
        for key, value in list(raw.items())[:MAX_DEVICE_GATE_CLASSES]
        if _motion_identifier(key) is not None and isinstance(value, dict)
    }


def _device_name(value: object) -> str:
    text = str(value or "")[:32]
    return text if all(char.isalnum() or char in "._:()-," for char in text) else ""


def _reid_snapshot(raw: object) -> dict[str, Any]:
    """Report where ReID actually executes; AUTO may move from CPU to GPU."""
    if not isinstance(raw, dict):
        return {}
    engines: dict[str, Any] = {}
    for kind in ("person", "vehicle"):
        engine = raw.get(kind)
        if not isinstance(engine, dict):
            continue
        devices = engine.get("execution_devices")
        engines[kind] = {
            "enabled": bool(engine.get("enabled")),
            "ready": bool(engine.get("ready")),
            "device": _device_name(engine.get("device")),
            "execution_devices": [
                name
                for name in (_device_name(item) for item in list(devices)[:4])
                if name
            ] if isinstance(devices, (list, tuple)) else [],
        }
    return {"enabled": bool(raw.get("enabled")), **engines}


def _retention_timing_snapshot(manager: Any) -> dict[str, Any]:
    """Project numeric stages only. Missing providers or stages remain unavailable."""
    sources = (
        ("recording_cleanup", lambda: manager.recorder.retention.cleanup_timing, (
            "selection_ms", "probe_ms", "ownership_ms", "recheck_ms", "identity_ms",
            "media_ms", "index_commit_ms", "directories_ms", "snapshot_cleanup_ms",
        )),
        ("snapshot_rollup", lambda: manager.events.snapshot_rollup_timing, (
            "reader_ms", "events_ms", "assets_ms", "merge_ms", "fallback_ms",
        )),
    )
    result = {}
    for name, source, stages in sources:
        try:
            raw = source().snapshot()
            if not isinstance(raw, dict):
                continue
            entry = _numeric_fields(raw, ("attempts", "failed", "cancelled", "metric_failures"))
            for key in ("last", "slowest"):
                if isinstance(raw.get(key), dict):
                    fields = ("at_epoch_seconds", "failed", "cancelled", "total_ms", *stages)
                    entry[key] = {k: v for k, v in _numeric_fields(raw[key], fields).items() if v is not None}
            result[name] = entry
        except AttributeError:
            continue  # Older or partially initialized service.
        except Exception:
            LOGGER.debug("retention timing unavailable for %s", name)
    return result


def _storage_snapshot(raw: dict[str, Any]) -> dict[str, Any]:
    plan = raw.get("plan")
    plan = plan if isinstance(plan, dict) else {}
    storage = plan.get("storage")
    storage = storage if isinstance(storage, dict) else {}
    return {
        "state": str(raw.get("state") or "unknown"),
        "last_plan_at": raw.get("last_plan_at"),
        "last_run_at": raw.get("last_run_at"),
        "total_bytes": int(_number(storage.get("total_bytes"))),
        "used_bytes": int(_number(storage.get("used_bytes"))),
        "free_bytes": int(_number(storage.get("free_bytes"))),
        "free_percent": _number(storage.get("free_percent")),
        "emergency": bool(storage.get("emergency")),
    }


def _safe_log_text(value: object, *, limit: int) -> str:
    redacted = redact_secret_text(value)
    redacted = _LOG_URL_RE.sub("[redacted-url]", redacted)
    return redacted[:limit]


_SPEECH_CAMERA_STATES = frozenset({
    "starting", "listening", "speaking", "restarting", "no_audio_track",
    "paused", "stopped", "disabled", "idle", "unavailable",
})
_SPEECH_FAILURES = frozenset({
    "", "no_audio_track", "stream_unauthorized", "stream_unavailable",
    "audio_decode_error", "ffmpeg_error", "ffmpeg_start_failed", "stream_ended",
})


def _speech_snapshot(raw: object) -> dict[str, Any]:
    """Operational speech state only; transcripts never enter this snapshot."""
    raw = raw if isinstance(raw, dict) else {}
    cameras: dict[str, Any] = {}
    raw_cameras = raw.get("cameras")
    for camera_id, item in (raw_cameras.items() if isinstance(raw_cameras, dict) else ()):
        if not isinstance(item, dict):
            continue
        state = str(item.get("state") or "")
        failure = str(item.get("failure") or "")
        cameras[str(camera_id)[:128]] = {
            "state": state if state in _SPEECH_CAMERA_STATES else "unknown",
            "failure": failure if failure in _SPEECH_FAILURES else "other",
            "transcribe": bool(item.get("transcribe")),
            "restarts": int(_number(item.get("restarts"))),
            "segments_since_restart": int(_number(item.get("segments"))),
            "incidents": "trigger" if item.get("incidents") == "trigger" else "attach",
            "incident_checks": int(_number(item.get("incident_checks"))),
            "incident_checks_suppressed": int(_number(item.get("incident_checks_suppressed"))),
        }
    transcriber = raw.get("transcriber")
    transcriber_snapshot = None
    if isinstance(transcriber, dict):
        transcriber_snapshot = {
            "state": _safe_log_text(transcriber.get("state") or "", limit=32),
            "requested_device": _safe_log_text(transcriber.get("requested_device") or "", limit=16),
            "device": _safe_log_text(transcriber.get("device") or "", limit=16),
            "model": _safe_log_text(transcriber.get("model") or "", limit=32),
            **_numeric_fields(
                transcriber,
                ("queue_depth", "completed", "failed", "dropped", "restarts", "cpu_threads"),
            ),
        }
    return {
        "enabled": bool(raw.get("enabled")),
        "state": _safe_log_text(raw.get("state") or "", limit=32),
        "cameras": cameras,
        "transcriber": transcriber_snapshot,
    }


def _recent_log_snapshot(
    log_rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Return newest-first-priority log context with strict field and size bounds."""
    selected: list[dict[str, str]] = []
    # Account for the JSON array delimiters as part of the hard byte ceiling.
    serialized_bytes = 2
    source_count = len(log_rows)
    for raw in reversed(log_rows):
        if not isinstance(raw, Mapping):
            continue
        row = {
            "timestamp": _safe_log_text(raw.get("time", ""), limit=64),
            "level": _safe_log_text(raw.get("level", ""), limit=16),
            "logger": _safe_log_text(raw.get("logger", ""), limit=128),
            "message": _safe_log_text(
                raw.get("message", ""),
                limit=MAX_RECENT_LOG_MESSAGE_CHARACTERS,
            ),
        }
        row_bytes = len(
            json.dumps(row, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        )
        separator_bytes = 1 if selected else 0
        if (
            len(selected) >= MAX_RECENT_LOG_ROWS
            or serialized_bytes + separator_bytes + row_bytes > MAX_RECENT_LOG_BYTES
        ):
            break
        selected.append(row)
        serialized_bytes += separator_bytes + row_bytes
    selected.reverse()
    return {
        "entries": selected,
        "truncated": len(selected) < source_count,
        "serialized_bytes": serialized_bytes,
        "limits": {
            "max_entries": MAX_RECENT_LOG_ROWS,
            "max_bytes": MAX_RECENT_LOG_BYTES,
        },
    }


MAX_RESOURCE_PROCESSES = 16
MAX_SCANNED_FDS = 4096
_DRM_ENGINES = ("render", "copy", "video", "video-enhance")
_DRM_UNITS_KIB = {"KiB": 1, "MiB": 1024, "GiB": 1024 * 1024}


_PROC = Path("/proc")


def _process_memory(pid: int, proc: Path = _PROC) -> dict[str, Any]:
    rss_mb: float | None = None
    threads: int | None = None
    try:
        for line in (proc / str(pid) / "status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                rss_mb = round(int(line.split()[1]) / 1024.0, 1)
            elif line.startswith("Threads:"):
                threads = int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return {"rss_mb": rss_mb, "threads": threads}


def _process_gpu(pid: int, proc: Path = _PROC) -> dict[str, Any] | None:
    """Sum DRM fdinfo per client so idle GPU handles are visible.

    One process may hold several descriptors for the same DRM client; the
    kernel's drm-client-id deduplicates them.
    """
    fd_dir = proc / str(pid) / "fd"
    try:
        names = os.listdir(fd_dir)[:MAX_SCANNED_FDS]
    except OSError:
        return None
    clients: dict[str, dict[str, float]] = {}
    for name in names:
        try:
            if not os.readlink(fd_dir / name).startswith("/dev/dri/"):
                continue
            lines = (proc / str(pid) / "fdinfo" / name).read_text().splitlines()
        except OSError:
            continue
        fields: dict[str, str] = {}
        for line in lines:
            key, _, value = line.partition(":")
            fields[key.strip()] = value.strip()
        client_id = fields.get("drm-client-id") or f"fd{name}"
        totals = {"resident_kib": 0.0, **{engine: 0.0 for engine in _DRM_ENGINES}}
        for key, value in fields.items():
            parts = value.split()
            try:
                if key.startswith("drm-resident-") and len(parts) == 2:
                    totals["resident_kib"] += float(parts[0]) * _DRM_UNITS_KIB.get(parts[1], 0)
                elif key.startswith("drm-engine-") and parts and parts[-1] == "ns":
                    engine = key[len("drm-engine-"):]
                    if engine in totals:
                        totals[engine] = float(parts[0])
            except ValueError:
                continue
        clients[client_id] = totals
    if not clients:
        return {"clients": 0, "resident_mb": 0.0, "busy_seconds": {}}
    return {
        "clients": len(clients),
        "resident_mb": round(sum(c["resident_kib"] for c in clients.values()) / 1024.0, 1),
        "busy_seconds": {
            engine.replace("-", "_"): round(sum(c[engine] for c in clients.values()) / 1e9, 1)
            for engine in _DRM_ENGINES
        },
    }


def _resource_processes(raw_detector: dict[str, Any], semantic_pid: object) -> list[tuple[str, int]]:
    processes: list[tuple[str, int]] = [("main", os.getpid())]
    workers = raw_detector.get("workers")
    workers = workers if isinstance(workers, dict) else {}
    objects = workers.get("object") if isinstance(workers.get("object"), dict) else {}
    for pid in objects.get("worker_pids") or ():
        processes.append(("object", pid))
    for role in ("reid", "face", "depth"):
        worker = workers.get(role)
        if isinstance(worker, dict):
            processes.append((role, worker.get("worker_pid")))
    processes.append(("semantic_search", semantic_pid))
    seen: set[int] = set()
    result: list[tuple[str, int]] = []
    for role, pid in processes:
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 or pid in seen:
            continue
        seen.add(pid)
        result.append((role, pid))
    return result[:MAX_RESOURCE_PROCESSES]


def _resources_snapshot(raw_detector: dict[str, Any], semantic: Any) -> dict[str, Any]:
    """Per-process memory and GPU use, to spot loaded-but-idle consumers."""
    semantic_pid = getattr(semantic, "worker_pid", None) if semantic is not None else None
    searches: dict[str, int] = {}
    counter = getattr(semantic, "searches_served", None)
    if callable(counter):
        try:
            raw = counter()
            searches = {
                kind: int(_number(raw.get(kind)))
                for kind in ("text", "image")
            } if isinstance(raw, dict) else {}
        except Exception as error:
            LOGGER.debug("semantic search usage unavailable (%s)", type(error).__name__)
    timing: dict[str, Any] = {}
    timing_source = getattr(semantic, "search_timing", None)
    if callable(timing_source):
        try:
            raw_timing = timing_source()
            timing = _search_timing_snapshot(raw_timing) if isinstance(raw_timing, dict) else {}
        except Exception as error:
            LOGGER.debug("semantic search timing unavailable (%s)", type(error).__name__)
    return {
        "processes": [
            {
                "role": role,
                "pid": pid,
                **_process_memory(pid),
                "gpu": _process_gpu(pid),
            }
            for role, pid in _resource_processes(raw_detector, semantic_pid)
        ],
        "semantic_search": {
            "enabled": bool(getattr(getattr(semantic, "config", None), "enabled", False)),
            "searches_since_start": searches,
            "search_timing_ms": timing,
        },
    }


_SEARCH_TIMING_PHASES = (
    "encoder_wait_ms", "encode_ms", "prepare_ms", "cache_ms",
    "score_ms", "database_ms", "rank_ms", "total_ms", "prompts",
)


def _search_timing_snapshot(raw: dict[str, Any]) -> dict[str, Any]:
    """Allowlist per-phase search milliseconds for the last search and average."""
    result: dict[str, Any] = {}
    for section in ("last", "average"):
        values = raw.get(section)
        if not isinstance(values, dict) or not values:
            continue
        entry: dict[str, Any] = {
            phase: _optional_number(values.get(phase)) for phase in _SEARCH_TIMING_PHASES
            if phase in values
        }
        if section == "last" and values.get("kind") in {"text", "image"}:
            entry["kind"] = values["kind"]
        result[section] = entry
    return result


_RETENTION_STEPS = (
    "candidate_jobs",
    "activity_decisions",
    "acquired_samples",
    "acquired_observations",
    "motion_audits",
)
_RETENTION_FILE_COUNTS = (
    "motion_sample_files_deleted",
    "motion_sample_files_missing",
    "motion_sample_files_failed",
)
# Mirrors ``database_retention.MOTION_FILE_FAILURE_REASONS``; kept local so the
# status client does not import the retention module.
_RETENTION_FILE_FAILURE_REASONS = (
    "outside_audit_location",
    "missing_unresolved",
    "volume_unavailable",
    "volume_unknown",
    "absent_unconfirmed",
    "permission_denied",
    "invalid_path",
    "os_error",
    "runtime_error",
)


# Mirrors ``shadow_run.runtime.STAGES``; kept local so the status client does
# not import the shadow run.
_SHADOW_RUN_STAGES = (
    "trigger", "doorbell", "look", "crop_pass", "ring_missing", "frame_missing",
    "engine", "health", "gap", "report", "store_lock_wait", "store_write", "loop_error",
    "picture", "picture_bytes", "picture_prune",
    "trigger_lost", "trigger_queue_full", "weak_ignored", "weak_open_refused",
    "sweep", "sweep_window", "still_ignored", "clear_person", "records", "same_camera_rejoin", "crop_unbacked",
)
_SHADOW_RUN_COUNTS = ("cameras", "open_stretches", "open_incidents", "open_gaps")
_SHADOW_RUN_SUMMARY_COUNTS = (
    "triggers", "looks_run", "looks_shed", "looks_repeated", "stretches", "follow_ons", "incidents",
    "would_be_sounds", "would_be_ai_calls", "movement_unrecorded", "departures_reappeared", "weak_ignored",
    "weak_open_refused", "sweeps", "sweep_windows", "sweep_stretches", "still_ignored",
    "clear_person_openings", "same_camera_rejoins", "crop_unbacked",
)


def _shadow_run_summary(raw: object) -> dict[str, Any]:
    if not isinstance(raw, dict) or not raw:
        return {}
    day = str(raw.get("day") or "")
    result: dict[str, Any] = {
        "day": day if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) else None,
        **{name: int(_number(raw.get(name))) for name in _SHADOW_RUN_SUMMARY_COUNTS},
        "movement_share": round(min(1.0, max(0.0, _number(raw.get("movement_share")))), 3),
    }
    for name in ("real_incidents", "real_incidents_missed"):
        value = raw.get(name)
        result[name] = None if value is None else int(_number(value))
    recording = raw.get("recording")
    # Per camera, how it records (main recorded, main fragmented, sub-stream
    # recorded): booleans only, anything else is null; camera ids as identifiers.
    result["recording"] = {
        camera: {key: (value.get(key) if isinstance(value.get(key), bool) else None)
                 for key in ("main_recorded", "main_fragmented", "sub_recorded")}
        for name, value in (list(recording.items())[:64] if isinstance(recording, dict) else ())
        if isinstance(value, dict) and (camera := _motion_identifier(name)) is not None
    }
    built = str(raw.get("built_at") or "")
    # When the digest was built (it is refreshed, not live): ISO time or None.
    result["built_at"] = built if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}([+-]\d{2}:\d{2}|Z)?", built) else None
    return result


def _shadow_run_snapshot(config: Any, service: Any) -> dict[str, Any]:
    """Shadow run ledger and daily summary; ``enabled`` alone when it is off."""
    configured = bool(getattr(getattr(config, "shadow_run", None), "enabled", False))
    status_source = getattr(service, "status", None)
    if not callable(status_source):
        return {"enabled": configured, "running": False}
    try:
        raw = status_source()
    except Exception as error:
        LOGGER.debug("shadow run status unavailable (%s)", type(error).__name__)
        return {"enabled": configured, "running": False}
    if not isinstance(raw, dict):
        return {"enabled": configured, "running": False}
    ledger = raw.get("ledger") if isinstance(raw.get("ledger"), dict) else {}
    device = raw.get("device")
    day = str(raw.get("last_report_day") or "")
    snapshot: dict[str, Any] = {
        "enabled": configured,
        "running": bool(raw.get("running")),
        "device": device if device in {"cpu", "gpu"} else None,
        **{name: int(_number(raw.get(name))) for name in _SHADOW_RUN_COUNTS},
        "ledger": {
            stage: _numeric_fields(ledger.get(stage), ("count", "seconds", "shed", "failed"))
            for stage in _SHADOW_RUN_STAGES
            if isinstance(ledger.get(stage), dict)
        },
        "today": _shadow_run_summary(raw.get("today")),
        "last_report": _shadow_run_summary(raw.get("last_report")),
        "last_report_day": day if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) else None,
    }
    if raw.get("last_error"):
        snapshot["last_error"] = _motion_identifier(raw.get("last_error")) or "error"
    return snapshot


def _retention_run_at(value: object) -> str | None:
    """The configured ``HH:MM`` run time, or None for anything else."""
    text = str(value or "")
    return text if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", text) else None


def _database_retention_snapshot(service: Any) -> dict[str, Any]:
    """Report pruning policy and the last run's per-table counts."""
    status_source = getattr(service, "status", None)
    if not callable(status_source):
        return {}
    try:
        raw = status_source()
    except Exception as error:
        LOGGER.debug("database retention status unavailable (%s)", type(error).__name__)
        return {}
    if not isinstance(raw, dict):
        return {}
    policy = raw.get("policy") if isinstance(raw.get("policy"), dict) else {}
    last = raw.get("last_run") if isinstance(raw.get("last_run"), dict) else None
    snapshot: dict[str, Any] = {
        "enabled": bool(raw.get("enabled")),
        "dry_run": bool(raw.get("dry_run")),
        "running": bool(raw.get("running")),
        "runs": int(_number(raw.get("runs"))),
        "next_run_at": str(raw.get("next_run_at") or "")[:40],
        "policy": {
            **_numeric_fields(policy, (
                "empty_discovery_hours", "activity_days", "motion_audit_days", "interval_hours",
            )),
            "run_at": _retention_run_at(policy.get("run_at")),
        },
        "last_run": None,
    }
    if raw.get("last_error"):
        snapshot["last_error"] = _motion_identifier(raw.get("last_error")) or "error"
    if last is not None:
        steps = last.get("steps") if isinstance(last.get("steps"), dict) else {}
        raw_failures = last.get("motion_sample_file_failures")
        failures = raw_failures if isinstance(raw_failures, dict) else {}
        snapshot["last_run"] = {
            "started_at": str(last.get("started_at") or "")[:40],
            "dry_run": bool(last.get("dry_run")),
            "interrupted": bool(last.get("interrupted")),
            "duration_seconds": _optional_number(last.get("duration_seconds")),
            "steps": {
                name: _numeric_fields(steps.get(name), ("eligible", "deleted", "skipped_batches"))
                for name in _RETENTION_STEPS
            },
            **{name: int(_number(last.get(name))) for name in _RETENTION_FILE_COUNTS},
            "motion_sample_file_failures": {
                reason: int(_number(failures.get(reason)))
                for reason in _RETENTION_FILE_FAILURE_REASONS
            },
        }
    return snapshot


def build_runtime_status(
    config: AppConfig,
    manager: Any,
    *,
    instance_id: str,
    uptime_seconds: float,
    stopping: bool,
    log_rows: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Build an allowlisted snapshot; never serialize config/status objects whole."""
    try:
        raw_cameras = manager.statuses()
    except Exception as error:
        LOGGER.warning(
            "local observability could not read camera status (%s)",
            type(error).__name__,
        )
        raw_cameras = []
    cameras = [
        _camera_snapshot(item)
        for item in raw_cameras
        if isinstance(item, dict)
    ]

    try:
        raw_detector = manager.detector_status()
    except Exception as error:
        LOGGER.warning(
            "local observability could not read detector status (%s)",
            type(error).__name__,
        )
        raw_detector = {}

    try:
        raw_retention = manager.recorder.retention_status()
    except Exception as error:
        LOGGER.warning(
            "local observability could not read storage status (%s)",
            type(error).__name__,
        )
        raw_retention = {}

    try:
        limiter = manager.inference.tracking_limiter.status()
        limiter = limiter if isinstance(limiter, dict) else {}
    except Exception as error:
        LOGGER.warning(
            "local observability could not read tracking capacity (%s)",
            type(error).__name__,
        )
        limiter = {}

    try:
        raw_speech = manager.speech_status()
    except Exception as error:
        LOGGER.warning(
            "local observability could not read speech status (%s)",
            type(error).__name__,
        )
        raw_speech = {}

    try:
        databases = _database_snapshot(
            database_metrics_snapshot(include_subsecond=True),
            getattr(manager, "database_write_lock", None),
            getattr(manager, "events", None),
        )
    except Exception as error:
        LOGGER.warning(
            "local observability could not read database metrics (%s)",
            type(error).__name__,
        )
        databases = {}

    retention_timing = _retention_timing_snapshot(manager)
    tracking_config = config.detector.tracking
    active_camera_ids = [
        camera["id"] for camera in cameras if camera["tracking"]["active"]
    ]
    return {
        "schema_version": PROTOCOL_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "process": {
            "instance_id": str(instance_id),
            "pid": os.getpid(),
            "uptime_seconds": round(max(0.0, float(uptime_seconds)), 1),
            "stopping": bool(stopping),
        },
        "tracking": {
            "settings": {
                "enabled": bool(tracking_config.enabled),
                "analysis_mode": tracking_config.analysis_mode,
                "max_active_cameras": int(tracking_config.max_active_cameras),
                "adaptive_burst_enabled": bool(tracking_config.adaptive_burst_enabled),
                "burst_max_active_cameras": int(
                    tracking_config.burst_max_active_cameras
                ),
                "capacity_wait_seconds": float(tracking_config.capacity_wait_seconds),
                "deferred_reid_enabled": bool(tracking_config.deferred_reid_enabled),
            },
            "capacity": {
                "active": int(_number(limiter.get("active"))),
                "baseline": int(
                    _number(limiter.get("baseline"), tracking_config.max_active_cameras)
                ),
                "burst_limit": int(
                    _number(
                        limiter.get("burst_limit"),
                        tracking_config.burst_max_active_cameras,
                    )
                ),
                "burst_enabled": bool(
                    limiter.get("burst_enabled", tracking_config.adaptive_burst_enabled)
                ),
                "burst_admissions": int(_number(limiter.get("burst_admissions"))),
                "burst_denials": int(_number(limiter.get("burst_denials"))),
                "active_camera_ids": active_camera_ids,
            },
            "activity_since_restart": {
                "requests": sum(
                    camera["tracking"]["capacity_requests"] for camera in cameras
                ),
                "waits": sum(camera["tracking"]["capacity_waits"] for camera in cameras),
                "timeouts": sum(
                    camera["tracking"]["capacity_timeouts"] for camera in cameras
                ),
            },
        },
        "detector": _detector_snapshot(config, raw_detector),
        "resources": _resources_snapshot(
            raw_detector,
            getattr(getattr(manager, "inference", None), "semantic_search", None),
        ),
        "storage": _storage_snapshot(raw_retention),
        **({"retention_timing": retention_timing} if retention_timing else {}),
        "database_retention": _database_retention_snapshot(
            getattr(manager, "database_retention", None)
        ),
        "shadow_run": _shadow_run_snapshot(config, getattr(manager, "shadow_run", None)),
        "speech": _speech_snapshot(raw_speech),
        "databases": databases,
        "cameras": cameras,
        "recent_logs": _recent_log_snapshot(log_rows),
    }


def _encode_response(response: dict[str, Any]) -> bytes:
    def encode(value: dict[str, Any]) -> bytes:
        return json.dumps(value, separators=(",", ":"), allow_nan=False).encode("utf-8")

    encoded = encode(response) + b"\n"
    if len(encoded) <= MAX_RESPONSE_BYTES:
        return encoded
    status = response.get("status")
    if not isinstance(status, dict):
        return encoded
    if "retention_timing" in status:
        # Drop only the optional timing first, without changing the shared snapshot.
        reduced = status.copy()
        del reduced["retention_timing"]
        return _encode_response({**response, "status": reduced})
    databases = status.get("databases")
    key = "subsecond_transactions"
    if not isinstance(databases, dict) or key not in databases:
        return encoded
    # Only re-encode if the optional field alone pushed this response over
    # the client limit. Count its compact JSON and any separating comma.
    added = len(encode({key: databases[key]})) - len(b"{}") + int(len(databases) > 1)
    if len(encoded) - added > MAX_RESPONSE_BYTES:
        return encoded
    reduced = databases.copy()
    del reduced[key]
    return encode({**response, "status": {**status, "databases": reduced}}) + b"\n"


class LocalObservabilityServer:
    """One-command JSON protocol over an owner-only Unix-domain socket."""

    def __init__(
        self,
        status_provider: Callable[[], dict[str, Any]],
        socket_path: Path | str | None = None,
        lag_monitor: EventLoopLagMonitor | None = None,
    ) -> None:
        self.status_provider = status_provider
        # Owned here so the app lifespan that starts/stops this server also
        # owns the continuous loop-lag task.
        self.lag_monitor = lag_monitor if lag_monitor is not None else EventLoopLagMonitor()
        self.socket_path = Path(socket_path) if socket_path is not None else default_socket_path()
        self._server: asyncio.AbstractServer | None = None
        self._clients: set[asyncio.Task[None]] = set()
        self._status_tasks: set[asyncio.Task[dict[str, Any]]] = set()
        self._socket_identity: tuple[int, int] | None = None

    @staticmethod
    def _prepare_parent(path: Path) -> None:
        parent = path.parent
        prepare_private_directory(
            parent,
            # Earlier FFmpeg helpers created this shared directory as 0755.
            # Custom socket parents remain strictly validated, never chmodded.
            repair_mode=parent == SERVICE_RUNTIME_DIRECTORY,
        )

    async def _remove_stale_socket(self) -> None:
        try:
            info = self.socket_path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(info.st_mode):
            raise RuntimeError(
                f"refusing to replace non-socket observability path: {self.socket_path}"
            )
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(self.socket_path)), timeout=0.25
            )
        except (ConnectionRefusedError, FileNotFoundError):
            self.socket_path.unlink(missing_ok=True)
            return
        except asyncio.TimeoutError as error:
            raise RuntimeError(
                f"observability socket is already in use: {self.socket_path}"
            ) from error
        writer.close()
        await writer.wait_closed()
        raise RuntimeError(f"another SurvNG observability server is active: {self.socket_path}")

    def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.create_task(self._handle(reader, writer))
        self._clients.add(task)
        task.add_done_callback(self._clients.discard)

    @staticmethod
    def _peer_is_allowed(writer: asyncio.StreamWriter) -> bool:
        if not hasattr(socket, "SO_PEERCRED"):
            return True
        connected = writer.get_extra_info("socket")
        if connected is None:
            return False
        try:
            credentials = connected.getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
            )
            _peer_pid, peer_uid, _peer_gid = struct.unpack("3i", credentials)
        except (OSError, struct.error):
            return False
        return peer_uid in {0, os.geteuid()}

    async def _read_status(self) -> dict[str, Any]:
        if len(self._status_tasks) >= MAX_STATUS_PROVIDERS:
            raise ValueError("runtime status is busy")
        abandoned = threading.Event()

        def read() -> dict[str, Any]:
            # A queued executor call might otherwise first touch the manager
            # after its client and the observability server have shut down.
            if abandoned.is_set():
                return {}
            return self.status_provider()

        task = asyncio.create_task(asyncio.to_thread(read))
        self._status_tasks.add(task)
        task.add_done_callback(self._status_tasks.discard)
        try:
            # Cancelling the await cannot stop a running thread. Keep the
            # provider counted until it has actually returned its lease.
            return await asyncio.wait_for(asyncio.shield(task), DEFAULT_IO_TIMEOUT_SECONDS)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            abandoned.set()
            task.add_done_callback(self._observe_late_result)
            raise

    @staticmethod
    def _observe_late_result(task: asyncio.Task[dict[str, Any]]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            LOGGER.warning("late local status provider failed (%s)", type(error).__name__)

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        response: dict[str, Any]
        try:
            if not self._peer_is_allowed(writer):
                response = {"ok": False, "error": "local peer is not authorized"}
            else:
                raw = await asyncio.wait_for(
                    reader.readline(), timeout=DEFAULT_IO_TIMEOUT_SECONDS
                )
                if not raw or len(raw) > MAX_REQUEST_BYTES or not raw.endswith(b"\n"):
                    raise ValueError("invalid request framing")
                request = json.loads(raw)
                if not isinstance(request, dict) or request.get("command") != "status":
                    raise ValueError("unsupported command")
                if int(request.get("version") or 0) != PROTOCOL_VERSION:
                    raise ValueError("unsupported protocol version")
                loop = asyncio.get_running_loop()
                probe_started = loop.time()
                await asyncio.sleep(0.01)
                probe_lag_ms = max(0.0, (loop.time() - probe_started - 0.01) * 1000)
                status_payload = await self._read_status()
                status_payload = {
                    **status_payload,
                    "event_loop": {
                        "tasks": len(asyncio.all_tasks(loop)),
                        "probe_lag_ms": round(probe_lag_ms, 3),
                        "lag": _event_loop_lag_snapshot(self.lag_monitor.snapshot()),
                    },
                }
                response = {"ok": True, "status": status_payload}
        except asyncio.TimeoutError:
            response = {"ok": False, "error": "runtime status timed out"}
        except (ValueError, json.JSONDecodeError) as error:
            response = {"ok": False, "error": str(error)}
        except asyncio.CancelledError:
            writer.close()
            raise
        except Exception as error:
            LOGGER.warning(
                "local observability request failed (%s)", type(error).__name__
            )
            response = {"ok": False, "error": "runtime status is unavailable"}
        try:
            writer.write(_encode_response(response))
            await writer.drain()
        except (ConnectionError, BrokenPipeError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, BrokenPipeError):
                pass

    async def start(self) -> None:
        if self._server is not None:
            return
        if not self.socket_path.is_absolute():
            raise ValueError("observability socket path must be absolute")
        self._prepare_parent(self.socket_path)
        await self._remove_stale_socket()
        try:
            self._server = await asyncio.start_unix_server(
                self._accept,
                path=str(self.socket_path),
                limit=MAX_REQUEST_BYTES + 1,
            )
            info = self.socket_path.lstat()
            self._socket_identity = (info.st_dev, info.st_ino)
            self.socket_path.chmod(0o600)
            self.lag_monitor.start()
        except BaseException:
            await self.stop()
            raise
        LOGGER.info("local observability ready at %s", self.socket_path)

    async def stop(self) -> None:
        await self.lag_monitor.stop()
        server = self._server
        self._server = None
        if server is not None:
            server.close()
            await server.wait_closed()
        tasks = tuple(self._clients)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._clients.clear()
        try:
            info = self.socket_path.lstat()
        except FileNotFoundError:
            return
        identity = (info.st_dev, info.st_ino)
        if stat.S_ISSOCK(info.st_mode) and identity == self._socket_identity:
            self.socket_path.unlink(missing_ok=True)
        self._socket_identity = None


def request_runtime_status(
    socket_path: Path | str | None = None,
    *,
    timeout: float = DEFAULT_IO_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Synchronously request a status snapshot for the CLI."""
    path = Path(socket_path) if socket_path is not None else default_socket_path()
    request = json.dumps(
        {"version": PROTOCOL_VERSION, "command": "status"}, separators=(",", ":")
    ).encode("utf-8") + b"\n"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(max(0.1, float(timeout)))
        client.connect(str(path))
        client.sendall(request)
        response_file = client.makefile("rb")
        raw = response_file.readline(MAX_RESPONSE_BYTES + 1)
    if not raw or len(raw) > MAX_RESPONSE_BYTES or not raw.endswith(b"\n"):
        raise RuntimeError("invalid response from SurvNG observability socket")
    response = json.loads(raw)
    if not isinstance(response, dict) or not response.get("ok"):
        detail = response.get("error") if isinstance(response, dict) else None
        raise RuntimeError(str(detail or "SurvNG runtime status is unavailable"))
    status_payload = response.get("status")
    if not isinstance(status_payload, dict):
        raise RuntimeError("SurvNG observability response did not contain a status object")
    return status_payload
