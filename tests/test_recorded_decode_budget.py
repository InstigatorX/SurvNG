from __future__ import annotations

import threading
import time
import unittest
from unittest.mock import patch

from survng.app.config import DetectorConfig
from survng.app.motion_pipeline.object_detection import (
    RecordedMotionObjectDetectorFactory,
)
from survng.app.recorded_decoder import decoder_error_codecs
from survng.app.motion_pipeline.recorded_decode_budget import (
    RecordedDecodeBudget,
    refinement_frame_count,
)


class RecordedDecodeBudgetTest(unittest.TestCase):
    def test_workflow_wait_distinguishes_slot_timeout_from_memory_and_process(self):
        budget = RecordedDecodeBudget(max_processes=1, memory_budget_bytes=16, estimated_frame_bytes=1)
        clock = [100.0]
        snapshots = []

        def advance(*, timeout):
            snapshots.append(budget.status())
            clock[0] += timeout

        with patch("survng.app.motion_pipeline.recorded_decode_budget.time", monotonic=lambda: clock[0]), \
             patch.object(budget._condition, "wait", side_effect=advance):
            holder = budget.reserve_workflow(maximum_frames=1, incident_epoch=1)
            assert holder is not None
            blocked = budget.reserve_workflow(maximum_frames=1, incident_epoch=2, deadline=100.05)
            self.assertIsNone(blocked)
            holder.release()

        during = snapshots[0]
        self.assertEqual((during["active_workflows"], during["active_processes"]), (1, 0))
        self.assertEqual((during["waiting"], during["waiting_workflow"]), (1, 1))
        self.assertEqual((during["waiting_memory"], during["waiting_process"]), (0, 0))
        status = budget.status()
        self.assertEqual(status["workflow_timeouts"], 1)
        self.assertEqual(status["workflow_timeout_wait_ms"], 50.0)
        self.assertEqual(status["workflow_wait_count"], 1)
        self.assertEqual(status["workflow_wait_ms"], 0.0)
        self.assertEqual(status["memory_timeouts"] + status["process_timeouts"], 0)
        self.assertEqual(status["waiting"] + status["active_workflows"], 0)

    def test_workflow_wait_grant_counts_only_time_before_memory(self):
        budget = RecordedDecodeBudget(max_processes=1, estimated_frame_bytes=1)
        clock = [100.0]

        def release(*, timeout):
            clock[0] += 0.04
            holder.release()

        with patch("survng.app.motion_pipeline.recorded_decode_budget.time", monotonic=lambda: clock[0]), \
             patch.object(budget._condition, "wait", side_effect=release):
            holder = budget.reserve_workflow(maximum_frames=1, incident_epoch=1)
            assert holder is not None
            lease = budget.reserve_workflow(maximum_frames=1, incident_epoch=2, deadline=100.1)
            assert lease is not None
            lease.release()
        status = budget.status()
        self.assertEqual(status["workflow_wait_count"], 2)
        self.assertEqual(status["workflow_wait_ms"], 40.0)
        self.assertEqual(status["memory_wait_ms"], 0.0)
        self.assertEqual(status["decode_workflow_wait_ms_p95"], 40.0)
        self.assertEqual(status["decode_workflow_wait_ms_p99"], 40.0)

    def test_expired_budget_does_not_grant_available_capacity(self):
        budget = RecordedDecodeBudget()
        self.assertIsNone(budget.acquire_process(incident_epoch=1, deadline=0))
        self.assertIsNone(budget.reserve_workflow(maximum_frames=1, incident_epoch=1, deadline=0))
        status = budget.status()
        self.assertEqual(status["workflow_timeouts"], 1)
        self.assertEqual(status["process_timeouts"], 1)
        self.assertEqual(status["admitted_processes"] + status["admitted_workflows"], 0)
        self.assertEqual(status["active_processes"] + status["active_workflows"], 0)

    def test_late_release_cannot_grant_expired_memory_or_process(self):
        for kind in ("memory", "process"):
            with self.subTest(kind=kind):
                budget = RecordedDecodeBudget(max_processes=2, memory_budget_bytes=1, estimated_frame_bytes=1)
                clock = [100.0]
                seen = []

                def release(*, timeout):
                    seen.append(budget.status())
                    clock[0] += timeout
                    holder.release()

                with patch("survng.app.motion_pipeline.recorded_decode_budget.time", monotonic=lambda: clock[0]), \
                     patch.object(budget._condition, "wait", side_effect=release):
                    if kind == "memory":
                        holder = budget.reserve_workflow(maximum_frames=1, incident_epoch=1)
                        lease = budget.reserve_workflow(maximum_frames=1, incident_epoch=2, deadline=100.05)
                    else:
                        holder = budget.acquire_process(incident_epoch=1)
                        other = budget.acquire_process(incident_epoch=2)
                        lease = budget.acquire_process(incident_epoch=3, deadline=100.05)
                        other.release()
                self.assertIsNone(lease)
                self.assertEqual(seen[0]["waiting_" + kind], 1)
                status = budget.status()
                self.assertEqual(status[kind + "_timeouts"], 1)
                self.assertEqual(status["workflow_timeouts"], 0)
                self.assertEqual(status["waiting"] + status["reserved_bytes"], 0)
                self.assertEqual(status["active_workflows"] + status["active_processes"], 0)
                if kind == "memory":
                    self.assertEqual((status["workflow_wait_count"], status["admitted_workflows"]), (2, 1))

    def test_memory_cancellation_error_releases_workflow_and_propagates(self):
        budget = RecordedDecodeBudget(max_processes=1)
        error = RuntimeError("cancellation check failed")

        def cancel():
            if budget.status()["active_workflows"]:
                raise error
            return False

        with self.assertRaises(RuntimeError) as raised:
            budget.reserve_workflow(maximum_frames=1, incident_epoch=1, cancelled=cancel)
        self.assertIs(raised.exception, error)
        status = budget.status()
        self.assertEqual(status["active_workflows"], 0)
        self.assertEqual(status["waiting"] + status["reserved_bytes"], 0)
        self.assertEqual(status["admitted_workflows"] + status["cancellations"], 0)
        self.assertEqual(status["memory_timeouts"] + status["workflow_timeouts"], 0)
        recovered = budget.reserve_workflow(
            maximum_frames=1, incident_epoch=2, deadline=time.monotonic() + 0.5,
        )
        assert recovered is not None
        recovered.release()

    def test_process_capacity_blocks_until_release(self) -> None:
        budget = RecordedDecodeBudget(max_processes=2, memory_budget_bytes=64 << 20)
        first = budget.acquire_process(incident_epoch=1.0)
        second = budget.acquire_process(incident_epoch=2.0)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        blocked = budget.acquire_process(incident_epoch=3.0, deadline=time.monotonic() + 0.05)
        self.assertIsNone(blocked)
        assert first is not None
        first.release()
        third = budget.acquire_process(incident_epoch=3.0, deadline=time.monotonic() + 0.5)
        self.assertIsNotNone(third)
        assert second is not None and third is not None
        second.release()
        third.release()
        self.assertEqual(budget.status()["active_processes"], 0)

    def test_memory_reservation_bounds_concurrent_workflows(self) -> None:
        budget = RecordedDecodeBudget(
            max_processes=4,
            memory_budget_bytes=16 << 20,
            estimated_frame_bytes=8 << 20,
        )
        first = budget.reserve_workflow(maximum_frames=2, incident_epoch=1.0)
        self.assertIsNotNone(first)
        second = budget.reserve_workflow(
            maximum_frames=2,
            incident_epoch=2.0,
            deadline=time.monotonic() + 0.05,
        )
        self.assertIsNone(second)
        assert first is not None
        first.release()
        recovered = budget.reserve_workflow(maximum_frames=2, incident_epoch=2.0)
        self.assertIsNotNone(recovered)
        assert recovered is not None
        recovered.release()

    def test_camera_allocation_is_reported_until_workflow_releases(self) -> None:
        budget = RecordedDecodeBudget(max_processes=1, memory_budget_bytes=16 << 20)
        lease = budget.reserve_workflow(
            maximum_frames=1,
            frame_bytes=8 << 20,
            camera_id="gate",
            incident_epoch=1.0,
        )
        self.assertIsNotNone(lease)
        self.assertEqual(budget.status()["camera_allocations"], {
            "gate": {
                "reserved_bytes": 8 << 20,
                "active_workflows": 1,
                "frame_bytes": 8 << 20,
                "frames": 1,
            },
        })
        assert lease is not None
        lease.release()
        self.assertEqual(budget.status()["camera_allocations"], {})

    def test_expanded_burst_scales_memory_capacity_per_decode_process(self) -> None:
        """Each decoder admits one 16-frame full refinement workflow."""
        budget = RecordedDecodeBudget.from_detector_config(DetectorConfig())
        first = budget.reserve_workflow(maximum_frames=16, incident_epoch=1.0)
        second = budget.reserve_workflow(maximum_frames=16, incident_epoch=2.0)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertEqual(budget.status()["reserved_bytes"], 2 * 16 * 36 << 20)

        admitted = threading.Event()
        released = threading.Event()

        def wait_for_capacity() -> None:
            lease = budget.reserve_workflow(
                maximum_frames=16,
                incident_epoch=3.0,
                deadline=time.monotonic() + 1.0,
            )
            if lease is not None:
                admitted.set()
                lease.release()
            released.set()

        waiter = threading.Thread(target=wait_for_capacity)
        waiter.start()
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline and budget.status()["waiting"] < 1:
            time.sleep(0.01)
        self.assertEqual(budget.status()["waiting"], 1)
        assert first is not None and second is not None
        first.release()
        self.assertTrue(admitted.wait(0.5))
        second.release()
        self.assertTrue(released.wait(0.5))
        waiter.join(timeout=0.5)
        self.assertEqual(budget.status()["reserved_bytes"], 0)

    def test_third_decode_process_adds_a_third_full_workflow_reservation(self) -> None:
        budget = RecordedDecodeBudget.from_detector_config(
            DetectorConfig(recorded_decode_max_processes=3)
        )
        leases = [
            budget.reserve_workflow(maximum_frames=16, incident_epoch=float(index))
            for index in range(3)
        ]
        self.assertTrue(all(lease is not None for lease in leases))
        self.assertEqual(budget.status()["memory_budget_bytes"], 3 * 22 * 36 << 20)
        self.assertEqual(budget.status()["reserved_bytes"], 3 * 16 * 36 << 20)
        for lease in leases:
            assert lease is not None
            lease.release()

    def test_configured_stages_derive_fallback_per_process_budget(self) -> None:
        budget = RecordedDecodeBudget.from_detector_config(
            DetectorConfig(
                recorded_decode_max_processes=3,
                event_refinement_stages=[[0.0, 0.5], [2.0]],
            )
        )
        status = budget.status()
        self.assertEqual(status["memory_per_process_bytes"], 22 * 36 << 20)
        self.assertEqual(status["memory_budget_bytes"], 3 * 22 * 36 << 20)

    def test_refinement_frame_count_keeps_pre_event_samples_distinct(self) -> None:
        self.assertEqual(refinement_frame_count([[-1.0, -0.5, 0.0]]), 3)
        self.assertEqual(refinement_frame_count(DetectorConfig().event_refinement_stages), 16)

    def test_observed_recording_geometry_replaces_fallback_capacity(self) -> None:
        budget = RecordedDecodeBudget.from_detector_config(
            DetectorConfig(recorded_decode_max_processes=3)
        )
        frame_bytes = 1920 * 1080 * 3
        budget.observe_frame_bytes(frame_bytes)
        status = budget.status()
        self.assertEqual(status["observed_frame_bytes"], frame_bytes)
        self.assertEqual(status["memory_per_process_bytes"], 22 * frame_bytes)
        self.assertEqual(status["memory_budget_bytes"], 3 * 22 * frame_bytes)

        budget.observe_frame_bytes(4512 * 2512 * 3)
        self.assertEqual(
            budget.status()["memory_per_process_bytes"], 22 * 4512 * 2512 * 3
        )

    def test_unknown_geometry_keeps_conservative_fallback_after_low_observation(self) -> None:
        budget = RecordedDecodeBudget.from_detector_config(
            DetectorConfig(recorded_decode_max_processes=1)
        )
        budget.observe_frame_bytes(1920 * 1080 * 3)
        lease = budget.reserve_workflow(maximum_frames=16, incident_epoch=1.0)
        self.assertIsNotNone(lease)
        self.assertEqual(budget.status()["reserved_bytes"], 16 * 36 << 20)
        assert lease is not None
        lease.release()

    def test_mixed_geometries_remain_bounded_by_decode_process_count(self) -> None:
        budget = RecordedDecodeBudget.from_detector_config(
            DetectorConfig(recorded_decode_max_processes=3)
        )
        budget.observe_frame_bytes(4512 * 2512 * 3)
        low_frame_bytes = 1920 * 1080 * 3
        leases = [
            budget.reserve_workflow(
                maximum_frames=16,
                frame_bytes=low_frame_bytes,
                incident_epoch=float(index),
            )
            for index in range(3)
        ]
        self.assertTrue(all(lease is not None for lease in leases))
        blocked = budget.reserve_workflow(
            maximum_frames=16,
            frame_bytes=low_frame_bytes,
            incident_epoch=4.0,
            deadline=time.monotonic() + 0.05,
        )
        self.assertIsNone(blocked)
        self.assertEqual(budget.status()["active_workflows"], 3)
        for lease in leases:
            assert lease is not None
            lease.release()

    def test_downscale_preserves_full_charge_for_queued_larger_workflow(self) -> None:
        budget = RecordedDecodeBudget(
            max_processes=3,
            memory_budget_bytes=384 << 20,
            estimated_frame_bytes=8 << 20,
        )
        active = [
            budget.reserve_workflow(maximum_frames=16, incident_epoch=float(index))
            for index in range(3)
        ]
        self.assertTrue(all(lease is not None for lease in active))
        admitted = threading.Event()
        release = threading.Event()
        observed: list[int] = []

        def wait_for_downscaled_capacity() -> None:
            lease = budget.reserve_workflow(
                maximum_frames=32,
                incident_epoch=4.0,
                deadline=time.monotonic() + 1.0,
            )
            if lease is not None:
                observed.append(budget.status()["reserved_bytes"])
                admitted.set()
                release.wait(0.5)
                lease.release()

        waiter = threading.Thread(target=wait_for_downscaled_capacity)
        waiter.start()
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline and budget.status()["waiting"] < 1:
            time.sleep(0.01)
        budget.reconfigure(
            max_processes=1,
            memory_budget_bytes=128 << 20,
            estimated_frame_bytes=8 << 20,
        )
        for lease in active:
            assert lease is not None
            lease.release()
        self.assertTrue(admitted.wait(0.5))
        self.assertEqual(observed, [256 << 20])
        release.set()
        waiter.join(timeout=0.5)
        self.assertEqual(budget.status()["reserved_bytes"], 0)

    def test_queued_unknown_geometry_keeps_fallback_on_hot_reconfigure(self) -> None:
        budget = RecordedDecodeBudget.from_detector_config(
            DetectorConfig(recorded_decode_max_processes=1)
        )
        holder = budget.reserve_workflow(maximum_frames=16, incident_epoch=1.0)
        self.assertIsNotNone(holder)
        admitted = threading.Event()
        release = threading.Event()
        observed: list[int] = []

        def wait_for_capacity() -> None:
            lease = budget.reserve_workflow(
                maximum_frames=16,
                incident_epoch=2.0,
                deadline=time.monotonic() + 1.0,
            )
            if lease is not None:
                observed.append(budget.status()["reserved_bytes"])
                admitted.set()
                release.wait(0.5)
                lease.release()

        waiter = threading.Thread(target=wait_for_capacity)
        waiter.start()
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline and budget.status()["waiting"] < 1:
            time.sleep(0.01)
        budget.reconfigure(
            max_processes=1,
            memory_budget_bytes=256 << 20,
            estimated_frame_bytes=16 << 20,
        )
        assert holder is not None
        holder.release()
        self.assertTrue(admitted.wait(0.5))
        self.assertEqual(observed, [576 << 20])
        release.set()
        waiter.join(timeout=0.5)
        self.assertFalse(waiter.is_alive())
        self.assertEqual(budget.status()["reserved_bytes"], 0)

    def test_queued_full_workflow_wakes_on_decode_process_upscale(self) -> None:
        budget = RecordedDecodeBudget.from_detector_config(
            DetectorConfig(recorded_decode_max_processes=1)
        )
        holder = budget.reserve_workflow(maximum_frames=16, incident_epoch=1.0)
        self.assertIsNotNone(holder)
        admitted = threading.Event()
        release = threading.Event()

        def wait_for_capacity() -> None:
            lease = budget.reserve_workflow(
                maximum_frames=16,
                incident_epoch=2.0,
                deadline=time.monotonic() + 1.0,
            )
            if lease is not None:
                admitted.set()
                release.wait(0.5)
                lease.release()

        waiter = threading.Thread(target=wait_for_capacity)
        waiter.start()
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline and budget.status()["waiting"] < 1:
            time.sleep(0.01)
        self.assertEqual(budget.status()["waiting"], 1)
        budget.reconfigure_from_detector_config(
            DetectorConfig(recorded_decode_max_processes=2)
        )
        self.assertTrue(admitted.wait(0.5))
        release.set()
        waiter.join(timeout=0.5)
        self.assertFalse(waiter.is_alive())
        assert holder is not None
        holder.release()
        self.assertEqual(budget.status()["reserved_bytes"], 0)

    def test_factory_hot_reconfigure_derives_all_capacity_inputs(self) -> None:
        factory = RecordedMotionObjectDetectorFactory(None, None)
        factory.reconfigure_decode_budget(
            DetectorConfig(recorded_decode_max_processes=3)
        )
        status = factory.decode_budget.status()
        self.assertEqual(status["memory_per_process_bytes"], 22 * 36 << 20)
        self.assertEqual(status["memory_budget_bytes"], 3 * 22 * 36 << 20)

        factory.reconfigure_decode_budget(
            DetectorConfig(
                recorded_decode_max_processes=2,
                event_refinement_stages=[[0.0, 0.5], [2.0]],
            )
        )
        status = factory.decode_budget.status()
        self.assertEqual(status["memory_per_process_bytes"], 22 * 36 << 20)
        self.assertEqual(status["memory_budget_bytes"], 2 * 22 * 36 << 20)

    def test_concurrent_reservations_drain_during_repeated_hot_scaling(self) -> None:
        budget = RecordedDecodeBudget.from_detector_config(
            DetectorConfig(recorded_decode_max_processes=3)
        )
        start = threading.Barrier(4)
        failures: list[str] = []

        def reserve_repeatedly(worker: int) -> None:
            start.wait(1.0)
            for iteration in range(12):
                lease = budget.reserve_workflow(
                    maximum_frames=16,
                    incident_epoch=float(worker * 100 + iteration),
                    deadline=time.monotonic() + 2.0,
                )
                if lease is None:
                    failures.append(f"worker {worker} timed out")
                    return
                time.sleep(0.002)
                lease.release()

        workers = [
            threading.Thread(target=reserve_repeatedly, args=(index,))
            for index in range(3)
        ]
        for worker in workers:
            worker.start()
        start.wait(1.0)
        plans = (
            DetectorConfig(recorded_decode_max_processes=1),
            DetectorConfig(
                recorded_decode_max_processes=3,
                event_refinement_stages=[[0.0, 0.5], [2.0]],
            ),
            DetectorConfig(recorded_decode_max_processes=3),
        )
        for iteration in range(24):
            budget.reconfigure_from_detector_config(plans[iteration % len(plans)])
            width, height = ((1920, 1080), (4512, 2512))[iteration % 2]
            budget.observe_frame_bytes(width * height * 3)
            time.sleep(0.001)
        for worker in workers:
            worker.join(timeout=3.0)
            self.assertFalse(worker.is_alive())
        self.assertEqual(failures, [])
        status = budget.status()
        self.assertEqual(status["reserved_bytes"], 0)
        self.assertEqual(status["active_processes"], 0)

    def test_oversized_workflow_keeps_its_full_charge_alone(self) -> None:
        budget = RecordedDecodeBudget(
            max_processes=2,
            memory_budget_bytes=16 << 20,
            estimated_frame_bytes=8 << 20,
        )
        lease = budget.reserve_workflow(maximum_frames=8, incident_epoch=1.0)
        self.assertIsNotNone(lease)
        status = budget.status()
        self.assertEqual(status["reserved_bytes"], 64 << 20)
        assert lease is not None
        lease.release()

    def test_older_incident_wins_process_wait_queue(self) -> None:
        budget = RecordedDecodeBudget(max_processes=1, memory_budget_bytes=64 << 20)
        holder = budget.acquire_process(incident_epoch=1.0)
        self.assertIsNotNone(holder)
        order: list[float] = []
        started = threading.Barrier(3)

        def wait_for(epoch: float) -> None:
            started.wait(1.0)
            lease = budget.acquire_process(
                incident_epoch=epoch,
                deadline=time.monotonic() + 1.0,
            )
            if lease is not None:
                order.append(epoch)
                time.sleep(0.02)
                lease.release()

        newer = threading.Thread(target=wait_for, args=(30.0,))
        older = threading.Thread(target=wait_for, args=(10.0,))
        newer.start()
        older.start()
        started.wait(1.0)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and budget.status()["waiting"] < 2:
            time.sleep(0.01)
        self.assertGreaterEqual(budget.status()["waiting"], 2)
        assert holder is not None
        holder.release()
        newer.join(timeout=1.0)
        older.join(timeout=1.0)
        self.assertEqual(order, [10.0, 30.0])

    def test_memory_waiter_does_not_block_free_process_slot(self) -> None:
        budget = RecordedDecodeBudget(
            max_processes=1,
            memory_budget_bytes=8 << 20,
            estimated_frame_bytes=8 << 20,
        )
        memory_holder = budget.reserve_workflow(maximum_frames=1, incident_epoch=1.0)
        self.assertIsNotNone(memory_holder)
        memory_waiting = threading.Event()

        def wait_for_memory() -> None:
            memory_waiting.set()
            lease = budget.reserve_workflow(
                maximum_frames=1,
                incident_epoch=2.0,
                deadline=time.monotonic() + 1.0,
            )
            if lease is not None:
                lease.release()

        waiter = threading.Thread(target=wait_for_memory)
        waiter.start()
        self.assertTrue(memory_waiting.wait(1.0))
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and budget.status()["waiting"] < 1:
            time.sleep(0.01)

        process = budget.acquire_process(
            incident_epoch=3.0,
            deadline=time.monotonic() + 0.2,
        )

        self.assertIsNotNone(process)
        assert process is not None and memory_holder is not None
        process.release()
        memory_holder.release()
        waiter.join(1.0)

    def test_cancellation_exits_without_admission(self) -> None:
        budget = RecordedDecodeBudget(max_processes=1, memory_budget_bytes=64 << 20)
        holder = budget.acquire_process(incident_epoch=1.0)
        self.assertIsNotNone(holder)
        cancelled = False

        def is_cancelled() -> bool:
            return cancelled

        waiter = threading.Thread(
            target=lambda: budget.acquire_process(
                incident_epoch=2.0,
                deadline=time.monotonic() + 1.0,
                cancelled=is_cancelled,
            )
        )
        waiter.start()
        time.sleep(0.05)
        cancelled = True
        waiter.join(timeout=1.0)
        assert holder is not None
        holder.release()
        self.assertGreaterEqual(budget.status()["cancellations"], 1)

    def test_reconfigure_blocks_new_admissions_above_reduced_limit(self) -> None:
        budget = RecordedDecodeBudget(max_processes=2, memory_budget_bytes=64 << 20)
        first = budget.acquire_process(incident_epoch=1.0)
        second = budget.acquire_process(incident_epoch=2.0)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        budget.reconfigure(
            max_processes=1,
            memory_budget_bytes=64 << 20,
            estimated_frame_bytes=8 << 20,
        )
        blocked = budget.acquire_process(
            incident_epoch=3.0,
            deadline=time.monotonic() + 0.05,
        )
        self.assertIsNone(blocked)
        assert first is not None and second is not None
        first.release()
        second.release()

    def test_from_detector_config_defaults(self) -> None:
        budget = RecordedDecodeBudget.from_detector_config(DetectorConfig())
        status = budget.status()
        self.assertEqual(status["max_processes"], 2)
        self.assertEqual(status["memory_budget_bytes"], 2 * 22 * 36 << 20)
        self.assertEqual(status["estimated_frame_bytes"], 36 << 20)

    def test_wait_percentiles_and_ffmpeg_outcomes_are_reported(self) -> None:
        budget = RecordedDecodeBudget(max_processes=1, memory_budget_bytes=16 << 20)
        process = budget.acquire_process(incident_epoch=1.0)
        workflow = budget.reserve_workflow(maximum_frames=1, incident_epoch=1.0)
        self.assertIsNotNone(process)
        self.assertIsNotNone(workflow)
        assert process is not None and workflow is not None
        process.release()
        workflow.release()

        budget.record_ffmpeg("hardware", success=False)
        budget.record_ffmpeg("cpu", success=True)
        status = budget.status()

        self.assertIsNotNone(status["decode_process_wait_ms_p95"])
        self.assertIsNotNone(status["decode_process_wait_ms_p99"])
        self.assertIsNotNone(status["decode_memory_wait_ms_p95"])
        self.assertIsNotNone(status["decode_memory_wait_ms_p99"])
        self.assertEqual(status["ffmpeg_attempts"], {"hardware": 1, "cpu": 1})
        self.assertEqual(status["ffmpeg_successes"], {"hardware": 0, "cpu": 1})

    def test_decoder_errors_are_attributed_to_the_camera(self) -> None:
        budget = RecordedDecodeBudget()

        budget.record_decoder_errors(
            camera_id="back-left",
            source="main",
            recording_name="20260831-123000-0400.mp4",
            backend="hardware",
            codec_lines={"hevc": 4, "h264": 1},
        )
        budget.record_decoder_errors(
            camera_id="back-left",
            source="live",
            recording_name="20260831-123010-0400.mp4",
            backend="cpu",
            codec_lines={"hevc": 2},
        )

        self.assertEqual(budget.status()["camera_decoder_errors"], {
            "back-left": {
                "hevc_error_lines": 6,
                "h264_error_lines": 1,
                "error_batches": 2,
                "last_source": "live",
                "last_recording": "20260831-123010-0400.mp4",
                "last_backend": "cpu",
            }
        })

    def test_decoder_error_pattern_includes_qsv_codec_contexts(self) -> None:
        stderr = (
            b"[h264_qsv @ 0x1] hardware decode failed\n"
            b"[hevc @ 0x2] invalid NAL unit\n"
        )

        self.assertEqual(decoder_error_codecs(stderr), {"h264": 1, "hevc": 1})


if __name__ == "__main__":
    unittest.main()
