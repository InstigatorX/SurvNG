from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import Mock, call, patch

import pytest

from survng.app.config import AppConfig, DetectorConfig
from survng.app.config_application import TargetedConfigApplication
from survng.app.inference import InferenceRollbackIncomplete, InferenceSupervisor
from survng.app.inference_lifecycle import InferenceLifecycle


def _lifecycle() -> InferenceLifecycle:
    service = object.__new__(InferenceLifecycle)
    config = AppConfig().detector
    service.storage_dir = Path("/storage")
    service.events = Mock()
    service.events.db_path = Path("/database/survng.sqlite3")
    service.semantic_index = Mock()
    service.detector = Mock()
    service.detector.object_model_unavailable.return_value = False
    service.detector.config = config
    service.semantic_search = Mock()
    service._lock = threading.RLock()
    service._core_started = False
    service._auxiliary_started = False
    service._closed = False
    service._retired_cleanup = []
    return service


def test_constructor_failure_stops_the_detector() -> None:
    detector = Mock()
    with (
        patch("survng.app.inference_lifecycle.InferenceSupervisor", return_value=detector),
        patch(
            "survng.app.inference_lifecycle.build_semantic_search",
            side_effect=RuntimeError("search construction failed"),
        ),
        pytest.raises(RuntimeError, match="search construction failed"),
    ):
        InferenceLifecycle(
            config=AppConfig().detector,
            semantic_config=AppConfig().semantic_search,
            storage_dir=Path("/storage"),
            events=Mock(),
            semantic_index=Mock(),
        )

    detector.stop.assert_called_once_with()


def test_core_start_stops_detector_when_starting_it_fails() -> None:
    service = _lifecycle()
    service.detector.start.side_effect = RuntimeError("worker spawn failed")

    with pytest.raises(RuntimeError, match="worker spawn failed"):
        service.start_core()

    service.detector.start.assert_called_once_with()
    service.detector.stop.assert_called_once_with()
    assert not service.status()["core_started"]


def test_core_start_enters_degraded_mode_for_an_unready_inference_pool() -> None:
    service = _lifecycle()
    service.detector.start.return_value = False

    service.start_core()

    service.detector.stop.assert_not_called()
    assert service.status()["core_started"]
    assert not service.status()["core_ready"]


def test_degraded_inference_start_retries_during_maintenance() -> None:
    service = _lifecycle()
    service.detector.start.side_effect = [False, True]

    service.start_core()
    service.maintain()

    assert service.detector.start.call_count == 2
    assert service.status()["core_ready"]


@pytest.mark.parametrize("recovery", ["maintenance", "reconfigure"])
def test_missing_object_model_recovers_when_it_appears(tmp_path: Path, recovery: str) -> None:
    import numpy as np

    from tests.test_detector_model_settings import export_test_model

    service = _lifecycle()
    service.detector = InferenceSupervisor(DetectorConfig(
        enabled=True, model_path=str(tmp_path / "model.xml"), cache_enabled=False,
        object_worker_count=2,
    ))
    frame = np.full((32, 32, 3), 255, dtype=np.uint8)
    try:
        service.start_core()
        assert not service.status()["core_ready"]
        assert service.detector.workload_status()["accepting"]
        assert service.detector.isolation_status()["alive_workers"] == 2
        for _ in range(2):
            assert service.detector.detect_initial(frame)[0]["status"] == "detector_unavailable"
            assert service.detector.detect_enrichment(frame)[0]["status"] == "detector_unavailable"
        assert all(
            worker.isolation_status()["ipc"]["frame_copy_bytes_total"] == 0
            for worker in service.detector._object_workers
        )

        replacement = tmp_path if recovery == "maintenance" else tmp_path / "replacement"
        replacement.mkdir(exist_ok=True)
        model = export_test_model(replacement)
        assert service.detector.inspect_model(str(model))["input_shape"] == [1, 3, 32, 32]
        assert not service.detector.probe_devices()["error"]
        if recovery == "maintenance":
            service.maintain()
        else:
            incoming = service.detector.config.model_copy(update={
                "model_path": str(model),
            })
            service.reconfigure_roles(incoming, {"object"})
        assert service.status()["core_ready"]
        assert service.detector.workload_status()["accepting"]
        assert service.detector.detect_initial(frame)[0]["label"] == "person"
    finally:
        service.detector.stop()


