"""SurvNG package."""

import os

# OpenVINO reports each import to Google Analytics unless this is exactly "1".
# SurvNG turns that off by default; set OPENVINO_TELEMETRY_OPTOUT=0 to allow it.
# Only openvino-telemetry 2026.5 and later read it (see requirements.txt).
os.environ.setdefault("OPENVINO_TELEMETRY_OPTOUT", "1")

__version__ = "3.1.0"
