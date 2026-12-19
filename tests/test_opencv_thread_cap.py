"""OpenCV must not start a per-core thread pool in SurvNG processes."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _run(code: str, **overrides: str) -> str:
    env = {key: value for key, value in os.environ.items() if key != "OPENCV_FOR_THREADS_NUM"}
    env.update(overrides)
    env["PYTHONPATH"] = str(ROOT)
    result = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    return result.stdout.strip().splitlines()[-1]


LIMIT = (
    "import cv2; from survng.app.opencv_threads import limit_opencv_threads; "
    "print(limit_opencv_threads({threads}), cv2.getNumThreads())"
)


def test_limit_applies_to_the_calling_process() -> None:
    assert _run(LIMIT.format(threads=1)) == "1 1"


def test_worker_budget_is_applied_as_given() -> None:
    if (os.cpu_count() or 1) < 2:
        pytest.skip("needs two CPUs to show a value other than one")
    assert _run(LIMIT.format(threads=2)) == "2 2"


def test_operator_setting_is_kept() -> None:
    if (os.cpu_count() or 1) < 3:
        pytest.skip("needs three CPUs to tell the operator value from the limit")
    assert _run(LIMIT.format(threads=1), OPENCV_FOR_THREADS_NUM="3") == "None 3"


def test_limit_is_not_passed_to_child_processes() -> None:
    """A worker must get its own budget, not inherit the main process's one."""
    code = (
        "import os; from survng.app.opencv_threads import limit_opencv_threads; "
        "limit_opencv_threads(1); print('OPENCV_FOR_THREADS_NUM' in os.environ)"
    )
    assert _run(code) == "False"


def test_main_process_uses_one_opencv_thread() -> None:
    assert _run("import survng.app.main, cv2; print(cv2.getNumThreads())") == "1"


def test_inference_worker_limits_opencv_to_its_thread_budget() -> None:
    source = (ROOT / "survng/app/inference_runtime/process.py").read_text()
    start = source.index("def _inference_worker_main(")
    body = source[start:]
    assert body.index("apply_inference_thread_limits(") < body.index("limit_opencv_threads(")
    assert 'limit_opencv_threads(int(thread_limits["threads"]))' in body
