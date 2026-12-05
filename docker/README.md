# SurvNG container image

This page describes the SurvNG container image: what is in it, the volumes it
needs, its models, how to build it, and how to move a native install to it.
To install from the published image, follow
[README.install.docker.md](../README.install.docker.md). Networking, image
tags, upgrades and Docker inside an LXC are in
[docs/docker.md](../docs/docker.md).

Docker is optional; the native systemd install remains supported. Never run
the native service and the container at the same time: both would open the
cameras, recorders, MQTT client and ONVIF subscriptions.

## Files

| File | Purpose |
| --- | --- |
| `Dockerfile` | Builds the web interface, then the `runtime` (CPU) and `runtime-intel` (Intel GPU) image targets |
| `Dockerfile.model-installer` | One-shot model installer image |
| `compose.yaml` | Base service for a Git checkout: builds `survng:local`, host networking, the four volumes |
| `compose.intel-gpu.yaml` | Selects `runtime-intel` and passes `/dev/dri` |
| `compose.lxc.yaml` | Turns off Docker's AppArmor profile for SurvNG only, for Docker inside an LXC |
| `.env.example` | Host paths, user and group IDs, timezone and GPU groups. No secrets |
| `docker/entrypoint.sh` | Switches to the configured user, creates the first configuration, starts go2rtc and SurvNG, and stops them cleanly |
| `docker/healthcheck.py` | Container health check against `/api/health` |
| `docker/config.example.json` | First configuration: no cameras, detection off, sign-in on |
| `docker/go2rtc.example.yaml` | First go2rtc configuration |
| `scripts/install-docker-models.sh` | Downloads and converts models, then writes their paths into `config.json` |
| `scripts/docker-build-lxc.sh` | Builds the image where Docker runs inside an LXC |
| `scripts/update-from-git.sh` | Pulls a checkout and rebuilds the running Compose deployment |

## Volumes

The image holds no configuration, passwords, databases, recordings or model
weights. They live in four host directories:

| Container path | Contents | Keep it on |
| --- | --- | --- |
| `/config` | `config.json`, encrypted `secrets.json` and `secrets.key`, `go2rtc.yaml` | Local disk, private, backed up |
| `/data` | SQLite databases, recording index, image cache and OpenVINO cache | Local disk (SSD preferred) |
| `/media` | Recordings, snapshots, clips, exports, HLS and playback cache | The recording disk; NFS is fine |
| `/models` | Detection, depth, face, ReID and Smart Search models (read-only) | Local disk |

Never put `/config` or `/data` on NFS. Mount NFS on the host and bind the
mount to `/media`. Camera, MQTT and AI passwords are entered in the app and
stored encrypted in `/config`; never put them in `.env`.

With a Git checkout, `compose.yaml` takes these host paths from `.env`:
`SURVNG_CONFIG_DIR`, `SURVNG_DATA_DIR`, `SURVNG_MEDIA_DIR` and
`SURVNG_MODELS_DIR`. The paste-in install writes its own `compose.yaml` that
uses `/var/lib/survng/{config,data,models}` and your media path.

## What the image contains

- Ubuntu 24.04 with Python packages installed from the hash-locked
  `requirements.lock`.
- FFmpeg 8.1.2 from `ppa:ubuntuhandbook1/ffmpeg8`, held so apt cannot replace
  it. Change `FFMPEG_VERSION` only when qualifying a new build.
- go2rtc 1.9.15 at `/usr/local/bin/go2rtc`. The entrypoint starts it before
  SurvNG unless `SURVNG_GO2RTC=0`.
- `runtime-intel` adds Intel's user-space GPU and media drivers from
  `ppa:kobuk-team/intel-graphics`: compute runtime 26.40.40196.15, IGC
  2.42.14, gmmlib 22.10.2, Level Zero 1.34.0, media driver 26.4.1 and oneVPL
  2.17. The kernel driver comes from the host through `/dev/dri`. These
  versions are build arguments; change them together.
- The user guide, served at `/help`.

The container starts as root only to change its internal `survng` user to
`SURVNG_UID` and `SURVNG_GID` and to join the GPU groups, then runs go2rtc and
SurvNG as that user.

## Model packages

