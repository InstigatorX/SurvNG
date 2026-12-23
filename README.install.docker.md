# SurvNG Docker installation

This guide installs the published SurvNG image. You do not need a Git
checkout, Python, Node.js, OpenVINO or FFmpeg on the host. You need Docker
Engine with the Compose plugin, and the host must reach your cameras, your
MQTT broker (if any) and the recording disk.

Paste the blocks in order. Set the values in step 1 first; later blocks use
them, so run everything in the same shell.

The container uses host networking, so SurvNG listens on port 8088 of the
host. Do not run it next to a native `survng.service` on the same cameras.
For what the image contains, its volumes, building it yourself and migrating
a native install, see [docker/README.md](docker/README.md). Upgrade, backup
and networking details are in [docs/docker.md](docs/docker.md).

## 1. Set these values

`1500` is an example. It must not already be a UID or GID on the host. Do not
use `0`: the container starts as root only to switch to this user.

```bash
SURVNG_UID=1500
SURVNG_GID=1500
SURVNG_TZ=America/New_York
SURVNG_MEDIA_DIR=/srv/survng/media
SURVNG_RELEASE=v3.1
SURVNG_IMAGE=ghcr.io/instigatorx/survng:${SURVNG_RELEASE}-intel

getent passwd "$SURVNG_UID" || true
getent group "$SURVNG_GID" || true
docker compose version
```

The published image includes Intel GPU support and also runs on hosts
without a GPU. For an Intel iGPU, also record the host's device groups. Skip
this if `/dev/dri` does not exist:

```bash
ls -l /dev/dri
SURVNG_VIDEO_GID="$(getent group video | cut -d: -f3)"
SURVNG_RENDER_GID="$(getent group render | cut -d: -f3)"
printf 'SURVNG_VIDEO_GID=%s SURVNG_RENDER_GID=%s\n' "$SURVNG_VIDEO_GID" "$SURVNG_RENDER_GID"
```

## 2. Create the SurvNG user and directories

This host user owns the mounted files. Keep it out of the `docker` group.

```bash
getent group survng >/dev/null \
  || sudo groupadd --system --gid "$SURVNG_GID" survng
getent passwd survng >/dev/null \
  || sudo useradd --system --uid "$SURVNG_UID" --gid survng \
       --home-dir /var/lib/survng --create-home \
       --shell /usr/sbin/nologin survng

sudo mkdir -p /opt/survng \
  /var/lib/survng/{config,data,models,model-cache} \
  "$SURVNG_MEDIA_DIR"

sudo chown -R survng:survng /var/lib/survng "$SURVNG_MEDIA_DIR"
sudo chmod 700 /var/lib/survng/config /var/lib/survng/data
```

If recordings go on NFS, mount it on the host first and make sure
`SURVNG_UID` can write to it. Keep `config` and `data` on a local disk.

## 3. Write the Compose files

The main file:

```bash
cat > /tmp/survng.env <<EOF
TZ=${SURVNG_TZ}
SURVNG_UID=${SURVNG_UID}
SURVNG_GID=${SURVNG_GID}
SURVNG_VIDEO_GID=${SURVNG_VIDEO_GID:-44}
SURVNG_RENDER_GID=${SURVNG_RENDER_GID:-993}
EOF
sudo mv /tmp/survng.env /opt/survng/.env

cat > /tmp/survng.compose.yaml <<EOF
name: survng

services:
  survng:
    image: ${SURVNG_IMAGE}
    container_name: survng
    restart: unless-stopped
    network_mode: host
    stop_grace_period: 60s
    environment:
      TZ: \${TZ:-UTC}
      SURVNG_CONFIG_PATH: /config/config.json
      SURVNG_GO2RTC: \${SURVNG_GO2RTC:-1}
      SURVNG_GO2RTC_CONFIG: \${SURVNG_GO2RTC_CONFIG:-/config/go2rtc.yaml}
      SURVNG_UID: \${SURVNG_UID:-1500}
      SURVNG_GID: \${SURVNG_GID:-1500}
      MALLOC_ARENA_MAX: \${MALLOC_ARENA_MAX:-4}
      MALLOC_MMAP_THRESHOLD_: \${MALLOC_MMAP_THRESHOLD_:-1048576}
    volumes:
      - /var/lib/survng/config:/config
      - /var/lib/survng/data:/data
      - "${SURVNG_MEDIA_DIR}:/media"
      - /var/lib/survng/models:/models:ro
    security_opt:
      - no-new-privileges:true
EOF
sudo mv /tmp/survng.compose.yaml /opt/survng/compose.yaml
```

