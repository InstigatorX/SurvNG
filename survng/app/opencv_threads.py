"""Bound OpenCV's worker thread pool in a SurvNG process."""

from __future__ import annotations

import os
from collections.abc import Mapping

OPERATOR_VARIABLE = "OPENCV_FOR_THREADS_NUM"


def limit_opencv_threads(threads: int, environ: Mapping[str, str] | None = None) -> int | None:
    """Limit this process's OpenCV pool; return the limit, or None if left alone.

    OpenCV otherwise starts one worker thread per core. In the main process,
    where one thread per camera already calls it on small frames, that pool
    only spins: on a 20-core host it was 19 threads and nearly half the
    process's CPU. The limit applies to this process only, so each worker
    process sets its own. An operator's ``OPENCV_FOR_THREADS_NUM`` is kept.
    """
    env = os.environ if environ is None else environ
    if str(env.get(OPERATOR_VARIABLE) or "").strip():
        return None
    import cv2

    limit = max(1, int(threads))
    cv2.setNumThreads(limit)
    return limit