@pytest.mark.parametrize("restore_before_maintenance", [False, True])
def test_maintenance_recovers_unloaded_respawn(tmp_path: Path, restore_before_maintenance: bool) -> None:
    import time

    import numpy as np

    from tests.test_detector_model_settings import export_test_model

    model = export_test_model(tmp_path)
    service = _lifecycle()
    service.detector = InferenceSupervisor(DetectorConfig(
        enabled=True, model_path=str(model), cache_enabled=False,
        object_worker_count=1,
    ))
    [worker] = service.detector._object_workers
    frame = np.full((32, 32, 3), 255, dtype=np.uint8)
    try:
        service.start_core()
        assert service.status()["core_ready"]
        saved = model.rename(tmp_path / "removed.xml")
        worker._process.terminate()
        worker._process.join(timeout=5)
        worker.status()
        assert worker._process is None
        service.maintain()
        assert worker._process is None  # Leave the crash restart delay intact.
        time.sleep(max(0.0, worker._next_restart_at - time.monotonic()))
        worker.status()
        assert worker._process.is_alive()
        assert not worker.object_model_loaded()
        if not restore_before_maintenance:
            service.maintain()
            assert not service.status()["core_ready"]
            assert service.detector.object_model_unavailable()
            with patch.object(worker, "request") as request:
                assert service.detector.detect_initial(frame)[0]["status"] == "detector_unavailable"
                request.assert_not_called()
        saved.rename(model)
        service.maintain()
        assert service.status()["core_ready"]
        assert worker.object_model_loaded()
        assert service.detector.detect_initial(frame)[0]["label"] == "person"
    finally:
        service.close()


