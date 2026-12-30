from __future__ import annotations

import asyncio
import json
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from survng import ctl
from survng.app.config import AppConfig
from survng.app.ffmpeg_process import named_ffmpeg_executable
from survng.app.local_observability import (
    LocalObservabilityServer,
    MAX_RECENT_LOG_BYTES,
    MAX_RECENT_LOG_ROWS,
    MAX_MOTION_STAGES,
    _process_gpu,
    _process_memory,
    _resource_processes,
    _resources_snapshot,
    build_runtime_status,
    request_runtime_status,
)


def _manager(secret: str = "must-not-leak") -> SimpleNamespace:
    return SimpleNamespace(
        statuses=Mock(return_value=[{
            "id": "gate",
            "name": "Gate",
            "running": True,
            "connected": True,
            "capture_connectivity": "healthy",
            "last_frame_age_seconds": 0.2,
            "recording": True,
            "recording_enabled": True,
            "detection_enabled": True,
            "onvif_connected": True,
            "last_error": secret,
            "stream_url": f"rtsp://admin:{secret}@camera/live",
            "incidents": {
                "object_activity_attribution": {
                    "mode": "enforce",
                    "scene_context_memory_entries": 3,
                    "enforced_suppressions": 2,
                },
                "private_key": secret,
            },
        }]),
        detector_status=Mock(return_value={
            "ready": True,
            "configured_device": "GPU",
            "runtime": {
                "queue_depth": 1,
                "total_inferences": 30,
                "failed_inferences": 2,
                "last_error": secret,
            },
            "isolation": {
                "configured_workers": 2,
                "alive_workers": 2,
                "pending_requests": 1,
            },
            "recorded_decode": {
                "max_processes": 3,
                "active_processes": 1,
                "active_workflows": 1,
                "memory_per_process_bytes": 112 << 20,
                "observed_frame_bytes": 8 << 20,
                "memory_budget_bytes": 336 << 20,
                "reserved_bytes": 112 << 20,
                "waiting": 2,
                "camera_allocations": {"private": secret},
                "waiting_workflow": 1,
                "waiting_memory": 0,
                "waiting_process": 1,
                "workflow_wait_count": 12,
                "workflow_wait_ms": 81.2,
                "workflow_timeout_wait_ms": 40,
                "decode_workflow_wait_ms_p95": 6.4,
                "decode_workflow_wait_ms_p99": 13,
                "workflow_timeouts": 1,
                "admitted_processes": 24,
                "admitted_workflows": 11,
                "process_wait_ms": 75.2,
                "memory_wait_ms": 1.6,
                "decode_process_wait_ms_p95": 2,
                "decode_process_wait_ms_p99": 3,
                "decode_memory_wait_ms_p95": 1,
                "decode_memory_wait_ms_p99": 2,
                "process_timeouts": 3,
                "memory_timeouts": 4,
            },
            "model_path": f"/models/{secret}",
        }),
        recorder=SimpleNamespace(retention_status=Mock(return_value={
            "state": "idle",
            "last_plan_at": "2026-08-29T12:00:00+00:00",
            "plan": {
                "storage": {
                    "total_bytes": 1000,
                    "used_bytes": 400,
                    "free_bytes": 600,
                    "free_percent": 60.0,
                },
                "path": f"/storage/{secret}",
            },
        })),
    )


def test_runtime_status_is_effective_and_strictly_allowlisted() -> None:
    secret = "secret-token-password"
    config = AppConfig(
        cameras=[{
            "id": "gate",
            "name": "Gate",
            "stream_url": f"rtsp://admin:{secret}@camera/live",
        }],
    )

    payload = build_runtime_status(
        config,
        _manager(secret),
        instance_id="instance-one",
        uptime_seconds=12.34,
        stopping=False,
    )

    assert payload["cameras"][0]["scene_context"] == {
        "entries": 3,
        "mode": "enforce",
        "enforced_suppressions": 2,
    }
    assert payload["detector"]["ready"] is True
    assert payload["detector"]["recorded_decode"] == {
        "configured_processes": 3,
        "active_processes": 1,
        "active_workflows": 1,
        "memory_per_process_bytes": 112 << 20,
        "observed_frame_bytes": 8 << 20,
        "memory_budget_bytes": 336 << 20,
        "reserved_bytes": 112 << 20,
        "waiting": 2,
        "waiting_workflow": 1,
        "waiting_memory": 0,
        "waiting_process": 1,
        "workflow_wait_count": 12,
        "workflow_wait_ms": 81.2,
        "workflow_timeout_wait_ms": 40,
        "decode_workflow_wait_ms_p95": 6.4,
        "decode_workflow_wait_ms_p99": 13,
        "workflow_timeouts": 1,
        "admitted_processes": 24,
        "admitted_workflows": 11,
        "process_wait_ms": 75.2,
        "memory_wait_ms": 1.6,
        "decode_process_wait_ms_p95": 2,
        "decode_process_wait_ms_p99": 3,
        "decode_memory_wait_ms_p95": 1,
        "decode_memory_wait_ms_p99": 2,
        "process_timeouts": 3,
        "memory_timeouts": 4,
    }
    assert payload["storage"]["free_bytes"] == 600
    assert payload["cameras"][0]["connectivity"] == "healthy"
    encoded = json.dumps(payload)
    assert secret not in encoded
    assert "rtsp://" not in encoded
    assert "stream_url" not in encoded
    assert "private_key" not in encoded


