from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
import socket
import subprocess
import tarfile
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest
from pydantic import ValidationError

from survng.app.config import AppConfig, CameraConfig, CameraHomeKitConfig, HomeKitConfig
from survng.app.config_application import TargetedConfigApplication, manager_owned_config
from survng.app.homekit import CameraWorker, HomeKitService, camera_port, private_directory, worker_settings
from survng.app.homekit_nodes import agent_archive, ffmpeg_archive, install_script, node_releases, public_api_root, runtime_archive
from survng.app.homekit_routes import HomeKitRouteDependencies, PairingReset, create_homekit_router, pairing_qr
from survng.app.media_sessions import MediaSessionManager
from survng.app.security import is_public_api_path, required_api_scope
from fastapi import HTTPException, Response


def configuration(tmp_path):
    return AppConfig(storage_dir=str(tmp_path), homekit=HomeKitConfig(enabled=True, bind="192.168.1.2"), cameras=[
        CameraConfig(id="porch", name="Porch", stream_url="rtsp://user:private-password@camera/main",
            homekit=CameraHomeKitConfig(enabled=True, object_motion=True, allow_software_encoding=True)),
        CameraConfig(id="yard", name="Yard", stream_url="rtsp://camera/yard", homekit=CameraHomeKitConfig(enabled=True, allow_software_encoding=True)),
    ])


