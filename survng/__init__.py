"""SurvNG package."""

import os

# OpenVINO 2026.5 reports each import to Google Analytics unless this is set.
# SurvNG leaves that off by default; set OPENVINO_TELEMETRY_OPTOUT=0 to allow it.
os.environ.setdefault("OPENVINO_TELEMETRY_OPTOUT", "1")

__version__ = "3.0.0"