def test_device_gate_is_allowlisted() -> None:
    secret = "secret-token-password"
    manager = _manager(secret)
    status = manager.detector_status.return_value
    status["runtime"]["workloads"] = {
        "accepting": True,
        "security_active": 1,
        "optional_active": 0,
        "optional_object_queue": {
            "waiting": 1, "queued": 23, "expired": 2, "overflow": 3,
            "cancelled": 4, "fenced": 5, "priority_deferred": 6, "error": secret,
        },
        "private": secret,
        "classes": {
            "enrichment": {
                "admitted": 40,
                "completed": 40,
                "shed": 6,
                "timed_out": 0,
                "max_wait_ms": 12.5,
                "admission_wait_ms_p95": 3.0,
                "error": secret,
            },
            "bad key!": {"shed": 1},
        },
        "enrichment_sources": {
            "scene_confirmation": {"admitted": 30, "rejected": 2, "error": secret},
            f"rtsp://{secret}": {"admitted": 1, "rejected": 0},
        },
    }

    detector = build_runtime_status(
        AppConfig(),
        manager,
        instance_id="instance-one",
        uptime_seconds=1.0,
        stopping=False,
    )["detector"]

    assert detector["device_gate"]["accepting"] is True
    assert detector["device_gate"]["security_active"] == 1
    assert detector["device_gate"]["optional_object_queue"] == {
        "waiting": 1, "queued": 23, "expired": 2, "overflow": 3,
        "cancelled": 4, "fenced": 5, "priority_deferred": 6,
    }
    assert detector["device_gate"]["classes"] == {
        "enrichment": {
            "admitted": 40,
            "completed": 40,
            "shed": 6,
            "timed_out": 0,
            "max_wait_ms": 12.5,
            "admission_wait_ms_p95": 3.0,
        },
    }
    assert detector["device_gate"]["enrichment_sources"] == {
        "scene_confirmation": {"admitted": 30, "rejected": 2},
    }
    assert secret not in str(detector["device_gate"])
    assert secret not in json.dumps(detector)


def test_live_frame_times_are_reported_without_free_text() -> None:
    from survng.app.local_observability import _camera_snapshot

    secret = "rtsp://viewer:secret@camera/main"
    live = _camera_snapshot({"capture_stats": {"live": {
        "frames_received": 9, "frames_timed_by_packet": 7, "capture_delay_last_ms": 412.5, "note": secret,
    }}})["live_frames"]
    assert live == {"received": 9, "timed_by_packet": 7, "out_of_order": 0, "capture_delay_ms": 412.5}
    assert _camera_snapshot({})["live_frames"]["received"] == 0


def test_runtime_status_log_tail_is_bounded_allowlisted_and_redacted() -> None:
    secret = "observer-secret-value"
    log_rows = [
        {
            "time": f"2026-08-29T12:00:{index:02d}+00:00",
            "level": "ERROR",
            "logger": "survng.camera",
            "message": (
                f"camera failed password={secret} "
                f"at rtsp://admin:{secret}@camera-{index}/live "
                f"see https://example.test/private/{secret}"
            ),
            "exception": f"traceback leaked {secret}",
            "structured_extra": {"api_token": secret},
        }
        for index in range(MAX_RECENT_LOG_ROWS + 25)
    ]

    payload = build_runtime_status(
        AppConfig(),
        _manager(secret),
        instance_id="instance-one",
        uptime_seconds=12.34,
        stopping=False,
        log_rows=log_rows,
    )

    recent = payload["recent_logs"]
    assert len(recent["entries"]) <= MAX_RECENT_LOG_ROWS
    assert recent["serialized_bytes"] <= MAX_RECENT_LOG_BYTES
    assert recent["truncated"] is True
    assert set(recent["entries"][0]) == {
        "timestamp",
        "level",
        "logger",
        "message",
    }
    encoded = json.dumps(recent)
    assert secret not in encoded
    assert "rtsp://" not in encoded
    assert "https://" not in encoded
    assert "[redacted-url]" in encoded
    assert "traceback" not in encoded
    assert "structured_extra" not in encoded


