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
- When SurvNG cannot recover from a failure in-process, or an administrator asks it to restart, it stops and exits with status `75`. systemd (`Restart=on-failure`) and Docker (`restart: unless-stopped`) then start it again; see [Restarting from the web interface](#restarting-from-the-web-interface).

## Restarting from the web interface

**Restart Server** and **Update** under **Admin → Server**, and **Restart with
HTTPS** under **Admin → Users & Access → HTTPS certificates**, restart
SurvNG without running `systemctl` or any other command. SurvNG releases
the cameras' ONVIF subscriptions, waits a second, stops gracefully and exits
with status `75`.
Whatever supervises it must then start it again: systemd with
`Restart=on-failure` (the units in the install guides and
`deploy/survng.service`), or a Docker restart policy such as
`restart: unless-stopped` (as in `compose.yaml`). This works with the
installer's non-root `survng` service user; no `sudo` or polkit rule is
needed.

SurvNG restarts itself only when both of these hold:

- It was started with `python -m survng.app`. Uvicorn started directly, or with `--reload`, cannot be stopped this way.
- A supervisor is declared or detected. The shipped systemd units set `SURVNG_SUPERVISED=1`. Otherwise SurvNG must be the process a systemd unit started (`INVOCATION_ID` with a matching `SYSTEMD_EXEC_PID`, or a parent that is PID 1 on older systemd), or run in a container (`/.dockerenv`, `/run/.containerenv`, a `container` variable or Kubernetes' `KUBERNETES_SERVICE_HOST`) whose PID 1 is SurvNG, its parent or its grandparent, as with the image's `tini` and entrypoint. A SurvNG started from a `docker exec`, `kubectl exec` or other shell is not supervised. `SURVNG_SUPERVISED` overrides the detection.

Otherwise `POST /api/system/restart` and `POST /api/tls/apply` answer `409`
with what to do instead, and nothing changes. On a Git checkout, **Update**
is not offered when it would change the code: the status says that updating
from here is unavailable, and why. Detection cannot tell whether a container
has a restart policy: a container started without one stays stopped after a
restart.

If an update is installed but SurvNG does not restart (the restart request
failed, or SurvNG was still restarting after 5 minutes), the update status
becomes `restart_required` and the message says why and asks for a restart
of SurvNG to finish the update (for example from its service manager, or
**Restart Server** once the reason is gone). That status does not block a
later update.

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
| `SURVNG_SUPERVISED` | server | `1`, `true`, `yes` or `on`: something starts SurvNG again after it exits (supervisord, runit, a container whose init is further up the process tree), so **Restart Server**, **Update** and **Restart with HTTPS** may restart it. The shipped systemd units set it to `1`. `0`, `false`, `no` or `off`: never restart from the web interface. Unset or any other value: detect; see [Restarting from the web interface](#restarting-from-the-web-interface). |
| `SURVNG_REPO_ROOT` | server | Git checkout used by **Check for Updates** under **Admin → Server**. |
| `SURVNG_UPDATE_HELPER` | server | Executable that **Update** runs instead of updating the checkout itself. Used to update a container install from a host-mounted script. |
| `SURVNG_GIT_SHA` | server | Commit shown as the running version when there is no checkout, for example in an image. |
| `SURVNG_HOMEKIT_NODE` | HomeKit build | Node.js 24 or 26 executable for the HomeKit worker. |
| `SURVNG_HOMEKIT_AUTO_BUILD` | server | `0` stops SurvNG from building the HomeKit worker by itself. |
| `OPENVINO_TELEMETRY_OPTOUT` | server, model installer | SurvNG sets this to `1` unless it is already set, which stops OpenVINO from reporting usage to Google Analytics. Set it to `0` to allow that reporting. OpenVINO treats only the exact value `1` as off. |
| `SURVNG_UID`, `SURVNG_GID` | container | User and group the server runs as. Both zero or both non-zero. |
| `SURVNG_VIDEO_GID`, `SURVNG_RENDER_GID` | container | Host `video` and `render` group IDs, for `/dev/dri` access. |
| `SURVNG_GO2RTC` | container | `0` skips the bundled go2rtc. Default `1`. |
| `SURVNG_GO2RTC_CONFIG` | container | go2rtc configuration path. Default `/config/go2rtc.yaml`. |
| `SURVNG_CONFIG_DIR`, `SURVNG_DATA_DIR`, `SURVNG_MEDIA_DIR`, `SURVNG_MODELS_DIR` | `compose.yaml` | Host directories mounted at `/config`, `/data`, `/media` and `/models`. |

The systemd unit and `compose.yaml` also set `MALLOC_ARENA_MAX=4`,
`MALLOC_MMAP_THRESHOLD_=1048576`, `OPENBLAS_NUM_THREADS=1`,
`OPENCV_FOR_THREADS_NUM=1` and `OPENCV_OPENCL_RUNTIME=disabled`. They limit memory held by decoder threads,
return freed video frames to the system, avoid idle numeric thread pools, and
keep OpenCV from opening the GPU. SurvNG also defaults
`OPENCV_FOR_THREADS_NUM` to `1` itself when it is unset, so an installation whose
unit predates the setting is covered; set another value to override it.

## Local status: survngctl

`survngctl status` prints a read-only JSON snapshot of the running process:
effective settings and tracking capacity, cameras, detector, resources,
storage, databases, and recent log lines. It reads an owner-only Unix socket,
so it works only on the server, as root or the service user. It leaves out
passwords, tokens, keys, stream URLs and raw error text, and it cannot change
anything.

The server listens on `--observability-socket`, then
`SURVNG_OBSERVABILITY_SOCKET`, then `/run/survng/observability.sock` when it
runs as root, then `$XDG_RUNTIME_DIR/survng/observability.sock`, then
`/tmp/survng-<uid>/observability.sock`. The systemd install sets
`/run/survng/observability.sock`.

`survngctl` looks for the socket in this order: `--socket`, then
`SURVNG_OBSERVABILITY_SOCKET`, then `/run/survng/observability.sock` when it
runs as root or that file exists and is visible to it (so
`sudo -u survng survngctl status` works without setting the variable), then
`$XDG_RUNTIME_DIR/survng/observability.sock`, then
`/tmp/survng-<uid>/observability.sock`.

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

**Hardware Acceleration** applies to work on recordings, including the
encoding of clips and exports. Live capture for motion and detection always
decodes in software, whatever the setting. Where the table names a method,
SurvNG tries it on the first `/dev/dri/renderD*` device and falls back to
software when it is unavailable or fails.

| Work | `auto` | `vaapi` | `qsv` |
| --- | --- | --- | --- |
| Incident clips | VA-API; QSV only when VA-API is unavailable | VA-API | QSV |
| Recording exports | VA-API, then QSV | VA-API | QSV |
| Timeline preview strips of large (main-stream) recordings, and single frames | VA-API | VA-API | VA-API |
| Evidence frames read from recordings | software | VA-API | QSV (VA-API when frames are resized) |

`off` uses software everywhere. Preview strips of small (sub-stream)
recordings always decode in software. After a hardware failure, preview
strips and single frames use software for a while before trying the GPU
again.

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
