# HomeKit reference

This page lists HomeKit settings, ports, files, the worker build and encoder nodes. It supports the [HomeKit](guide/homekit.md) guide page. The HomeKit runtime is an experimental Node.js worker in `homekit-worker/`; its protocol notes, hardware acceptance status and encoder migration steps are in `homekit-worker/README.md` in the repository.

## Settings

Server settings are under **Admin → HomeKit**; per-camera settings are in the **HomeKit** panel of each camera's **Settings** tab. HomeKit settings apply on save without restarting camera workers.

| Interface label | Configuration key | Default | Meaning |
| --- | --- | --- | --- |
| **Enable HomeKit** | `homekit.enabled` | `false` | Runs the HomeKit worker; disabling keeps pairings |
| **Server LAN IPv4 address** | `homekit.bind` | empty | LAN IPv4 address HomeKit accessories listen on; loopback, multicast and `0.0.0.0` are rejected. Required when enabled |
| **Node.js executable** | `homekit.node_path` | `node` | Node.js 24 or 26 used to run the worker |
| **Streaming upload origin (optional)** | `homekit.ingest_origin` | empty | HTTPS origin (host and optional port only) that encoder nodes upload video to; empty uses the server's private LAN listener when available, otherwise the enrolled server URL |
| **Enable HomeKit for this camera** | `cameras[].homekit.enabled` | `false` | Publish this camera as a HomeKit accessory |
| **Allow software HEVC fallback** | `cameras[].homekit.allow_software_encoding` | `false` | Permit software HEVC when Intel QSV is unavailable |
| **Encoder** | `cameras[].homekit.encoder` | `local` | `local` (this server) or an enrolled encoder node ID |
| **Video source** | `cameras[].homekit.source` | `live` | `live` or `main` camera stream |
| **Include camera audio** | `cameras[].homekit.audio` | `false` | Include the source's audio |
| **Trigger HomeKit motion from object detection** | `cameras[].homekit.object_motion` | `false` | Qualifying object detections open or extend a ten-second HomeKit motion window. Requires detection on the camera. |
| **Minimum motion priority** | `cameras[].homekit.motion_min_priority` | `normal` (Medium) | `low` allows all incident priorities, `normal` allows Medium and High, and `high` allows only High. |
| **HomeKit port** (Connection details) | `cameras[].homekit.port` | `0` | HAP port; `0` picks a stable port from the camera ID in 52000–61999. An explicit port must be 1024 or higher and unique per camera |

## Network

Apple devices and the home hub connect to each camera's HAP port on the **Server LAN IPv4 address**. Allow those ports, and Bonjour (mDNS) discovery, between the Apple devices and the SurvNG server. Each camera is a separate accessory with its own setup code; the code and QR are shown for two minutes after **Pair with Apple Home**. Keep it out of issues and logs.

## Files

Pairing identities live in `{database_dir or storage_dir}/homekit/`. Back this directory up to keep pairings across a reinstall or move. **Reset pairing** deletes only the selected camera's identity.

## Worker build

The worker is built from `homekit-worker/` into `homekit-worker/.releases/current`. It needs Linux, Python 3.12 or later, Node.js 24 or 26, npm, `ffprobe`, and FFmpeg with `libx265`, `libopus`, AAC and MJPEG encoders.

- With HomeKit enabled or encoder nodes enrolled, SurvNG starts a background build at startup when the release is missing or stale. **Admin → HomeKit** shows progress and errors, with **Rebuild worker** or **Retry build**.
- The product updater rebuilds the worker when the installation has built it before.
- `SURVNG_HOMEKIT_AUTO_BUILD=0` turns automatic builds off. Build by hand with `python -m survng.app.homekit_build`, run in the SurvNG checkout as the service account.
- `SURVNG_HOMEKIT_NODE` names the Node.js 24 or 26 executable when `homekit.node_path` does not.
- A failed build leaves the previous release in place.

SurvNG supervises the worker; do not start it by hand alongside SurvNG.

## Encoding

Viewers and HomeKit Secure Video recording for the same video profile share one HEVC encoder. Intel QSV is used when it passes a startup test; software HEVC is used only for cameras that allow it. Available encoder capacity limits concurrent streams: when it is exhausted, a new viewer is refused rather than degrading others. Two-way audio (talkback) is not implemented.

## Encoder nodes

An encoder node is another Linux machine or container that encodes HomeKit video for assigned cameras; Apple devices still connect to the main server. **Add encoder** creates a one-time installer command that enrolls one node. Nodes check in with their own secret, report their encoder (Intel QSV or software HEVC) and version, and receive managed updates (**Sync now**). Nodes installed before managed updates need a one-time migration described in `homekit-worker/README.md`.

## API

All `/api/homekit/*` routes need the `admin` scope, except the node enrollment (`/api/homekit/enroll/{token}`), sync, media, snapshot, releases, agent, ffmpeg and runtime routes, which authenticate with the one-time enrollment token or the node secret. Main routes: `GET /api/homekit/status`, `POST /api/homekit/cameras/{id}/pairing`, `POST /api/homekit/cameras/{id}/reset-pairing`, `POST /api/homekit/worker/rebuild`, `POST /api/homekit/nodes` (create an installer), `DELETE /api/homekit/nodes/{node_id}`, `POST /api/homekit/nodes/{node_id}/resync`. See [HTTP API](http-api.md#property-speech-and-homekit).
