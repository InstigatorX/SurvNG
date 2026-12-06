# Automatic detector model settings

This page explains how SurvNG reads an object-detection model's inputs and outputs, and the overrides under **Admin → Detection → Object Detection → Model paths and startup options**. It supports the [Motion & detection](guide/motion-detection.md) guide page. Other detection settings are in [Detection settings](detection-settings.md).

## What is read from the model

OpenVINO model loading reads the input size, FP16 or FP32 input type, and NCHW or NHWC layout. Floating-point constant types are reported separately: compressed FP16 weights do not imply FP16 inputs or FP16 execution. Execution precision stays under OpenVINO's device policy.

The output parser uses, in order, `metadata.yaml` beside the model, OpenVINO `model_info` runtime metadata, and NMS operations in the graph; shape inference is the fallback. Explicit labels and label files take priority over embedded labels. ONNX files loaded through OpenVINO get the same graph inspection; export metadata that OpenVINO does not keep needs the adjacent `metadata.yaml`.

**Model paths and startup options** shows the loaded properties, errors and warnings.

## Overrides

| Interface label | Key | Default | Values |
| --- | --- | --- | --- |
| **Output format** | `detector.model_output_format` | `auto` (Automatic) | `yolo` (Raw YOLO, apply NMS), `yolo-e2e` (Final detections, embedded NMS / end-to-end), `yolo-seg` (Raw YOLO segmentation), `yolo-seg-e2e` (Final YOLO segmentation), `ssd` |
| **OpenVINO input layout** | `detector.model_input_layout` | `auto` (Automatic) | `NCHW`, `NHWC` |
| **Labels path** | `detector.labels_path` | from metadata | Label file |
| **Compiled model cache** / **Cache compiled model** | `detector.cache_dir` / `detector.cache_enabled` | `.cache/openvino` / `true` | OpenVINO compiled-model cache |
| **Warm up at startup** | `detector.warmup_enabled` | `true` | Warm the model up when it loads |

The `e2e` formats are final detections, including exports with embedded NMS; SurvNG does not apply NMS to them again. The NMS threshold affects raw outputs only, and filtering done inside an export cannot be undone at runtime.

Six-column outputs can also describe raw two-class models. When only tensor shapes support the final-detection reading, Admin shows an inference warning and offers the override. An unsupported output contract produces a model-settings error instead of being decoded as SSD.

Changing **Output format**, **OpenVINO input layout** or **Labels path** rebuilds the object detector workers and restarts tracking sessions. **Warm up at startup** rebuilds only the object workers. The compiled-model cache settings rebuild all inference workers. See [Configuration application](configuration-application.md).

## Supported inputs

- Preprocessing is RGB, divided by 255, letterboxed with padding 114. Other normalization cannot be inferred from tensor shapes.
- Static three-channel single-image FP16 or FP32 inputs are supported. Dynamic image inputs and integer image inputs need a compatible re-export.
- Segmentation models need 32-channel mask prototypes.
- Core ML and OpenCV use the same output resolver; input precision and layout inspection is OpenVINO-only. The OpenCV fallback needs FP32 NCHW input.
