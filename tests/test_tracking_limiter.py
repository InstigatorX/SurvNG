from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import threading
import unittest
from unittest.mock import Mock

from survng.app.object_tracking import AdaptiveTrackingLimiter


class AdaptiveTrackingLimiterTest(unittest.TestCase):
    def test_guard_only_runs_for_an_available_burst_slot(self) -> None:
        guard = Mock(return_value=False)
        limiter = AdaptiveTrackingLimiter(2, 3, burst_guard=guard)
        self.assertTrue(limiter.acquire(blocking=False))
        self.assertTrue(limiter.acquire(blocking=False))
        guard.assert_not_called()
        self.assertFalse(limiter.acquire(blocking=False))
        guard.return_value = True
        self.assertTrue(limiter.acquire(blocking=False))
        self.assertFalse(limiter.acquire(blocking=False))
        self.assertEqual(guard.call_count, 2)
        self.assertEqual(limiter.status()["burst_denials"], 1)
        self.assertEqual(limiter.status()["burst_admissions"], 1)

    def test_timeout_counts_a_failed_burst_check_once(self) -> None:
        guard = Mock(return_value=False)
        limiter = AdaptiveTrackingLimiter(1, 2, burst_guard=guard)
        self.assertTrue(limiter.acquire())
        self.assertFalse(limiter.acquire(timeout=0.01))
        guard.assert_called_once_with()
        self.assertEqual(limiter.status()["burst_denials"], 1)

    def test_release_during_guard_restores_baseline_capacity(self) -> None:
        entered = threading.Event()
        done = threading.Event()

        def guard():
            entered.set()
            done.wait(timeout=3)
            return False

        limiter = AdaptiveTrackingLimiter(1, 2, burst_guard=guard)
        self.assertTrue(limiter.acquire(blocking=False))
        with ThreadPoolExecutor(max_workers=2) as pool:
            request = pool.submit(limiter.acquire, blocking=False)
            try:
                self.assertTrue(entered.wait(1))
                pool.submit(limiter.release).result(timeout=1)
            finally:
                done.set()
            self.assertTrue(request.result(timeout=1))
        self.assertEqual(limiter.status()["burst_denials"], 0)
        self.assertEqual(limiter.status()["burst_admissions"], 0)
        limiter.release()

    def test_competing_burst_guards_cannot_overfill_limiter(self) -> None:
        barrier = threading.Barrier(2)

        def guard():
            barrier.wait(timeout=2)
            return True

        limiter = AdaptiveTrackingLimiter(1, 2, burst_guard=guard)
        self.assertTrue(limiter.acquire(blocking=False))
        with ThreadPoolExecutor(max_workers=2) as pool:
            requests = [pool.submit(limiter.acquire, blocking=False) for _ in range(2)]
            self.assertEqual(sum(request.result(timeout=3) for request in requests), 1)
        self.assertEqual(limiter.status()["active"], 2)
        self.assertEqual(limiter.status()["burst_admissions"], 1)

    def test_burst_slot_requires_healthy_guard(self) -> None:
        healthy = False
        limiter = AdaptiveTrackingLimiter(2, 3, burst_guard=lambda: healthy)
        self.assertTrue(limiter.acquire(blocking=False))
        self.assertTrue(limiter.acquire(blocking=False))
        self.assertFalse(limiter.acquire(blocking=False))
        healthy = True
        self.assertTrue(limiter.acquire(blocking=False))
        self.assertEqual(limiter.status()["burst_admissions"], 1)
        limiter.release()
        limiter.release()
        limiter.release()


if __name__ == "__main__":
    unittest.main()
