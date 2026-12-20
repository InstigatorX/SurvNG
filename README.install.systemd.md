# SurvNG systemd installation

This guide installs SurvNG from Git into a Python virtualenv on Linux, run by
a dedicated `survng` user under systemd. It is written for Ubuntu 24.04 or
Debian 13. The host needs Python 3.12 or newer, Node.js 22 or newer to build
the web interface, Git and FFmpeg.

Paste the blocks in order. Set the values in step 1 first; later blocks use
them, so run everything in the same shell. Do not run this next to the Docker
container, and do not run SurvNG as root on a new install.

## Scripted install

On a fresh Debian 13 or Ubuntu 24.04 LXC or VM, `scripts/install-ubuntu-lxc.sh`
does steps 2 to 8 as root:

```bash
curl -fsSL https://raw.githubusercontent.com/InstigatorX/SurvNG/v3.0/scripts/install-ubuntu-lxc.sh | bash
```

It checks out the `v3.0` branch. Add `--gpu` when `/dev/dri` is available,
`--skip-models` to start with detection off, and `--media-dir PATH` for the
recording folder (default `/srv/survng/media`). `--help` lists the rest.

The script writes the same configuration and unit as steps 5 and 8: sign-in
is on and SurvNG starts with `python -m survng.app`. When it finishes, it
prints the address to open and the command that prints the setup token;
then continue at step 9.

Running the script again updates the checkout and rewrites the unit. It
keeps an existing `config.json`. If sign-in and API tokens are both off
there, SurvNG would refuse to start, so the script stops before it changes
the checkout, the Python packages, the web interface or the unit. Re-run it
with `--enable-sign-in` (the next visit asks you to create the
administrator), or turn on sign-in in **Admin → Users & Access** first. If
HTTPS was turned on in the app, SurvNG serves HTTPS from this start on, on
the **TLS port** if one is set.

## 1. Set these values

`1500` is an example. It must not already be a UID or GID on the host.

```bash
SURVNG_UID=1500
SURVNG_GID=1500
SURVNG_TZ=America/New_York
SURVNG_ROOT=/opt/survng
SURVNG_MEDIA_DIR=/srv/survng/media
SURVNG_GIT_URL=https://github.com/InstigatorX/SurvNG.git
SURVNG_GIT_BRANCH=v3.0

getent passwd "$SURVNG_UID" || true
getent group "$SURVNG_GID" || true
```

## 2. Install host packages

```bash
sudo apt-get update
sudo apt-get install -y \
  ca-certificates curl git python3 python3-venv python3-pip \
  ffmpeg pkg-config build-essential \
  libgl1 libglib2.0-0 libgomp1

curl -fsSL https://deb.nodesource.com/setup_26.x | sudo -E bash -
sudo apt-get install -y nodejs
python3 --version
node --version
ffmpeg -version | head -1
```

Python must be 3.12 or newer. The optional
[HomeKit](docs/guide/homekit.md) worker needs Node.js 24 or 26.

## 3. Create the SurvNG user and directories

Keep this user out of the `docker` group. The `video` and `render` groups let
it use an Intel GPU.

```bash
getent group survng >/dev/null \
  || sudo groupadd --system --gid "$SURVNG_GID" survng
getent passwd survng >/dev/null \
  || sudo useradd --system --uid "$SURVNG_UID" --gid survng \
       --home-dir /var/lib/survng --create-home \
       --shell /usr/sbin/nologin survng

getent group video >/dev/null && sudo usermod -aG video survng || true
getent group render >/dev/null && sudo usermod -aG render survng || true

sudo mkdir -p "$SURVNG_ROOT" "$SURVNG_MEDIA_DIR" /var/lib/survng
sudo chown -R survng:survng "$SURVNG_ROOT" "$SURVNG_MEDIA_DIR" /var/lib/survng
sudo chmod 700 /var/lib/survng
```

If recordings go on NFS, mount it on the host first. Databases stay on the
local disk under `/var/lib/survng` (step 5).

## 4. Clone and build