def test_motion_projection_excludes_payloads_and_preserves_unavailable_values() -> None:
    manager = _manager()
    raw = manager.statuses.return_value[0]
    raw["motion_qualification"] = {
        "mode": "camera_rescue", "metrics_instance_id": "motion-one",
        "continuous_frames": 0, "continuous_candidates": float("nan"),
        "analysis_runtime": {"qualification_count": True, "preprocess_total_ms": float("inf")},
        "debug": {"enabled": False, "snapshot": {"image": "secret-payload"}, "last_error": "secret-payload"},
        "pipeline": {
            "configuration": [{"stage_id": "background", "implementation": "adaptive_ema_background", "options": {"password": "secret-payload"}}],
            "stages": {"background": {"calls": 1, "total_ms": 0.123456789, "last_error": "secret-payload"}},
        },
        "continuous_last_result": {"features": {"token": "secret-payload"}},
        "demand": {"frame_analysis_required": "false"},
    }
    payload = build_runtime_status(AppConfig(), manager, instance_id="one", uptime_seconds=10, stopping=False)
    motion = payload["cameras"][0]["motion"]
    assert motion["continuous_frames"] == 0
    assert motion["continuous_candidates"] is None
    assert motion["analysis"]["qualification_count"] is None
    assert motion["analysis"]["preprocess_total_ms"] is None
    assert motion["analysis"]["qualification_total_ms"] is None
    assert motion["debug"]["enabled"] is False
    assert motion["demand"]["frame_analysis_required"] is None
    assert motion["pipelines"]["observation"] is None
    assert motion["pipelines"]["qualification"]["stages"][0]["total_ms"] == 0.123456789
    assert "secret-payload" not in json.dumps(payload, allow_nan=False)
    manager.statuses.assert_called_once()

    del raw["motion_qualification"]
    assert build_runtime_status(AppConfig(), manager, instance_id="one", uptime_seconds=10, stopping=False)["cameras"][0]["motion"] is None


def test_owner_button_counters_are_numeric_and_worker_scoped() -> None:
    from survng.app.config import CameraConfig
    from survng.app.onvif_events import OnvifEventListener
    from survng.app.refinement_activity import RefinementActivity

    manager = _manager()
    raw = manager.statuses.return_value[0]
    activity = RefinementActivity()
    camera = CameraConfig.model_validate({
        "id": "gate", "name": "Gate", "stream_url": "rtsp://example.invalid/main",
        "doorbell": {"enabled": True, "topics": ["private-topic"]},
    })
    listener = OnvifEventListener(camera, Mock(), register=False)
    listener._thread = SimpleNamespace(is_alive=lambda: True)
    listener.doorbell_parsed = 9
    listener.doorbell_notifications = 7
    listener.doorbell_presses = 2
    listener.doorbell_duplicates = "private-topic"
    listener.last_doorbell_press_at = "private-topic"
    manager.workers = {"gate": SimpleNamespace(
        motion_incidents=SimpleNamespace(refinement_activity=activity), onvif=listener,
    )}
    raw["incidents"]["refinement_instance"] = activity.instance

    def snapshot():
        return build_runtime_status(AppConfig(), manager, instance_id="one", uptime_seconds=1, stopping=False)

    status = snapshot()
    assert "private-topic" not in json.dumps(status, allow_nan=False)
    counters = {k: v for k, v in status["cameras"][0].items() if k.startswith("onvif_doorbell_")}
    assert counters == {
        "onvif_doorbell_parsed": 9, "onvif_doorbell_duplicates": None,
        "onvif_doorbell_motion_priority": 0, "onvif_doorbell_notifications": 7,
        "onvif_doorbell_inactive": 0, "onvif_doorbell_unknown_state": 0,
        "onvif_doorbell_presses": 2, "onvif_doorbell_handoff_attempts": 0,
        "onvif_doorbell_state_resets": 0,
    }
    raw["incidents"]["refinement_instance"] = "previous"
    assert "onvif_doorbell_parsed" not in snapshot()["cameras"][0]
    raw["incidents"]["refinement_instance"] = activity.instance
    camera.doorbell.enabled = False
    assert "onvif_doorbell_parsed" not in snapshot()["cameras"][0]


def test_owner_button_counters_skip_listener_replaced_during_status() -> None:
    from survng.app.config import CameraConfig
    from survng.app.onvif_events import OnvifEventListener
    from survng.app.onvif_handoff import PushContinuity
    from survng.app.refinement_activity import RefinementActivity

    manager = _manager()
    activity = RefinementActivity()
    raw = manager.statuses.return_value[0]
    raw["incidents"]["refinement_instance"] = activity.instance
    camera = CameraConfig.model_validate({
        "id": "gate", "name": "Gate", "stream_url": "rtsp://example.invalid/main",
        "onvif": {"enabled": True, "transport": "push", "host": "example.invalid", "username": "test"},
        "doorbell": {"enabled": True},
    })
    listener = OnvifEventListener(camera, Mock(), register=False)
    listener._thread = SimpleNamespace(is_alive=lambda: True)
    listener.doorbell_parsed = 7
    worker = SimpleNamespace(
        camera=camera, motion_incidents=SimpleNamespace(refinement_activity=activity),
        onvif=listener, lifecycle=SimpleNamespace(), status_reporter=SimpleNamespace(),
        handle_motion_event=Mock(), handle_doorbell_press=Mock(),
    )
    manager.workers = {"gate": worker}
    continuity = PushContinuity([camera])

    def park_after_status():
        continuity.park(worker)
        assert worker.onvif is not listener
        return [raw]

    def counters():
        status = build_runtime_status(AppConfig(), manager, instance_id="one", uptime_seconds=1, stopping=False)
        return status["cameras"][0]

    assert counters()["onvif_doorbell_parsed"] == 7
    manager.statuses.side_effect = park_after_status
    assert "onvif_doorbell_parsed" not in counters()
    manager.statuses.side_effect = None
    assert "onvif_doorbell_parsed" not in counters()  # Still parked on the idle copy.

    def start_another_listener():
        worker.onvif = listener.idle_copy()
        worker.onvif._thread = listener._thread
        return [raw]

    worker.onvif = listener
    manager.statuses.side_effect = start_another_listener
    assert "onvif_doorbell_parsed" not in counters()


