# Face detector model (previous face pipeline)

This page describes the model contract for **Face Detector Model** under
**Admin → Detection → Faces → Previous face detection**
(`detector.face_detection_model_path`). That pipeline is off by default and
replaced by face capture, which uses YuNet; see
[People and face capture](people-rebuild.md). SurvNG has no built-in tool for
labelling crops or training a face detector.

## What the worker accepts

`OpenVinoFaceDetector` stretch-resizes the crop with `cv2.INTER_AREA` to the
IR's static `H×W`, then sends BGR NCHW float32 in the range 0–255. It does not
letterbox and does not divide by 255. The output must be SSD rows of seven
floats, preferably shaped `[1, 1, N, 7]`:

```text
image_id, class_id, confidence, x1, y1, x2, y2
```

Confidence is index 2. The box is indices 3–6, normalized to the stretched
crop. Channel order, normalization, box decoding and NMS have to be inside the
graph: a raw YOLO or SCRFD head will not parse. Any static input size loads,
because the loader reads the shape from the IR.

## The crop it sees

Only `person` boxes are searched. The crop is the person box plus 8% of its
width on each side, 5% of its height above the top, and down to 68% of its
height. Crops under 24 pixels on either side are skipped. A detected face must
still pass `face_min_size` and the five-point landmark check before it is
embedded.

## Replacing the model

1. Export an OpenVINO IR with a static `[1, 3, H, W]` input that meets the
   contract above, for example from ONNX with `compress_to_fp16=True`.
2. Compare the IR's outputs with the source model on a few crops.
3. Keep the previous model on disk, then point **Face Detector Model** at the
   new XML. **Face Detection Confidence** (`face_detection_threshold`,
   default 0.60) applies to live detections.
