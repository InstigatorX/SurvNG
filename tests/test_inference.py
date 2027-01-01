from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
from multiprocessing import resource_tracker
from pathlib import Path
import signal
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import numpy as np
from pydantic import ValidationError

from survng.app.config import DetectorConfig
from survng.app.inference import (
    InferenceRollbackIncomplete,
    InferenceWorkload,
    InferenceSupervisor,
    InferenceUnavailable,
    _InferenceWorker,
)
from survng.app.inference_runtime.supervisor import OPTIONAL_OBJECT_WAIT_SECONDS


def _single_object_detector(**overrides) -> DetectorConfig:
    """Disabled detector with one object worker."""
    values: dict = {
        "enabled": False,
        "object_worker_count": 1,
    }
    values.update(overrides)
    return DetectorConfig(**values)


class InferenceSupervisorTest(unittest.TestCase):
    def test_worker_rollback_failure_raises_fencing_exception(self) -> None:
        worker = _InferenceWorker(
            DetectorConfig(enabled=False),
            "object",
            {},
        )
        worker._process = Mock()
        worker._process.is_alive.return_value = True

        with (
            patch.object(
                worker,
                "stop",
                side_effect=[None, RuntimeError("rollback stop failed")],
            ),
            patch.object(worker, "start", side_effect=[False, False]),
            self.assertRaises(InferenceRollbackIncomplete),
        ):
            worker.reconfigure(
                DetectorConfig(enabled=False),
                {},
                start_enabled=True,
            )

    def test_detector_threshold_configuration_is_bounded(self) -> None:
        with self.assertRaises(ValidationError):
            DetectorConfig(confidence_threshold=0.0)
        with self.assertRaises(ValidationError):
            DetectorConfig(nms_threshold=1.0)
        with self.assertRaises(ValidationError):
            DetectorConfig(backend="unknown")
        with self.assertRaises(ValidationError):
            DetectorConfig(object_worker_count=0)
        with self.assertRaises(ValidationError):
            DetectorConfig(object_worker_count=5)
        with self.assertRaises(ValidationError):
            DetectorConfig(object_activity_attribution="unsupported")

    def setUp(self) -> None:
        self.supervisor = InferenceSupervisor(_single_object_detector())

    def tearDown(self) -> None:
        self.supervisor.stop()

    def test_disabled_detector_uses_isolated_worker_contract(self) -> None:
        self.assertTrue(self.supervisor.start())
        status = self.supervisor.status()

        self.assertTrue(status["isolation"]["worker_alive"])
        self.assertIsNotNone(status["isolation"]["worker_pid"])
        comm_path = Path(f"/proc/{status['isolation']['worker_pid']}/comm")
        if comm_path.exists():
            self.assertEqual(comm_path.read_text(encoding="utf-8"), "survng-object\n")
        self.assertEqual(status["workers"]["object"]["role"], "object")
        self.assertFalse(status["workers"]["face"]["enabled"])
        self.assertFalse(status["enabled"])

        result = self.supervisor.detect(np.zeros((24, 32, 3), dtype=np.uint8))
        self.assertEqual(result, [{"status": "detector_unavailable"}])

    def test_multiple_object_workers_start_report_and_stop_independently(self) -> None:
        supervisor = InferenceSupervisor(
            DetectorConfig(enabled=False, object_worker_count=2)
        )
        self.addCleanup(supervisor.stop)

        self.assertTrue(supervisor.start())
        status = supervisor.status()
        isolation = status["isolation"]

        self.assertEqual(isolation["configured_workers"], 2)
        self.assertEqual(isolation["alive_workers"], 2)
        self.assertTrue(isolation["all_workers_alive"])
        self.assertEqual(len(set(isolation["worker_pids"])), 2)
        self.assertEqual(len(status["runtime"]["workers"]), 2)

        processes = [worker._process for worker in supervisor._object_workers]
        supervisor.stop()
        self.assertTrue(all(process is not None and not process.is_alive() for process in processes))

    def test_multi_worker_status_polling_is_concurrent(self) -> None:
        supervisor = InferenceSupervisor(
            DetectorConfig(enabled=False, object_worker_count=2)
        )
        self.addCleanup(supervisor.stop)
        barrier = threading.Barrier(2)

        def synchronized_status() -> dict[str, object]:
            barrier.wait(timeout=1.0)
            return supervisor._base_detector_status()

        for worker in supervisor._object_workers:
            worker.status = Mock(side_effect=synchronized_status)

        status = supervisor.status()

        self.assertEqual(status["object_worker_count"], 2)
        self.assertEqual(barrier.n_waiting, 0)

    def test_object_requests_rotate_across_equally_idle_workers(self) -> None:
        supervisor = InferenceSupervisor(
            DetectorConfig(enabled=False, object_worker_count=2)
        )
        self.addCleanup(supervisor.stop)
        workers = supervisor._object_workers
        for index, worker in enumerate(workers):
            worker.pending_requests = Mock(return_value=0)
            worker.request = Mock(return_value=[{"worker": index + 1}])

        frame = np.zeros((24, 32, 3), dtype=np.uint8)
        first = supervisor.detect(frame)
        second = supervisor.detect(frame)

        self.assertEqual(first, [{"worker": 1}])
        self.assertEqual(second, [{"worker": 2}])
        workers[0].request.assert_called_once()
        workers[1].request.assert_called_once()

    def test_object_request_fails_over_to_another_pool_worker(self) -> None:
        supervisor = InferenceSupervisor(
            DetectorConfig(enabled=False, object_worker_count=2)
        )
        self.addCleanup(supervisor.stop)
        first, second = supervisor._object_workers
        first.pending_requests = Mock(return_value=0)
        second.pending_requests = Mock(return_value=0)
        first.request = Mock(side_effect=InferenceUnavailable("worker one unavailable"))
        second.request = Mock(return_value=[{"label": "person"}])

        result = supervisor.detect(np.zeros((24, 32, 3), dtype=np.uint8))

        self.assertEqual(result, [{"label": "person"}])
        first.request.assert_called_once()
        second.request.assert_called_once()

    def test_connection_failure_reaches_healthy_worker_through_supervisor(self) -> None:
        frame = np.zeros((24, 32, 3), dtype=np.uint8)
        for method in ("detect", "detect_initial"):
            for stage, error_type in (
                ("send", BrokenPipeError),
                ("poll", OSError),
                ("recv", EOFError),
            ):
                with self.subTest(method=method, stage=stage):
                    supervisor = InferenceSupervisor(
                        DetectorConfig(enabled=False, object_worker_count=2)
                    )
                    self.addCleanup(supervisor.stop)
                    failed, healthy = supervisor._object_workers
                    # Exercise real admission, IPC exception translation and pool
                    # failover; only native startup/frame transport are replaced.
                    failed._connection = Mock()
                    getattr(failed._connection, stage).side_effect = error_type("closed")
                    healthy.request = Mock(return_value=[{"label": "person"}])
                    with (
                        patch.object(failed, "_ensure_worker_locked", return_value=True),
                        patch.object(failed, "_write_frame_locked", return_value={}),
                        patch.object(failed, "_terminate_failed_worker_locked") as terminate,
                    ):
                        result = getattr(supervisor, method)(frame)

                    self.assertEqual(result, [{"label": "person"}])
                    terminate.assert_called_once_with(
                        "object inference worker connection failed."
                    )
                    healthy.request.assert_called_once()
                    self.assertEqual(failed.pending_requests(), 0)

    def test_initial_detection_uses_bounded_per_worker_failover(self) -> None:
        supervisor = InferenceSupervisor(
            DetectorConfig(enabled=False, object_worker_count=2)
        )
        self.addCleanup(supervisor.stop)
        first, second = supervisor._object_workers
        first.pending_requests = Mock(return_value=0)
        second.pending_requests = Mock(return_value=0)
        first.request = Mock(side_effect=InferenceUnavailable("worker one wedged"))
        second.request = Mock(return_value=[{"label": "person"}])

        result = supervisor.detect_initial(
            np.zeros((24, 32, 3), dtype=np.uint8)
        )

        self.assertEqual(result, [{"label": "person"}])
        self.assertEqual(first.request.call_args.kwargs["timeout"], 3.0)
        self.assertEqual(first.request.call_args.kwargs["admission_timeout"], 0.75)
        self.assertEqual(
            second.request.call_args.kwargs["workload"],
            InferenceWorkload.INCIDENT_INITIAL,
        )

    def test_unloaded_worker_response_reaches_healthy_peer(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            for method in ("detect_initial", "detect_enrichment"):
                with self.subTest(method=method):
                    supervisor = InferenceSupervisor(DetectorConfig(
                        enabled=True,
                        model_path=str(Path(directory) / "missing.xml"),
                        object_worker_count=3,
                    ))
                    self.addCleanup(supervisor.stop)
                    reserved, background, healthy = supervisor._object_workers
                    failed = reserved if method == "detect_initial" else background
                    # Keep the unloaded child's real ready handshake, IPC and
                    # detector-unavailable response; only the healthy peer is fake.
                    self.assertTrue(failed.start())
                    self.assertFalse(failed.status()["openvino_loaded"])
                    if method == "detect_initial":
                        background.request = Mock(return_value=[{"label": "person"}])
                        expected_peer = background
                    else:
                        reserved.request = Mock()
                        healthy.request = Mock(return_value=[{"label": "person"}])
                        expected_peer = healthy
                    with patch.object(failed, "request", wraps=failed.request) as request:
                        result = getattr(supervisor, method)(
                            np.zeros((24, 32, 3), dtype=np.uint8)
                        )
                    self.assertEqual(result, [{"label": "person"}])
                    request.assert_called_once()
                    expected_peer.request.assert_called_once()
                    if method == "detect_initial":
                        self.assertEqual(request.call_args.kwargs["timeout"], 3.0)
                        self.assertEqual(request.call_args.kwargs["admission_timeout"], 0.75)
                    else:
                        reserved.request.assert_not_called()
                    supervisor.stop()

    def test_all_unloaded_workers_preserve_unavailable_response(self) -> None:
        supervisor = InferenceSupervisor(DetectorConfig(enabled=False, object_worker_count=2))
        self.addCleanup(supervisor.stop)
        self.assertTrue(supervisor.start())
        first, second = supervisor._object_workers
        with (
            patch.object(first, "request", wraps=first.request) as first_request,
            patch.object(second, "request", wraps=second.request) as second_request,
        ):
            result = supervisor.detect_initial(np.zeros((24, 32, 3), dtype=np.uint8))
        self.assertEqual(result, [{"status": "detector_unavailable"}])
        first_request.assert_called_once()
        second_request.assert_called_once()

    def test_one_loaded_peer_keeps_enabled_pool_usable_for_each_backend(self) -> None:
        supervisor = InferenceSupervisor(DetectorConfig(
            enabled=True, model_path="model.xml", object_worker_count=2,
        ))
        self.addCleanup(supervisor.stop)
        unloaded, healthy = supervisor._object_workers
        alive = Mock()
        alive.is_alive.return_value = True
        with patch.object(unloaded, "_process", alive), patch.object(healthy, "_process", alive):
            for key in ("openvino_loaded", "opencv_loaded", "coreml_loaded"):
                with self.subTest(backend=key), patch.dict(healthy._status, {key: True}):
                    self.assertTrue(supervisor.start())
                    self.assertTrue(supervisor.workload_status()["accepting"])

    def test_transport_failure_still_closes_all_device_admission(self) -> None:
        with patch.object(self.supervisor._object, "start", return_value=False):
            self.assertFalse(self.supervisor.start())
        self.assertFalse(self.supervisor.workload_status()["accepting"])
        with patch.object(self.supervisor._object, "request") as request:
            self.assertTrue(self.supervisor.probe_devices()["error"])
            request.assert_not_called()

    def test_empty_detection_is_success_without_failover(self) -> None:
        supervisor = InferenceSupervisor(DetectorConfig(enabled=False, object_worker_count=2))
        self.addCleanup(supervisor.stop)
        first, second = supervisor._object_workers
        first.request = Mock(return_value=[])
        second.request = Mock()

        self.assertEqual(supervisor.detect_initial(np.zeros((8, 8, 3), dtype=np.uint8)), [])
        second.request.assert_not_called()

    def test_enrichment_uses_only_non_reserved_object_worker(self) -> None:
        supervisor = InferenceSupervisor(
            DetectorConfig(enabled=False, object_worker_count=2)
        )
        self.addCleanup(supervisor.stop)
        reserved, background = supervisor._object_workers
        reserved.pending_requests = Mock(return_value=0)
        background.pending_requests = Mock(return_value=0)
        reserved.request = Mock(return_value=[{"worker": 1}])
        background.request = Mock(return_value=[{"worker": 2}])

        result = supervisor.detect_enrichment(
            np.zeros((24, 32, 3), dtype=np.uint8)
        )

        self.assertEqual(result, [{"worker": 2}])
        reserved.request.assert_not_called()
        self.assertEqual(
            background.request.call_args.kwargs["workload"],
            InferenceWorkload.ENRICHMENT,
        )

    def _wait_for_optional_queue(self, supervisor, pending, depth: int) -> None:
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            if pending.done():
                self.fail(f"unexpected early completion: {pending.result()}")
            if supervisor.workload_status().get("optional_object_queue", {}).get("waiting") == depth:
                return
            time.sleep(0.001)
        self.fail("optional request did not join the queue")

    def test_optional_object_bursts_drain_in_order_after_incident_priority(self) -> None:
        supervisor = InferenceSupervisor(DetectorConfig(object_worker_count=2))
        self.addCleanup(supervisor.stop)
        frame = np.zeros((8, 8, 3), dtype=np.uint8)
        sent = []
        running = threading.Event()
        release = threading.Event()

        def detect(_operation, *, frame, **kwargs):
            sent.append(int(frame[0, 0, 0]))
            if len(sent) == 1:
                running.set()
                self.assertTrue(release.wait(3))
            return []

        for worker in supervisor._object_workers:
            worker.request = Mock(side_effect=detect)
        for incident in (False, True):
            with self.subTest(incident=incident), ThreadPoolExecutor(max_workers=4) as pool:
                sent.clear()
                running.clear()
                release.clear()
                first = pool.submit(supervisor.detect_enrichment, frame)
                try:
                    self.assertTrue(running.wait(1))
                    second = pool.submit(supervisor.detect_enrichment, frame + 1)
                    self._wait_for_optional_queue(supervisor, second, 1)
                    third = pool.submit(supervisor.detect_enrichment, frame + 2)
                    self._wait_for_optional_queue(supervisor, third, 2)
                    if incident:
                        initial = pool.submit(supervisor.detect_initial, frame + 3)
                        deadline = time.monotonic() + 1
                        while not supervisor.workload_status()["initial_waiting"]:
                            self.assertLess(time.monotonic(), deadline)
                            time.sleep(0.001)
                        self.assertEqual(supervisor.detect_enrichment(frame)[0]["status"], "inference_deferred")
                        self.assertEqual(supervisor.workload_status()["optional_object_queue"]["priority_deferred"], 1)
                    self.assertEqual(supervisor.workload_status()["optional_active"], 1)
                    self.assertEqual(sent, [0])
                finally:
                    release.set()
                if incident:
                    self.assertEqual(initial.result(timeout=1), [])
                for call in (first, second, third):
                    self.assertEqual(call.result(timeout=1), [])
                self.assertEqual(sent, [0, 3, 1, 2] if incident else [0, 1, 2])
                self.assertEqual(supervisor.workload_status()["optional_object_queue"]["waiting"], 0)

    def test_evidence_jobs_take_turns_but_yield_to_incidents_at_once(self) -> None:
        from survng.app.evidence_work import EvidenceWorkPreempted, cancellable_evidence_work

        supervisor = self.supervisor
        frame = np.zeros((8, 8, 3), dtype=np.uint8)
        running = threading.Event()
        release = threading.Event()

        def hold(*args, **kwargs):
            running.set()
            self.assertTrue(release.wait(3))
            return []

        def job(source, detect):
            with cancellable_evidence_work(lambda: False, source=source):
                return detect(frame)

        for worker in supervisor._object_workers:
            worker.request = Mock(side_effect=hold)
        with ThreadPoolExecutor(max_workers=2) as pool:
            faces = pool.submit(job, "face_capture", supervisor.detect_enrichment)
            try:
                self.assertTrue(running.wait(1))
                verification = pool.submit(job, "scene_confirmation", supervisor.detect_refinement)
                self._wait_for_optional_queue(supervisor, verification, 1)
            finally:
                release.set()
            self.assertEqual(faces.result(timeout=1), [])
            self.assertEqual(verification.result(timeout=1), [])

        self.assertTrue(supervisor._enter_device_workload(InferenceWorkload.INCIDENT_REFINEMENT))
        try:
            started = time.monotonic()
            with self.assertRaises(EvidenceWorkPreempted):
                job("scene_confirmation", supervisor.detect_refinement)
            self.assertLess(time.monotonic() - started, OPTIONAL_OBJECT_WAIT_SECONDS / 2)
        finally:
            supervisor._leave_device_workload(InferenceWorkload.INCIDENT_REFINEMENT)
        self.assertEqual(supervisor.workload_status()["enrichment_sources"], {
            "face_capture": {"admitted": 1, "rejected": 0},
            "scene_confirmation": {"admitted": 1, "rejected": 1},
        })

    def test_pending_object_cancellation_and_shutdown_release_waiters(self) -> None:
        from survng.app.evidence_work import EvidenceWorkPreempted, cancellable_evidence_work

        supervisor = self.supervisor
        frame = np.zeros((8, 8, 3), dtype=np.uint8)
        cancelled = threading.Event()
        running = threading.Event()
        release = threading.Event()

        def hold(*args, **kwargs):
            running.set()
            self.assertTrue(release.wait(3))
            return []

        def check_cancelled():
            # An application callback must not run under the device gate.
            self.assertTrue(supervisor._device_condition.acquire(timeout=0.2))
            supervisor._device_condition.release()
            return cancelled.is_set()

        def cancellable():
            with cancellable_evidence_work(check_cancelled, optional=False):
                return supervisor.detect_enrichment(frame)

        for worker in supervisor._object_workers:
            worker.request = Mock(side_effect=hold)
        with ThreadPoolExecutor(max_workers=3) as pool:
            first = pool.submit(supervisor.detect_enrichment, frame)
            try:
                self.assertTrue(running.wait(1))
                second = pool.submit(cancellable)
                self._wait_for_optional_queue(supervisor, second, 1)
                third = pool.submit(supervisor.detect_enrichment, frame)
                self._wait_for_optional_queue(supervisor, third, 2)
                with patch("survng.app.inference_runtime.supervisor.MAX_OPTIONAL_OBJECT_WAITERS", 2):
                    self.assertEqual(supervisor.detect_enrichment(frame)[0]["status"], "inference_deferred")
                cancelled.set()
                with self.assertRaises(EvidenceWorkPreempted):
                    second.result(timeout=1)
                supervisor.stop()
                self.assertEqual(third.result(timeout=1)[0]["status"], "inference_deferred")
                queue = supervisor.workload_status()["optional_object_queue"]
                self.assertEqual(queue["waiting"], 0)
                self.assertEqual(queue["cancelled"], 1)
                self.assertEqual(queue["overflow"], 1)
                self.assertEqual(queue["fenced"], 1)
            finally:
                release.set()
            self.assertEqual(first.result(timeout=1), [])
        self.assertEqual(supervisor.workload_status()["optional_active"], 0)
        self.assertEqual(sum(w.request.call_count for w in supervisor._object_workers), 1)

    def test_busy_background_lane_defers_backlog_before_incident(self) -> None:
        supervisor = InferenceSupervisor(DetectorConfig(object_worker_count=2))
        self.addCleanup(supervisor.stop)
        reserved, background = supervisor._object_workers
        frame = np.zeros((8, 8, 3), dtype=np.uint8)
        sent: list[InferenceWorkload] = []
        running = threading.Event()
        release = threading.Event()

        def detect(_operation, *, workload, **kwargs):
            sent.append(workload)
            if workload is InferenceWorkload.ENRICHMENT:
                running.set()
                if not release.wait(3):
                    raise TimeoutError("test did not release enrichment")
            return []

        reserved.request = Mock(side_effect=detect)
        background.request = Mock(side_effect=detect)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(supervisor.detect_enrichment, frame)
            try:
                self.assertTrue(running.wait(1))
                second = pool.submit(supervisor.detect_enrichment, frame)
                self.assertEqual(second.result(timeout=1)[0]["status"], "inference_deferred")
                self.assertEqual(supervisor.workload_status()["optional_object_queue"]["expired"], 1)
                initial = pool.submit(supervisor.detect_initial, frame)
                with supervisor._device_condition:
                    self.assertTrue(supervisor._device_condition.wait_for(
                        lambda: supervisor._initial_waiting == 1, timeout=1,
                    ))
                self.assertEqual(sent, [InferenceWorkload.ENRICHMENT])
                self.assertEqual(supervisor.workload_status()["optional_active"], 1)
            finally:
                release.set()
            self.assertEqual(first.result(timeout=1), [])
            self.assertEqual(initial.result(timeout=1), [])
        self.assertEqual(sent, [InferenceWorkload.ENRICHMENT, InferenceWorkload.INCIDENT_INITIAL])
        self.assertEqual(supervisor.workload_status()["classes"]["enrichment"]["shed"], 1)
        self.assertEqual(supervisor.detect_enrichment(frame), [])

    def test_fenced_enrichment_defers_without_waiting_for_pool_reconfiguration(self) -> None:
        frame = np.zeros((8, 8, 3), dtype=np.uint8)
        supervisor = self.supervisor
        with supervisor._device_condition:
            supervisor._device_accepting = False
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                with supervisor._config_lock:
                    request = pool.submit(supervisor.detect_enrichment, frame)
                    self.assertEqual(request.result(timeout=1)[0]["status"], "inference_deferred")
        finally:
            with supervisor._device_condition:
                supervisor._device_accepting = True
        self.assertEqual(supervisor.workload_status()["optional_active"], 0)

    def test_enrichment_failover_rechecks_a_previously_busy_peer(self) -> None:
        frame = np.zeros((8, 8, 3), dtype=np.uint8)
        for free_on_failure in (True, False):
            with self.subTest(free_on_failure=free_on_failure):
                supervisor = InferenceSupervisor(DetectorConfig(object_worker_count=3))
                self.addCleanup(supervisor.stop)
                reserved, healthy, unloaded = supervisor._object_workers
                reserved.request = Mock()
                healthy.request = Mock(return_value=[{"label": "person"}])
                occupied = supervisor._optional_object_workers
                occupied.add(healthy)

                def unavailable(*args, **kwargs):
                    if free_on_failure:
                        occupied.remove(healthy)
                    return [{"status": "detector_unavailable"}]

                unloaded.request = Mock(side_effect=unavailable)
                result = supervisor.detect_enrichment(frame)
                if free_on_failure:
                    self.assertEqual(result, [{"label": "person"}])
                else:
                    self.assertEqual(result[0]["status"], "inference_deferred")
                self.assertEqual(healthy.request.call_count, int(free_on_failure))
                reserved.request.assert_not_called()
                self.assertEqual(occupied, set() if free_on_failure else {healthy})
                self.assertEqual(supervisor.workload_status()["optional_active"], 0)

    def test_optional_capacity_matches_eligible_workers(self) -> None:
        from survng.app.evidence_work import EvidenceWorkPreempted, cancellable_evidence_work
        frame = np.zeros((8, 8, 3), dtype=np.uint8)
        for config, slots in ((_single_object_detector(), 1), (DetectorConfig(object_worker_count=3), 2)):
            with self.subTest(slots=slots):
                supervisor = InferenceSupervisor(config)
                self.addCleanup(supervisor.stop)
                barrier = threading.Barrier(slots + 1)
                release = threading.Event()

                def hold(*args, **kwargs):
                    barrier.wait(timeout=2)
                    release.wait(timeout=3)
                    return []

                for worker in supervisor._object_workers:
                    worker.request = Mock(side_effect=hold)
                with ThreadPoolExecutor(max_workers=slots) as pool:
                    calls = [pool.submit(supervisor.detect_enrichment, frame) for _ in range(slots)]
                    try:
                        barrier.wait(timeout=2)
                        self.assertEqual(
                            supervisor.detect_enrichment(frame)[0]["status"], "inference_deferred"
                        )
                        with cancellable_evidence_work(lambda: False, source="cover_retry"):
                            with self.assertRaises(EvidenceWorkPreempted):
                                supervisor.detect_refinement(frame)
                        status = supervisor.workload_status()
                        self.assertEqual(status["optional_active"], slots)
                        self.assertEqual(status["enrichment_sources"]["cover_retry"]["rejected"], 1)
                    finally:
                        release.set()
                    self.assertEqual([call.result(timeout=1) for call in calls], [[]] * slots)
                if slots > 1:
                    supervisor._object_workers[0].request.assert_not_called()
                for worker in supervisor._object_workers[-slots:]:
                    worker.request.assert_called_once()

    def test_object_capacity_released_on_cancellation_and_worker_error(self) -> None:
        from survng.app.evidence_work import EvidenceWorkPreempted
        frame = np.zeros((8, 8, 3), dtype=np.uint8)
        self.supervisor._object.request = Mock(side_effect=[
            EvidenceWorkPreempted(), RuntimeError("failed"), InferenceUnavailable("failed"), [],
        ])
        with self.assertRaises(EvidenceWorkPreempted):
            self.supervisor.detect_enrichment(frame)
        for _ in range(2):
            self.assertEqual(self.supervisor.detect_enrichment(frame)[0]["status"], "detector_unavailable")
        self.assertEqual(self.supervisor.detect_enrichment(frame), [])
        self.assertEqual(self.supervisor.workload_status()["optional_active"], 0)

    def test_security_workload_quiesces_and_sheds_optional_gpu_work(self) -> None:
        self.assertTrue(
            self.supervisor._enter_device_workload(InferenceWorkload.ENRICHMENT)
        )
        incident_admitted = threading.Event()

        def admit_incident() -> None:
            if self.supervisor._enter_device_workload(
                InferenceWorkload.INCIDENT_INITIAL
            ):
                incident_admitted.set()

        thread = threading.Thread(target=admit_incident)
        thread.start()
        with self.supervisor._device_condition:
            self.assertTrue(self.supervisor._device_condition.wait_for(
                lambda: self.supervisor._security_waiting == 1,
                timeout=1.0,
            ))
        self.assertFalse(
            self.supervisor._enter_device_workload(InferenceWorkload.ENRICHMENT)
        )
        self.supervisor._leave_device_workload(InferenceWorkload.ENRICHMENT)
        self.assertTrue(incident_admitted.wait(1.0))
        self.supervisor._leave_device_workload(InferenceWorkload.INCIDENT_INITIAL)
        thread.join(timeout=1.0)

        status = self.supervisor.workload_status()
        self.assertEqual(status["classes"]["enrichment"]["shed"], 1)
        self.assertEqual(status["classes"]["incident_initial"]["admitted"], 1)

    def test_interactive_work_is_single_flight_and_yields_to_security(self) -> None:
        self.assertTrue(
            self.supervisor._enter_device_workload(
                InferenceWorkload.INTERACTIVE,
                shed_optional=True,
            )
        )
        self.assertFalse(
            self.supervisor._enter_device_workload(
                InferenceWorkload.INTERACTIVE,
                shed_optional=True,
            )
        )
        incident_admitted = threading.Event()

        def admit_incident() -> None:
            if self.supervisor._enter_device_workload(
                InferenceWorkload.INCIDENT_INITIAL,
            ):
                incident_admitted.set()

        thread = threading.Thread(target=admit_incident)
        thread.start()
        self.assertFalse(incident_admitted.wait(0.05))
        self.supervisor._leave_device_workload(InferenceWorkload.INTERACTIVE)
        self.assertTrue(incident_admitted.wait(1.0))
        self.supervisor._leave_device_workload(InferenceWorkload.INCIDENT_INITIAL)
        thread.join(timeout=1.0)

        status = self.supervisor.workload_status()
        self.assertEqual(status["interactive_active"], 0)
        self.assertEqual(status["classes"]["interactive"]["shed"], 1)

    def test_optional_depth_requests_are_single_flight(self) -> None:
        supervisor = InferenceSupervisor(DetectorConfig.model_validate({
            "depth": {"enabled": True, "model_path": "depth.xml"},
        }))
        self.addCleanup(supervisor.stop)
        self.assertTrue(supervisor._depth_optional_slot.acquire(blocking=False))

        objects = [{"label": "person", "box": [0, 0, 10, 10]}]
        enriched, metadata = supervisor.estimate_depth_for_objects(
            np.zeros((12, 12, 3), dtype=np.uint8),
            objects,
            workload=InferenceWorkload.INTERACTIVE,
        )

        self.assertEqual(enriched, objects)
        self.assertEqual(metadata, {"status": "depth_deferred"})
        supervisor._depth_optional_slot.release()

    def test_depth_worker_failure_does_not_expose_native_error(self) -> None:
        supervisor = InferenceSupervisor(DetectorConfig.model_validate({
            "depth": {"enabled": True, "model_path": "depth.xml"},
        }))
        self.addCleanup(supervisor.stop)
        supervisor._depth.request = Mock(
            side_effect=RuntimeError("/private/models/depth.xml failed on GPU.0")
        )

        _objects, metadata = supervisor.estimate_depth_for_objects(
            np.zeros((12, 12, 3), dtype=np.uint8),
            [{"label": "person", "box": [0, 0, 10, 10]}],
        )

        self.assertEqual(metadata["status"], "depth_error")
        self.assertEqual(
            metadata["error"],
            "Depth estimation failed in the isolated worker.",
        )
        self.assertNotIn("/private", metadata["error"])

    def test_cancellable_refinement_retains_security_priority(self) -> None:
        from survng.app.evidence_work import cancellable_evidence_work
        with patch.object(self.supervisor, "_enter_device_workload", return_value=False) as enter:
            with cancellable_evidence_work(lambda: False, optional=False):
                self.supervisor.detect_refinement(np.zeros((12, 12, 3), dtype=np.uint8))
        enter.assert_called_once_with(
            InferenceWorkload.INCIDENT_REFINEMENT, shed_optional=False, source="", route=None
        )

    def test_confirmation_yields_to_initial_before_using_last_worker(self) -> None:
        from survng.app.evidence_work import cancellable_evidence_work
        supervisor = InferenceSupervisor(DetectorConfig(object_worker_count=2))
        self.addCleanup(supervisor.stop)
        refinement = InferenceWorkload.INCIDENT_REFINEMENT
        initial = InferenceWorkload.INCIDENT_INITIAL
        self.assertTrue(supervisor._enter_device_workload(refinement))
        waiting = threading.Event()
        wait = supervisor._device_condition.wait

        def signal_wait(timeout):
            waiting.set()
            return wait(timeout)

        def confirm():
            with cancellable_evidence_work(lambda: False, optional=False, admission_wait=.65):
                return supervisor._enter_device_workload(refinement)

        with patch.object(supervisor._device_condition, "wait", side_effect=signal_wait), ThreadPoolExecutor(1) as pool:
            pending = pool.submit(confirm)
            self.assertTrue(waiting.wait(1))
            self.assertTrue(supervisor._enter_device_workload(initial, timeout=0))
            supervisor._leave_device_workload(refinement)
            self.assertFalse(pending.done())
            supervisor._leave_device_workload(initial)
            self.assertTrue(pending.result(timeout=1))
        supervisor._leave_device_workload(refinement)

    def test_confirmation_heartbeat_does_not_hold_up_live_admission(self) -> None:
        from survng.app.evidence_work import cancellable_evidence_work

        supervisor = self.supervisor
        refinement = InferenceWorkload.INCIDENT_REFINEMENT
        initial = InferenceWorkload.INCIDENT_INITIAL
        self.assertTrue(supervisor._enter_device_workload(refinement))
        waited, renewing, release = threading.Event(), threading.Event(), threading.Event()
        wait = supervisor._device_condition.wait

        def signal_wait(timeout):
            waited.set()
            return wait(timeout)

        def heartbeat():
            if waited.is_set():
                renewing.set()
                self.assertTrue(release.wait(3))
            return False

        def confirm():
            with cancellable_evidence_work(heartbeat, optional=False, admission_wait=.65):
                return supervisor._enter_device_workload(refinement)

        with patch.object(supervisor._device_condition, "wait", side_effect=signal_wait), ThreadPoolExecutor(2) as pool:
            pending = pool.submit(confirm)
            try:
                self.assertTrue(renewing.wait(1))
                live = pool.submit(supervisor._enter_device_workload, initial, timeout=.05)
                self.assertTrue(live.result(timeout=1))
                supervisor._leave_device_workload(refinement)
                supervisor._leave_device_workload(initial)
            finally:
                release.set()
            self.assertTrue(pending.result(timeout=1))
            supervisor._leave_device_workload(refinement)
        self.assertEqual(supervisor.workload_status()["security_waiting"], 0)

    def test_confirmation_wait_rechecks_generation_and_request_deadline(self) -> None:
        from survng.app.evidence_work import cancellable_evidence_work

        supervisor = self.supervisor
        refinement = InferenceWorkload.INCIDENT_REFINEMENT
        self.assertTrue(supervisor._enter_device_workload(refinement))

        def wait(timeout):
            nonlocal now
            now += timeout
            if restart:
                supervisor._fence_device_locked()
                supervisor._device_accepting = True

        def heartbeat():
            nonlocal now
            if not restart and now > 0:
                now += 1
            return False

        for restart in (True, False):
            now = 0.
            with self.subTest(restart=restart), \
                 patch("survng.app.inference_runtime.supervisor.time.monotonic", lambda: now), \
                 patch.object(supervisor._device_condition, "wait", side_effect=wait), \
                 cancellable_evidence_work(heartbeat, optional=False, admission_wait=.04):
                self.assertFalse(supervisor._enter_device_workload(refinement, timeout=.1))
            self.assertEqual(supervisor.workload_status()["security_waiting"], 0)
        supervisor._leave_device_workload(refinement)

    def test_confirmation_wait_is_bounded_per_frame_and_per_job(self) -> None:
        from survng.app.evidence_work import cancellable_evidence_work
        supervisor = self.supervisor
        refinement = InferenceWorkload.INCIDENT_REFINEMENT
        self.assertTrue(supervisor._enter_device_workload(refinement))
        now = 0.

        def wait(timeout):
            nonlocal now
            now += timeout

        with patch("survng.app.inference_runtime.supervisor.time.monotonic", lambda: now), \
             patch.object(supervisor._device_condition, "wait", side_effect=wait):
            with cancellable_evidence_work(lambda: False, optional=False, admission_wait=.65):
                for frame in range(1, 9):
                    self.assertTrue(supervisor._enter_device_workload(refinement))
                    supervisor._leave_device_workload(refinement)
                    self.assertAlmostEqual(now, min(.15 * frame, .65))
            self.assertTrue(supervisor._enter_device_workload(refinement))
            self.assertAlmostEqual(now, .65)
            supervisor._leave_device_workload(refinement)
        supervisor._leave_device_workload(refinement)

    def test_cancelled_confirmation_releases_admission_waiter(self) -> None:
        from survng.app.evidence_work import EvidenceWorkPreempted, cancellable_evidence_work
        supervisor = self.supervisor
        refinement = InferenceWorkload.INCIDENT_REFINEMENT
        self.assertTrue(supervisor._enter_device_workload(refinement))
        stop = threading.Event()
        with patch.object(supervisor._device_condition, "wait", side_effect=lambda _: stop.set()):
            with self.assertRaises(EvidenceWorkPreempted):
                with cancellable_evidence_work(stop.is_set, optional=False, admission_wait=.65):
                    supervisor._enter_device_workload(refinement)
        supervisor._leave_device_workload(refinement)
        self.assertEqual(supervisor.workload_status()["security_waiting"], 0)
        self.assertEqual(supervisor.workload_status()["security_active"], 0)

    def test_enrichment_admissions_are_attributed_to_their_job(self) -> None:
        from survng.app.evidence_work import cancellable_evidence_work
        worker = self.supervisor._object_workers[0]
        worker.request = Mock(return_value=[])
        frame = np.zeros((12, 12, 3), dtype=np.uint8)

        self.supervisor.detect_enrichment(frame)
        with cancellable_evidence_work(lambda: False, source="cover_retry"):
            self.supervisor.detect_refinement(frame)
            self.supervisor.detect_refinement(frame)
        # Security work and other classes are not attributed.
        self.supervisor.detect_refinement(frame)

        self.assertTrue(self.supervisor._enter_device_workload(
            InferenceWorkload.INCIDENT_REFINEMENT
        ))
        try:
            self.assertFalse(self.supervisor._enter_device_workload(
                InferenceWorkload.ENRICHMENT, source="person_detection",
            ))
        finally:
            self.supervisor._leave_device_workload(InferenceWorkload.INCIDENT_REFINEMENT)

        self.assertEqual(self.supervisor.workload_status()["enrichment_sources"], {
            "person_detection": {"admitted": 1, "rejected": 1},
            "cover_retry": {"admitted": 2, "rejected": 0},
        })

    def test_cover_recovery_yields_to_other_camera_security_work(self) -> None:
        from survng.app.evidence_work import EvidenceWorkPreempted, cancellable_evidence_work
        self.assertTrue(self.supervisor._enter_device_workload(InferenceWorkload.INCIDENT_REFINEMENT))
        try:
            with cancellable_evidence_work(lambda: False):
                with self.assertRaises(EvidenceWorkPreempted):
                    self.supervisor.detect_refinement(np.zeros((12, 12, 3), dtype=np.uint8))
        finally:
            self.supervisor._leave_device_workload(InferenceWorkload.INCIDENT_REFINEMENT)
        self.assertEqual(self.supervisor.workload_status()["optional_active"], 0)

    def test_offline_lease_is_exclusive_with_optional_device_work(self) -> None:
        self.assertTrue(
            self.supervisor._enter_device_workload(InferenceWorkload.ENRICHMENT)
        )
        offline_admitted = threading.Event()

        def admit_offline() -> None:
            if self.supervisor._enter_device_workload(
                InferenceWorkload.OFFLINE,
                shed_optional=False,
                timeout=1.0,
            ):
                offline_admitted.set()

        thread = threading.Thread(target=admit_offline)
        thread.start()
        self.assertFalse(offline_admitted.wait(0.05))
        self.supervisor._leave_device_workload(InferenceWorkload.ENRICHMENT)
        self.assertTrue(offline_admitted.wait(1.0))
        self.assertFalse(
            self.supervisor._enter_device_workload(InferenceWorkload.ENRICHMENT)
        )
        self.supervisor._leave_device_workload(InferenceWorkload.OFFLINE)
        thread.join(timeout=1.0)
        self.assertEqual(self.supervisor.workload_status()["offline_active"], 0)

    def test_waiting_initial_runs_before_another_refinement(self) -> None:
        self.assertTrue(self.supervisor._enter_device_workload(
            InferenceWorkload.INCIDENT_REFINEMENT
        ))
        order: list[str] = []
        initial_entered = threading.Event()
        refinement_entered = threading.Event()

        def enter_initial() -> None:
            assert self.supervisor._enter_device_workload(
                InferenceWorkload.INCIDENT_INITIAL
            )
            order.append("initial")
            initial_entered.set()

        def enter_refinement() -> None:
            assert self.supervisor._enter_device_workload(
                InferenceWorkload.INCIDENT_REFINEMENT
            )
            order.append("refinement")
            refinement_entered.set()

        initial_thread = threading.Thread(target=enter_initial)
        initial_thread.start()
        self.assertTrue(initial_entered.wait(1.0))
        refinement_thread = threading.Thread(target=enter_refinement)
        refinement_thread.start()
        self.assertFalse(refinement_entered.wait(0.05))
        self.supervisor._leave_device_workload(
            InferenceWorkload.INCIDENT_REFINEMENT
        )
        self.assertFalse(refinement_entered.is_set())
        self.supervisor._leave_device_workload(InferenceWorkload.INCIDENT_INITIAL)
        self.assertTrue(refinement_entered.wait(1.0))
        self.supervisor._leave_device_workload(
            InferenceWorkload.INCIDENT_REFINEMENT
        )
        initial_thread.join(timeout=1.0)
        refinement_thread.join(timeout=1.0)
        self.assertEqual(order, ["initial", "refinement"])

    def test_initial_admits_while_refinement_active(self) -> None:
        self.assertTrue(
            self.supervisor._enter_device_workload(
                InferenceWorkload.INCIDENT_REFINEMENT
            )
        )
        self.assertTrue(
            self.supervisor._enter_device_workload(
                InferenceWorkload.INCIDENT_INITIAL,
                timeout=0.2,
            )
        )
        status = self.supervisor.workload_status()
        self.assertGreaterEqual(status["refinement_active"], 1)
        self.assertEqual(status["initial_active"], 1)
        self.supervisor._leave_device_workload(InferenceWorkload.INCIDENT_INITIAL)
        self.supervisor._leave_device_workload(InferenceWorkload.INCIDENT_REFINEMENT)

    def test_refinement_burst_does_not_timeout_initial(self) -> None:
        held = 3
        for _ in range(held):
            self.assertTrue(
                self.supervisor._enter_device_workload(
                    InferenceWorkload.INCIDENT_REFINEMENT
                )
            )
        admitted = threading.Event()

        def enter_initial() -> None:
            if self.supervisor._enter_device_workload(
                InferenceWorkload.INCIDENT_INITIAL,
                timeout=0.5,
            ):
                admitted.set()

        thread = threading.Thread(target=enter_initial)
        thread.start()
        self.assertTrue(admitted.wait(1.0))
        status = self.supervisor.workload_status()
        self.assertEqual(status["initial_active"], 1)
        self.assertEqual(status["refinement_active"], held)
        self.assertEqual(status["classes"]["incident_initial"]["timed_out"], 0)
        self.supervisor._leave_device_workload(InferenceWorkload.INCIDENT_INITIAL)
        for _ in range(held):
            self.supervisor._leave_device_workload(
                InferenceWorkload.INCIDENT_REFINEMENT
            )
        thread.join(timeout=1.0)

    def test_optional_still_sheds_behind_concurrent_initial_and_refinement(self) -> None:
        self.assertTrue(
            self.supervisor._enter_device_workload(
                InferenceWorkload.INCIDENT_REFINEMENT
            )
        )
        self.assertTrue(
            self.supervisor._enter_device_workload(
                InferenceWorkload.INCIDENT_INITIAL
            )
        )
        self.assertFalse(
            self.supervisor._enter_device_workload(InferenceWorkload.ENRICHMENT)
        )
        status = self.supervisor.workload_status()
        self.assertEqual(status["classes"]["enrichment"]["shed"], 1)
        self.supervisor._leave_device_workload(InferenceWorkload.INCIDENT_INITIAL)
        self.supervisor._leave_device_workload(InferenceWorkload.INCIDENT_REFINEMENT)

    def test_refinement_admission_bounded_under_burst(self) -> None:
        supervisor = InferenceSupervisor(
            DetectorConfig(enabled=False, max_concurrent_refinements=2)
        )
        self.addCleanup(supervisor.stop)
        self.assertTrue(
            supervisor._enter_device_workload(InferenceWorkload.INCIDENT_REFINEMENT)
        )
        self.assertTrue(
            supervisor._enter_device_workload(InferenceWorkload.INCIDENT_REFINEMENT)
        )
        self.assertFalse(
            supervisor._enter_device_workload(
                InferenceWorkload.INCIDENT_REFINEMENT,
                timeout=0.05,
            )
        )
        self.assertTrue(
            supervisor._enter_device_workload(
                InferenceWorkload.INCIDENT_INITIAL,
                timeout=0.2,
            )
        )
        status = supervisor.workload_status()
        self.assertEqual(status["refinement_active"], 2)
        self.assertEqual(status["max_concurrent_refinements"], 2)
        self.assertEqual(status["initial_active"], 1)
        self.assertEqual(status["classes"]["incident_refinement"]["timed_out"], 1)
        supervisor._leave_device_workload(InferenceWorkload.INCIDENT_INITIAL)
        supervisor._leave_device_workload(InferenceWorkload.INCIDENT_REFINEMENT)
        supervisor._leave_device_workload(InferenceWorkload.INCIDENT_REFINEMENT)

    def test_runtime_config_update_reaches_supervisor_and_future_worker_respawns(self) -> None:
        updated = DetectorConfig(
            enabled=False,
            confidence_threshold=0.67,
            event_confirmation_frames=3,
            face_capture_min_norm=14.0,
        )

        self.supervisor.update_runtime_config(updated)

        self.assertEqual(self.supervisor.config.confidence_threshold, 0.67)
        self.assertEqual(self.supervisor.config.event_confirmation_frames, 3)
        self.assertEqual(self.supervisor.config.face_capture_min_norm, 14.0)
        self.assertIs(self.supervisor._object.config, self.supervisor.config)
        self.assertIs(self.supervisor._face.config, self.supervisor.config)

    def test_failed_runtime_metadata_validation_does_not_mutate_config_references(self) -> None:
        previous = self.supervisor.config
        updated = DetectorConfig(enabled=False, labels_path="/unreadable/labels.txt")

        with patch(
            "survng.app.inference_runtime.supervisor.load_detector_labels",
            side_effect=OSError("labels unreadable"),
        ):
            with self.assertRaisesRegex(OSError, "labels unreadable"):
                self.supervisor.update_runtime_config(updated)

        self.assertIs(self.supervisor.config, previous)
        self.assertIs(self.supervisor._object.config, previous)
        self.assertIs(self.supervisor._face.config, previous)

    def test_failed_role_metadata_validation_leaves_live_worker_unchanged(self) -> None:
        self.assertTrue(self.supervisor.start())
        previous = self.supervisor.config
        previous_pid = self.supervisor.isolation_status()["worker_pid"]
        updated = DetectorConfig(enabled=False, labels_path="/unreadable/labels.txt")

        with patch(
            "survng.app.inference_runtime.supervisor.load_detector_labels",
            side_effect=OSError("labels unreadable"),
        ):
            with self.assertRaisesRegex(OSError, "labels unreadable"):
                self.supervisor.reconfigure_roles(updated, {"object"})

        self.assertIs(self.supervisor.config, previous)
        self.assertEqual(
            self.supervisor.isolation_status()["worker_pid"],
            previous_pid,
        )

    def test_incomplete_reconfiguration_rollback_keeps_device_fenced(self) -> None:
        with patch.object(
            self.supervisor,
            "_reconfigure_roles_unfenced",
            side_effect=InferenceRollbackIncomplete("rollback incomplete"),
        ):
            with self.assertRaises(InferenceRollbackIncomplete):
                self.supervisor.reconfigure_roles(
                    DetectorConfig(enabled=False),
                    {"object"},
                )

        self.assertFalse(self.supervisor.workload_status()["accepting"])

    def test_role_reconfiguration_restarts_only_selected_worker(self) -> None:
        updated = _single_object_detector(device="GPU")

        with (
            patch.object(self.supervisor._object, "reconfigure") as object_reconfigure,
            patch.object(self.supervisor._face, "reconfigure") as face_reconfigure,
        ):
            self.supervisor.reconfigure_roles(updated, {"object"})

        object_reconfigure.assert_called_once()
        face_reconfigure.assert_not_called()
        self.assertEqual(self.supervisor.config.device, "GPU")
        self.assertIs(self.supervisor._face.config, self.supervisor.config)

    def test_recovery_requires_every_incompletely_restored_role(self) -> None:
        with patch.object(
            self.supervisor, "_reconfigure_roles_unfenced",
            side_effect=InferenceRollbackIncomplete("rollback incomplete"),
        ):
            with self.assertRaises(InferenceRollbackIncomplete):
                self.supervisor.reconfigure_roles(self.supervisor.config, {"object", "depth"})
        with patch.object(self.supervisor, "_reconfigure_roles_unfenced"):
            for roles, accepting in (({"face"}, False), ({"object"}, False), ({"depth"}, True)):
                self.supervisor.reconfigure_roles(self.supervisor.config, roles)
                self.assertEqual(self.supervisor.workload_status()["accepting"], accepting)

    def test_stopped_pool_does_not_reopen_after_role_reconfiguration(self) -> None:
        with patch.object(
            self.supervisor, "_reconfigure_roles_unfenced",
            side_effect=InferenceRollbackIncomplete("rollback incomplete"),
        ):
            with self.assertRaises(InferenceRollbackIncomplete):
                self.supervisor.reconfigure_roles(self.supervisor.config, {"object"})
        self.supervisor.stop()
        with patch.object(self.supervisor, "_reconfigure_roles_unfenced"):
            self.supervisor.reconfigure_roles(self.supervisor.config, {"object"})
        self.assertFalse(self.supervisor.workload_status()["accepting"])

    def test_stop_during_reconfiguration_keeps_admission_closed(self) -> None:
        with patch.object(
            self.supervisor, "_reconfigure_roles_unfenced",
            side_effect=lambda *_args, **_kwargs: self.supervisor.stop(),
        ):
            self.supervisor.reconfigure_roles(self.supervisor.config, {"object"})
        self.assertFalse(self.supervisor.workload_status()["accepting"])

    def test_full_start_clears_incomplete_role_recovery(self) -> None:
        with patch.object(
            self.supervisor, "_reconfigure_roles_unfenced",
            side_effect=InferenceRollbackIncomplete("rollback incomplete"),
        ):
            with self.assertRaises(InferenceRollbackIncomplete):
                self.supervisor.reconfigure_roles(self.supervisor.config, {"object"})
        self.assertTrue(self.supervisor.start())
        with patch.object(self.supervisor, "_reconfigure_roles_unfenced"):
            self.supervisor.reconfigure_roles(self.supervisor.config, {"face"})
        self.assertTrue(self.supervisor.workload_status()["accepting"])

    def test_depth_crash_fallback_selects_cpu(self) -> None:
        config = DetectorConfig.model_validate({
            "depth": {"enabled": True, "model_path": "depth.xml", "device": "GPU"},
        })
        worker = _InferenceWorker(config, "depth", {})
        for _ in range(3):
            worker._record_dead_worker_locked(-11)

        self.assertTrue(worker.isolation_status()["fallback_active"])
        payload = worker._active_config_payload()
        self.assertEqual(payload["depth"]["device"], "CPU")
        worker._fallback_until = 0.0
        self.assertEqual(worker._active_config_payload()["depth"]["device"], "GPU")

    def test_object_role_reconfiguration_replaces_live_worker_process(self) -> None:
        self.assertTrue(self.supervisor.start())
        previous_pid = self.supervisor.isolation_status()["worker_pid"]
        updated = _single_object_detector(nms_threshold=0.51)

        self.supervisor.reconfigure_roles(updated, {"object"})

        status = self.supervisor.isolation_status()
        self.assertTrue(status["worker_alive"])
        self.assertNotEqual(status["worker_pid"], previous_pid)
        self.assertEqual(self.supervisor.config.nms_threshold, 0.51)

    def test_object_role_reconfiguration_resizes_worker_pool(self) -> None:
        self.assertTrue(self.supervisor.start())
        previous_process = self.supervisor._object._process
        self.assertIsNotNone(previous_process)

        self.supervisor.reconfigure_roles(
            DetectorConfig(enabled=False, object_worker_count=2),
            {"object"},
        )

        isolation = self.supervisor.isolation_status()
        self.assertEqual(isolation["configured_workers"], 2)
        self.assertEqual(isolation["alive_workers"], 2)
        self.assertFalse(previous_process.is_alive())
        self.assertEqual(self.supervisor.config.object_worker_count, 2)

    def test_unloaded_object_reload_restores_working_model_and_pool_size(self) -> None:
        from tests.test_detector_model_settings import export_test_model

        with tempfile.TemporaryDirectory() as directory:
            model = export_test_model(Path(directory))
            config = _single_object_detector(
                enabled=True, model_path=str(model), cache_enabled=False,
            )
            supervisor = InferenceSupervisor(config)
            self.addCleanup(supervisor.stop)
            self.assertTrue(supervisor.start())
            frame = np.full((32, 32, 3), 255, dtype=np.uint8)
            for count in (1, 2):
                with self.subTest(object_worker_count=count):
                    updated = config.model_copy(update={
                        "model_path": str(model.with_name("missing.xml")),
                        "object_worker_count": count,
                    })
                    with self.assertRaises(InferenceUnavailable):
                        supervisor.reconfigure_roles(updated, {"object"})
                    self.assertEqual(supervisor.config, config)
                    self.assertEqual(len(supervisor._object_workers), 1)
                    self.assertTrue(supervisor.workload_status()["accepting"])
                    self.assertEqual(supervisor.detect_initial(frame)[0]["label"], "person")

            # The old generation still runs from memory, but a rollback
            # cannot restore it if its file has also disappeared.
            model.unlink()
            with self.assertRaises(InferenceRollbackIncomplete):
                supervisor.reconfigure_roles(updated, {"object"})
            self.assertFalse(supervisor.workload_status()["accepting"])

    def test_multi_role_reconfiguration_rolls_back_completed_roles(self) -> None:
        previous = self.supervisor.config.model_copy(deep=True)
        updated = _single_object_detector(cache_dir="/tmp/new-cache")

        with (
            patch.object(self.supervisor._object, "reconfigure") as object_reconfigure,
            patch.object(
                self.supervisor._face,
                "reconfigure",
                side_effect=RuntimeError("face restart failed"),
            ) as face_reconfigure,
        ):
            with self.assertRaisesRegex(RuntimeError, "face restart failed"):
                self.supervisor.reconfigure_roles(
                    updated,
                    {"object", "face", "depth"},
                )

        self.assertEqual(object_reconfigure.call_count, 2)
        self.assertEqual(object_reconfigure.call_args_list[-1].args[0], previous)
        face_reconfigure.assert_called_once()
        self.assertEqual(self.supervisor.config, previous)

    def test_failed_worker_stop_keeps_prior_worker_recoverable(self) -> None:
        worker = _InferenceWorker(
            DetectorConfig(enabled=False),
            "object",
            {},
        )

        def fail_stop() -> None:
            worker._stopping = True
            raise RuntimeError("worker remained alive")

        with patch.object(worker, "stop", side_effect=fail_stop):
            with self.assertRaisesRegex(RuntimeError, "remained alive"):
                worker.reconfigure(
                    DetectorConfig(enabled=False, device="GPU"),
                    {},
                    start_enabled=True,
                )

        self.assertFalse(worker._stopping)
        self.assertEqual(worker.config.device, "CPU")

    def test_worker_restarts_after_native_style_process_death(self) -> None:
        self.assertTrue(self.supervisor.start())
        first_pid = self.supervisor.isolation_status()["worker_pid"]
        self.assertIsNotNone(first_pid)

        os.kill(int(first_pid), signal.SIGKILL)
        process = self.supervisor._object._process
        self.assertIsNotNone(process)
        process.join(timeout=3.0)

        failed_status = self.supervisor.status()["isolation"]
        self.assertFalse(failed_status["worker_alive"])
        self.assertEqual(failed_status["last_exit_code"], -signal.SIGKILL)
        self.assertEqual(failed_status["crash_count"], 1)

        time.sleep(1.1)
        recovered_status = self.supervisor.status()["isolation"]
        self.assertTrue(recovered_status["worker_alive"])
        self.assertNotEqual(recovered_status["worker_pid"], first_pid)
        self.assertEqual(recovered_status["restart_count"], 1)

    def test_cached_worker_status_does_not_report_stale_readiness_after_exit(self) -> None:
        worker = _InferenceWorker(
            DetectorConfig(enabled=False),
            "reid",
            {
                "ready": True,
                "person": {"ready": True},
                "vehicle": {"ready": True},
            },
            start_enabled=False,
        )
        worker._process = Mock(is_alive=Mock(return_value=False))

        status = worker.cached_status()

        self.assertFalse(status["ready"])
        self.assertFalse(status["person"]["ready"])
        self.assertFalse(status["vehicle"]["ready"])

    def test_face_worker_crash_does_not_restart_object_worker(self) -> None:
        supervisor = InferenceSupervisor(
            DetectorConfig(enabled=False, face_capture_enabled=True)
        )
        self.addCleanup(supervisor.stop)
        self.assertTrue(supervisor.start())
        workers = supervisor.worker_status()
        object_pid = workers["object"]["worker_pid"]
        face_pid = workers["face"]["worker_pid"]
        self.assertIsNotNone(object_pid)
        self.assertIsNotNone(face_pid)
        self.assertNotEqual(object_pid, face_pid)
        face_comm_path = Path(f"/proc/{face_pid}/comm")
        if face_comm_path.exists():
            self.assertEqual(face_comm_path.read_text(encoding="utf-8"), "survng-face\n")

        os.kill(int(face_pid), signal.SIGKILL)
        face_process = supervisor._face._process
        self.assertIsNotNone(face_process)
        face_process.join(timeout=3.0)

        failed_face = supervisor._face.status()["isolation"]
        self.assertFalse(failed_face["worker_alive"])
        self.assertEqual(failed_face["last_exit_code"], -signal.SIGKILL)
        self.assertEqual(supervisor.worker_status()["object"]["worker_pid"], object_pid)

        time.sleep(1.1)
        recovered_face = supervisor._face.status()["isolation"]
        self.assertTrue(recovered_face["worker_alive"])
        self.assertNotEqual(recovered_face["worker_pid"], face_pid)
        self.assertEqual(recovered_face["restart_count"], 1)
        self.assertEqual(supervisor.worker_status()["object"]["worker_pid"], object_pid)

    def test_stop_reaps_both_workers(self) -> None:
        supervisor = InferenceSupervisor(
            DetectorConfig(enabled=False, face_capture_enabled=True)
        )
        self.assertTrue(supervisor.start())
        object_process = supervisor._object._process
        face_process = supervisor._face._process
        self.assertIsNotNone(object_process)
        self.assertIsNotNone(face_process)

        supervisor.stop()

        self.assertFalse(object_process.is_alive())
        self.assertFalse(face_process.is_alive())
        self.assertIsNone(supervisor.worker_status()["object"]["worker_pid"])
        self.assertIsNone(supervisor.worker_status()["face"]["worker_pid"])

    def test_supervisor_attempts_every_worker_stop_after_failure(self) -> None:
        supervisor = InferenceSupervisor(DetectorConfig(enabled=False))
        supervisor._depth.stop = Mock(side_effect=RuntimeError("depth stuck"))
        supervisor._face.stop = Mock()
        supervisor._object.stop = Mock()

        with self.assertRaisesRegex(RuntimeError, "depth"):
            supervisor.stop()

        supervisor._face.stop.assert_called_once_with()
        supervisor._object.stop.assert_called_once_with()

    def test_supervisor_preserves_base_exception_after_stopping_every_worker(self) -> None:
        supervisor = InferenceSupervisor(DetectorConfig(enabled=False))
        supervisor._depth.stop = Mock(side_effect=KeyboardInterrupt())
        supervisor._face.stop = Mock()
        supervisor._object.stop = Mock()

        with self.assertRaises(KeyboardInterrupt):
            supervisor.stop()

        supervisor._face.stop.assert_called_once_with()
        supervisor._object.stop.assert_called_once_with()

    def test_final_shutdown_reaps_multiprocessing_resource_tracker(self) -> None:
        self.assertTrue(self.supervisor.start())
        tracker_pid = resource_tracker._resource_tracker._pid
        self.assertIsNotNone(tracker_pid)

        self.supervisor.stop()
        stopped = self.supervisor.stop_resource_tracker()

        self.assertTrue(stopped)
        self.assertIsNone(resource_tracker._resource_tracker._pid)
        self.assertFalse(Path(f"/proc/{tracker_pid}").exists())

    def test_resource_tracker_is_preserved_while_worker_is_alive(self) -> None:
        self.assertTrue(self.supervisor.start())

        with patch(
            "survng.app.inference_runtime.supervisor.stop_multiprocessing_resource_tracker"
        ) as stop_tracker:
            stopped = self.supervisor.stop_resource_tracker()

        self.assertFalse(stopped)
        stop_tracker.assert_not_called()

    def test_worker_heartbeat_does_not_block_a_live_request_or_survive_restart(self) -> None:
        from survng.app.evidence_work import cancellable_evidence_work

        worker = self.supervisor._object
        waited, renewing, release = threading.Event(), threading.Event(), threading.Event()
        wait = worker._admission.wait
        connection = Mock()
        connection.recv.side_effect = lambda: {
            "id": connection.send.call_args.args[0]["id"], "ok": True, "result": [],
        }

        def signal_wait(timeout):
            waited.set()
            return wait(timeout)

        def heartbeat():
            if waited.is_set():
                renewing.set()
                self.assertTrue(release.wait(3))
            return False

        def confirm():
            with cancellable_evidence_work(lambda: False, poll=heartbeat, optional=False):
                return worker.request("detect", workload=InferenceWorkload.INCIDENT_REFINEMENT)

        def finish_active_and_detect():
            with worker._admission:
                worker._admission_active = False
                worker._admission.notify_all()
            return worker.request("detect", workload=InferenceWorkload.INCIDENT_INITIAL, admission_timeout=.05)

        with (
            patch.object(worker._admission, "wait", side_effect=signal_wait),
            patch.object(worker, "_connection", connection),
            patch.object(worker, "_ensure_worker_locked", return_value=True),
            ThreadPoolExecutor(2) as pool,
        ):
            worker._admission_active = True
            confirmation = pool.submit(confirm)
            try:
                self.assertTrue(renewing.wait(1))
                self.assertEqual(pool.submit(finish_active_and_detect).result(timeout=1), [])
                worker.stop()
                self.assertTrue(worker.start())
                self.assertTrue(worker._admission_open)
                # A replacement worker can run an equally ranked request
                # even while the retired waiter is still in its slow poll.
                worker._connection = connection
                self.assertEqual(worker.request("detect", workload=InferenceWorkload.INCIDENT_REFINEMENT,
                                                admission_timeout=.1), [])
            finally:
                release.set()
            with self.assertRaises(InferenceUnavailable):
                confirmation.result(timeout=1)
        self.assertEqual(connection.send.call_count, 2)
        self.assertEqual(worker.pending_requests(), 0)
        self.assertFalse(worker._admission_active)
        self.assertEqual(worker._admission_waiters, [])

    def test_worker_restart_fences_frame_preparation_and_admitted_lock_wait(self) -> None:
        frame = np.zeros((8, 8, 3), dtype=np.uint8)
        for stage in ("resize", "admitted"):
            worker = _InferenceWorker(_single_object_detector(), "object", {})
            paused, release = threading.Event(), threading.Event()
            fresh = Mock()
            fresh.recv.side_effect = lambda: {"id": fresh.send.call_args.args[0]["id"], "ok": True, "result": []}

            def prepare(image):
                if stage == "resize":
                    paused.set()
                    self.assertTrue(release.wait(3))
                return image, None

            with (
                self.subTest(stage=stage),
                patch.object(worker, "_ensure_worker_locked", return_value=True),
                patch.object(worker, "_prepare_object_frame", side_effect=prepare),
                patch.object(worker, "_write_frame_locked", return_value={}),
                ThreadPoolExecutor(1) as pool,
            ):
                with worker._lock:
                    request = pool.submit(worker.request, "detect", frame=frame)
                    try:
                        if stage == "resize":
                            self.assertTrue(paused.wait(1))
                        else:
                            deadline = time.monotonic() + 1
                            while not worker._admission_active and time.monotonic() < deadline:
                                time.sleep(.001)
                            self.assertTrue(worker._admission_active)
                        worker.stop()
                        worker._connection = fresh
                        self.assertTrue(worker.start())
                    finally:
                        release.set()
                with self.assertRaises(InferenceUnavailable):
                    request.result(timeout=1)
                fresh.send.assert_not_called()
                self.assertEqual(worker.request("detect", frame=frame), [])
                self.assertEqual(worker.pending_requests(), 0)
                worker.stop()

    def test_cancelled_refinement_respects_dispatch_and_reply_ownership(self) -> None:
        from survng.app.evidence_work import EvidenceWorkPreempted, cancellable_evidence_work

        worker = self.supervisor._object
        frame = np.zeros((8, 8, 3), dtype=np.uint8)
        for stage in ("prepare", "sent"):
            with self.subTest(stage=stage):
                stopped = threading.Event()
                connection = Mock()

                def prepare(_frame):
                    if stage == "prepare":
                        stopped.set()
                    return {}

                def poll(_timeout):
                    if stage == "sent":
                        stopped.set()
                    return True

                connection.poll.side_effect = poll
                connection.recv.side_effect = lambda: {
                    "id": connection.send.call_args.args[0]["id"],
                    "ok": True, "result": [{"label": "person"}],
                }
                with (
                    patch.object(worker, "_connection", connection),
                    patch.object(worker, "_ensure_worker_locked", return_value=True),
                    patch.object(worker, "_write_frame_locked", side_effect=prepare),
                ):
                    with self.assertRaises(EvidenceWorkPreempted):
                        with cancellable_evidence_work(stopped.is_set, optional=False):
                            self.supervisor.detect_refinement(frame)
                            self.fail("cancelled inference returned a result")
                    self.assertEqual(connection.send.call_count, int(stage == "sent"))
                    self.assertEqual(connection.recv.call_count, connection.send.call_count)
                    self.assertEqual(worker.pending_requests(), 0)
                    self.assertFalse(worker._admission_active)
                    self.assertEqual(worker._admission_waiters, [])
                    self.assertEqual(self.supervisor.workload_status()["refinement_active"], 0)
                    self.assertEqual(self.supervisor.detect_initial(frame), [{"label": "person"}])

    def test_cancel_queued_refinement_keeps_active_request_and_releases_waiter(self) -> None:
        from survng.app.evidence_work import EvidenceWorkPreempted, cancellable_evidence_work

        worker = self.supervisor._object
        entered, release, cancelled, left = (threading.Event() for _ in range(4))
        connection = Mock()
        connection.recv.return_value = {"id": 1, "ok": True, "result": []}
        results = []

        def poll(_timeout):
            entered.set()
            return release.wait(2)

        def queued():
            try:
                with cancellable_evidence_work(cancelled.is_set, optional=False):
                    worker.request("detect", workload=InferenceWorkload.INCIDENT_REFINEMENT)
            except EvidenceWorkPreempted:
                left.set()

        connection.poll.side_effect = poll
        with (
            patch.object(worker, "_connection", connection),
            patch.object(worker, "_ensure_worker_locked", return_value=True),
        ):
            active = threading.Thread(target=lambda: results.append(worker.request("detect")))
            waiting = threading.Thread(target=queued)
            active.start()
            try:
                self.assertTrue(entered.wait(1))
                waiting.start()
                deadline = time.monotonic() + 1
                while not worker._admission_waiters and time.monotonic() < deadline:
                    time.sleep(0.005)
                self.assertEqual(len(worker._admission_waiters), 1)
                cancelled.set()
                self.assertTrue(left.wait(1))
                self.assertEqual(worker.pending_requests(), 1)
                self.assertTrue(worker._admission_active)
                self.assertEqual(worker._admission_waiters, [])
            finally:
                release.set()
                active.join(2)
                if waiting.ident is not None:
                    waiting.join(2)
            self.assertEqual(results, [[]])
            self.assertFalse(worker._admission_active)
            self.assertEqual(worker.pending_requests(), 0)
            connection.send.assert_called_once()
            connection.recv.assert_called_once()

    def test_request_timeout_includes_time_waiting_for_worker_lock(self) -> None:
        worker = _InferenceWorker(
            DetectorConfig(enabled=False),
            "object",
            {},
            start_enabled=False,
        )
        acquired = threading.Event()
        release = threading.Event()

        def hold_lock() -> None:
            with worker._lock:
                acquired.set()
                release.wait(timeout=2.0)

        thread = threading.Thread(target=hold_lock)
        thread.start()
        self.assertTrue(acquired.wait(timeout=1.0))
        started = time.monotonic()
        try:
            with self.assertRaisesRegex(InferenceUnavailable, "timed out waiting"):
                worker.request("status", timeout=0.05)
        finally:
            release.set()
            thread.join(timeout=1.0)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(worker.isolation_status()["pending_requests"], 0)

    def test_stop_wakes_queued_priority_admissions(self) -> None:
        worker = _InferenceWorker(
            DetectorConfig(enabled=False),
            "object",
            {},
            start_enabled=False,
        )

        class Connection:
            request_id = 0

            def send(self, request):
                self.request_id = int(request["id"])

            @staticmethod
            def poll(_timeout):
                return True

            def recv(self):
                return {"id": self.request_id, "ok": True, "result": []}

            @staticmethod
            def close():
                return None

        worker._connection = Connection()
        worker._ensure_worker_locked = Mock(return_value=True)
        lock_held = threading.Event()
        release_lock = threading.Event()
        queued_done = threading.Event()
        errors: list[str] = []

        def hold_worker_lock() -> None:
            with worker._lock:
                lock_held.set()
                release_lock.wait(timeout=2.0)

        def request(operation: str, done: threading.Event | None = None) -> None:
            try:
                worker.request(operation)
            except InferenceUnavailable as error:
                errors.append(str(error))
            finally:
                if done is not None:
                    done.set()

        holder = threading.Thread(target=hold_worker_lock)
        holder.start()
        self.assertTrue(lock_held.wait(1.0))
        active = threading.Thread(target=request, args=("active",))
        active.start()
        with worker._admission:
            self.assertTrue(worker._admission.wait_for(
                lambda: worker._admission_active,
                timeout=1.0,
            ))
        queued = threading.Thread(target=request, args=("queued", queued_done))
        queued.start()
        with worker._admission:
            self.assertTrue(worker._admission.wait_for(
                lambda: len(worker._admission_waiters) == 1,
                timeout=1.0,
            ))
        stopper = threading.Thread(target=worker.stop)
        stopper.start()
        self.assertTrue(queued_done.wait(1.0))
        self.assertIn("stopping", errors[0])
        release_lock.set()
        for thread in (holder, active, queued, stopper):
            thread.join(timeout=1.0)

    def test_incident_request_runs_before_queued_enrichment_request(self) -> None:
        worker = _InferenceWorker(
            DetectorConfig(enabled=False),
            "object",
            {},
            start_enabled=False,
        )
        sent: list[str] = []

        class Connection:
            request_id = 0

            def send(self, request):
                self.request_id = int(request["id"])
                sent.append(str(request["op"]))

            @staticmethod
            def poll(_timeout):
                return True

            def recv(self):
                return {"id": self.request_id, "ok": True, "result": []}

        worker._connection = Connection()
        worker._ensure_worker_locked = Mock(return_value=True)
        lock_held = threading.Event()
        release_lock = threading.Event()

        def hold_worker_lock() -> None:
            with worker._lock:
                lock_held.set()
                release_lock.wait(timeout=2.0)

        holder = threading.Thread(target=hold_worker_lock)
        holder.start()
        self.assertTrue(lock_held.wait(timeout=1.0))

        threads = [
            threading.Thread(
                target=worker.request,
                args=("enrichment-active",),
                kwargs={"workload": InferenceWorkload.ENRICHMENT},
            )
        ]
        threads[0].start()
        with worker._admission:
            self.assertTrue(
                worker._admission.wait_for(
                    lambda: worker._admission_active,
                    timeout=1.0,
                )
            )
        threads.extend([
            threading.Thread(
                target=worker.request,
                args=("enrichment-queued",),
                kwargs={"workload": InferenceWorkload.ENRICHMENT},
            ),
            threading.Thread(
                target=worker.request,
                args=("refinement",),
                kwargs={"workload": InferenceWorkload.INCIDENT_REFINEMENT},
            ),
            threading.Thread(
                target=worker.request,
                args=("incident-initial",),
                kwargs={"workload": InferenceWorkload.INCIDENT_INITIAL},
            ),
        ])
        for thread in threads[1:]:
            thread.start()
        with worker._admission:
            self.assertTrue(worker._admission.wait_for(
                lambda: {
                    priority
                    for priority, _sequence, _token, _queued_at
                    in worker._admission_waiters
                } == {
                    int(InferenceWorkload.INCIDENT_INITIAL),
                    int(InferenceWorkload.INCIDENT_REFINEMENT),
                    int(InferenceWorkload.ENRICHMENT),
                },
                timeout=1.0,
            ))
        release_lock.set()
        holder.join(timeout=1.0)
        for thread in threads:
            thread.join(timeout=1.0)

        self.assertEqual(
            sent,
            ["enrichment-active", "incident-initial", "refinement", "enrichment-queued"],
        )
        self.assertEqual(worker.pending_requests(), 0)

    def test_shared_frame_contract_rejects_non_bgr_and_non_uint8_arrays(self) -> None:
        worker = _InferenceWorker(DetectorConfig(enabled=False), "object", {})
        with self.assertRaisesRegex(InferenceUnavailable, "uint8 BGR"):
            worker._write_frame_locked(np.zeros((10, 10), dtype=np.uint8))
        with self.assertRaisesRegex(InferenceUnavailable, "uint8 BGR"):
            worker._write_frame_locked(np.zeros((10, 10, 3), dtype=np.float32))

    def test_object_worker_downscales_ipc_frame_and_restores_boxes(self) -> None:
        worker = _InferenceWorker(
            DetectorConfig(enabled=False),
            "object",
            {"input_shape": [640, 640]},
            start_enabled=False,
        )
        frame = np.zeros((2160, 3840, 3), dtype=np.uint8)

        ipc_frame, scale = worker._prepare_object_frame(frame)
        result = worker._restore_object_boxes(
            [{
                "box": {"x1": 100, "y1": 50, "x2": 500, "y2": 300},
                "mask_polygon": [[100, 50], [500, 50], [500, 300]],
            }],
            scale,
        )

        self.assertEqual(ipc_frame.shape, (720, 1280, 3))
        self.assertEqual(scale, (3.0, 3.0))
        self.assertEqual(
            result[0]["box"],
            {"x1": 300.0, "y1": 150.0, "x2": 1500.0, "y2": 900.0},
        )
        self.assertEqual(result[0]["mask_polygon"], [[300, 150], [1500, 150], [1500, 900]])

        list_result = worker._restore_object_boxes(
            [{"box": [100, 50, 500, 300]}],
            scale,
        )
        self.assertEqual(list_result[0]["box"], [300.0, 150.0, 1500.0, 900.0])

    def test_object_worker_restores_polygon_using_actual_per_axis_ipc_scale(self) -> None:
        worker = _InferenceWorker(
            DetectorConfig(enabled=False), "object", {"input_shape": [640, 640]},
            start_enabled=False,
        )
        for height, width in ((1081, 1920), (640, 640)):
            with self.subTest(size=(height, width)):
                frame, scale = worker._prepare_object_frame(np.zeros((height, width, 3), np.uint8))
                h, w = frame.shape[:2]
                result = worker._restore_object_boxes([{
                    "box": [0, 0, w, h],
                    "mask_polygon": [[0, 0], [w, h], [1, 1]],
                }], scale)
                self.assertEqual(result[0]["box"], [0, 0, width, height])
                self.assertEqual(result[0]["mask_polygon"], [[0, 0], [width, height], [width / w, height / h]])

    def test_malformed_polygon_does_not_discard_restored_box(self) -> None:
        result = _InferenceWorker._restore_object_boxes(
            [{"box": [2, 3, 5, 7], "mask_polygon": [[2, 3], [5], [5, 7]]}], (2.0, 3.0),
        )
        self.assertEqual(result, [{"box": [4, 9, 10, 21]}])

    def test_object_frame_resize_runs_before_waiting_for_busy_worker(self) -> None:
        worker = _InferenceWorker(
            DetectorConfig(enabled=False),
            "object",
            {"input_shape": [640, 640]},
            start_enabled=False,
        )
        sent: list[dict] = []

        class Connection:
            request_id = 0

            def send(self, request):
                self.request_id = int(request["id"])
                sent.append(request)

            @staticmethod
            def poll(_timeout):
                return True

            def recv(self):
                return {
                    "id": self.request_id,
                    "ok": True,
                    "result": [{"box": {"x1": 100, "y1": 50, "x2": 500, "y2": 300}}],
                }

        worker._connection = Connection()
        worker._ensure_worker_locked = Mock(return_value=True)
        worker._frame_buffer = bytearray(1280 * 720 * 3)
        prepared = threading.Event()
        original_prepare = worker._prepare_object_frame

        def recording_prepare(frame):
            result = original_prepare(frame)
            prepared.set()
            return result

        worker._prepare_object_frame = recording_prepare
        lock_held = threading.Event()
        release_lock = threading.Event()

        def hold_worker_lock() -> None:
            with worker._lock:
                lock_held.set()
                release_lock.wait(timeout=2.0)

        holder = threading.Thread(target=hold_worker_lock)
        holder.start()
        self.assertTrue(lock_held.wait(timeout=1.0))
        results: list = []
        requester = threading.Thread(
            target=lambda: results.append(worker.request(
                "detect",
                frame=np.zeros((2160, 3840, 3), dtype=np.uint8),
                timeout=2.0,
            )),
        )
        requester.start()
        try:
            # The resize must finish while another request still owns the worker.
            self.assertTrue(prepared.wait(timeout=1.0))
            self.assertEqual(sent, [])
        finally:
            release_lock.set()
            holder.join(timeout=1.0)
            requester.join(timeout=2.0)

        self.assertEqual(sent[0]["shape"], [720, 1280, 3])
        self.assertEqual(
            results[0][0]["box"],
            {"x1": 300.0, "y1": 150.0, "x2": 1500.0, "y2": 900.0},
        )

    def test_object_worker_keeps_frame_when_model_shape_is_unknown(self) -> None:
        worker = _InferenceWorker(
            DetectorConfig(enabled=False),
            "object",
            {},
            start_enabled=False,
        )
        frame = np.zeros((2160, 3840, 3), dtype=np.uint8)

        ipc_frame, scale = worker._prepare_object_frame(frame)

        self.assertIs(ipc_frame, frame)
        self.assertIsNone(scale)

    def test_admission_percentiles_and_ipc_copy_bytes_are_reported(self) -> None:
        self.assertTrue(
            self.supervisor._enter_device_workload(
                InferenceWorkload.INCIDENT_INITIAL
            )
        )
        self.supervisor._leave_device_workload(InferenceWorkload.INCIDENT_INITIAL)
        device_status = self.supervisor.workload_status()["classes"][
            "incident_initial"
        ]
        self.assertIsNotNone(device_status["admission_wait_ms_p95"])
        self.assertIsNotNone(device_status["admission_wait_ms_p99"])

        worker = _InferenceWorker(
            DetectorConfig(enabled=False),
            "object",
            {},
            start_enabled=False,
        )
        frame = np.zeros((10, 12, 3), dtype=np.uint8)
        worker._frame_buffer = bytearray(frame.nbytes)
        worker._write_frame_locked(frame)
        ipc = worker.isolation_status()["ipc"]
        self.assertEqual(ipc["frame_copy_bytes_total"], frame.nbytes)
        self.assertEqual(ipc["samples"], 1)
        self.assertIsNotNone(ipc["frame_copy_ms_p95"])
        self.assertIsNotNone(ipc["frame_copy_ms_p99"])

    def test_stop_retains_and_reports_worker_that_survives_forced_termination(self) -> None:
        class StubbornProcess:
            exitcode = None

            @staticmethod
            def is_alive() -> bool:
                return True

            @staticmethod
            def join(timeout=None) -> None:
                return None

            @staticmethod
            def terminate() -> None:
                return None

            @staticmethod
            def kill() -> None:
                return None

        worker = _InferenceWorker(
            DetectorConfig(enabled=False),
            "object",
            {},
            start_enabled=False,
        )
        process = StubbornProcess()
        frame_buffer = object()
        worker._process = process
        worker._frame_buffer = frame_buffer

        with self.assertRaisesRegex(RuntimeError, "did not stop"):
            worker.stop()

        self.assertIs(worker._process, process)
        self.assertIs(worker._frame_buffer, frame_buffer)

    def test_stop_clears_state_when_connection_close_fails(self) -> None:
        worker = _InferenceWorker(
            DetectorConfig(enabled=False),
            "object",
            {},
            start_enabled=False,
        )
        connection = Mock()
        connection.close.side_effect = OSError("already closed")
        worker._connection = connection
        worker._frame_buffer = object()

        with self.assertLogs("uvicorn.error", level="ERROR"):
            worker.stop()

        self.assertIsNone(worker._connection)
        self.assertIsNone(worker._frame_buffer)


if __name__ == "__main__":
    unittest.main()