def test_owner_refinement_activity_is_bounded_allowlisted_and_generation_scoped(monkeypatch) -> None:
    from survng.app import local_observability as module
    from survng.app.refinement_activity import MAX_ACTIVITY_ROWS, RefinementActivity

    manager = _manager()
    raw = manager.statuses.return_value[0]
    activity = RefinementActivity()
    manager.workers = {"gate": SimpleNamespace(motion_incidents=SimpleNamespace(refinement_activity=activity))}
    raw["incidents"]["refinement_instance"] = activity.instance
    raw["incidents"]["refinement_jobs"] = {"stale_event_unclaimed": 3, "stale_event_released": 2}
    raw["incidents"]["refinement_worker_alive"] = True
    raw["motion_qualification"] = {"mode": "camera_rescue"}

    for _ in range(MAX_ACTIVITY_ROWS):
        activity.begin("claim")
        activity.claimed({
            "id": "secret-payload", "reclaimed": True, "attempts": 2,
            "payload": {"message": "secret-payload", "evidence_ready_epoch": float("inf")},
            "lease_owner": "secret-payload", "available_at": "secret-payload",
        })
        activity.evidence_stage("secret-payload")
        activity.prepare_retry("nonterminal", rejection="secret-payload", timing={
            "workflow_ms": float("inf"), "phases_ms": {
                "secret-payload": 4, "recording_samples_decoded": True,
                "recording_samples_requested": 1.5, "recording_batch_processes": -1,
                "refinement_plan_samples": 2**2000, "recording_wait_ms": float("nan"),
                "decode_budget_wait_ms": "secret-payload", "detector_request_ms": 2.12345,
            },
        })
        activity.retry(True)
    activity.begin("secret-payload")

    def snapshot():
        return build_runtime_status(AppConfig(), manager, instance_id="one", uptime_seconds=1, stopping=False)

    status = snapshot()
    assert "secret-payload" not in json.dumps(status, allow_nan=False)
    refinement = status["cameras"][0]["motion"]["refinement"]
    assert refinement["refinement_worker_alive"] is True
    assert refinement["stale_event_unclaimed"] == 3
    assert refinement["stale_event_released"] == 2
    detail = status["refinement_activity"]["gate"]
    assert len(detail["recent"]) == detail["evicted"] == MAX_ACTIVITY_ROWS
    assert detail["recent"][-2]["action"] == "reclaim"
    assert detail["recent"][-1]["action"] == "retry"
    row = detail["recent"][-1]
    assert row["sampling_failure"] is row["decision_reason"] is None
    assert row["detector_request_ms"] == 2.123
    assert not set(row).intersection({
        "workflow_ms", "recording_samples_decoded", "recording_samples_requested",
        "recording_batch_processes", "refinement_plan_samples", "recording_wait_ms",
        "decode_budget_wait_ms", "phases_ms",
    })
    detail["recent"][-1]["stage_ms"]["inference"] = 5
    monkeypatch.setattr(module, "MAX_REFINEMENT_ROWS", 1)
    latest = snapshot()["refinement_activity"]["gate"]
    assert len(latest["recent"]) == 1
    assert latest["recent"][0]["seq"] == MAX_ACTIVITY_ROWS * 2
    assert "inference" not in latest["recent"][0]["stage_ms"]

    # If optional detail alone exceeds the wire limit, keep the rest intact.
    original = {"cameras": status["cameras"]}
    response = {"status": {**original, "refinement_activity": status["refinement_activity"]}}
    monkeypatch.setattr(module, "MAX_RESPONSE_BYTES", len(module._encode_response({"status": original})))
    assert json.loads(module._encode_response(response))["status"] == original
    assert "refinement_activity" in response["status"]
    raw["incidents"]["refinement_instance"] = "previous"
    assert "refinement_activity" not in snapshot()


