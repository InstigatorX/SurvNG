"""SurvNG package."""

import os

# OpenVINO reports each import to Google Analytics unless this is exactly "1".
# SurvNG turns that off by default; set OPENVINO_TELEMETRY_OPTOUT=0 to allow it.
# Only openvino-telemetry 2026.5 and later read it (see requirements.txt).
os.environ.setdefault("OPENVINO_TELEMETRY_OPTOUT", "1")

# OpenCV otherwise starts one worker thread per core in every process that
# calls it. SurvNG's frames are small and already processed by one thread per
# camera, so that pool only spins: on a 20-core host it was 19 threads and
# nearly half the main process's CPU. OpenCV reads this when it is first
# imported, which is after this package; spawned workers inherit it. An
# operator's own value is kept.
os.environ.setdefault("OPENCV_FOR_THREADS_NUM", "1")

__version__ = "3.0.0"
