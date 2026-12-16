"""SurvNG keeps OpenVINO's usage reporting off unless the operator allows it."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

REPO = Path(__file__).resolve().parents[1]
SETTING = "OPENVINO_TELEMETRY_OPTOUT"


def _setting_after_import(configured: str | None) -> str:
    env = {name: value for name, value in os.environ.items() if name != SETTING}
    if configured is not None:
        env[SETTING] = configured
    completed = subprocess.run(
        [sys.executable, "-c", f"import os, survng; print(os.environ[{SETTING!r}])"],
        cwd=REPO, env=env, capture_output=True, text=True, check=True, timeout=60,
    )
    return completed.stdout.strip()


def test_importing_survng_opts_out_of_openvino_telemetry() -> None:
    assert _setting_after_import(None) == "1"


def test_an_operator_setting_is_kept() -> None:
    assert _setting_after_import("0") == "0"


def test_the_installed_telemetry_package_obeys_the_setting() -> None:
    # Packages before openvino-telemetry 2026.5 ignore the variable and report anyway.
    env = {name: value for name, value in os.environ.items() if name != SETTING}
    completed = subprocess.run(
        [sys.executable, "-c",
         "import survng; from openvino_telemetry import Telemetry; print(Telemetry.opted_out_by_env())"],
        cwd=REPO, env=env, capture_output=True, text=True, check=True, timeout=60,
    )
    assert completed.stdout.strip() == "True"