def test_refinement_burst_uses_spare_socket_capacity_without_starving_other_workers(monkeypatch) -> None:
    from survng.app import local_observability as module
    from survng.app import refinement_activity as activity

    now = 100.0
    monkeypatch.setattr(activity, "time", SimpleNamespace(monotonic=lambda: now, time=lambda: 1.0))
    workers = {str(i): activity.RefinementActivity() for i in range(13)}
    manager = SimpleNamespace(workers={
        key: SimpleNamespace(motion_incidents=SimpleNamespace(refinement_activity=worker))
        for key, worker in workers.items()
    })
    cameras = [{"id": key, "incidents": {"refinement_instance": worker.instance}}
               for key, worker in workers.items()]

    def turns(worker, count):
        for i in range(count):
            worker.begin("claim")
            worker.claimed({"id": i, "attempts": 1})
            worker.finish("complete")

    def counts():
        result = module._refinement_activity(manager, cameras)
        assert sum(len(status["recent"]) for status in result.values()) <= module.MAX_REFINEMENT_ROWS
        for status in result.values():
            rows = status["recent"]
            assert [r["seq"] for r in rows] == list(range(status["evicted"] + 1, rows[-1]["seq"] + 1))
        return {key: len(status["recent"]) for key, status in result.items()}

    for worker in workers.values():
        turns(worker, 37)
    now += 60
    assert set(counts().values()) == {24}
    # Reproduce the observed 62 changes with 31 synthetic turns. Keep the
    # ordinary response size for unrelated, previously busy workers.
    turns(workers["0"], 31)
    assert counts() == {key: 62 if key == "0" else 24 for key in workers}

    turns(workers["1"], 15)
    assert counts() == {key: {"0": 62, "1": 30}.get(key, 24) for key in workers}
    turns(workers["1"], 24)
    assert counts() == {key: 60 if key in {"0", "1"} else 24 for key in workers}
    # A replacement's data and its demand must both be fenced out.
    cameras[1]["incidents"]["refinement_instance"] = "retired"
    assert "1" not in counts()
    assert counts()["0"] == 62
    now += 60
    assert set(counts().values()) == {24}
    monkeypatch.setattr(module, "MAX_REFINEMENT_ROWS", len(cameras) * 4)
    turns(workers["0"], 32)
    assert set(counts().values()) == {4}


def test_owner_socket_trims_bursts_before_existing_history_and_ingress(monkeypatch) -> None:
    from survng.app import local_observability as module
    from survng.app.refinement_activity import RefinementActivity

    worker = RefinementActivity()
    for _ in range(71):
        worker.finish("discovery")

    worker_snapshot = worker.snapshot(64)

    def response(limit):
        return {"status": {
            "ingress_activity": {"first": {"sequence": 4}},
            "refinement_activity": {"first": {
                **worker_snapshot, "evicted": 71 - limit, "recent": worker_snapshot["recent"][-limit:],
            }},
        }}

    ordinary, expanded = response(24), response(64)
    monkeypatch.setattr(module, "MAX_RESPONSE_BYTES", len(module._encode_response(ordinary)))
    assert json.loads(module._encode_response(expanded)) == ordinary
    assert expanded == response(64)


def test_refinement_worker_timing_is_numeric_and_allowlisted() -> None:
    manager = _manager()
    raw = manager.statuses.return_value[0]
    raw["motion_qualification"] = {"mode": "camera_rescue"}
    raw["incidents"].update({
        "refinements_resumed": 3,
        "worker_stage_ms": {
            "refine": {"samples": 4, "p95_ms": 812.5, "last_error": "secret-payload"},
            "rtsp://secret@example/stream": {"samples": 1},
        },
        "store_lock_wait": {"jobs": {
            "contended": 2,
            "wait_p99_ms": float("inf"),
            "hold_p95_ms": 12.5,
        }},
        "scene_discovery": {"offered": 9, "superseded": 6, "event_at": "secret-payload"},
    })
    payload = build_runtime_status(AppConfig(), manager, instance_id="one", uptime_seconds=10, stopping=False)
    refinement = payload["cameras"][0]["motion"]["refinement"]
    assert refinement["refinements_resumed"] == 3
    assert refinement["worker_stage_ms"] == {
        "refine": {"samples": 4, "p50_ms": None, "p95_ms": 812.5, "p99_ms": None},
    }
    assert refinement["store_lock_wait"]["jobs"]["contended"] == 2
    assert refinement["store_lock_wait"]["jobs"]["wait_p99_ms"] is None
    assert refinement["store_lock_wait"]["jobs"]["hold_p95_ms"] == 12.5
    assert refinement["scene_discovery"]["superseded"] == 6
    encoded = json.dumps(payload, allow_nan=False)
    assert "secret-payload" not in encoded and "rtsp://" not in encoded


def test_motion_stage_projection_has_explicit_bounds() -> None:
    manager = _manager()
    manager.statuses.return_value[0]["motion_qualification"] = {
        "pipeline": {"stages": {f"stage-{i}": {"calls": i} for i in range(MAX_MOTION_STAGES + 2)}},
        "observation_pipeline": {"stages": {"rtsp://secret@example/stream": {}, "x" * 129: {}}},
    }
    payload = build_runtime_status(AppConfig(), manager, instance_id="one", uptime_seconds=10, stopping=False)
    pipelines = payload["cameras"][0]["motion"]["pipelines"]
    assert len(pipelines["qualification"]["stages"]) == MAX_MOTION_STAGES
    assert pipelines["qualification"]["truncated"] is True
    assert all(stage["stage_id"] is None for stage in pipelines["observation"]["stages"])
    assert "rtsp://" not in json.dumps(payload)