@pytest.mark.parametrize(
    ("remote", "ready_at", "expected_motion_calls", "terminated_at"),
    [(False, 6, 1, 9), (False, None, 0, 120), (True, None, 0, 3)],
    ids=["slow-start-then-unhealthy", "local-grace-expires", "remote-restarts-promptly"],
)
def test_worker_control_startup_and_health_deadlines(
    tmp_path, monkeypatch, remote, ready_at, expected_motion_calls, terminated_at,
):
    from survng.app import homekit

    config = configuration(tmp_path)
    service = HomeKitService(config, MediaSessionManager(), "test-generation", lambda _: True)
    worker = CameraWorker(service, config, config.cameras[0])
    if remote:
        monkeypatch.setattr(service.nodes, "decision", lambda *_: "remote")
        monkeypatch.setattr(service.nodes, "remote_for", lambda *_: {
            "feeds": str(tmp_path / "feed"), "profile": {}, "encoding": {},
        })
    elapsed = 0
    stops = []

    def poll_pipe(*_args):
        nonlocal elapsed
        elapsed += 1
        return [], [], []

    def control(_path, method, _params=None):
        if method == "status":
            if elapsed != ready_at:
                raise ConnectionRefusedError
            return {"homeKitActive": True, "paired": False}
        assert method == "motion"
        assert elapsed == ready_at

    def terminate():
        if worker.process is not None:
            stops.append(elapsed)
            worker.process = None

    monkeypatch.setattr(homekit.homekit_build, "verified_release", lambda: (tmp_path, None))
    monkeypatch.setattr(homekit, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(homekit, "select", SimpleNamespace(select=poll_pipe))
    # Keep preflight isolated from the host LAN address and installed tools.
    monkeypatch.setattr(homekit, "socket", SimpleNamespace(
        AF_INET=socket.AF_INET, SOCK_DGRAM=socket.SOCK_DGRAM, socket=MagicMock(),
    ))
    monkeypatch.setattr(homekit, "subprocess", SimpleNamespace(
        run=Mock(side_effect=[
            SimpleNamespace(stdout=b"v24.0.0"),
            SimpleNamespace(stdout=b"libopus aac mjpeg"),
        ]),
        Popen=Mock(return_value=SimpleNamespace(stdin=io.BytesIO(), stdout=object(), poll=lambda: None)),
        PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL, SubprocessError=subprocess.SubprocessError,
    ))
    mocked_control = Mock(side_effect=control)
    monkeypatch.setattr(homekit, "control", mocked_control)
    monkeypatch.setattr(worker, "_terminate", terminate)
    monkeypatch.setattr(worker.stopping, "wait", lambda _delay: worker.stopping.set())
    try:
        worker._run()
    finally:
        service.nodes.close()

    assert [call.args[1] for call in mocked_control.call_args_list].count("motion") == expected_motion_calls
    assert stops == [terminated_at]


@pytest.mark.parametrize(
    ("version", "expected_error"),
    [
        (b"v24.24.0\n", "encoder_unavailable"),
        (b"v26.15.0\n", "encoder_unavailable"),
        (b"v22.24.0\n", "node_version_unsupported"),
        (b"v25.9.0\n", "node_version_unsupported"),
        (b"v2.4.0\n", "node_version_unsupported"),
        (b"", "node_version_unsupported"),
    ],
)
def test_worker_preflight_accepts_node_24_and_26_only(tmp_path, monkeypatch, version, expected_error):
    from survng.app import homekit

    config = configuration(tmp_path)
    service = HomeKitService(config, MediaSessionManager(), "test-generation", lambda _: True)
    worker = CameraWorker(service, config, config.cameras[0])
    monkeypatch.setattr(homekit, "socket", SimpleNamespace(
        AF_INET=socket.AF_INET, SOCK_DGRAM=socket.SOCK_DGRAM, socket=MagicMock(),
    ))
    # FFmpeg without the required encoders stops preflight right after the Node.js check.
    run = Mock(side_effect=[SimpleNamespace(stdout=version), SimpleNamespace(stdout=b"")])
    monkeypatch.setattr(homekit, "subprocess", SimpleNamespace(
        run=run, PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL, SubprocessError=subprocess.SubprocessError,
    ))
    try:
        worker._run()
    finally:
        service.nodes.close()

    assert worker.state["state"] == "blocked" and worker.state["error"] == expected_error
    assert run.call_count == (2 if expected_error == "encoder_unavailable" else 1)


def test_homekit_defaults_validation_and_stable_ports(tmp_path):
    assert not AppConfig().homekit.enabled
    assert not CameraHomeKitConfig().enabled
    assert not CameraHomeKitConfig().object_motion
    assert CameraHomeKitConfig().motion_min_priority == "normal"
    with pytest.raises(ValidationError):
        CameraHomeKitConfig(motion_min_priority="urgent")
    with pytest.raises(ValidationError):
        AppConfig(homekit={"enabled": True})
    with pytest.raises(ValidationError):
        HomeKitConfig(bind="0.0.0.0")
    with pytest.raises(ValidationError):
        CameraHomeKitConfig(port=80)
    config = configuration(tmp_path)
    assert camera_port(config.cameras[0]) == camera_port(config.cameras[::-1][1])
    config.cameras[1].homekit.port = camera_port(config.cameras[0])
    with pytest.raises(ValidationError, match="different ports"):
        AppConfig.model_validate(config.model_dump())


def test_worker_status_is_read_only_and_admin_can_retry(tmp_path, monkeypatch):
    from survng.app import homekit_build

    config = configuration(tmp_path)
    service = HomeKitService(config, MediaSessionManager(), "generation", lambda _: True)
    ensure = Mock(return_value=True)
    monkeypatch.setattr(service.builder, "ensure", ensure)
    monkeypatch.setattr(homekit_build, "verify", lambda: homekit_build.STALE)
    assert service.status()["workerBuild"] == homekit_build.STALE
    ensure.assert_not_called()

    router = create_homekit_router(HomeKitRouteDependencies(lambda: SimpleNamespace(homekit=service), lambda: service.config))
    path = "/api/homekit/worker/rebuild"
    assert required_api_scope("POST", path) == "admin"
    assert not is_public_api_path("POST", path)
    retry = next(route.endpoint for route in router.routes if route.path == path)
    response = Response()
    result = retry(response)
    assert result["requested"] is True
    assert result["job"] == service.builder.status()
    ensure.assert_called_once_with(config.homekit.node_path, force=True)
    assert response.headers["cache-control"] == "no-store"


def test_motion_is_opt_in_recent_object_evidence_and_expires(tmp_path):
    config = configuration(tmp_path)
    active = Mock(return_value=True)
    service = HomeKitService(config, MediaSessionManager(), "generation", active)
    payload = {"camera_id": "porch", "timestamp": datetime.now(timezone.utc).isoformat(), "objects": [{"label": "person"}]}
    service.observe_objects(payload)
    assert service.motion_active("porch")
    service.motion.clear()
    for changes in ({"historical": True}, {"source": "manual_openvino"}, {"objects": []}, {"incident_objects": []},
                    {"objects": [{"label": "person", "incident_eligible": False}]},
                    {"timestamp": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()},
                    {"camera_id": "yard"}, {"timestamp": "invalid"}, {"timestamp": None},
                    {"timestamp": 123}, {"incident_objects": 1}):
        service.observe_objects({**payload, **changes})
        assert not service.motion_active("porch")
    active.return_value = False
    service.observe_objects(payload)
    assert not service.motion_active("porch")
    assert "private-password" not in json.dumps(service.status())


@pytest.mark.parametrize(("minimum", "accepted"), [
    ("low", {"low", "normal", "high"}),
    ("normal", {"normal", "high"}),
    ("high", {"high"}),
])
def test_motion_uses_current_incident_priority(tmp_path, minimum, accepted):
    config = configuration(tmp_path)
    config.cameras[0].homekit.motion_min_priority = minimum
    lookup = Mock()
    service = HomeKitService(config, MediaSessionManager(), "generation", lambda _: True, incident_priority=lookup)
    payload = {"camera_id": "porch", "event_id": 42, "timestamp": datetime.now(timezone.utc).isoformat(),
               "incident_objects": [{"label": "person"}]}
    service.observe_objects({**payload, "camera_id": "yard"})
    service.observe_objects({**payload, "historical": True})
    lookup.assert_not_called()
    for priority in ("low", "normal", "high"):
        lookup.return_value = priority
        service.observe_objects(payload)
        lookup.assert_called_with(42)
        assert service.motion_active("porch") == (priority in accepted)
        service.clear_motion("porch")


@pytest.mark.parametrize(("validated", "priority"), [(False, "low"), (True, "low"), (True, "normal"), (True, "high")])
def test_motion_waits_for_priority_on_provisional_detection(tmp_path, validated, priority):
    import numpy as np

    from survng.app.detector import objects_to_json
    from survng.app.events import EventStore
    from survng.app.motion_pipeline import MotionDecisionHandler
    from survng.app.motion_pipeline.object_detection import RecordedDetectionResult
    from tests.test_scene_zone_admission import box, policy, recorded_frames, zone

    store = EventStore(tmp_path)
    if priority != "normal":
        store.save_incident_priority_rule({"label": "car", "priority": priority,
                                            "targets": [{"camera_id": "porch", "zone": "Road"}]})
    service = HomeKitService(configuration(tmp_path), MediaSessionManager(), "generation", lambda _: True,
                             incident_priority=store.incident_priority_for_event)
    now = datetime.now(timezone.utc)
    at = now.timestamp()
    qualification = {
        "trigger_source": "camera",
        "establishment_zone_policy": policy(zone("Road", "incident", 0, 1)),
        "camera_notice_admission": {"version": 1, "trigger_class": "generic_camera", "motion_validated": validated},
        "features": {"motion_regions": [[0.1, 0.5, 0.3, 0.9]]},
    }
    frame = np.zeros((100, 160, 3), dtype=np.uint8)
    live = {"label": "car", "confidence": 0.94, "box": box(20, 80), "zones": ["Road"],
            "incident_eligible": True, "provisional_detection": True, "frame_geometry_trusted": True,
            "detection_frame_width": 160, "detection_frame_height": 100}
    samples = recorded_frames("porch", at, [[("car", box(x, 80))] for x in (20, 50)])
    items = [item for sample in samples for item in sample["observations"]]
    for item in items:
        item.update(incident_eligible=True, temporal_consensus=True, activity_role="active", zones=["Road"])
    batch = {"status": "scene_observations", "observations": items, "samples": samples}
    handler = MotionDecisionHandler(
        camera_id="porch", events=store, snapshot_writer=lambda *_: "", object_serializer=objects_to_json,
        initial_detection_provider=lambda *_: RecordedDetectionResult(
            frame, [live], "", {}, refinement_pending=True, frame_source="live_fast_path", frame_captured_at_epoch=at),
        detection_provider=lambda *_: RecordedDetectionResult(
            frame, [items[-1], batch], "", {}, frame_source="recorded_main", frame_captured_at_epoch=at + 1),
        event_callback=lambda kind, payload: service.observe_objects(payload) if kind == "object" else None,
    )
    args = ("onvif/motion", "motion", now, qualification)
    event_id = handler.handle(*args).event_id
    # A validated notice can open a motion-only incident before the car is confirmed.
    assert (store.scene_incident(event_id=event_id) is not None) == validated
    assert not service.motion_active("porch")
    handler.refine(*args, existing_event_id=event_id)
    assert store.incident_priority_for_event(event_id) == priority
    assert service.motion_active("porch") == (priority != "low")


def test_unranked_motion_uses_low_only_while_provisional(tmp_path):
    config = configuration(tmp_path)
    lookup = Mock(return_value=None)
    service = HomeKitService(config, MediaSessionManager(), "generation", lambda _: True, incident_priority=lookup)
    payload = {"camera_id": "porch", "event_id": 1, "timestamp": datetime.now(timezone.utc).isoformat(),
               "objects": [{"label": "car", "provisional_detection": True}]}
    low = config.model_copy(deep=True)
    low.cameras[0].homekit.motion_min_priority = "low"
    service.reconfigure(low)
    service.observe_objects(payload)
    assert service.motion_active("porch")
    service.reconfigure(config)
    assert not service.motion_active("porch")
    service.observe_objects({**payload, "objects": [{"label": "car"}]})
    assert service.motion_active("porch")


def test_raising_minimum_preserves_only_the_high_motion_deadline(tmp_path):
    config = configuration(tmp_path)
    service = HomeKitService(config, MediaSessionManager(), "generation", lambda _: True)
    payload = {"camera_id": "porch", "timestamp": datetime.now(timezone.utc).isoformat(),
               "objects": [{"label": "person"}]}
    high_only = config.model_copy(deep=True)
    high_only.cameras[0].homekit.motion_min_priority = "high"
    with patch("survng.app.homekit.time.monotonic", return_value=100) as clock:
        service.observe_objects({**payload, "priority": "high"})
        clock.return_value = 105
        service.observe_objects(payload)
        service.reconfigure(high_only)
        assert service.motion_active("porch")
        clock.return_value = 111
        assert not service.motion_active("porch")


def test_media_admission_releases_only_on_child_release(tmp_path):
    config = configuration(tmp_path)
    manager = MediaSessionManager()
    service = HomeKitService(config, manager, "generation", lambda _: True)
    worker = CameraWorker(service, config, config.cameras[0])
    worker.process = SimpleNamespace(pid=12345, stdin=io.BytesIO())
    worker._admission({"version": 1, "id": 1, "method": "acquire", "token": "1"})
    assert "1" in worker.leases
    lease = worker.leases["1"]
    manager.cancel_generation("generation", "stop")
    assert lease.cancelled()
    assert "1" in worker.leases  # cancellation is not cleanup
    worker._admission({"version": 1, "id": 2, "method": "release", "token": "1"})
    assert not worker.leases
    assert manager.wait_idle(0)


def test_two_camera_shared_sources_leave_capacity_for_viewers_and_snapshots(tmp_path):
    config = configuration(tmp_path)
    manager = MediaSessionManager()
    service = HomeKitService(config, manager, "generation", lambda _: True)
    workers = [CameraWorker(service, config, camera) for camera in config.cameras]
    for worker in workers:
        worker.process = SimpleNamespace(pid=12345, stdin=io.BytesIO())
        for token, purpose in (("1", "encoder"), ("2", "relay"), ("3", "relay"), ("4", "snapshot")):
            worker._admission({"version": 1, "id": token, "method": "acquire", "token": token, "purpose": purpose})
        assert len(worker.leases) == 4
    workers[0]._admission({"version": 1, "id": 5, "method": "acquire", "token": "5", "purpose": "encoder"})
    assert "5" not in workers[0].leases  # the two shared encoders fill the budget
    assert workers[0].status()["mediaCapacity"] == "unavailable"
    for worker in workers:
        for token in list(worker.leases):
            worker._admission({"version": 1, "id": token, "method": "release", "token": token})
    assert manager.wait_idle(0)


def test_per_camera_reconfiguration_preserves_other_workers_and_pairing(tmp_path):
    config = configuration(tmp_path)
    service = HomeKitService(config, MediaSessionManager(), "generation", lambda _: True)
    with patch("survng.app.homekit.CameraWorker") as factory:
        factory.side_effect = lambda service, app, camera: SimpleNamespace(camera=camera, config=app, start=Mock(), close=Mock(), status=lambda: {})
        service.start()
        first, other = service.workers.values()
        next_config = config.model_copy(deep=True)
        next_config.cameras[0].homekit.enabled = False
        service.reconfigure(next_config)
        first.close.assert_called_once()
        other.close.assert_not_called()
        assert service.workers["yard"] is other
        next_config = next_config.model_copy(deep=True)
        next_config.cameras[1].homekit.object_motion = True
        service.reconfigure(next_config)
        payload = {"camera_id": "yard", "timestamp": datetime.now(timezone.utc).isoformat(),
                   "objects": [{"label": "person"}]}
        service.observe_objects(payload)
        assert service.motion_active("yard")
        next_config = next_config.model_copy(deep=True)
        next_config.cameras[1].homekit.motion_min_priority = "high"
        service.reconfigure(next_config)
        assert not service.motion_active("yard")
        service.observe_objects(payload)
        assert not service.motion_active("yard")
        assert service.workers["yard"] is other
        other.close.assert_not_called()
        service.close()
        other.close.assert_called_once()


def test_partial_reconfiguration_recovers_drained_workers_without_replacing_residuals(tmp_path, monkeypatch):
    config = configuration(tmp_path)
    config.cameras.append(config.cameras[1].model_copy(update={"id": "driveway"}, deep=True))
    service = HomeKitService(config, MediaSessionManager(), "generation", lambda _: True)
    monkeypatch.setattr(service, "ensure_worker_build", lambda: False)
    with patch("survng.app.homekit.CameraWorker") as factory:
        factory.side_effect = lambda service, app, camera: SimpleNamespace(camera=camera, config=app, start=Mock(), close=Mock(), status=lambda: {})
        service.start()
        original = service.workers.copy()
        original["yard"].close.side_effect = RuntimeError("injected stop failure")
        incoming = config.model_copy(deep=True)
        incoming.cameras[0].homekit.audio = not incoming.cameras[0].homekit.audio
        incoming.cameras[1].homekit.audio = not incoming.cameras[1].homekit.audio

        with pytest.raises(RuntimeError, match="reconfiguration shutdown incomplete"):
            service.reconfigure(incoming)
        assert service.config is config
        assert service.workers["porch"] is not original["porch"]
        service.workers["porch"].start.assert_called_once()
        assert service.workers["driveway"] is original["driveway"]
        assert service.workers["yard"] is original["yard"]
        assert service.status()["cameras"][1]["state"] == "stopping"
        original["driveway"].close.assert_not_called()

        replacement = service.workers["porch"]
        original["yard"].close.side_effect = None
        service.reconfigure(config)
        assert service.workers["porch"] is replacement
        assert service.workers["yard"] is not original["yard"]
        assert service.workers["driveway"] is original["driveway"]
        service.close()


def test_reconfigure_before_start_only_updates_desired_homekit_config(tmp_path):
    initial = configuration(tmp_path)
    updated = initial.model_copy(deep=True)
    updated.cameras[0].homekit.enabled = False
    service = HomeKitService(initial, MediaSessionManager(), "generation", lambda _: True)
    with patch("survng.app.homekit.CameraWorker") as factory:
        service.reconfigure(updated)
        factory.assert_not_called()
    assert service.config is updated
    assert not service.started
    assert not service.workers


def test_config_homekit_is_targeted_not_camera_reload(tmp_path):
    current = configuration(tmp_path)
    incoming = current.model_copy(deep=True)
    incoming.cameras[0].homekit.object_motion = False
    assert manager_owned_config(current) == manager_owned_config(incoming)
    import threading
    runtime = Mock(config=current)
    application = TargetedConfigApplication(lock=threading.RLock(), save=Mock(), active_exports=lambda: [])
    _, result = application.apply(current, incoming, runtime, persist=False)
    runtime.homekit.reconfigure.assert_called_once_with(incoming)
    assert not result["camera_workers_restarted"]
    assert "homekit" in result["hot_updated"]


def test_private_state_rejects_permissions_and_symlinks(tmp_path):
    directory = tmp_path / "homekit"
    private_directory(directory)
    directory.chmod(0o755)
    with pytest.raises(RuntimeError):
        private_directory(directory)
    link = tmp_path / "link"
    link.symlink_to(directory, target_is_directory=True)
    with pytest.raises(RuntimeError):
        private_directory(link)


def test_pairing_is_admin_only_not_cached_and_reset_requires_confirmation():
    service = Mock()
    service.pairing.return_value = {"setupCode": "123-45-679", "setupUri": "X-HM://0023ISYWY1234"}
    router = create_homekit_router(HomeKitRouteDependencies(lambda: SimpleNamespace(homekit=service), lambda: service.config))
    pairing = next(route.endpoint for route in router.routes if route.path.endswith("/pairing"))
    response = Response()
    result = pairing("porch", response)
    assert response.headers["cache-control"] == "no-store"
    assert result["qrSvg"].startswith("<svg")
    assert "setupUri" not in result
    for path in ("/api/homekit/status", "/api/homekit/cameras/porch/pairing", "/api/homekit/cameras/porch/reset-pairing"):
        assert required_api_scope("GET", path) == "admin"
        assert required_api_scope("POST", path) == "admin"
    reset = next(route.endpoint for route in router.routes if route.path.endswith("/reset-pairing"))
    with pytest.raises(HTTPException):
        reset("porch", PairingReset(confirm_camera_id="yard"), Response())
    service.reset_pairing.assert_not_called()


def test_pairing_qr_round_trips_through_a_scanner():
    import cv2
    import numpy as np
    import re
    uri = "X-HM://0023ISYWY1234"
    svg = pairing_qr(uri)
    side = int(re.search(r'viewBox="0 0 (\d+)', svg)[1])
    image = np.full((side, side), 255, dtype=np.uint8)
    for x, y in re.findall(r'M(\d+) (\d+)h1', svg):
        image[int(y), int(x)] = 0
    image = np.repeat(np.repeat(image, 10, axis=0), 10, axis=1)
    assert cv2.QRCodeDetector().detectAndDecode(image)[0] == uri


def test_failed_replacement_start_is_drained_before_camera_is_restored(tmp_path, monkeypatch):
    config = configuration(tmp_path)
    service = HomeKitService(config, MediaSessionManager(), "generation", lambda _: True)
    monkeypatch.setattr(service, "ensure_worker_build", lambda: False)
    incoming = config.model_copy(deep=True)
    incoming.cameras[0].homekit.audio = not incoming.cameras[0].homekit.audio

    def make_worker(service, app, camera):
        error = RuntimeError("start failed") if app is incoming else None
        return SimpleNamespace(camera=camera, config=app, start=Mock(side_effect=error), close=Mock(), status=lambda: {})

    with patch("survng.app.homekit.CameraWorker", side_effect=make_worker):
        service.start()
        unaffected = service.workers["yard"]
        with pytest.raises(RuntimeError, match="startup incomplete"):
            service.reconfigure(incoming)
        failed = service.workers["porch"]
        assert service.status()["cameras"][0]["state"] == "stopping"
        service.reconfigure(config)
        failed.close.assert_called_once()
        assert service.workers["porch"] is not failed
        assert service.workers["yard"] is unaffected
        service.close()


def test_compensation_uses_restored_config_even_when_a_replacement_will_not_stop(tmp_path, monkeypatch):
    config = configuration(tmp_path)
    incoming = config.model_copy(deep=True)
    for camera in incoming.cameras:
        camera.homekit.audio = not camera.homekit.audio
    incoming.cameras[1].homekit.port = 57321
    service = HomeKitService(config, MediaSessionManager(), "generation", lambda _: True)
    monkeypatch.setattr(service, "ensure_worker_build", lambda: False)
    with patch("survng.app.homekit.CameraWorker") as factory:
        factory.side_effect = lambda service, app, camera: SimpleNamespace(
            camera=camera, config=app, start=Mock(), close=Mock(), status=lambda: {},
        )
        service.start()
        service.reconfigure(incoming)
        retained = service.workers["yard"]
        retained.close.side_effect = RuntimeError("injected stop failure")

        with pytest.raises(RuntimeError, match="reconfiguration shutdown incomplete"):
            service.reconfigure(config, rollback=True)
        assert service.config is config
        assert service.workers["porch"].config is config
        assert service.workers["yard"] is retained
        assert service.status()["cameras"][1]["port"] == 57321
        with pytest.raises(RuntimeError, match="before resetting its pairing"):
            service.reset_pairing("yard")
        retained.close.assert_called_once()
        retained.close.side_effect = None
        service.reconfigure(config)
        assert all(worker.config is config for worker in service.workers.values())
        service.close()


def _profile():
    return {"width": 896, "height": 672, "tiers": [
        {"identifier": 1, "quality": 2, "width": 1600, "height": 1200, "frameRate": 30, "targetAverageBitrate": 1700, "peakBitrate": 1800},
    ], "resolutions": [[1600, 1200, 30], [1600, 1200, 15]]}


def test_encoder_enrollment_is_one_time_and_keeps_secrets_off_status(tmp_path):
    config = configuration(tmp_path)
    service = HomeKitService(config, MediaSessionManager(), "generation", lambda _: True)
    service.nodes.reopen()
    try:
        started = service.nodes.begin_enrollment("https://survng.example:8443")
        token = started["command"].split("/enroll/")[1].split("'")[0]
        script = service.nodes.enrollment_script(token)
        assert "ORIGIN='https://survng.example:8443'" in script
        assert f"TOKEN='{token}'" in script
        assert "linux-${node_arch}" in script
        assert "SURVNG_FFMPEG=%s" in script and "/opt/survng-homekit-node/bin/ffmpeg" in script
        assert "/api/homekit/nodes/agent?release=$agent_release" in script
        assert script.index("sha256sum --check") < script.index('tar -xzf "$work/survng-homekit-agent.tgz"')
        migrate = "node /opt/survng-homekit-node/dist/src/agent-launcher.js --migrate"
        assert script.index('await writeFile(".releases.json"') < script.index(migrate) < script.index("systemctl enable")
        assert "/api/homekit/nodes/sync" not in script
        assert "/api/homekit/nodes/ffmpeg" in script
        assert "apt-get install -y --no-install-recommends ca-certificates curl ffmpeg" not in script
        assert "private-password" not in script and "rtsp://" not in script
        enrolled = service.nodes.complete_enrollment(token, "gate box")
        with pytest.raises(KeyError):
            service.nodes.enrollment_script(token)
        with pytest.raises(KeyError):
            service.nodes.complete_enrollment(token, "gate box")
        secret = enrolled["secret"]
        assert secret not in (tmp_path / "homekit" / "nodes.json").read_text()
        node = service.nodes.authenticate(secret)
        assert node and service.nodes.authenticate("wrong") is None
        service.nodes.sync(node, {"name": "Gate box", "hardware": "qsv", "ffmpeg": "ffmpeg version",
            "profiles": {"porch": _profile()}, "backends": {"porch": "qsv"}, "fps": {"porch": 29.5}}, [], timeout=0)
        config.cameras[0].homekit.encoder = node["id"]
        visible = json.dumps(service.status())
        assert secret not in visible and token not in visible and "private-password" not in visible and "secretHash" not in visible
        assert "Gate box" in visible
        remote = service.nodes.remote_for(config.cameras[0])
        settings = worker_settings(config, config.cameras[0], remote)
        assert settings["remote"] is True and "url" not in settings
        assert "private-password" not in json.dumps(settings)
        assert worker_settings(config, config.cameras[1])["url"] == "rtsp://camera/yard"
        assert service.node_assignments()[0]["id"] == "porch"
        feed_dir = service.nodes.prepare_feeds("porch", [1])
        client = socket.socket(socket.AF_UNIX)
        client.connect(str(feed_dir / "1.sock"))
        deadline = time.monotonic() + 2
        while not service.nodes.feeds[("porch", 1)].wanted() and time.monotonic() < deadline:
            time.sleep(0.02)
        service.nodes.write_feed("porch", 1, b"mpegts")
        client.settimeout(1)
        assert client.recv(16) == b"mpegts"
        client.close()
        with service.nodes.lock:
            service.nodes.nodes[node["id"]]["lastSeen"] = 0
        assert service.nodes.decision(config.cameras[0]) == "offline"
        assert service.nodes.remote_for(config.cameras[0]) is None
        service.nodes.update_report(node["id"], {"hardware": "software", "backends": {"porch": "software"}, "profiles": {"porch": _profile()}})
        config.cameras[0].homekit.allow_software_encoding = False
        assert service.nodes.decision(config.cameras[0]) == "software_not_allowed"
        assert service.node_assignments() == []
        assert is_public_api_path("GET", f"/api/homekit/enroll/{token}")
        assert is_public_api_path("POST", "/api/homekit/nodes/sync")
        assert is_public_api_path("GET", "/api/homekit/nodes/agent")
        assert is_public_api_path("GET", "/api/homekit/nodes/ffmpeg")
        assert is_public_api_path("GET", "/api/homekit/nodes/runtime")
        assert not is_public_api_path("POST", "/api/homekit/nodes")
        assert required_api_scope("POST", "/api/homekit/nodes") == "admin"
        assert required_api_scope("DELETE", f"/api/homekit/nodes/{node['id']}") == "admin"
    finally:
        service.close()


def test_agent_archive_ships_the_program_without_cache(tmp_path):
    root = tmp_path / "worker"
    (root / "dist" / "src").mkdir(parents=True)
    (root / "dist" / "src" / "agent.js").write_text("export {}\n")
    (root / "dist" / "src" / "agent-launcher.js").write_text("export {}\n")
    (root / "dist" / "src" / "agent-generations.js").write_text("export {}\n")
    (root / "node_modules" / ".cache").mkdir(parents=True)
    (root / "node_modules" / ".cache" / "secret").write_text("nope")
    (root / "node_modules" / "pkg").mkdir()
    (root / "node_modules" / "pkg" / "index.js").write_text("module\n")
    (root / "package.json").write_text("{}\n")
    import io
    import tarfile
    with tarfile.open(fileobj=io.BytesIO(agent_archive(root)), mode="r:gz") as archive:
        names = archive.getnames()
    assert "dist/src/agent.js" in names
    assert "node_modules/pkg/index.js" in names
    assert all(".cache" not in name for name in names)


def test_encoder_assignment_restarts_only_that_camera(tmp_path):
    config = configuration(tmp_path)
    service = HomeKitService(config, MediaSessionManager(), "generation", lambda _: True)
    with patch("survng.app.homekit.CameraWorker") as factory:
        factory.side_effect = lambda service, app, camera: SimpleNamespace(camera=camera, config=app, start=Mock(), close=Mock(), status=lambda: {})
        service.start()
        first, other = service.workers["porch"], service.workers["yard"]
        next_config = config.model_copy(deep=True)
        next_config.cameras[0].homekit.encoder = "0123456789abcdef"
        service.reconfigure(next_config)
        first.close.assert_called_once()
        other.close.assert_not_called()
        service.close()


def test_ffmpeg_archive_ships_only_the_configured_tools(tmp_path):
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "ffmpeg").write_bytes(b"ffmpeg-bytes")
    (tools / "ffprobe").write_bytes(b"ffprobe-bytes")
    (tools / "ffplay").write_bytes(b"not-shipped")
    with tarfile.open(fileobj=io.BytesIO(ffmpeg_archive(str(tools / "ffmpeg"))), mode="r:gz") as archive:
        assert archive.getnames() == ["ffmpeg", "ffprobe"]
    assert node_releases(str(tools / "ffmpeg"), tmp_path / "missing", lib_dir=tmp_path / "no-runtime") == {"ffmpeg": hashlib.sha256(b"ffmpeg-bytes" + b"ffprobe-bytes").hexdigest()}
    script = install_script("https://survng.example", "a" * 32)
    assert "/api/homekit/nodes/runtime" in script
    assert "LD_LIBRARY_PATH=/opt/survng-homekit-node/lib" in script
    assert "LIBVA_DRIVERS_PATH=/opt/survng-homekit-node/lib/dri" in script
    assert "libdrm2" in script and "intel-media-va-driver" not in script
    subprocess.run(["sh", "-n"], input=script, text=True, check=True)


