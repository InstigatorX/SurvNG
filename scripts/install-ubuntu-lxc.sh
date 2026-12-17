#!/usr/bin/env bash
# Install SurvNG as a systemd service on a fresh Ubuntu or Debian LXC.
#
# Prerequisite: a root shell with systemd and a network connection.
# The survng user, packages, checkout, config, go2rtc, and unit are created
# here. Nothing else is expected to exist. Debian 12's default Python is too
# old; Debian 13 and Ubuntu 24.04 supply Python 3.12 or newer.
#
#   curl -fsSL https://raw.githubusercontent.com/InstigatorX/SurvNG/v3.0/scripts/install-ubuntu-lxc.sh | bash
#   bash scripts/install-ubuntu-lxc.sh --gpu --media-dir /srv/survng/media
set -euo pipefail

SURVNG_UID="${SURVNG_UID:-1500}"
SURVNG_GID="${SURVNG_GID:-1500}"
SURVNG_TZ="${SURVNG_TZ:-America/New_York}"
SURVNG_ROOT="${SURVNG_ROOT:-/opt/survng}"
SURVNG_MEDIA_DIR="${SURVNG_MEDIA_DIR:-/srv/survng/media}"
SURVNG_GIT_URL="${SURVNG_GIT_URL:-https://github.com/InstigatorX/SurvNG.git}"
SURVNG_GIT_BRANCH="${SURVNG_GIT_BRANCH:-v3.0}"
DEVICE="CPU"
SKIP_MODELS=0
SKIP_GO2RTC=0
SKIP_START=0
ENABLE_SIGN_IN=0

GO2RTC_VERSION="1.9.15"
GO2RTC_SHA256="20b46c6910734cb05ecefb234066f36868ff19b42ba1418a7a32e13a3e035712"

usage() {
  cat <<'EOF'
Usage: install-ubuntu-lxc.sh [options]

Install SurvNG from Git onto a fresh Ubuntu or Debian LXC and start survng.service.
Run as root. The script creates the survng user. The service does not run as root.
Debian 13 or Ubuntu 24.04 is required. Debian 12 ships Python 3.11.

Options:
  --uid N            survng uid (default: 1500, or $SURVNG_UID)
  --gid N            survng gid (default: 1500, or $SURVNG_GID)
  --tz ZONE          Service timezone (default: America/New_York)
  --root PATH        Checkout directory (default: /opt/survng)
  --media-dir PATH   Recording and snapshot storage (default: /srv/survng/media)
  --url URL          Git remote (default: https://github.com/InstigatorX/SurvNG.git)
  --branch REF       Branch or tag to check out (default: v3.0)
  --gpu              Install models for an Intel GPU and require /dev/dri
  --skip-models      Boot with detection off
  --skip-go2rtc      Do not install the local go2rtc restreamer
  --no-start         Write the unit but do not start it
  --enable-sign-in   Turn on browser sign-in in an existing config.json
                     (a new config.json always has sign-in on)
  -h, --help         Show this help
EOF
}

log() { printf '==> %s\n' "$*"; }
die() { printf 'survng-install: %s\n' "$*" >&2; exit 1; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --uid) SURVNG_UID="$2"; shift 2 ;;
    --gid) SURVNG_GID="$2"; shift 2 ;;
    --tz) SURVNG_TZ="$2"; shift 2 ;;
    --root) SURVNG_ROOT="$2"; shift 2 ;;
    --media-dir) SURVNG_MEDIA_DIR="$2"; shift 2 ;;
    --url) SURVNG_GIT_URL="$2"; shift 2 ;;
    --branch) SURVNG_GIT_BRANCH="$2"; shift 2 ;;
    --gpu) DEVICE="GPU"; shift ;;
    --skip-models) SKIP_MODELS=1; shift ;;
    --skip-go2rtc) SKIP_GO2RTC=1; shift ;;
    --no-start) SKIP_START=1; shift ;;
    --enable-sign-in) ENABLE_SIGN_IN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option: $1" ;;
  esac