def test_maintenance_leaves_busy_and_healthy_object_peers_alone() -> None:
    from concurrent.futures import ThreadPoolExecutor

    service = _lifecycle()
    service.detector = InferenceSupervisor(DetectorConfig(enabled=True, object_worker_count=2))
    first, second = service.detector._object_workers
    with (
        patch.object(first, "_process", Mock()),
        patch.object(second, "_process", Mock()),
        patch.object(service.detector, "start", return_value=True) as start,
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        service.start_core()
        with second._lock:
            executor.submit(service.maintain).result(timeout=1)
        second._status = {"enabled": True, "opencv_loaded": True}
        service.maintain()
        start.assert_called_once_with()
        assert service.status()["core_ready"]
        assert not service.detector.object_model_unavailable()


@pytest.mark.parametrize("fence", ["shutdown", "rollback"])
def test_maintenance_does_not_reopen_fenced_inference(fence: str) -> None:
    service = _lifecycle()
    service.detector = InferenceSupervisor(DetectorConfig(enabled=True))
    with patch.object(service.detector, "start", return_value=False) as start:
        service.start_core()
        if fence == "shutdown":
            service.detector.stop()
        else:
            with (
                patch.object(service.detector, "_reconfigure_roles_unfenced", side_effect=InferenceRollbackIncomplete()),
                pytest.raises(InferenceRollbackIncomplete),
            ):
                service.detector.reconfigure_roles(service.detector.config, {"object"})
        service.maintain()
        start.assert_called_once_with()
        assert not service.detector.workload_status()["accepting"]


@pytest.mark.parametrize("failure", ["face", "resize_face", "restart", "policy"])
def test_rejected_recovery_restores_missing_model(tmp_path: Path, failure: str) -> None:
    from tests.test_detector_model_settings import export_test_model

    current = AppConfig.model_validate({"detector": {
        "enabled": True, "model_path": str(tmp_path / "absent.xml"),
        "object_worker_count": 1, "cache_enabled": False,
    }})
    incoming = current.model_copy(deep=True)
    incoming.detector.model_path = str(export_test_model(tmp_path))
    if failure == "resize_face":
        incoming.detector.object_worker_count = 2
    service = _lifecycle()
    service.detector = InferenceSupervisor(current.detector)
    try:
        service.start_core()
        assert not service.status()["core_ready"]
        error = RuntimeError("reject replacement")
        with pytest.raises(RuntimeError, match="reject replacement"):
            if failure == "policy":
                incoming.detector.scene_discovery_enabled = not current.detector.scene_discovery_enabled
                runtime = Mock(config=current)
                runtime.object_model_unavailable.side_effect = service.detector.object_model_unavailable
                runtime.reconfigure_inference.side_effect = service.reconfigure_roles
                runtime.reconfigure_detector_policy.side_effect = [error, None]
                application = TargetedConfigApplication(
                    lock=threading.RLock(), save=Mock(), active_exports=lambda: [],
                )
                application.apply(current, incoming, runtime, persist=False)
            elif failure == "restart":
                with patch.object(service.detector, "start", side_effect=error):
                    service.reconfigure_roles(incoming.detector, {"object"})
            else:
                with patch.object(service.detector._face, "reconfigure", side_effect=error):
                    service.reconfigure_roles(incoming.detector, {"object", "face"})
        assert service.detector.config == current.detector
        assert len(service.detector._object_workers) == 1
        assert service.detector._object.config == current.detector
        service.maintain()
        assert not service.status()["core_ready"]
        assert not service.detector._object.object_model_loaded()
    finally:
        service.detector.stop()


def test_targeted_compensation_restores_inference_admission_after_failed_inner_rollback() -> None:
    import numpy as np

    current = AppConfig.model_validate({
        "detector": {"enabled": False, "object_worker_count": 1},
    })
    incoming = current.model_copy(deep=True)
    incoming.detector.device = "GPU"
    service = _lifecycle()
    service.detector = InferenceSupervisor(current.detector)
    runtime = Mock(config=current)
    runtime.object_model_unavailable.side_effect = service.detector.object_model_unavailable
    runtime.reconfigure_inference.side_effect = service.reconfigure_roles
    save = Mock()
    application = TargetedConfigApplication(
        lock=threading.RLock(), save=save, active_exports=lambda: [],
    )
    try:
        service.start_core()
        worker = service.detector._object
        original_start = worker.start
        attempts = 0

        def fail_candidate_and_inner_rollback() -> bool:
            nonlocal attempts
            attempts += 1
            return False if attempts <= 2 else original_start()

        with (
            patch.object(worker, "start", side_effect=fail_candidate_and_inner_rollback),
            pytest.raises(InferenceRollbackIncomplete),
        ):
            application.apply(current, incoming, runtime, persist=True)

        assert attempts == 3
        assert runtime.config is current
        assert service.detector.config == current.detector
        assert service.detector.isolation_status()["worker_alive"]
        assert service.detector.workload_status()["accepting"]
        assert service.status()["core_ready"]
        assert save.call_args_list == [call(incoming, assign_ids=False), call(current, assign_ids=False)]
        with patch.object(worker, "request", wraps=worker.request) as request:
            assert service.detector.detect_initial(np.zeros((8, 8, 3), dtype=np.uint8)) == [
                {"status": "detector_unavailable"},
            ]
        request.assert_called_once()
        with patch.object(service.detector, "start", wraps=service.detector.start) as start:
            service.maintain()
        start.assert_not_called()
    finally:
        service.close()


def test_auxiliary_start_closes_search_when_it_fails() -> None:
    service = _lifecycle()
    service.semantic_search.start.side_effect = RuntimeError("search failed")

    with pytest.raises(RuntimeError, match="search failed"):
        service.start_auxiliary()

    service.semantic_search.close.assert_called_once_with()
    assert not service.status()["auxiliary_started"]


def test_close_attempts_every_owned_and_retired_generation() -> None:
    service = _lifecycle()
    retired = Mock(side_effect=RuntimeError("retired close failed"))
    service._retired_cleanup = [("retired search", retired)]
    service.semantic_search.close.side_effect = RuntimeError("search close failed")

    with pytest.raises(RuntimeError, match="semantic search, retired search"):
        service.close()

    service.semantic_search.close.assert_called_once_with()
    service.detector.stop.assert_called_once_with()
    retired.assert_called_once_with()
    assert service.status()["closed"]
    assert service.status()["retired_cleanup_pending"] == 2
    service.semantic_search.close.side_effect = None
    retired.side_effect = None
    service.close()
    assert service.semantic_search.close.call_count == 2
    assert retired.call_count == 2
    service.detector.stop.assert_called_once_with()
    assert service.status()["retired_cleanup_pending"] == 0


def test_close_does_not_chain_secret_bearing_dependency_error() -> None:
    service = _lifecycle()
    service.semantic_search.close.side_effect = RuntimeError(
        "https://admin:supersecret@example.invalid/model"
    )

    with pytest.raises(RuntimeError) as raised:
        service.close()

    assert "supersecret" not in str(raised.value)
    assert raised.value.__cause__ is None


def test_policy_reconfiguration_updates_the_detector_config() -> None:
    service = _lifecycle()
    next_config = service.detector.config.model_copy(deep=True)
    next_config.confidence_threshold = 0.61

    service.reconfigure_policy(next_config)

    service.detector.update_runtime_config.assert_called_once_with(next_config)


def test_semantic_replacement_start_failure_preserves_previous() -> None:
    service = _lifecycle()
    service._auxiliary_started = True
    previous = service.semantic_search
    replacement = Mock()
    replacement.start.side_effect = RuntimeError("load failed")

    with (
        patch(
            "survng.app.inference_lifecycle.build_semantic_search",
            return_value=replacement,
        ),
        pytest.raises(RuntimeError, match="load failed"),
    ):
        service.reconfigure_semantic_search(AppConfig().semantic_search)

    assert service.semantic_search is previous
    previous.close.assert_not_called()
    replacement.close.assert_called_once_with()


def test_semantic_retirement_failure_keeps_new_generation_and_defers_cleanup() -> None:
    service = _lifecycle()
    previous = service.semantic_search
    previous.close.side_effect = RuntimeError("busy")
    replacement = Mock()

    with patch(
        "survng.app.inference_lifecycle.build_semantic_search",
        return_value=replacement,
    ):
        service.reconfigure_semantic_search(AppConfig().semantic_search)

    assert service.semantic_search is replacement
    assert service.status()["retired_cleanup_pending"] == 1

    previous.close.side_effect = None
    service.maintain()

    assert service.status()["retired_cleanup_pending"] == 0
    assert previous.close.call_count == 2