@pytest.mark.parametrize(
    ("installed", "unpacked_node_is_first", "outcome"),
    [
        ("v24.24.0", True, "kept"),
        ("v26.15.0", True, "kept"),
        ("v22.24.0", True, "downloaded"),
        ("v25.9.0", True, "downloaded"),
        (None, True, "downloaded"),
        # An older Node.js ahead of /usr/local/bin on PATH would run the encoder.
        ("v22.24.0", False, "refused"),
        (None, False, "refused"),
    ],
)
def test_installer_keeps_node_24_or_26_and_otherwise_installs_node_26(tmp_path, installed, unpacked_node_is_first, outcome):
    import shutil

    script = install_script("https://fixture", "test-token")
    start = script.index("node_major=")
    block = script[start:script.index("\nfi\n", start) + len("\nfi\n")]
    bin_dir = tmp_path / "commands"
    bin_dir.mkdir()
    (bin_dir / "cut").symlink_to(shutil.which("cut"))
    unpack = f"printf '#!/bin/sh\\necho v26.15.0\\n' > '{bin_dir}/node'; chmod 755 '{bin_dir}/node'"
    fakes = {"uname": "echo x86_64", "curl": 'echo "$2" >> "$FIXTURE/downloads"', "rm": "exit 0",
        "chmod": f'exec {shutil.which("chmod")} "$@"', "tar": unpack if unpacked_node_is_first else "exit 0"}
    if installed:
        fakes["node"] = f"echo {installed}"
    for name, body in fakes.items():
        command = bin_dir / name
        command.write_text("#!/bin/sh\n" + body + "\n")
        command.chmod(0o755)
    result = subprocess.run([shutil.which("sh"), "-eu"], input=f'work="{tmp_path}"\n' + block + "echo continued\n",
        text=True, capture_output=True, env={"PATH": str(bin_dir), "FIXTURE": str(tmp_path)}, timeout=10)

    log = tmp_path / "downloads"
    if outcome == "kept":
        assert result.returncode == 0 and result.stdout == "continued\n" and not log.exists()
    else:
        assert log.read_text().split() == ["https://nodejs.org/dist/v26.15.0/node-v26.15.0-linux-x64.tar.xz"]
        if outcome == "downloaded":
            assert result.returncode == 0 and result.stdout == "continued\n"
        else:
            assert result.returncode == 1 and result.stdout == "" and "another node comes first on PATH" in result.stderr


