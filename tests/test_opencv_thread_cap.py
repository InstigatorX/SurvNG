"""OpenCV must not start a per-core thread pool in SurvNG processes."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROBE = "import survng, cv2; print(cv2.getNumThreads())"


def _opencv_threads(**overrides: str) -> int:
    env = {key: value for key, value in os.environ.items() if key != "OPENCV_FOR_THREADS_NUM"}
    env.update(overrides)
    env["PYTHONPATH"] = str(ROOT)
    result = subprocess.run(
        [sys.executable, "-c", PROBE], env=env, capture_output=True, text=True, timeout=60, check=True,
    )
    return int(result.stdout.strip().splitlines()[-1])


def test_importing_survng_limits_opencv_to_one_thread() -> None:
    assert _opencv_threads() == 1


def test_operator_thread_setting_is_kept() -> None:
    if (os.cpu_count() or 1) < 2:
        pytest.skip("needs two CPUs to show a value other than one")
    assert _opencv_threads(OPENCV_FOR_THREADS_NUM="2") == 2


def test_child_processes_inherit_the_limit() -> None:
    """Workers are separate processes: the limit must be in the environment."""
    env = {key: value for key, value in os.environ.items() if key != "OPENCV_FOR_THREADS_NUM"}
    env["PYTHONPATH"] = str(ROOT)
    probe = (
        "import survng, subprocess, sys; "
        "print(subprocess.run([sys.executable, '-c', 'import cv2; print(cv2.getNumThreads())'], "
        "capture_output=True, text=True, check=True).stdout)"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe], env=env, capture_output=True, text=True, timeout=60, check=True,
    )
    assert int(result.stdout.strip().splitlines()[-1]) == 1


@pytest.mark.parametrize("path", [
    "deploy/survng.service", "compose.yaml", "scripts/install-ubuntu-lxc.sh", "README.install.systemd.md",
])
def test_deployment_files_set_the_limit(path: str) -> None:
    assert "OPENCV_FOR_THREADS_NUM" in (ROOT / path).read_text()