The image has no model weights. `scripts/install-docker-models.sh` downloads
them into the host models directory and writes container paths into
`config.json`, keeping cameras and other settings. It needs no Git checkout:
copy the script to the host and point it at your directories. By default it
runs the model installer image, so the host needs no PyTorch.

```bash
SURVNG_MODELS_DIR=/var/lib/survng/models \
SURVNG_CONFIG_DIR=/var/lib/survng/config \
scripts/install-docker-models.sh --device GPU \
  --installer-image ghcr.io/instigatorx/survng:v2.1-model-installer
```

| Option | Effect |
| --- | --- |
| `--device CPU` or `GPU` | Device written for detection and Smart Search. Default `CPU` |
| `--skip-detector`, `--skip-depth`, `--skip-reid`, `--skip-face`, `--skip-semantic` | Leave out that package |
| `--speech` | Also install the speech models; does not turn speech listening on |
| `--no-enable` | Write paths without turning the features on |
| `--force` | Download and convert again even if files exist |
| `--native` | Run on this host instead of in the installer image |
| `--lxc` | Run the installer image with `apparmor=unconfined`, for Docker inside an LXC |

Re-running is safe: existing files are kept unless you pass `--force`. If
one package fails, the paths of those that installed are still written.

| Host path under the models directory | Container path | Licence |
| --- | --- | --- |
| `yolo26s_openvino_model/yolo26s.xml` | `/models/yolo26s_openvino_model/yolo26s.xml` | Ultralytics AGPL-3.0 |
| `yolo26n-depth_openvino_model/yolo26n-depth.xml` | `/models/yolo26n-depth_openvino_model/yolo26n-depth.xml` | Ultralytics AGPL-3.0 |
| `person_reid_model/person-reidentification-retail-0286.xml` | `/models/person_reid_model/...` | Intel Open Model Zoo, Apache-2.0 |
| `vehicle_reid_model/vehicle-reid-0001.onnx` | `/models/vehicle_reid_model/...` | MIT |
| `face_model/face-recognition-resnet100-arcface-onnx.xml` | `/models/face_model/...` | Intel Open Model Zoo |
| `face_model/landmarks-regression-retail-0009.xml` | `/models/face_model/...` | Intel Open Model Zoo, Apache-2.0 |
| `face_detector/face-detection-retail-0004.xml` | `/models/face_detector/...` | Intel Open Model Zoo, Apache-2.0 |
| `mobileclip2-b-openvino-fp16/` | `/models/mobileclip2-b-openvino-fp16` | Apple ML Research, non-commercial |

A detector folder name must end in `_openvino_model`. Full licence notes are
in [THIRD_PARTY_MODELS.md](model-installer/THIRD_PARTY_MODELS.md).

## Build the image

From a Git checkout, on an ordinary Docker host or VM:

```bash
cp .env.example .env    # then set the paths and IDs in .env
docker compose -f compose.yaml -f compose.intel-gpu.yaml build
docker compose -f compose.yaml -f compose.intel-gpu.yaml up -d
```

For the CPU-only image, use `docker compose build` and
`docker compose up -d`. The result is tagged `survng:local`.

Where Docker runs inside an LXC, Docker's built-in builder usually cannot
apply its AppArmor profile and fails before the first build step. Use the
helper, which keeps a separate builder container with its own cache:

```bash
scripts/docker-build-lxc.sh            # Intel image
scripts/docker-build-lxc.sh runtime    # CPU image
docker compose -f compose.yaml -f compose.intel-gpu.yaml -f compose.lxc.yaml \
  up -d --no-build
```

That builder container is privileged and unconfined, so build only trusted
source with it. The SurvNG container itself is not privileged. You can also
build on another machine and copy the image:

```bash
docker save survng:local | gzip > survng-local.tar.gz   # on the build host
gzip -dc survng-local.tar.gz | docker load              # on the SurvNG host
```

## Check the Intel GPU

```bash
docker exec survng python -c \
  'from openvino import Core; print(Core().available_devices)'
docker exec survng ffmpeg -hide_banner -hwaccels
docker exec survng dpkg-query -W ffmpeg intel-opencl-icd libze-intel-gpu1 \
  intel-media-va-driver-non-free libvpl2
```