@pytest.mark.parametrize("failure", [None, "enrollment", "enrollment-timeout", "agent", "ffmpeg", "runtime", "start"])
def test_installer_verifies_pinned_bundle_before_enabling_service(tmp_path, failure):
    import shutil
    import sys
    from survng.app import homekit_nodes

    node = shutil.which("node")
    if not node:
        pytest.skip("installer fixture requires Node.js")
    bin_dir = tmp_path / "commands"
    bin_dir.mkdir()
    for name, body in (
        ("apt-get", "exit 0"),
        ("id", "echo 0"),
        ("node", 'if [ "$1" = --version ]; then echo v24.0.0; else exec "$NODE_BIN" "$@"; fi'),
        ("systemctl", 'echo "$*" >> "$FIXTURE/systemctl.log"; [ "$1" != enable ] || [ "$FAILURE" != start ]'),
    ):
        command = bin_dir / name
        command.write_text("#!/bin/sh\n" + body + "\n")
        command.chmod(0o755)
    curl = bin_dir / "curl"
    curl.write_text(f"#!{sys.executable}\n" + """import os, shutil, sys
from pathlib import Path
args = sys.argv[1:]
root = Path(os.environ["FIXTURE"])
url = next(arg for arg in args if arg.startswith("https://"))
if "/enroll/" in url:
    if os.environ["FAILURE"] == "enrollment":
        sys.exit(22)
    if os.environ["FAILURE"] == "enrollment-timeout":
        sys.exit(28)
    print("SURVNG_NODE_ID=0123456789abcdef\\nSURVNG_NODE_SECRET=credential")
else:
    assert "Authorization: Bearer credential" in args
    artifact = url.rsplit("/", 1)[1]
    if artifact.startswith("agent"):
        assert artifact == "agent?release=" + os.environ["AGENT_DIGEST"]
        artifact = "agent"
    shutil.copyfile(root / artifact, args[args.index("-o") + 1])
""")
    curl.chmod(0o755)

    worker = tmp_path / "worker"
    (worker / "dist/src").mkdir(parents=True)
    (worker / "node_modules").mkdir()
    (worker / "package.json").write_text("{}")
    (worker / "dist/src/agent.js").write_text("")
    (worker / "dist/src/agent-generations.js").write_text("")
    # The real migration and recovery behavior has its own launcher process tests.
    (worker / "dist/src/agent-launcher.js").write_text("""
const assert = require('node:assert/strict'), fs = require('node:fs');
assert.deepEqual(process.argv.slice(2), ['--migrate', process.cwd(), process.cwd()]);
assert.equal(JSON.parse(fs.readFileSync('.releases.json')).agent, process.env.AGENT_DIGEST);
fs.writeFileSync('migration-ran', 'yes');
""")
    (tmp_path / "agent").write_bytes(agent_archive(worker))
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("ffmpeg", "ffprobe"):
        (tools / name).write_bytes(name.encode())
    ffmpeg = str(tools / "ffmpeg")
    (tmp_path / "ffmpeg").write_bytes(ffmpeg_archive(ffmpeg))
    libs = tmp_path / "libs"
    (libs / "dri").mkdir(parents=True)
    for name in (*homekit_nodes.RUNTIME_SONAMES, "dri/iHD_drv_video.so"):
        (libs / name).write_bytes(name.encode())
    (tmp_path / "runtime").write_bytes(runtime_archive(libs))
    releases = {"agent": hashlib.sha256((tmp_path / "agent").read_bytes()).hexdigest(),
                "ffmpeg": homekit_nodes.ffmpeg_release(ffmpeg), "runtime": homekit_nodes.runtime_release(libs)}
    if failure in releases:
        releases[failure] = "0" * 64
    (tmp_path / "releases").write_text(json.dumps(releases))
    host = tmp_path / "host"
    (host / "opt").mkdir(parents=True)
    (host / "etc/systemd/system").mkdir(parents=True)
    script = install_script("https://fixture", "test-token")
    for directory in ("/etc/", "/opt/", "/usr/local"):
        script = script.replace(directory, str(host) + directory)
    env = {**os.environ, "NODE_BIN": node, "FIXTURE": str(tmp_path), "AGENT_DIGEST": releases["agent"], "FAILURE": failure or "",
           "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"]}
    def install():
        return subprocess.run(["sh"], input=script, text=True, env=env, capture_output=True, timeout=10)

    result = install()
    installed = host / "opt/survng-homekit-node"
    marker = installed / ".installing-node-id"
    if failure in {"enrollment", "enrollment-timeout"}:
        assert result.returncode != 0 and marker.read_text().strip() == "pending"
        assert "Verify enrollment records" in result.stderr
        assert not (host / "etc/survng/homekit-node.env").exists()
    elif failure == "start":
        assert result.returncode != 0 and marker.read_text().strip() == "0123456789abcdef"
        assert "revoke that ID" in result.stderr and "Fresh encoder setup was interrupted" in install().stderr
    elif failure:
        assert result.returncode != 0 and marker.read_text().strip() == "0123456789abcdef"
        assert not (installed / ".releases.json").exists()
        assert not (installed / "migration-ran").exists()
        assert not (tmp_path / "systemctl.log").exists()
    else:
        assert result.returncode == 0, result.stderr
        assert not marker.exists()
        assert (installed / "migration-ran").read_text() == "yes"
        assert (tmp_path / "systemctl.log").read_text().splitlines() == [
            "daemon-reload", "enable --now survng-homekit-node.service"]
        credentials = host / "etc/survng/homekit-node.env"
        credentials.write_text("existing-enrollment")
        retry = install()
        assert retry.returncode != 0 and "already exists" in retry.stderr
        assert credentials.read_text() == "existing-enrollment"