done

[[ "$(id -u)" -eq 0 ]] || die "run this script as root"
[[ "$SURVNG_UID" != "0" && "$SURVNG_GID" != "0" ]] || die "refusing to install SurvNG as uid 0 or gid 0"
[[ "$SURVNG_UID" =~ ^[0-9]+$ && "$SURVNG_GID" =~ ^[0-9]+$ ]] || die "uid and gid must be numeric"
[[ -d /run/systemd/system ]] || die "systemd is not running. Use a Debian or Ubuntu LXC template with systemd."

if [[ -r /etc/os-release ]]; then
  # shellcheck disable=SC1091
  . /etc/os-release
fi
# Ubuntu ships /etc/debian_version too. Match the family instead of requiring ID=ubuntu.
if [[ ! -f /etc/debian_version ]]; then
  die "Debian and Ubuntu are supported. This system reports ID=${ID:-unknown} and has no /etc/debian_version."
fi
log "Detected ${PRETTY_NAME:-${ID:-debian}}"

if command -v docker >/dev/null 2>&1; then
  if docker ps --format '{{.Names}}' 2>/dev/null | grep -qx 'survng'; then
    die "Docker container survng is running on port 8088. Stop it first: docker stop survng"
  fi
fi

as_survng() { runuser -u survng -- "$@"; }

log "Installing host packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y \
  ca-certificates curl gnupg sudo git python3 python3-venv python3-pip \
  ffmpeg pkg-config build-essential \
  libgl1 libglib2.0-0 libgomp1

python_is_new_enough() {
  "$1" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)'
}

PYTHON_BIN=""
if python_is_new_enough python3; then
  PYTHON_BIN="python3"
else
  log "Default python3 is older than 3.12; looking for a newer package"
  for pkg in python3.13 python3.12; do
    if apt-cache show "$pkg" >/dev/null 2>&1; then
      apt-get install -y "$pkg" "${pkg}-venv"
    fi
  done
  for candidate in python3.13 python3.12 python3; do
    if command -v "$candidate" >/dev/null 2>&1 && python_is_new_enough "$candidate"; then
      PYTHON_BIN="$candidate"
      break
    fi
  done
fi
if [[ -z "$PYTHON_BIN" ]]; then
  die "Python 3.12 or newer is required. Debian 12 ships Python 3.11; use Debian 13 (or Ubuntu 24.04)."
fi
log "Using $($PYTHON_BIN -c 'import sys; print(sys.version.split()[0])') ($PYTHON_BIN)"

# The web interface build needs Node.js 22.12 or newer. The optional HomeKit
# worker needs Node.js 24 or 26.
node_is_new_enough() {
  command -v node >/dev/null 2>&1 \
    && node -e 'const [a, b] = process.versions.node.split(".").map(Number); process.exit(a > 22 || (a === 22 && b >= 12) ? 0 : 1)'
}
if ! node_is_new_enough; then
  log "Installing Node.js 26"
  curl -fsSL https://deb.nodesource.com/setup_26.x | bash -
  apt-get install -y nodejs
fi
node_is_new_enough || die "Node.js 22.12 or newer is required"

if [[ "$DEVICE" == "GPU" && ! -d /dev/dri ]]; then
  die "--gpu needs /dev/dri inside this LXC. Pass the host GPU through, or omit --gpu."
fi

if getent passwd survng >/dev/null; then
  log "Using the existing survng account"
else
  log "Creating the survng user (it is not expected to exist on a fresh LXC)"
fi
if getent group survng >/dev/null; then
  existing_gid="$(getent group survng | cut -d: -f3)"
  [[ "$existing_gid" == "$SURVNG_GID" ]] || die "group survng exists with gid $existing_gid, not $SURVNG_GID"
