from __future__ import annotations

import math
import multiprocessing
import os
from pathlib import Path
import resource
import threading
from typing import Any

import numpy as np

from ..config import DetectorConfig
from ..detector_labels import load_detector_labels as load_detector_labels
from .types import LOGGER, RESOURCE_TRACKER_STOP_TIMEOUT_SECONDS


def stop_multiprocessing_resource_tracker(
    timeout: float = RESOURCE_TRACKER_STOP_TIMEOUT_SECONDS,
) -> bool:
    """Reap Python's tracker after all SurvNG multiprocessing users stop."""
    try:
        from multiprocessing import resource_tracker

        tracker = resource_tracker._resource_tracker
        pid = getattr(tracker, "_pid", None)
        if pid is None:
            return True
        failure: list[BaseException] = []

        def stop_tracker() -> None:
            try:
                tracker._stop()
            except BaseException as exc:
                failure.append(exc)

        thread = threading.Thread(
            target=stop_tracker,
            name="stop-multiprocessing-resource-tracker",
            daemon=True,
        )
        thread.start()
        thread.join(timeout=max(0.0, float(timeout)))
        if thread.is_alive():
            LOGGER.warning(
                "multiprocessing resource tracker pid=%s did not stop within %.1fs; systemd will clean it up",
                pid,
                timeout,
            )
            return False
        if failure:
            LOGGER.warning(
                "multiprocessing resource tracker pid=%s cleanup failed: %s",
                pid,
                failure[0],
            )
            return False
        LOGGER.info("multiprocessing resource tracker stopped pid=%s", pid)
        return True
    except (AttributeError, ImportError, RuntimeError) as exc:
        LOGGER.warning("multiprocessing resource tracker cleanup unavailable: %s", exc)
        return False

def _disable_worker_core_dumps() -> None:
    try:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (OSError, ValueError):
        pass

def _set_worker_process_name(role: str) -> str:
    name = f"survng-{role}"[:15]
    multiprocessing.current_process().name = name
    try:
        Path("/proc/self/comm").write_text(name, encoding="utf-8")
    except OSError:
        pass
    return name

def _openvino_devices() -> dict[str, Any]:
    try:
        try:
            from openvino import Core
        except ImportError:
            from openvino.runtime import Core

        return {"devices": list(Core().available_devices), "error": ""}
    except Exception as exc:
        LOGGER.warning("OpenVINO device probe failed (%s)", type(exc).__name__)
        return {"devices": [], "error": "OpenVINO device probe failed."}

def _inspect_openvino_model(path_text: str) -> dict[str, Any]:
    try:
        try:
            from openvino import Core
        except ImportError:
            from openvino.runtime import Core

        model = Core().read_model(model=path_text)
        return {
            "input_shape": [int(value) for value in model.input(0).shape],
            "output_shapes": [[int(value) for value in output.shape] for output in model.outputs],
            "error": "",
        }
    except Exception as exc:
        LOGGER.warning("OpenVINO model inspection failed (%s)", type(exc).__name__)
        return {
            "input_shape": [],
            "output_shapes": [],
            "error": "OpenVINO model inspection failed.",
        }

def _face_worker_status(capture_engine: Any) -> dict[str, Any]:
    """The face worker's status: its capture engine's, under ``capture``."""
    if capture_engine is None:
        return {"ready": False, "error": "Face capture is disabled."}
    capture = capture_engine.status()
    return {"ready": bool(capture.get("ready")), "error": capture.get("error") or "", "capture": capture}