def test_runtime_archive_ships_the_primary_va_stack(tmp_path):
    lib = tmp_path / "lib"
    (lib / "dri").mkdir(parents=True)
    for name in ("libva.so.2.2400.0", "libva-drm.so.2", "libigdgmm.so.12", "libmfx-gen.so.1.2", "libvpl.so.2"):
        (lib / name).write_bytes(name.encode())
    (lib / "libva.so.2").symlink_to("libva.so.2.2400.0")
    (lib / "dri" / "iHD_drv_video.so").write_bytes(b"ihd")
    (lib / "libva-x11.so.2").write_bytes(b"not-shipped")
    outside = tmp_path / "outside.so"
    outside.write_bytes(b"outside")
    (lib / "libevil.so.2").symlink_to(outside)
    with tarfile.open(fileobj=io.BytesIO(runtime_archive(lib)), mode="r:gz") as archive:
        assert archive.getnames() == ["libva.so.2", "libva-drm.so.2", "libigdgmm.so.12", "libmfx-gen.so.1.2", "libvpl.so.2", "dri/iHD_drv_video.so"]
        assert archive.extractfile("libva.so.2").read() == b"libva.so.2.2400.0"
    assert "runtime" in node_releases("/no/such/ffmpeg", tmp_path / "missing", lib_dir=lib)


