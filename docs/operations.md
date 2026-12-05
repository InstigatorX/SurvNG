# Operations

This page is for whoever runs the SurvNG server. It covers the start command
and its options, environment variables, the host-only status command, the
support bundle, and hardware acceleration. It supports the
[Admin](guide/admin.md) and [Troubleshooting](guide/troubleshooting.md) guide
pages. Installation steps are in the repository's
[README.install](https://github.com/InstigatorX/SurvNG/blob/HEAD/README.install);
container details are in [Docker deployment](docker.md).

## Start command

Start SurvNG with `python -m survng.app` from the checkout's virtualenv. The
container image, the unit written by `scripts/install-ubuntu-lxc.sh` (the same
unit as in README.install.systemd.md) and `deploy/survng.service` use it.

| Option | Default | Meaning |
| --- | --- | --- |
| `--host` | `0.0.0.0` | Listen address. `127.0.0.1` accepts local clients only. |
| `--port` | `8088` | Listen port. With HTTPS on, the **TLS port** setting can replace it; see [Access and security reference](access-security.md#settings). |
| `--loop` | `asyncio` | Uvicorn event loop. |
| `--timeout-graceful-shutdown` | `30` | Seconds Uvicorn waits for open connections when stopping. The image uses `45`. |
| `--observability-socket` | see below | Path of the local status socket read by `survngctl status`. |
| `--reload` | off | Development only: reload on code changes. |

This command does three things that starting Uvicorn directly
(`uvicorn survng.app.main:app`) does not:

- It applies the [network-binding check](access-security.md#network-binding).
- It serves [built-in HTTPS](access-security.md#built-in-https) when that is turned on.
- When SurvNG cannot recover from a failure in-process, it stops and exits with status `75`. systemd (`Restart=on-failure`) and Docker (`restart: unless-stopped`) then start it again.

## Stopping

Send `SIGUSR1` first, wait about a second, then send `SIGTERM`. `SIGUSR1`
releases the cameras' ONVIF PullPoint subscriptions, which some cameras allow
only a few of. The systemd units in the install guide do this with
`ExecStop`. The container entrypoint does the same when Docker stops the
container, within the 60-second `stop_grace_period`. Avoid `docker kill` and
`kill -9`: they skip that cleanup.

## Environment variables

| Variable | Used by | Meaning |
| --- | --- | --- |
| `SURVNG_CONFIG_PATH` | server, tools | Path of `config.json`. Default: `config.json` in the working directory. If set and the file is missing, startup fails. |
| `SURVNG_SECRETS_PATH` | server, tools | Encrypted secrets file. Default: `secrets.json` beside `config.json`. |
| `SURVNG_SECRETS_KEY_PATH` | server, tools | Key for the secrets file. Default: `secrets.key` beside the secrets file. |
| `SURVNG_OBSERVABILITY_SOCKET` | server, `survngctl` | Status socket path. |
| `SURVNG_ALLOW_OPEN_BIND` | start command | Allows a non-loopback listen address with sign-in and API tokens both off, for a trusted lab network only; see [Network binding](access-security.md#network-binding). |
| `SURVNG_TRUSTED_ORIGINS` | server | Browser origins allowed to call `/api/` and open WebSockets; see [Origin check](reverse-proxy-reference.md#origin-check). |
| `SURVNG_REPO_ROOT` | server | Git checkout used by **Check for Updates** under **Admin → Server**. |
| `SURVNG_UPDATE_HELPER` | server | Executable that **Update** runs instead of updating the checkout itself. Used to update a container install from a host-mounted script. |
| `SURVNG_GIT_SHA` | server | Commit shown as the running version when there is no checkout, for example in an image. |
| `SURVNG_HOMEKIT_NODE` | HomeKit build | Node.js 24 executable for the HomeKit worker. |
| `SURVNG_HOMEKIT_AUTO_BUILD` | server | `0` stops SurvNG from building the HomeKit worker by itself. |
| `SURVNG_UID`, `SURVNG_GID` | container | User and group the server runs as. Both zero or both non-zero. |
| `SURVNG_VIDEO_GID`, `SURVNG_RENDER_GID` | container | Host `video` and `render` group IDs, for `/dev/dri` access. |
| `SURVNG_GO2RTC` | container | `0` skips the bundled go2rtc. Default `1`. |
| `SURVNG_GO2RTC_CONFIG` | container | go2rtc configuration path. Default `/config/go2rtc.yaml`. |
| `SURVNG_CONFIG_DIR`, `SURVNG_DATA_DIR`, `SURVNG_MEDIA_DIR`, `SURVNG_MODELS_DIR` | `compose.yaml` | Host directories mounted at `/config`, `/data`, `/media` and `/models`. |

The systemd unit and `compose.yaml` also set `MALLOC_ARENA_MAX=16`,
`OPENBLAS_NUM_THREADS=1` and `OPENCV_OPENCL_RUNTIME=disabled`. They limit
memory held by decoder threads, avoid idle numeric thread pools, and keep
OpenCV from opening the GPU.

## Local status: survngctl

`survngctl status` prints a read-only JSON snapshot of the running process:
effective settings and tracking capacity, cameras, detector, resources,
storage, databases, and recent log lines. It reads an owner-only Unix socket,
so it works only on the server, as root or the service user. It leaves out
passwords, tokens, keys, stream URLs and raw error text, and it cannot change
anything.

The socket path is, in order: `--socket`, then `SURVNG_OBSERVABILITY_SOCKET`,
then `/run/survng/observability.sock` for root, then
`$XDG_RUNTIME_DIR/survng/observability.sock`, then
`/tmp/survng-<uid>/observability.sock`. The systemd install sets
`/run/survng/observability.sock`.

```bash
# Native install (root can read the service user's socket)
sudo /opt/survng/survngctl status
sudo /opt/survng/survngctl status --compact

# Container: run it as the same user as the server
docker exec -u survng survng python -m survng.ctl status
```

If the container runs with `SURVNG_UID=0`, leave out `-u survng`.
Options: `--socket PATH`, `--timeout SECONDS` (default `5`), `--compact`.
If the socket is missing, SurvNG is not running, the path differs, or the
service has not finished starting. A permission error means you are not root
or the service user.

## Support bundle

**Download support bundle** is on **Admin → Overview** and under **Admin →
Diagnostics**. It saves one JSON file to share when asking for help. It
contains the SurvNG version, runtime and camera health, a safe configuration
snapshot, up to 200 operational events from the last 24 hours, up to 50
diagnostic sessions, and up to 300 recent log lines.

It never contains recordings, snapshots, images, camera stream URLs,
passwords, API tokens, cookies, private keys or filesystem paths. Each
section is collected separately, so one failure does not stop the rest. The
file is capped at 4 MB; a larger bundle keeps only its manifest and system
summary and marks the other sections truncated. Administrators can also fetch
it from `GET /api/support-bundle`.

## Hardware acceleration

Video decoding and object detection are set separately.

| Setting | Where | Values | Default |
| --- | --- | --- | --- |
| Video decoding | **Admin → Server → Hardware Acceleration** (`hardware_acceleration`) | `auto`, `vaapi`, `qsv`, `off` | `auto` |
| Detection device | **Admin → Detection → OpenVINO Device** (`detector.device`) | `CPU`, `GPU`, `AUTO` | `CPU` |

Live capture uses hardware decoding only when a `/dev/dri/renderD*` device
exists and FFmpeg lists the method under `ffmpeg -hwaccels`. With `auto` it
tries Intel QSV, then VA-API, then software. `qsv` or `vaapi` tries that one,
then software. Recorded-frame decoding uses hardware only when `qsv` or
`vaapi` is selected; `auto` keeps it in software. `off` uses software
everywhere.

Passing `/dev/dri` to the container or adding the service user to the
`video` and `render` groups makes the GPU available; it does not move any
work onto it until you choose these settings. To check the host:

```bash
ls -l /dev/dri
ffmpeg -hide_banner -hwaccels
python -c 'from openvino import Core; print(Core().available_devices)'
```

OpenVINO should list `GPU` as well as `CPU` before you select `GPU`.

## Health check

`GET /api/health` needs no sign-in, so a supervisor can call it. It returns
`{"status": "ok"}` whenever the web server answers. It does not check cameras, FFmpeg, storage,
databases or models, so a slow camera or disk does not make Docker restart a
working server. Use **Admin → Health** for subsystem health.