`.env` holds paths and numeric IDs only. Camera, MQTT and AI passwords are
entered in the app and stored encrypted under `/var/lib/survng/config`.

Intel GPU (skip without `/dev/dri`):

```bash
cat > /tmp/survng.intel.yaml <<'EOF'
services:
  survng:
    devices:
      - /dev/dri:/dev/dri
    environment:
      SURVNG_VIDEO_GID: ${SURVNG_VIDEO_GID:-44}
      SURVNG_RENDER_GID: ${SURVNG_RENDER_GID:-993}
EOF
sudo mv /tmp/survng.intel.yaml /opt/survng/compose.intel-gpu.yaml
```

Docker inside a Proxmox LXC only: if containers fail because Docker cannot
load its `docker-default` AppArmor profile, add this override. It weakens
isolation; see [docs/docker.md](docs/docker.md#docker-inside-an-lxc).

```bash
cat > /tmp/survng.lxc.yaml <<'EOF'
services:
  survng:
    security_opt:
      - no-new-privileges:true
      - apparmor=unconfined
EOF
sudo mv /tmp/survng.lxc.yaml /opt/survng/compose.lxc.yaml
```

Extra recording disks (optional): write `/opt/survng/compose.storage.yaml`
with one bind mount per disk, for example:

```yaml
services:
  survng:
    volumes:
      - /srv/survng-a:/media-a
      - /srv/survng-b:/media-b
```

After the first start, add `/media-a` and `/media-b` under **Admin → Storage &
Retention → Media locations**, and tick **Require a real mount** for network
disks. See [docs/storage.md](docs/storage.md).

Collect the file list that later steps use, and check it:

```bash
cd /opt/survng
COMPOSE=( -f compose.yaml )
for extra in compose.intel-gpu.yaml compose.lxc.yaml compose.storage.yaml; do
  [ -f "$extra" ] && COMPOSE+=( -f "$extra" )
done
docker compose "${COMPOSE[@]}" config >/dev/null && echo "Compose OK"
```

Run this block again in any new shell before the commands in later steps.

## 4. Optional: install detection models

The image contains no model weights. Skip this step to start with detection
off; you can run it later.

```bash
docker run --rm --user "${SURVNG_UID}:${SURVNG_GID}" \
  --security-opt no-new-privileges:true \
  -v /var/lib/survng/models:/models-out \
  -v /var/lib/survng/config:/config-out \
  -v /var/lib/survng/model-cache:/cache \
  "ghcr.io/instigatorx/survng:${SURVNG_RELEASE}-model-installer" \
  --device GPU
```

- Use `--device CPU` without an Intel GPU.
- Add `--skip-semantic`, `--skip-face` or `--skip-depth` to leave out Smart
  Search, face recognition or depth estimation. Add `--speech` for the
  optional speech models.
- Inside an LXC, add `--security-opt apparmor=unconfined`.
- The installer writes the model paths into `config.json` and turns the
  features on; `--no-enable` writes the paths only.

Model licences differ from SurvNG's: YOLO26 models are AGPL-3.0 and
MobileCLIP2-B is for non-commercial research use. See
[THIRD_PARTY_MODELS.md](docker/model-installer/THIRD_PARTY_MODELS.md). Model
paths in Admin are container paths, such as
`/models/yolo26s_openvino_model/yolo26s.xml`.

## 5. Start

```bash
cd /opt/survng
docker compose "${COMPOSE[@]}" pull
docker compose "${COMPOSE[@]}" up -d
docker compose "${COMPOSE[@]}" ps
docker compose "${COMPOSE[@]}" logs --tail=100 survng
curl -fsS http://127.0.0.1:8088/api/health
```

The first start creates `config.json`, the encrypted `secrets.json` and its
`secrets.key` in `/var/lib/survng/config`, and a starter `go2rtc.yaml`. Back
up those files together; without `secrets.key` the saved passwords cannot be
read.

## 6. Open SurvNG and create the administrator

Open `http://SERVER-IP:8088/survng/`. Sign-in is on from the start, so
SurvNG asks you to **Create the administrator**.

From a browser on another computer it also asks for a **Setup token**. Print
it on the server:

```bash
sudo cat "$SURVNG_MEDIA_DIR/bootstrap.token"
```

The token file is removed once the administrator exists. Keep port 8088 on
your LAN or VPN; to reach SurvNG from the internet, use a reverse proxy as
described in [Reverse proxy](docs/guide/reverse-proxy.md).

## 7. Connect cameras through go2rtc

The container runs go2rtc, which holds the camera connections and shares them
with SurvNG. Add each camera stream to `/var/lib/survng/config/go2rtc.yaml`:

```yaml
streams:
  porch_main: rtsp://USER:PASSWORD@192.168.1.20:554/h264Preview_01_main
  porch_sub: rtsp://USER:PASSWORD@192.168.1.20:554/h264Preview_01_sub
```

Restart, then add the camera in **Admin → Cameras** with
`rtsp://127.0.0.1:8554/porch_main` as **Main Stream URL** and
`rtsp://127.0.0.1:8554/porch_sub` as **Live/Sub Stream URL**:

```bash
docker compose "${COMPOSE[@]}" restart survng
```

Camera passwords then stay in `go2rtc.yaml` instead of SurvNG's stream URLs.
The rest of the first-run walkthrough is in
[Getting started](docs/guide/getting-started.md).

## 8. Check Intel GPU acceleration (GPU hosts only)

```bash
docker exec survng python -c \
  'from openvino import Core; print(Core().available_devices)'
docker exec survng ffmpeg -hide_banner -hwaccels
```

OpenVINO should list `CPU` and `GPU`, and FFmpeg should list `qsv` and
`vaapi`. Then choose `GPU` under **Admin → Detection → OpenVINO Device**.
Video decoding is set under **Admin → Server**, tab **Custom**,
**Hardware Acceleration**; see
[docs/operations.md](docs/operations.md#hardware-acceleration).

## 9. Check that it works

Confirm that each camera shows on **Live**, that **Timeline** fills with
recordings, and that walking past a camera creates an incident (with a
labelled object if you installed models). Then open **Admin → Health** and
check cameras, detection, ONVIF and MQTT (if used), and that every media
location is online and writable.

## 10. Upgrade

Before switching to v3.1, stop all SurvNG writers and verify a consistent
backup including the matching media (step 11). Startup migrates the main
database and recording index, and deletes the appearance signatures stored by
earlier versions. Rolling back requires the pre-upgrade state.

Set the runtime image to `ghcr.io/instigatorx/survng:v3.1-intel`. This tag
follows the v3.1 branch. To keep one build, use its registry digest in
`compose.yaml`, for example `ghcr.io/instigatorx/survng@sha256:<digest>`.

```bash
cd /opt/survng
docker compose "${COMPOSE[@]}" pull
docker compose "${COMPOSE[@]}" up -d --remove-orphans
curl -fsS http://127.0.0.1:8088/api/health
```

Configuration, databases, models and recordings stay on the host.
Re-run step 4 to update models.

## 11. Back up

```bash
cd /opt/survng
docker compose "${COMPOSE[@]}" down
sudo tar -C /var/lib/survng -czf /root/survng-state-backup.tgz config data
# Back up the matching media volumes and verify the set before restarting.
docker compose "${COMPOSE[@]}" up -d
```

Never add `-v` to `docker compose down`. Store the archive somewhere
encrypted: it contains `secrets.key`. Models can be downloaded again.
The archive covers configuration and state. Back up each media volume
separately while the service is stopped to preserve matching recordings,
snapshots and volume identities.

`volume-identity.sqlite3` in `/var/lib/survng/data/database` (in the archive)
pairs each media location with the `.survng-volume` file on its disk.
Restore it together with the other databases. If they come back without
it, SurvNG defers new recordings and cleanup on the locations they
reference until each volume is verified. See
[Verifying mounted media](docs/storage.md#verifying-mounted-media).

## Help

- In the app: **Help** in the navigation, or `http://SERVER-IP:8088/survng/help`.
- For a support request: **Admin → Diagnostics → Download support bundle**
  creates a redacted report you can share. See
  [docs/operations.md](docs/operations.md#support-bundle).
- To build the image yourself instead of pulling it, see
  [docker/README.md](docker/README.md#build-the-image).
