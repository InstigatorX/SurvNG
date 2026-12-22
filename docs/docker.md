# Docker deployment

This page covers running SurvNG in Docker after installation: networking,
configuration and passwords, the bundled go2rtc, image tags, upgrades and
backups, and Docker inside an LXC. Installation steps are in
[README.install.docker.md](https://github.com/InstigatorX/SurvNG/blob/HEAD/README.install.docker.md).
The image contents, volumes, models, building and moving a native install are
in [docker/README.md](https://github.com/InstigatorX/SurvNG/blob/HEAD/docker/README.md).
Start options, environment variables and `survngctl` are in
[Operations](operations.md).

## Networking

The service uses host networking, so cameras, ONVIF events, go2rtc, MQTT and
VPN routes behave as they would for a native install, and port 8088 opens on
the host itself. On Docker Desktop, remove `network_mode: host` from
`compose.yaml` and publish the port instead:

```yaml
ports:
  - "8088:8088"
```

Camera discovery and event callbacks can behave differently behind Docker
Desktop's virtual machine, so use Linux host networking for a recorder.

Keep port 8088 on your LAN or VPN. To reach SurvNG from the internet, put a
reverse proxy with HTTPS in front of it: see [Reverse proxy](guide/reverse-proxy.md).

## Configuration and passwords

On first start the entrypoint creates `/config/config.json` from the image's
starter configuration: no cameras, detection and MQTT off, and browser sign-in
on with no users. The first visit therefore asks you to create the
administrator. A browser that is not on the server itself must also enter the
setup token from `bootstrap.token` in the recording directory (`/media` in the
container); the file is removed once the administrator exists.

Passwords for cameras, MQTT, AI providers, API tokens and sign-in are stored
encrypted (AES-GCM) in `/config/secrets.json`, with the key in
`/config/secrets.key`; `config.json` holds placeholders. All three files are
mode `0600`. `SURVNG_SECRETS_PATH` and `SURVNG_SECRETS_KEY_PATH` move them.
Back the three files up together and only to an encrypted destination:
without `secrets.key` the passwords cannot be read. Do not put passwords in
`.env`; environment variables are easy to read through container inspection.

FFmpeg receives its input URL on the command line, which a privileged user on
the host can read. Keep camera passwords out of SurvNG's stream URLs: define
the camera in `go2rtc.yaml` and give SurvNG the local restream URL. SurvNG
logs a warning when a stream URL contains a password.

The build context and image exclude `config.json`, `.env`, `docker-data/`,
`runtime/`, databases, keys, certificates and model files (see
`.dockerignore`). Never publish an image made with `docker commit` from a
running container.

## Bundled go2rtc

The image includes go2rtc 1.9.15. On first start the entrypoint copies a
starter `/config/go2rtc.yaml` and starts go2rtc before SurvNG. With host
networking:

| Listener | Address | Purpose |
| --- | --- | --- |
| API | `127.0.0.1:1984` | SurvNG reads stream information here |
| RTSP | `127.0.0.1:8554` | Restreams for SurvNG: `rtsp://127.0.0.1:8554/<stream_name>` |
| WebRTC | `:8555` | Browser live view, proxied through SurvNG |

The RTSP listener stays on loopback because RTSP has no SurvNG sign-in. If
your `go2rtc.yaml` has `listen: ":8554"`, RTSP is reachable from the network
without sign-in; change it to `127.0.0.1:8554` and restart. If another device
needs RTSP, set up go2rtc's own authentication before widening the address.

Set `SURVNG_GO2RTC=0` when an external go2rtc already provides the streams;
`SURVNG_GO2RTC_CONFIG` moves the configuration file. If the bundled go2rtc
exits, the entrypoint stops SurvNG too, so Docker restarts both.

## Health check

The container health check (`docker/healthcheck.py`) calls `/api/health`
over HTTP, then HTTPS. What it does and does not check is in
[Operations](operations.md#health-check).

## Image tags

The [Docker publishing workflow](https://github.com/InstigatorX/SurvNG/blob/v3.0/.github/workflows/docker-publish-v3.yml)
runs daily and accepts manual runs on the `v3.0` branch. The `v3.1` branch
publishes only the model installer, when a push changes something it is built
from or by a manual run. The images are in `ghcr.io/instigatorx/survng`.

| Tag | Contents |
| --- | --- |
| `v3.0-intel` | SurvNG runtime with Intel GPU support |
| `v3.0-model-installer` | Tool for downloading and preparing models |
| `v3.1-model-installer` | The same tool for v3.1, which installs no ReID models; the default of `scripts/install-docker-models.sh` |

The Intel image also runs without a GPU. The CPU-only `runtime` target is not
published; build it from a checkout (`docker compose build`) if you want it.
Pulling needs read access to the package when it is private
(`docker login ghcr.io`).

## Upgrades

Before upgrading to v3.0, stop all writers and verify a consistent backup
including the matching media. Startup migrates the main database and
recording index. Set the image to `ghcr.io/instigatorx/survng:v3.0-intel`
and use the same Compose files as the original installation.

```bash
cd /opt/survng
docker compose pull
docker compose up -d --remove-orphans
```

Configuration, databases, models and recordings stay on the host.
Pin a build by setting `image:` to `ghcr.io/instigatorx/survng@sha256:<digest>`
using the digest from the registry. To downgrade across schema versions,
preserve new recordings, then restore the pre-upgrade state and matching
media while stopped before starting the old image.

With a Git checkout, `scripts/update-from-git.sh` pulls and rebuilds the
running deployment with its Compose files. **Admin → Server → Update** works
in a container only when you mount an update script into it and point
`SURVNG_UPDATE_HELPER` at it; otherwise upgrade from the host.

## Backups

Stop SurvNG, or use a SQLite-aware backup, before copying `/config` and
`/data`:

```bash
docker compose down
sudo tar -C /var/lib/survng -czf /root/survng-state-backup.tgz config data
# Back up the matching media volumes and verify the set before restarting.
docker compose up -d
```

`docker compose down` keeps bind-mounted data; never add `-v` unless you mean
to delete volumes. The archive covers `/config` and `/data`. For an upgrade,
back up every media volume including snapshots and volume identities while
the service is stopped.

`volume-identity.sqlite3` in `/data/database` (in the archive)
pairs each media location with the `.survng-volume` file on its disk.
Restore it together with the other databases. If they come back without
it, SurvNG defers new recordings and cleanup on the locations they
reference until each volume is verified. See
[Verifying mounted media](storage.md#verifying-mounted-media).

## Stopping

Docker allows 60 seconds (`stop_grace_period`). The entrypoint releases ONVIF
subscriptions as described in [Operations](operations.md#stopping), then stops
SurvNG and, after it, go2rtc. Avoid `docker kill`, which skips this.

**Restart Server** and **Restart with HTTPS** also stop SurvNG gracefully;
it exits with status 75 and the entrypoint exits with it. The
`restart: unless-stopped` policy in `compose.yaml` starts the container
again. A container started without a restart policy stays stopped.
See [Restarting from the web interface](operations.md#restarting-from-the-web-interface).

## Docker inside an LXC

Proxmox recommends a virtual machine rather than an LXC for Docker. An LXC
that runs Docker needs at least the `nesting=1,keyctl=1` features; on the
Proxmox host, replacing `CTID`:

```bash
pct config CTID
pct set CTID -features nesting=1,keyctl=1
```

First check Docker itself inside the LXC:

```bash
docker run --rm hello-world
```

If Docker says it cannot load or apply the `docker-default` AppArmor profile,
the outer host does not allow nested AppArmor. Two workarounds exist:

- Running: add `compose.lxc.yaml` (or the paste-in guide's LXC override). It sets `apparmor=unconfined` for the SurvNG container only. The LXC boundary and `no-new-privileges` remain, but isolation is weaker than in a VM.
- Building: Docker's built-in builder fails the same way, and `security_opt` does not reach it. Use `scripts/docker-build-lxc.sh`, or build on another machine and load the image, as described in [docker/README.md](https://github.com/InstigatorX/SurvNG/blob/HEAD/docker/README.md#build-the-image). Then start with `up -d --no-build`.

The model installer needs the same treatment: pass `--lxc` to
`install-docker-models.sh`, or `--security-opt apparmor=unconfined` to
`docker run`.
