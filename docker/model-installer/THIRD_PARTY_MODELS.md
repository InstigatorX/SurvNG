# Third-party models installed by `survng-model-installer`

The SurvNG **runtime** GHCR image (`ghcr.io/instigatorx/survng`) ships no
detector, face, or semantic-search weights. This **installer** image
downloads them into a host bind mount at install time. None of the rows below
are SurvNG MIT code.

| Model | Artifact | License | Source / notes |
| --- | --- | --- | --- |
| YOLO26s (Ultralytics) | OpenVINO IR (`*.xml` / `*.bin`) | **AGPL-3.0** | Exported at install time via `ultralytics`. AGPL obligations apply if you run or modify this detector in production. |
| YOLO26n-depth (Ultralytics) | OpenVINO IR (`*.xml` / `*.bin`) | **AGPL-3.0** | Exported at install time via `ultralytics` (`yolo depth` task). Optional monocular depth enrichment for incident objects. |
| MobileCLIP2-B | OpenVINO package dir | **Apple ML Research Model terms** | Research / non-commercial use; exported at install time via `open_clip_torch`. |
| Silero VAD (`--speech` only) | **ONNX** (`silero_vad_openvino_16k.onnx`) | **MIT** | Extracted from the pinned `silero-vad` PyPI wheel; SHA-256 verified. |
| Whisper base.en / small.en (`--speech` only) | OpenVINO package dir | **MIT** (OpenAI Whisper weights) | Pre-converted int8 packages from the `OpenVINO` Hugging Face organization. |

No face or ReID models are installed here; `--skip-face` and `--skip-reid` are
still accepted and do nothing.

## Python packages used during install

Install-time venvs may pull PyTorch, Ultralytics, OpenCLIP, OpenVINO, and
transitive dependencies. See pinned ranges in `scripts/install-docker-models.sh`
and the exporter script. Their licenses (Apache-2.0, BSD, MIT, AGPL for
Ultralytics, etc.) apply to those packages inside this installer container only.