def test_owner_only_socket_serves_status_and_is_removed(tmp_path: Path) -> None:
    async def exercise() -> None:
        socket_path = tmp_path / "runtime" / "observability.sock"
        server = LocalObservabilityServer(
            lambda: {"schema_version": 1, "detector": {"ready": True}},
            socket_path,
        )
        await server.start()
        try:
            assert stat.S_IMODE(socket_path.parent.stat().st_mode) == 0o700
            assert stat.S_IMODE(socket_path.stat().st_mode) == 0o600
            payload = await asyncio.to_thread(request_runtime_status, socket_path)
            assert payload["detector"]["ready"] is True
            assert payload["event_loop"]["tasks"] >= 2
            assert payload["event_loop"]["probe_lag_ms"] >= 0
        finally:
            await server.stop()
        assert not socket_path.exists()

    asyncio.run(exercise())


def test_blocked_status_provider_does_not_fill_the_executor(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("survng.app.local_observability.DEFAULT_IO_TIMEOUT_SECONDS", 0.1)

    async def exercise() -> None:
        path = tmp_path / "runtime" / "status.sock"
        release = threading.Event()
        calls = []

        def blocked():
            calls.append(1)
            assert release.wait(3)
            return {"released": True}

        async def sample():
            reader, writer = await asyncio.open_unix_connection(str(path))
            try:
                writer.write(b'{"command":"status","version":1}\n')
                await writer.drain()
                return json.loads(await asyncio.wait_for(reader.readline(), 1))
            finally:
                writer.close()
                await writer.wait_closed()

        server = LocalObservabilityServer(blocked, path)
        await server.start()
        try:
            replies = await asyncio.gather(*(sample() for _ in range(16)))
            assert all(not reply["ok"] and reply["error"] for reply in replies)
            assert len(calls) == 2
            # Client timeouts cannot release a thread still using its manager.
            assert not (await sample())["ok"]
            assert len(calls) == 2
            release.set()
            async with asyncio.timeout(1):
                while server._status_tasks:
                    await asyncio.sleep(0.01)
            assert (await sample())["status"]["released"]
            assert len(calls) == 3
        finally:
            release.set()
            await server.stop()
        assert not server._clients

    asyncio.run(exercise())


def test_cancelled_status_does_not_begin_after_waiting_in_executor(tmp_path: Path) -> None:
    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        release = threading.Event()
        occupied = loop.run_in_executor(None, release.wait, 2)
        provider = Mock(return_value={})
        server = LocalObservabilityServer(provider, tmp_path / "status.sock")
        try:
            request = asyncio.create_task(server._read_status())
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert len(server._status_tasks) == 1
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
        finally:
            release.set()
            await occupied
        await asyncio.gather(*server._status_tasks)
        provider.assert_not_called()

    asyncio.run(exercise())


def test_cli_status_prints_json(monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        ctl,
        "request_runtime_status",
        lambda _path, timeout: {"schema_version": 1, "process": {"stopping": False}},
    )

    assert ctl.main(["status", "--socket", "/tmp/test.sock", "--compact"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "schema_version": 1,
        "process": {"stopping": False},
    }


def test_cli_default_socket_prefers_env_then_existing_service_socket(tmp_path: Path, monkeypatch) -> None:
    service_socket = tmp_path / "run-survng" / "observability.sock"
    monkeypatch.setattr(ctl, "SERVICE_SOCKET_PATH", str(service_socket))
    monkeypatch.setattr(ctl.os, "geteuid", lambda: 1000)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "xdg"))
    monkeypatch.setenv("SURVNG_OBSERVABILITY_SOCKET", str(tmp_path / "configured.sock"))
    assert ctl.default_socket_path() == tmp_path / "configured.sock"

    monkeypatch.delenv("SURVNG_OBSERVABILITY_SOCKET")
    # Service socket absent: the caller's development location.
    assert ctl.default_socket_path() == tmp_path / "xdg" / "survng" / "observability.sock"

    # The service user (any non-root euid) finds the unit's socket when it exists.
    service_socket.parent.mkdir()
    service_socket.touch()
    assert ctl.default_socket_path() == service_socket

    # A path that cannot be examined falls back instead of raising.
    blocker = tmp_path / "not-a-directory"
    blocker.touch()
    monkeypatch.setattr(ctl, "SERVICE_SOCKET_PATH", str(blocker / "observability.sock"))
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    assert ctl.default_socket_path() == Path("/tmp/survng-1000/observability.sock")

    # Root keeps the service path even before the server has created it.
    monkeypatch.setattr(ctl.os, "geteuid", lambda: 0)
    assert ctl.default_socket_path() == blocker / "observability.sock"


def test_server_refuses_insecure_parent_directory(tmp_path: Path) -> None:
    parent = tmp_path / "shared"
    parent.mkdir(mode=0o755)
    parent.chmod(0o755)
    server = LocalObservabilityServer(lambda: {}, parent / "status.sock")

    async def exercise() -> None:
        try:
            await server.start()
        except PermissionError as error:
            assert "mode 0700" in str(error)
        else:
            raise AssertionError("insecure socket parent should be rejected")

    asyncio.run(exercise())