```bash
sudo -u survng git clone --branch "$SURVNG_GIT_BRANCH" --single-branch \
  "$SURVNG_GIT_URL" "$SURVNG_ROOT"
cd "$SURVNG_ROOT"

sudo -u survng python3 -m venv "$SURVNG_ROOT/.venv"
sudo -u survng "$SURVNG_ROOT/.venv/bin/pip" install --upgrade pip
sudo -u survng "$SURVNG_ROOT/.venv/bin/pip" install -r "$SURVNG_ROOT/requirements.txt"

sudo -u survng bash -lc "cd '$SURVNG_ROOT/frontend' && npm ci --no-audit --no-fund && npm run build"
```

## 5. Create the configuration

This creates `config.json`, the encrypted `secrets.json` and its
`secrets.key`, all readable only by `survng`. It then keeps the databases on
the local disk and turns browser sign-in on, so the first visit asks you to
create the administrator.

```bash
cd "$SURVNG_ROOT"
if [ ! -f config.json ]; then
  sudo -u survng "$SURVNG_ROOT/.venv/bin/python" -m survng.app.config_init \
    --template config.example.json --config config.json \
    --storage-dir "$SURVNG_MEDIA_DIR" --ffmpeg-path /usr/bin/ffmpeg
  sudo -u survng "$SURVNG_ROOT/.venv/bin/python" - "$SURVNG_ROOT/config.json" <<'PY'
import json, os, sys
path = sys.argv[1]
with open(path, encoding="utf-8") as handle:
    config = json.load(handle)
config["database_dir"] = "/var/lib/survng/database"
config["recording_index_dir"] = "/var/lib/survng/recording-index"
config.setdefault("web_auth", {})["enabled"] = True
with open(path, "w", encoding="utf-8") as handle:
    json.dump(config, handle, indent=2)
    handle.write("\n")
os.chmod(path, 0o600)
print("Updated", path)
PY
fi
```

Enter camera, MQTT and AI passwords in the app, not in `config.json`. Back up
`config.json`, `secrets.json` and `secrets.key` together: without the key the
saved passwords cannot be read. This release reads only current
configuration and database formats; see
[current-only compatibility](docs/current-only.md) before replacing an older
install.

## 6. Install go2rtc

go2rtc holds the camera connections and shares them with SurvNG, so camera
passwords stay out of SurvNG's stream URLs. The Docker image includes it; here
you install it yourself.

```bash
GO2RTC_VERSION=1.9.15
GO2RTC_SHA256=20b46c6910734cb05ecefb234066f36868ff19b42ba1418a7a32e13a3e035712
curl -fsSL -o /tmp/go2rtc \
  "https://github.com/AlexxIT/go2rtc/releases/download/v${GO2RTC_VERSION}/go2rtc_linux_amd64"
printf '%s  %s\n' "$GO2RTC_SHA256" /tmp/go2rtc | sha256sum -c -
sudo install -m 755 /tmp/go2rtc /usr/local/bin/go2rtc
rm -f /tmp/go2rtc
go2rtc -version

sudo -u survng tee /var/lib/survng/go2rtc.yaml >/dev/null <<'EOF'
api:
  listen: "127.0.0.1:1984"
rtsp:
  listen: "127.0.0.1:8554"
webrtc:
  listen: ":8555"
ffmpeg:
  bin: "/usr/bin/ffmpeg"
streams: {}
EOF
sudo chmod 600 /var/lib/survng/go2rtc.yaml

sudo tee /etc/systemd/system/go2rtc.service >/dev/null <<EOF
[Unit]
Description=go2rtc restreamer for SurvNG
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=survng
Group=survng
NoNewPrivileges=true
ExecStart=/usr/local/bin/go2rtc -config /var/lib/survng/go2rtc.yaml
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now go2rtc.service
sudo systemctl --no-pager --full status go2rtc.service
```

The RTSP restream listens on this host only, because it has no sign-in. Add
cameras under `streams:` in `/var/lib/survng/go2rtc.yaml`, for example
`porch_main: rtsp://USER:PASSWORD@192.168.1.20:554/h264Preview_01_main`,
restart `go2rtc.service`, then use `rtsp://127.0.0.1:8554/porch_main` as the
camera's **Main Stream URL** in SurvNG.