elif getent group "$SURVNG_GID" >/dev/null; then
  die "gid $SURVNG_GID is already in use. Pass a free --gid."
else
  groupadd --system --gid "$SURVNG_GID" survng
fi

if getent passwd survng >/dev/null; then
  existing_uid="$(id -u survng)"
  [[ "$existing_uid" == "$SURVNG_UID" ]] || die "user survng exists with uid $existing_uid, not $SURVNG_UID"
elif getent passwd "$SURVNG_UID" >/dev/null; then
  die "uid $SURVNG_UID is already in use. Pass a free --uid."
else
  useradd --system --uid "$SURVNG_UID" --gid survng \
    --home-dir /var/lib/survng --create-home \
    --shell /usr/sbin/nologin survng
fi

id survng >/dev/null || die "the survng user was not created"
getent group video >/dev/null && usermod -aG video survng || true
getent group render >/dev/null && usermod -aG render survng || true
log "survng is $(id survng)"

mkdir -p "$SURVNG_ROOT" "$SURVNG_MEDIA_DIR" /var/lib/survng
chown survng:survng "$SURVNG_ROOT" "$SURVNG_MEDIA_DIR" /var/lib/survng
chmod 700 /var/lib/survng

config_path="$SURVNG_ROOT/config.json"

# survng.app refuses to listen on 0.0.0.0 while browser sign-in and API tokens
# are both off. A SURVNG_ALLOW_OPEN_BIND value set in a drop-in for
# survng.service counts; the installer never sets it.
unit_open_bind="$(systemctl show --property=Environment --value survng.service 2>/dev/null \
  | tr ' ' '\n' | sed -n 's/^SURVNG_ALLOW_OPEN_BIND=//p' | tail -n 1 || true)"

# $1 is an extra choice to list, or empty.
sign_in_refusal() {
  printf '%s\n' "browser sign-in and API tokens are both off in $config_path, so SurvNG would refuse to start." \
    "Choose one, then run this script again:" \
    "  - re-run with --enable-sign-in; the next visit asks you to create the administrator"
  if [[ -n "$1" ]]; then
    printf '  - %s\n' "$1"
  fi
  printf '%s\n' "  - or, on an isolated lab network only, run 'systemctl edit survng.service' and add" \
    "    [Service]" \
    "    Environment=SURVNG_ALLOW_OPEN_BIND=1"
}

# An earlier install may have left sign-in off. Read its config.json before the
# checkout, packages and web interface change, so a refusal leaves the running
# install as it was. The check after the build loads the config with the new
# code and stays the authoritative one.
if [[ -f "$config_path" && "$ENABLE_SIGN_IN" -eq 0 ]]; then
  log "Checking sign-in settings in $config_path"
  preflight_status=0
  "$PYTHON_BIN" -I - "$config_path" "$unit_open_bind" <<'PREFLIGHT_SIGN_IN' || preflight_status=$?
import json
import sys

path, open_bind = sys.argv[1], sys.argv[2]
try:
    with open(path, encoding="utf-8") as handle:
        raw = json.load(handle)
except (OSError, ValueError) as exc:
    print(f"config.json cannot be read: {exc}", file=sys.stderr)
    raise SystemExit(2)
if not isinstance(raw, dict):
    print("config.json does not hold a JSON object", file=sys.stderr)
    raise SystemExit(2)

OFF = {"", "0", "false", "f", "no", "n", "off"}


def section_enabled(name):
    # Anything but a clear "off" passes here; load_config decides later.
    section = raw.get(name)
    if not isinstance(section, dict):
        return False
    value = section.get("enabled", False)
    if isinstance(value, str):
        return value.strip().lower() not in OFF
    return bool(value)


if section_enabled("web_auth") or section_enabled("api_auth"):
    raise SystemExit(0)
if open_bind.strip().lower() in {"1", "true", "yes", "on"}:
    raise SystemExit(0)