@pytest.mark.parametrize(("origin", "expected"), [
    (None, None), ("", None), ("https://relay.example", "https://relay.example"),
    ("https://192.0.2.1:9443/", "https://192.0.2.1:9443"),
    ("https://[2001:db8::1]:9443", "https://[2001:db8::1]:9443"),
])
def test_homekit_ingest_origin(origin, expected):
    assert HomeKitConfig(ingest_origin=origin).ingest_origin == expected


@pytest.mark.parametrize("origin", [
    "http://relay.example", "relay.example", "https://relay.example/prefix",
    "https://relay.example/?", "https://relay.example/#", "https://relay.example?q=1",
    "https://user:password@relay.example", "https://@relay.example", "https://",
    "https://relay.example:65536", "https://relay.example:",
    "https://[::1]suffix", "https://[bad::address]", "https://relay.example\\other",
    "https://relay.example\n", "https://relay%2fother",
])
def test_homekit_ingest_rejects_unsafe_or_ambiguous_origins(origin):
    with pytest.raises(ValidationError):
        HomeKitConfig(ingest_origin=origin)


def test_installer_root_includes_the_survng_prefix():
    assert public_api_root("https://ha.example", "/survng") == "https://ha.example/survng"
    assert public_api_root("https://ha.example/survng/", "/survng") == "https://ha.example/survng"
    assert public_api_root("https://ha.example", "") == "https://ha.example"
    assert public_api_root("https://survng", "/survng") == "https://survng/survng"