## 7. Optional: install detection models

Skip this to start with detection off; you can run it later. The installer
downloads and converts the models with its own temporary Python
environments.

```bash
cd "$SURVNG_ROOT"
sudo -u survng mkdir -p "$SURVNG_ROOT/models"
sudo -u survng env \
  SURVNG_MODELS_DIR="$SURVNG_ROOT/models" \
  SURVNG_CONFIG_DIR="$SURVNG_ROOT" \
  SURVNG_HOST_CONFIG_PATH="$SURVNG_ROOT/config.json" \
  "$SURVNG_ROOT/scripts/install-docker-models.sh" --native --device GPU
```

Use `--device CPU` without an Intel GPU. Add `--skip-semantic`,
`--skip-face` or `--skip-depth` to leave out Smart Search, face recognition or
depth estimation. Model licences differ from SurvNG's: YOLO26 models are
AGPL-3.0 and MobileCLIP2-B is for non-commercial research use; see
[THIRD_PARTY_MODELS.md](docker/model-installer/THIRD_PARTY_MODELS.md).

The installer writes container paths (`/models/...`). Rewrite them for this
host:

```bash
sudo -u survng "$SURVNG_ROOT/.venv/bin/python" - <<PY
import os
from pathlib import Path
root = Path("$SURVNG_ROOT")
models = str(root / "models")
path = root / "config.json"
text = path.read_text()
text = text.replace('"/models/', f'"{models}/')
text = text.replace('"/data/openvino-cache"', f'"{root / "runtime" / "openvino-cache"}"')
path.write_text(text)
os.chmod(path, 0o600)
(root / "runtime" / "openvino-cache").mkdir(parents=True, exist_ok=True)
print("Rewrote model paths in", path)
PY
```

## 8. Install and start survng.service

```bash
sudo tee /etc/systemd/system/survng.service >/dev/null <<EOF
[Unit]
Description=SurvNG network video recorder
Wants=network-online.target
After=network-online.target go2rtc.service
StartLimitIntervalSec=60
StartLimitBurst=5

[Service]
Type=simple
User=survng
Group=survng
NoNewPrivileges=true
RuntimeDirectory=survng
RuntimeDirectoryMode=0700
WorkingDirectory=${SURVNG_ROOT}
ExecStart=${SURVNG_ROOT}/.venv/bin/python -m survng.app --host 0.0.0.0 --port 8088 --loop asyncio --timeout-graceful-shutdown 30
ExecStop=-/bin/kill -USR1 \$MAINPID
ExecStop=/bin/sleep 1
ExecStop=-/bin/kill -TERM \$MAINPID
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONFAULTHANDLER=1
Environment=TZ=${SURVNG_TZ}
Environment=SURVNG_REPO_ROOT=${SURVNG_ROOT}
Environment=SURVNG_SUPERVISED=1
Environment=SURVNG_CONFIG_PATH=${SURVNG_ROOT}/config.json
Environment=SURVNG_OBSERVABILITY_SOCKET=/run/survng/observability.sock
Environment=MALLOC_ARENA_MAX=4
Environment=MALLOC_MMAP_THRESHOLD_=1048576
Environment=OPENBLAS_NUM_THREADS=1
Environment=OPENCV_OPENCL_RUNTIME=disabled
KillSignal=SIGTERM
KillMode=mixed
TimeoutStopSec=60
SendSIGKILL=yes
Restart=on-failure
RestartSec=5
LimitNOFILE=65536
LimitCORE=infinity

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now survng.service
sudo systemctl --no-pager --full status survng.service
curl -fsS http://127.0.0.1:8088/api/health
```

SurvNG refuses to listen on the network while sign-in and API tokens are
both off; step 5 turned sign-in on. The stop commands release the cameras'
ONVIF subscriptions before shutdown. What each setting does is in
[docs/operations.md](docs/operations.md).

The repository's `deploy/survng.service` is a reference unit that runs as
root from `/root/SurvNG`; new installs should use the unit above.