OpenVINO should report both `CPU` and `GPU`, and FFmpeg should list `qsv` and
`vaapi`. Passing `/dev/dri` only makes the GPU available; choose it in Admin
as described in
[docs/operations.md](../docs/operations.md#hardware-acceleration).

## Move a native install to Docker

This uses a Git checkout of the same release and keeps the native install
untouched, so you can switch back.

1. In the checkout, copy `.env.example` to `.env` and set the paths. Point the
   media path at the same recording directory the native install uses:

   ```dotenv
   TZ=America/New_York
   SURVNG_UID=1500
   SURVNG_GID=1500
   SURVNG_CONFIG_DIR=./docker-data/config
   SURVNG_DATA_DIR=./docker-data/data
   SURVNG_MODELS_DIR=./docker-data/models
   SURVNG_MEDIA_DIR=/srv/survng/media
   SURVNG_VIDEO_GID=44
   SURVNG_RENDER_GID=993
   ```

   Use the UID and GID that own the native files. A native install that runs
   as root over root-squashed NFS can use `0` for both.

2. Build the image as above, or pull the published one and tag it so
   Compose uses it:

   ```bash
   docker pull ghcr.io/instigatorx/survng:v2.1-intel
   docker tag ghcr.io/instigatorx/survng:v2.1-intel survng:local
   ```

3. Stop the native service, then copy its configuration (all three files) and
   databases. The database folders are the `database_dir` and
   `recording_index_dir` in the native `config.json`. When those are empty,
   the databases are in the recording directory itself; skip the two `cp`
   lines and leave both settings empty in step 5.

   ```bash
   sudo systemctl stop survng.service
   install -d -m 700 docker-data/config docker-data/data docker-data/models
   install -m 600 /path/to/native/config.json /path/to/native/secrets.json \
     /path/to/native/secrets.key docker-data/config/
   cp -a /path/to/native/database docker-data/data/database
   cp -a /path/to/native/recording-index docker-data/data/recording-index
   ```

4. Copy the model folders into `docker-data/models`, keeping each `.xml`
   with its `.bin` and labels, or run the model installer above. Do not copy
   the old OpenVINO cache.

5. In `docker-data/config/config.json` only, change the paths to container
   paths: `storage_dir` to `/media`; `database_dir` to `/data/database` and
   `recording_index_dir` to `/data/recording-index` unless they were empty;
   `ffmpeg_path` to `/usr/bin/ffmpeg`; `detector.cache_dir` to
   `/data/openvino-cache`; and every model and labels path to its place under
   `/models`.

6. The container refuses to start while browser sign-in and API tokens are
   both off. If the native install had sign-in off, turn it on there first,
   or set `SURVNG_ALLOW_OPEN_BIND=1` in `.env` for a trusted lab network.

7. Check the merged Compose files, start, and verify:

   ```bash
   docker compose -f compose.yaml -f compose.intel-gpu.yaml config >/dev/null
   docker compose -f compose.yaml -f compose.intel-gpu.yaml up -d --no-build
   curl -fsS http://127.0.0.1:8088/api/health
   docker compose -f compose.yaml -f compose.intel-gpu.yaml logs --tail=200 survng
   ```

   Add `-f compose.lxc.yaml` to each command inside an LXC. Check live view,
   recordings, detection, ONVIF and MQTT before you disable the native unit
   with `sudo systemctl disable survng.service`.

To switch back:

```bash
docker compose -f compose.yaml -f compose.intel-gpu.yaml down
sudo systemctl start survng.service
```

Both installs use the same recording directory, one at a time. The native
configuration and databases are unchanged; anything recorded while Docker ran
is in the Docker copies under `docker-data`.

## Day-to-day commands

```bash
docker compose -f compose.yaml -f compose.intel-gpu.yaml ps
docker compose -f compose.yaml -f compose.intel-gpu.yaml logs --tail=200 survng
docker exec -u survng survng python -m survng.ctl status
```

`scripts/update-from-git.sh` pulls the checkout and rebuilds and restarts the
running deployment with the same Compose files. Stopping the container lets
SurvNG release its ONVIF subscriptions first; avoid `docker kill`.