raise SystemExit(3)
PREFLIGHT_SIGN_IN
  case "$preflight_status" in
    0) ;;
    3) die "$(sign_in_refusal "or turn on sign-in in Admin > Users & Access while SurvNG is still running")
Nothing was changed: the checkout, Python packages, web interface and survng.service are as they were." ;;
    *) die "could not read $config_path (see the message above). Nothing was changed." ;;
  esac
fi

log "Checking out $SURVNG_GIT_BRANCH"
if [[ ! -d "$SURVNG_ROOT/.git" ]]; then
  as_survng git clone --branch "$SURVNG_GIT_BRANCH" --single-branch \
    "$SURVNG_GIT_URL" "$SURVNG_ROOT"
else
  if [[ -n "$(as_survng git -C "$SURVNG_ROOT" status --porcelain --untracked-files=no)" ]]; then
    die "tracked changes in $SURVNG_ROOT. Commit or stash them before re-running."
  fi
  # A checkout cloned with --single-branch fetches only its first branch or
  # tag. Add the requested branch to the fetch list so it can be checked out.
  if as_survng git -C "$SURVNG_ROOT" ls-remote --exit-code --heads origin "$SURVNG_GIT_BRANCH" >/dev/null; then
    if ! as_survng git -C "$SURVNG_ROOT" config --get-all remote.origin.fetch \
      | grep -Fx -e '+refs/heads/*:refs/remotes/origin/*' \
          -e "+refs/heads/${SURVNG_GIT_BRANCH}:refs/remotes/origin/${SURVNG_GIT_BRANCH}" >/dev/null; then
      as_survng git -C "$SURVNG_ROOT" remote set-branches --add origin "$SURVNG_GIT_BRANCH"
    fi
  fi
  as_survng git -C "$SURVNG_ROOT" fetch --prune --tags origin
  as_survng git -C "$SURVNG_ROOT" checkout "$SURVNG_GIT_BRANCH"
  if as_survng git -C "$SURVNG_ROOT" show-ref --verify --quiet "refs/heads/$SURVNG_GIT_BRANCH"; then
    as_survng git -C "$SURVNG_ROOT" pull --ff-only origin "$SURVNG_GIT_BRANCH"
  fi
fi
chown -R survng:survng "$SURVNG_ROOT"

log "Building the virtualenv and frontend"
if [[ ! -x "$SURVNG_ROOT/.venv/bin/python" ]]; then
  as_survng "$PYTHON_BIN" -m venv "$SURVNG_ROOT/.venv"
fi
as_survng "$SURVNG_ROOT/.venv/bin/pip" install --upgrade pip
as_survng "$SURVNG_ROOT/.venv/bin/pip" install -r "$SURVNG_ROOT/requirements.txt"
as_survng bash -lc "cd '$SURVNG_ROOT/frontend' && npm ci --no-audit --no-fund && npm run build"

new_config=0
if [[ ! -f "$config_path" ]]; then
  log "Writing $config_path"
  as_survng env PYTHONPATH="$SURVNG_ROOT" "$SURVNG_ROOT/.venv/bin/python" -m survng.app.config_init \
    --template "$SURVNG_ROOT/config.example.json" --config "$config_path" \
    --storage-dir "$SURVNG_MEDIA_DIR" --ffmpeg-path /usr/bin/ffmpeg
  new_config=1
fi
chown survng:survng "$config_path"
chmod 600 "$config_path"

# A new config gets sign-in on and its databases under /var/lib/survng. Every
# config is loaded with the new code and checked against the bind policy
# before the unit is replaced, so a running install is not left with a
# service that cannot start.
log "Loading $config_path with the new code"
config_status=0
as_survng env PYTHONPATH="$SURVNG_ROOT" SURVNG_ALLOW_OPEN_BIND="$unit_open_bind" \
  "$SURVNG_ROOT/.venv/bin/python" - "$config_path" "$new_config" "$ENABLE_SIGN_IN" <<'PREPARE_CONFIG' || config_status=$?