def test_ffmpeg_and_observer_share_private_runtime_across_restarts(tmp_path: Path, monkeypatch) -> None:
    parent = tmp_path / "survng"
    monkeypatch.setattr("survng.app.local_observability.SERVICE_RUNTIME_DIRECTORY", parent)

    async def exercise() -> None:
        # Reproduce both startup orders, including an existing legacy 0755 root.
        for ffmpeg_first in (True, False, True):
            parent.mkdir(exist_ok=True)
            parent.chmod(0o755)
            if ffmpeg_first:
                assert named_ffmpeg_executable("sh", "survng-test", runtime_dir=parent) == str(parent / "survng-test")
            server = LocalObservabilityServer(lambda: {"ready": True}, parent / "observability.sock")
            await server.start()
            try:
                if not ffmpeg_first:
                    named_ffmpeg_executable("sh", "survng-test", runtime_dir=parent)
                assert stat.S_IMODE(parent.stat().st_mode) == 0o700
                assert stat.S_IMODE(server.socket_path.stat().st_mode) == 0o600
                payload = await asyncio.to_thread(request_runtime_status, server.socket_path)
                assert payload["ready"] is True
                assert payload["event_loop"]["tasks"] >= 2
            finally:
                await server.stop()
            assert not server.socket_path.exists()

    asyncio.run(exercise())


def test_resource_processes_map_live_worker_roles(monkeypatch) -> None:
    monkeypatch.setattr("survng.app.local_observability.os.getpid", lambda: 10)
    raw = {"workers": {
        "object": {"worker_pids": [11, 12, None]},
        "face": {"worker_pid": "rtsp://secret"},
        "depth": {"worker_pid": 13},
    }}

    assert _resource_processes(raw, 14) == [
        ("main", 10), ("object", 11), ("object", 12),
        ("depth", 13), ("semantic_search", 14),
    ]
    # A stopped semantic worker, or a PID already listed, is not repeated.
    assert _resource_processes(raw, 13)[-1] == ("depth", 13)


def _fake_proc(tmp_path: Path, pid: int, fds: dict[str, tuple[str, str]]) -> Path:
    base = tmp_path / str(pid)
    (base / "fd").mkdir(parents=True)
    (base / "fdinfo").mkdir()
    (base / "status").write_text("Name:\tpython\nVmRSS:\t   204800 kB\nThreads:\t52\n")
    for name, (target, info) in fds.items():
        (base / "fd" / name).symlink_to(target)
        (base / "fdinfo" / name).write_text(info)
    return tmp_path


def test_process_gpu_sums_drm_clients_once(tmp_path: Path) -> None:
    worker = (
        "drm-client-id:\t7\n"
        "drm-resident-system0:\t102 MiB\n"
        "drm-resident-stolen-system0:\t512 KiB\n"
        "drm-engine-render:\t2500000000 ns\n"
        "drm-engine-video:\t0 ns\n"
    )
    proc = _fake_proc(tmp_path, 42, {
        "7": ("/dev/dri/renderD128", worker),
        "8": ("/dev/dri/renderD128", worker),  # same client, second descriptor
        "9": ("/dev/null", "pos:\t0\n"),
    })

    assert _process_memory(42, proc) == {"rss_mb": 200.0, "threads": 52}
    assert _process_gpu(42, proc) == {
        "clients": 1,
        "resident_mb": 102.5,
        "busy_seconds": {"render": 2.5, "copy": 0.0, "video": 0.0, "video_enhance": 0.0},
    }


def test_idle_gpu_client_and_no_gpu_are_distinct(tmp_path: Path) -> None:
    idle = _fake_proc(tmp_path / "idle", 1, {
        "60": ("/dev/dri/renderD128", "drm-client-id:\t5\ndrm-resident-system0:\t12 KiB\ndrm-engine-render:\t0 ns\n"),
    })
    none = _fake_proc(tmp_path / "none", 2, {"3": ("/dev/null", "")})

    assert _process_gpu(1, idle)["clients"] == 1
    assert _process_gpu(1, idle)["busy_seconds"]["render"] == 0.0
    assert _process_gpu(2, none) == {"clients": 0, "resident_mb": 0.0, "busy_seconds": {}}
    assert _process_gpu(3, none) is None  # process gone


def test_resources_report_semantic_usage_without_index_queries(monkeypatch) -> None:
    semantic = SimpleNamespace(
        config=SimpleNamespace(enabled=True),
        worker_pid=None,
        searches_served=Mock(return_value={"text": 3, "image": 1, "private": "secret"}),
        search_timing=Mock(return_value={
            "last": {"kind": "text", "encode_ms": 41.5, "database_ms": 12.0,
                     "total_ms": 60.2, "prompts": 13.0, "query": "secret"},
            "average": {"encode_ms": 30.0, "total_ms": 45.0},
        }),
        status=Mock(side_effect=AssertionError("status() queries the index")),
    )

    snapshot = _resources_snapshot({}, semantic)

    assert snapshot["semantic_search"] == {
        "enabled": True,
        "searches_since_start": {"text": 3, "image": 1},
        "search_timing_ms": {
            "last": {"kind": "text", "encode_ms": 41.5, "database_ms": 12.0,
                     "total_ms": 60.2, "prompts": 13.0},
            "average": {"encode_ms": 30.0, "total_ms": 45.0},
        },
    }
    assert "secret" not in str(snapshot)
    assert [item["role"] for item in snapshot["processes"]] == ["main"]
    semantic.status.assert_not_called()