def _inference_worker_main(
    connection,
    frame_buffer,
    config_payload: dict[str, Any],
    role: str,
) -> None:
    _set_worker_process_name(role)
    _disable_worker_core_dumps()
    try:
        config = DetectorConfig.model_validate(config_payload)
        from .worker_topology import apply_inference_thread_limits

        # Pin BLAS/OMP/OpenVINO pools before importing engines that create Core().
        thread_limits = apply_inference_thread_limits(
            role=role,
            object_worker_count=config.effective_object_worker_count(),
        )
        from ..opencv_threads import limit_opencv_threads

        # Large-frame resizing and the OpenCV detector fallback use this pool.
        limit_opencv_threads(int(thread_limits["threads"]))
        capture_engine = None
        if role == "object":
            from ..detector import OpenVinoDetector

            engine = OpenVinoDetector(config)
        elif role == "face":
            # The face worker hosts face capture only.
            if config.face_capture_enabled:
                from ..face_capture.engine import FaceCaptureEngine

                capture_engine = FaceCaptureEngine(config)
            engine = None
        elif role == "reid":
            from ..person_reidentification import OpenVinoAppearanceReidentifier

            engine = OpenVinoAppearanceReidentifier(config)
        elif role == "depth":
            from ..depth_estimation import OpenVinoDepthEstimator

            engine = OpenVinoDepthEstimator(config)
        else:
            raise ValueError(f"unknown inference worker role: {role}")
        engine_status = _face_worker_status(capture_engine) if role == "face" else engine.status()
        connection.send({
            "type": "ready",
            "pid": os.getpid(),
            "role": role,
            "status": engine_status,
        })
    except BaseException as exc:
        LOGGER.error(
            "%s inference worker failed during startup (%s)",
            role.capitalize(),
            type(exc).__name__,
        )
        try:
            connection.send({
                "type": "fatal",
                "error": f"{role} inference worker failed during startup.",
            })
        finally:
            connection.close()
        return

    try:
        while True:
            try:
                request = connection.recv()
            except EOFError:
                return
            request_id = request.get("id")
            operation = request.get("op")
            if operation == "shutdown":
                connection.send({"id": request_id, "ok": True, "result": {"stopped": True}})
                return
            try:
                if operation in {
                    "detect",
                    "capture_faces",
                    "embed_person",
                    "embed_reid",
                    "estimate_depth",
                }:
                    shape = tuple(int(value) for value in request.get("shape") or ())
                    dtype_name = str(request.get("dtype") or "")
                    byte_count = int(request.get("byte_count") or 0)
                    if (
                        dtype_name != "uint8"
                        or len(shape) != 3
                        or shape[2] != 3
                        or any(value <= 0 for value in shape)
                        or byte_count != math.prod(shape)
                        or byte_count > len(frame_buffer)
                    ):
                        raise ValueError("invalid shared inference frame")
                    view = np.frombuffer(frame_buffer, dtype=np.uint8, count=byte_count)
                    frame = view.reshape(shape)
                    if operation == "detect" and role == "object":
                        result = engine.detect(
                            frame,
                            confidence_threshold=request.get("confidence_threshold"),
                        )
                    elif operation == "capture_faces" and role == "face":
                        if capture_engine is None:
                            raise ValueError("face capture is disabled in the face worker")
                        result = capture_engine.capture(frame, embed=bool(request.get("embed", True)))
                    elif operation == "embed_person" and role == "reid":
                        result = engine.embed(frame).astype(np.float32).tolist()
                    elif operation == "embed_reid" and role == "reid":
                        result = engine.embed_for_label(
                            str(request.get("label") or ""),
                            frame,
                        ).astype(np.float32).tolist()
                    elif operation == "estimate_depth" and role == "depth":
                        objects = request.get("objects") or []
                        frame_offset_s = request.get("frame_offset_s")
                        include_heatmap = request.get("include_heatmap")
                        enriched, metadata = engine.enrich_objects(
                            frame,
                            list(objects),
                            frame_offset_s=frame_offset_s,
                            include_heatmap=(
                                bool(include_heatmap)
                                if include_heatmap is not None
                                else None
                            ),
                        )
                        result = {
                            "objects": enriched,
                            "metadata": metadata,
                        }
                    else:
                        raise ValueError(f"{operation} is unavailable in the {role} worker")
                elif operation == "status":
                    result = _face_worker_status(capture_engine) if role == "face" else engine.status()
                elif operation == "probe_devices" and role == "object":
                    result = _openvino_devices()
                elif operation == "inspect_model" and role == "object":
                    result = _inspect_openvino_model(str(request.get("path") or ""))
                else:
                    raise ValueError(f"unknown inference operation: {operation}")
                connection.send({"id": request_id, "ok": True, "result": result})
            except BaseException as exc:
                LOGGER.error(
                    "%s inference operation %s failed (%s)",
                    role.capitalize(),
                    operation,
                    type(exc).__name__,
                )
                connection.send({
                    "id": request_id,
                    "ok": False,
                    "error": f"{role} inference operation failed.",
                })
    finally:
        connection.close()