import json
import os
import sys

from survng.app.bind_policy import assert_network_bind_allowed
from survng.app.config import load_config

path, new_config, enable_sign_in = sys.argv[1], sys.argv[2] == "1", sys.argv[3] == "1"
with open(path, encoding="utf-8") as handle:
    original = handle.read()
config = json.loads(original)
if new_config:
    config["database_dir"] = "/var/lib/survng/database"
    config["recording_index_dir"] = "/var/lib/survng/recording-index"
if new_config or enable_sign_in:
    config.setdefault("web_auth", {})["enabled"] = True


def write(text):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(path, 0o600)


changed = config != json.loads(original)
if changed:
    write(json.dumps(config, indent=2) + "\n")
    print("Turned on browser sign-in in", path)
try:
    loaded = load_config(path)
except Exception as exc:  # report any config the service could not load
    if changed:
        write(original)
        print("Left", path, "unchanged", file=sys.stderr)
    print(f"config.json cannot be loaded: {exc}", file=sys.stderr)
    raise SystemExit(2)
try:
    assert_network_bind_allowed("0.0.0.0", loaded)
except SystemExit as exc:
    print(exc, file=sys.stderr)
    raise SystemExit(3)
PREPARE_CONFIG
case "$config_status" in
  0) ;;
  3) die "$(sign_in_refusal "")
The checkout, Python packages and web interface were already updated; survng.service was not changed. A SurvNG that is still running may already serve the new web interface, and runs the new code once it restarts." ;;
  *) die "could not load $config_path (see the message above).
The checkout, Python packages and web interface were already updated; survng.service was not changed. A SurvNG that is still running may already serve the new web interface, and runs the new code once it restarts." ;;
esac

if [[ "$SKIP_GO2RTC" -eq 0 ]]; then
  log "Installing go2rtc $GO2RTC_VERSION"
  tmp_go2rtc="$(mktemp)"
  curl -fsSL -o "$tmp_go2rtc" \
    "https://github.com/AlexxIT/go2rtc/releases/download/v${GO2RTC_VERSION}/go2rtc_linux_amd64"
  printf '%s  %s\n' "$GO2RTC_SHA256" "$tmp_go2rtc" | sha256sum -c -
  install -m 755 "$tmp_go2rtc" /usr/local/bin/go2rtc
  rm -f "$tmp_go2rtc"

  go2rtc_config="/var/lib/survng/go2rtc.yaml"
  if [[ ! -f "$go2rtc_config" ]]; then
    as_survng tee "$go2rtc_config" >/dev/null <<'EOF'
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
  fi
  chown survng:survng "$go2rtc_config"
  chmod 600 "$go2rtc_config"

  tee /etc/systemd/system/go2rtc.service >/dev/null <<EOF
[Unit]
Description=go2rtc restreamer for SurvNG
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=survng
Group=survng
NoNewPrivileges=true
ExecStart=/usr/local/bin/go2rtc -config ${go2rtc_config}
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable --now go2rtc.service
fi

if [[ "$SKIP_MODELS" -eq 0 ]]; then
  log "Installing detection models for $DEVICE"
  as_survng mkdir -p "$SURVNG_ROOT/models"
  as_survng env \
    SURVNG_MODELS_DIR="$SURVNG_ROOT/models" \
    SURVNG_CONFIG_DIR="$SURVNG_ROOT" \
    SURVNG_HOST_CONFIG_PATH="$config_path" \
    "$SURVNG_ROOT/scripts/install-docker-models.sh" \
      --native --device "$DEVICE" --python "$SURVNG_ROOT/.venv/bin/python"
  as_survng "$SURVNG_ROOT/.venv/bin/python" - "$SURVNG_ROOT" <<'PY'