## 9. Open SurvNG and create the administrator

Open `http://SERVER-IP:8088/survng/`. SurvNG asks you to **Create the
administrator**. From a browser on another computer it also asks for a
**Setup token**. Print it on the server:

```bash
sudo cat "$SURVNG_MEDIA_DIR/bootstrap.token"
```

Keep port 8088 on your LAN or VPN; to reach SurvNG from the internet, use a
reverse proxy as described in [Reverse proxy](docs/guide/reverse-proxy.md).
Then follow [Getting started](docs/guide/getting-started.md) to add your
first camera.

## 10. Optional: Intel GPU

OpenVINO on the GPU needs a current Intel driver stack. Ubuntu 24.04's own
packages may be older than OpenVINO expects; Intel's instructions are at
[Ubuntu graphics packages](https://dgpu-docs.intel.com/installation-guides/installing-packages-from-the-intel-ppa.html).
Do not install `intel-i915-dkms` on a Proxmox kernel.

```bash
ls -l /dev/dri
sudo -u survng "$SURVNG_ROOT/.venv/bin/python" -c \
  'from openvino import Core; print(Core().available_devices)'
ffmpeg -hide_banner -hwaccels
```

OpenVINO should list `CPU` and `GPU`. Then choose `GPU` under **Admin →
Detection → OpenVINO Device**; video decoding is under **Admin → Server**,
tab **Custom**, **Hardware Acceleration** (see
[docs/operations.md](docs/operations.md#hardware-acceleration)).

To install the newer Intel packages (this stops SurvNG and ends with a
reboot):

```bash
sudo systemctl stop survng.service
sudo apt-get update
sudo apt-get install -y software-properties-common
sudo add-apt-repository -y ppa:kobuk-team/intel-graphics
sudo apt-get update
sudo apt-get install -y \
  intel-opencl-icd libze-intel-gpu1 libze1 clinfo \
  intel-media-va-driver-non-free libmfx-gen1.2 libvpl2 libvpl-tools vainfo
sudo -u survng mv "$SURVNG_ROOT/.cache/openvino" \
  "$SURVNG_ROOT/.cache/openvino-before-intel-$(date +%Y%m%d-%H%M%S)" 2>/dev/null || true
sudo reboot
```

After the reboot:

```bash
clinfo -l
vainfo --display drm --device /dev/dri/renderD128
sudo systemctl start survng.service
curl -fsS http://127.0.0.1:8088/api/health
```

## 11. Check that it works

```bash
curl -fsS http://127.0.0.1:8088/api/health
journalctl -u survng.service -n 100 --no-pager
sudo "$SURVNG_ROOT/survngctl" status | head -40
```

Confirm that each camera shows on **Live**, that **Timeline** fills with
recordings, and that walking past a camera creates an incident. Then open
**Admin → Health** and check cameras, detection, ONVIF and MQTT (if used),
and that every media location is online and writable.

## 12. Upgrade

Before moving to v3.0, stop all SurvNG writers and verify a consistent
backup (step 13). Startup migrates the main database to schema 6 and the
recording index to schema 2. Older writers cannot use the upgraded files.

Select `v3.0` as the update branch. For a shell upgrade, first set
`SURVNG_GIT_BRANCH=v3.0` and confirm the checkout is clean.

**Admin → Server → Check for Updates** shows whether the selected **Update
branch** has new commits; **Update** fast-forwards the checkout, reinstalls
Python packages, rebuilds the web interface and restarts SurvNG. The checkout
must have no local changes. SurvNG restarts by exiting with status 75, and
systemd starts it again because of `Restart=on-failure` in the unit above, so
the `survng` user needs no extra permission. If the update reports that a
restart is required, run `sudo systemctl restart survng.service`. Details:
[Restarting from the web interface](docs/operations.md#restarting-from-the-web-interface).

To upgrade from a shell instead (Git, pip and npm as `survng`, the restart as
root):

```bash
cd "$SURVNG_ROOT"
sudo -u survng git status --short
# Confirm the checkout is clean before continuing.
if ! sudo -u survng git config --get-all remote.origin.fetch | grep -Fxq \
    -e '+refs/heads/*:refs/remotes/origin/*' \
    -e "+refs/heads/${SURVNG_GIT_BRANCH}:refs/remotes/origin/${SURVNG_GIT_BRANCH}"; then
  sudo -u survng git remote set-branches --add origin "$SURVNG_GIT_BRANCH"
fi
sudo -u survng git fetch origin
sudo systemctl stop survng.service
sudo -u survng git switch "$SURVNG_GIT_BRANCH"
sudo -u survng git merge --ff-only "origin/$SURVNG_GIT_BRANCH"
sudo -u survng "$SURVNG_ROOT/.venv/bin/pip" install -r requirements.txt
sudo -u survng bash -lc "cd '$SURVNG_ROOT/frontend' && npm ci --no-audit --no-fund && npm run build"
sudo -u survng "$SURVNG_ROOT/.venv/bin/python" -m survng.app.homekit_build --if-present
sudo systemctl restart survng.service
curl -fsS http://127.0.0.1:8088/api/health
```

`scripts/update-from-git.sh` does the same for an install that runs as root.

### Python dependency conflicts after an upgrade

An upgrade can leave extra packages in the server's virtual environment.
If `pip check` reports that `transformers` requires older versions of
`tokenizers` or `huggingface-hub`, check which packages depend on it.

```bash
sudo -u survng "$SURVNG_ROOT/.venv/bin/python" -m pip check
sudo -u survng "$SURVNG_ROOT/.venv/bin/python" -m pip show transformers
```

SurvNG does not require `transformers`. If `Required-by` is empty and no
local tools use it, remove it and verify the environment. Keep the versions
of `tokenizers` and `huggingface-hub` specified in `requirements.lock`.

```bash
sudo -u survng "$SURVNG_ROOT/.venv/bin/python" -m pip uninstall transformers
sudo -u survng "$SURVNG_ROOT/.venv/bin/python" -m pip check
```

## 13. Back up

```bash
sudo systemctl stop survng.service
sudo tar -C "$SURVNG_ROOT" -czf /root/survng-native-config.tgz config.json secrets.json secrets.key
sudo tar -C /var/lib/survng -czf /root/survng-native-state.tgz database recording-index go2rtc.yaml
# Back up the matching media volumes and verify the set before restarting.
sudo systemctl start survng.service
```

Store the archives somewhere encrypted: they contain `secrets.key` and the
camera passwords in `go2rtc.yaml`. Models can be downloaded again.
While stopped, preserve every media volume including recordings, snapshots
and volume identities. The two archives above cover configuration and
local state for the paths in this guide.

`volume-identity.sqlite3` in `/var/lib/survng/database` (in the state archive)
pairs each media location with the `.survng-volume` file on its disk.
Restore it together with the other databases. If they come back without
it, SurvNG defers new recordings and cleanup on the locations they
reference until each volume is verified. See
[Verifying mounted media](docs/storage.md#verifying-mounted-media).

## 14. Roll back to an earlier commit

For a downgrade across schema versions, restore the matching configuration,
databases, sidecars, volume identities and media from before the upgrade
while stopped. Preserve any new recordings first.

```bash
sudo systemctl stop survng.service
cd "$SURVNG_ROOT"
sudo -u survng git log --oneline -5
# Restore the pre-upgrade set here if the schema changed.
sudo -u survng git checkout '<previous-sha>'
sudo -u survng "$SURVNG_ROOT/.venv/bin/pip" install -r requirements.txt
sudo -u survng bash -lc "cd '$SURVNG_ROOT/frontend' && npm ci --no-audit --no-fund && npm run build"
sudo systemctl start survng.service
```

Verify camera connectivity, storage and playback after restarting.

## Help

- In the app: **Help** in the navigation, or `http://SERVER-IP:8088/survng/help`.
- For a support request: **Admin → Diagnostics → Download support bundle**
  creates a redacted report you can share. See
  [docs/operations.md](docs/operations.md#support-bundle).
- `survngctl status` and the other host tools are described in
  [docs/operations.md](docs/operations.md).
