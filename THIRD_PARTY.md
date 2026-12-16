# Third-party software

This document summarizes the main third-party components SurvNG uses or ships.
It is not a substitute for the full license texts of those projects. Exact
versions are pinned in `requirements.txt`, `frontend/package-lock.json`, and
the `Dockerfile`.

## Bundled in Docker images

| Component | Role | Typical license | Notes |
|-----------|------|-----------------|-------|
| [go2rtc](https://github.com/AlexxIT/go2rtc) | Restream / WebRTC / MSE helper | MIT | Binary downloaded in the image build; keep copyright notice when redistributing |
| [FFmpeg](https://ffmpeg.org/) | Recording, remux, decode helpers | LGPL/GPL (build-dependent) | Installed from `ppa:ubuntuhandbook1/ffmpeg8` (see `Dockerfile`). Redistributing the binary requires GPL/LGPL compliance (source offer for corresponding FFmpeg) |
| Ubuntu / Debian packages | Base OS libraries | Various | Base image `ubuntu:24.04` |
| Intel GPU userspace (`runtime-intel`) | OpenCL / VA-API / QSV | Vendor / package licenses | From `ppa:kobuk-team/intel-graphics`; confirm redistributable terms for your use |

## Core Python runtime dependencies

| Package | License (as declared) |
|---------|------------------------|
| FastAPI | MIT |
| Uvicorn | BSD-3-Clause |
| websockets | BSD-3-Clause |
| opencv-python | Apache-2.0 |
| openvino | Apache-2.0 |
| openvino-genai / openvino-tokenizers | Apache-2.0 |
| pydantic | MIT |
| onvif-zeep | MIT |
| paho-mqtt | EPL-2.0 / EDL-1.0 (see package metadata) |
| ftfy / regex | MIT / Apache-2.0 (see package metadata) |

Optional Darwin-only packages (`coremltools`, Pillow) are not installed in the
Linux container image.

## Frontend dependencies

Most frontend packages are MIT, ISC, Apache-2.0, or BSD-3-Clause. See
`frontend/package-lock.json` for the locked set. Notable exceptions may include
font licenses (for example OFL-1.1) and documentation assets (for example
CC-BY-4.0); retain those notices when redistributing the corresponding files.

The interface bundles these typefaces from the `@fontsource-variable` packages,
each under OFL-1.1: Inter, Figtree, Manrope, DM Sans and Source Sans 3.

## Optional / external tools

The optional HKSV3 protocol lab has a separate `homekit-worker/package-lock.json`.
It uses HAP-NodeJS (Apache-2.0), pinned to source commit
`d0359d529de18ef318b09a74b71380a879023ec4`, and werift 0.29.4 (MIT).
License texts are retained in `homekit-worker/licenses/`. Adapted SFrame/RTP
helpers from camera.ui plugins commit
`91ce370391c0f18e63faeb26a876967315a317bc` retain their MIT notice and provenance
in `homekit-worker/src/vendor/`. This does not introduce a camera.ui runtime
dependency. Retain dependency notices when packaging the worker.
werift includes congestion-control code ported from libwebrtc (BSD-3-Clause);
its notice is retained in `homekit-worker/licenses/LICENSE.werift-libwebrtc`.
The locked werift dependency tree also includes mediabunny 1.66.8 (MPL-2.0).
Its license is retained in `homekit-worker/licenses/LICENSE.mediabunny`; the
unmodified npm package includes its `src/` directory. Preserve that source and
license when redistributing the worker dependencies.

| Component | Notes |
|-----------|--------|
| Ultralytics (YOLO model export) | AGPL-3.0 — installed only in the model installer's separate export environment (`scripts/install-docker-models.sh`); not part of the SurvNG runtime. The former optional tracking-comparison backend has been removed. |
| OpenAI / other AI providers | Used only when configured; subject to their API terms |

## Model installer image (`survng-model-installer`)

The GHCR tag `ghcr.io/instigatorx/survng:v3.0-model-installer` (see
`Dockerfile.model-installer`) downloads third-party weights at install time.
It does not ship those weights in the image layer. License summaries:
`docker/model-installer/THIRD_PARTY_MODELS.md` and `docker/model-installer/NOTICE`.

## Source offers

For GPL-covered binaries shipped in SurvNG images (notably FFmpeg), corresponding
source is obtainable from the upstream project and from the package versions
recorded in the `Dockerfile`. SurvNG application source for a tagged release is
the matching Git tag in this repository.