import os, sys
from pathlib import Path
root = Path(sys.argv[1])
models = str(root / "models")
path = root / "config.json"
text = path.read_text().replace('"/models/', f'"{models}/')
text = text.replace('"/data/openvino-cache"', f'"{root / "runtime" / "openvino-cache"}"')
path.write_text(text)
os.chmod(path, 0o600)
(root / "runtime" / "openvino-cache").mkdir(parents=True, exist_ok=True)
print("Rewrote model paths in", path)
PY
fi

after_go2rtc=""
if [[ "$SKIP_GO2RTC" -eq 0 ]]; then
  after_go2rtc=" go2rtc.service"
fi

log "Installing survng.service"
tee /etc/systemd/system/survng.service >/dev/null <<EOF
[Unit]
Description=SurvNG network video recorder
Wants=network-online.target
After=network-online.target${after_go2rtc}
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
Environment=OPENCV_FOR_THREADS_NUM=1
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

systemctl daemon-reload
systemctl enable survng.service

# Built-in HTTPS (tls.enabled) serves HTTPS only, on tls.port or 8088.
config_view="$(as_survng "$SURVNG_ROOT/.venv/bin/python" - "$config_path" "$SURVNG_ROOT" <<'PY'
import json, os, sys
with open(sys.argv[1], encoding="utf-8") as handle:
    config = json.load(handle)
tls = config.get("tls") or {}
print("https" if tls.get("enabled") else "http")
print(int(tls.get("port") or 8088))
print(os.path.join(sys.argv[2], config.get("storage_dir") or "survng/storage"))
PY
)" || die "could not read the listen address from $config_path"
web_scheme="$(sed -n 1p <<<"$config_view")"
web_port="$(sed -n 2p <<<"$config_view")"
storage_dir="$(sed -n 3p <<<"$config_view")"
[[ "$web_scheme" =~ ^https?$ && "$web_port" =~ ^[0-9]+$ && -n "$storage_dir" ]] \
  || die "could not read the listen address from $config_path"
health_url="${web_scheme}://127.0.0.1:${web_port}/api/health"
curl_health=(curl -fsS)
if [[ "$web_scheme" == "https" ]]; then
  # A self-signed certificate is expected; this only checks that SurvNG answers.
  curl_health+=(-k)
fi
token_path="${storage_dir}/bootstrap.token"

if [[ "$SKIP_START" -eq 0 ]]; then
  log "Starting SurvNG"
  systemctl restart survng.service
  ok=0
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12; do
    if "${curl_health[@]}" "$health_url" >/dev/null; then
      ok=1
      break
    fi
    sleep 2
  done
  if [[ "$ok" -ne 1 ]]; then
    systemctl --no-pager --full status survng.service >&2 || true
    journalctl -u survng.service -n 80 --no-pager >&2 || true
    die "SurvNG did not answer $health_url"
  fi
  "${curl_health[@]}" "$health_url"
  printf '\n'
fi

log "SurvNG is installed at $SURVNG_ROOT"
printf 'Open %s://<this-lxc-ip>:%s/survng/\n' "$web_scheme" "$web_port"
if [[ "$web_scheme" == "https" ]]; then
  printf 'A self-signed certificate makes the browser warn you until you trust it.\n'
fi
if [[ -f "$token_path" ]]; then
  printf 'SurvNG asks you to create the first administrator. From a browser on another\n'
  printf 'computer it also asks for a Setup token. Print it on this server with:\n'
  printf '  sudo cat %s\n' "$token_path"
else
  printf 'If SurvNG asks for a Setup token when you create the first administrator,\n'
  printf 'print it on this server with:\n'
  printf '  sudo cat %s\n' "$token_path"
fi
if [[ "$SKIP_GO2RTC" -eq 0 ]]; then
  printf 'Add camera streams in /var/lib/survng/go2rtc.yaml, then use rtsp://127.0.0.1:8554/<name>\n'
fi