def test_runtime_status_includes_resources_without_semantic_service() -> None:
    status = build_runtime_status(
        AppConfig(), _manager(), instance_id="one", uptime_seconds=1.0, stopping=False,
    )

    assert status["resources"]["semantic_search"] == {
        "enabled": False, "searches_since_start": {}, "search_timing_ms": {},
    }
    assert status["resources"]["processes"][0]["role"] == "main"


def test_database_retention_status_is_allowlisted() -> None:
    secret = "rtsp://admin:secret@camera"
    manager = _manager()
    manager.database_retention = SimpleNamespace(status=Mock(return_value={
        "enabled": True, "dry_run": True, "running": False, "runs": 2,
        "next_run_at": "2026-11-12T03:00:00+00:00",
        "policy": {"empty_discovery_hours": 24.0, "activity_days": 30,
                   "motion_audit_days": 30, "interval_hours": 24.0, "run_at": "03:00",
                   "path": secret},
        "last_run": {
            "started_at": "2026-11-11T03:00:00+00:00", "dry_run": True,
            "duration_seconds": 42.5, "error": secret,
            "steps": {"motion_audits": {"eligible": 7, "deleted": 0, "sql": secret}},
            "motion_sample_files_deleted": 0,
            "motion_sample_file_failures": {"volume_unknown": 3, secret: 1, "os_error": secret},
        },
    }))

    status = build_runtime_status(
        AppConfig(), manager, instance_id="one", uptime_seconds=1.0, stopping=False,
    )["database_retention"]

    failures = status["last_run"]["motion_sample_file_failures"]
    assert failures["volume_unknown"] == 3
    assert failures["os_error"] == 0
    assert sum(failures.values()) == 3
    assert status["dry_run"] is True
    assert status["runs"] == 2
    assert status["policy"]["motion_audit_days"] == 30
    assert status["policy"]["run_at"] == "03:00"
    assert status["last_run"]["steps"]["motion_audits"] == {
        "eligible": 7, "deleted": 0, "skipped_batches": None,
    }
    assert status["last_run"]["steps"]["acquired_samples"] == {
        "eligible": None, "deleted": None, "skipped_batches": None,
    }
    assert secret not in json.dumps(status)


def test_database_retention_run_at_reports_only_a_clock_time() -> None:
    from survng.app.local_observability import _retention_run_at

    for value in ("rtsp://admin:secret@camera", "25:00", None, 3):
        assert _retention_run_at(value) is None


def test_database_retention_failure_reasons_match_the_retention_module() -> None:
    from survng.app import database_retention, local_observability

    assert (
        local_observability._RETENTION_FILE_FAILURE_REASONS
        == database_retention.MOTION_FILE_FAILURE_REASONS
    )


def test_owner_ingress_rows_are_fenced_bounded_and_optional(monkeypatch) -> None:
    from survng.app import local_observability as local
    from survng.app.ema_v2 import MotionEpisodeController
    from survng.app.motion_ingress import MotionEventIngressService

    manager = _manager()
    raw = manager.statuses.return_value[0]
    controller = MotionEpisodeController("gate")
    controller.start_generation(1)
    service = MotionEventIngressService(
        camera_id="gate", events=SimpleNamespace(episode_controller=controller),
        qualification=Mock(), state=Mock(),
    )
    service.state.begin_ingress.return_value = 1
    manager.workers = {"gate": SimpleNamespace(motion_ingress=service)}
    for _ in range(4):
        service.handle("private-topic", "private-message", active=False)

    def status():
        return build_runtime_status(AppConfig(), manager, instance_id="one", uptime_seconds=1, stopping=False)

    assert "ingress_activity" not in status()
    episode = {"incarnation_id": "other"}
    raw["motion_qualification"] = {"event_runtime": {"episode": episode}}
    assert "ingress_activity" not in status()
    episode["incarnation_id"] = controller.incarnation_id
    monkeypatch.setattr(local, "MAX_INGRESS_ROWS", 3)
    manager.statuses.return_value.append({"id": "other"})
    snapshot = status()
    gate = snapshot["ingress_activity"]["gate"]
    assert gate["sequence"] == 4 and gate["truncated"]
    assert [row["sequence"] for row in gate["rows"]] == [4]
    assert "private-" not in json.dumps(snapshot)
    assert controller.incarnation_id not in json.dumps(snapshot)
    assert "ingress_activity" not in snapshot["cameras"][0]
    core = {k: v for k, v in snapshot.items() if k != "ingress_activity"}
    monkeypatch.setattr(local, "MAX_RESPONSE_BYTES", len(local._encode_response({"status": core})))
    assert json.loads(local._encode_response({"status": snapshot})) == {"status": core}
    assert "ingress_activity" in snapshot