def test_homekit_encoder_must_be_local_or_a_node_id():
    with pytest.raises(ValidationError):
        CameraHomeKitConfig(encoder="../other")


@pytest.mark.skipif(os.environ.get("HKSV_CAMERA_RUNTIME_TESTS") != "1", reason="optional Node.js lifecycle integration")
def test_real_workers_keep_identity_reconfigure_independently_and_reset(tmp_path):
    def until(predicate):
        deadline = time.monotonic() + 30
        while not predicate():
            if time.monotonic() > deadline:
                raise AssertionError(f"HomeKit runtime condition timed out: {service.status()}")
            time.sleep(0.05)

    config = configuration(tmp_path)
    # Isolated loopback publication only; the admin model requires a LAN address.
    config.homekit.bind = "127.0.0.1"
    config.homekit.node_path = os.environ["HKSV_NODE_PATH"]
    config.ffmpeg_path = os.environ.get("HKSV_FFMPEG", config.ffmpeg_path)
    for camera in config.cameras:
        # Geometry probing now opens the source. Keep this identity/lifecycle
        # fixture on loopback and fail the probe immediately without a camera.
        camera.stream_url = "rtsp://user:private-password@127.0.0.1:1/unavailable"
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            camera.homekit.port = reservation.getsockname()[1]
    media = MediaSessionManager()
    service = HomeKitService(config, media, "test-generation", lambda _: True)
    try:
        service.start()
        until(lambda: all(row["state"] == "running" for row in service.status()["cameras"]))
        first = service.workers["porch"]
        other_pid = service.workers["yard"].process.pid
        identity = json.loads((first.path / "identity.json").read_text())["id"]
        assert all(not row["paired"] for row in service.status()["cameras"])
        assert "private-password" not in json.dumps(service.status())
        from survng.app.homekit import control as runtime_control
        original_pid = first.process.pid
        def unavailable(path, method, params=None):
            if path == first.path and method == "status":
                raise RuntimeError("simulated unavailable control")
            return runtime_control(path, method, params)
        with patch("survng.app.homekit.control", side_effect=unavailable):
            until(lambda: first.process is not None and first.process.pid != original_pid)
        until(lambda: first.status()["state"] == "running")
        assert json.loads((first.path / "identity.json").read_text())["id"] == identity
        assert service.workers["yard"].process.pid == other_pid
        next_config = config.model_copy(deep=True)
        next_config.cameras[0].homekit.enabled = False
        service.reconfigure(next_config)
        assert service.workers["yard"].process.pid == other_pid
        assert (first.path / "identity.json").is_file()
        service.reconfigure(config)
        until(lambda: service.workers["porch"].status()["state"] == "running")
        assert json.loads((first.path / "identity.json").read_text())["id"] == identity
        service.reset_pairing("porch")
        until(lambda: service.workers["porch"].status()["state"] == "running")
        assert json.loads((first.path / "identity.json").read_text())["id"] != identity
        assert service.workers["yard"].process.pid == other_pid
    finally:
        service.close()
    assert media.wait_idle(0)
    assert not list(service.directory.glob("*/control.sock"))
