# Access and security reference

This page covers browser sign-in, roles and API scopes, the network-binding check, the first-administrator setup token, built-in HTTPS, and how sign-out clears cached pictures. It supports the [Access](guide/access.md) guide page. Reverse-proxy headers and the trusted-proxy list are in [Reverse proxy reference](reverse-proxy-reference.md); API tokens are in [Integrations reference](integrations-reference.md#api-tokens).

## Settings

| Interface label | Configuration key | Default | Meaning |
| --- | --- | --- | --- |
| **Require sign-in for the browser console** | `web_auth.enabled` | `false` | Browser sessions are required for the console and API |
| **Session length (days)** | `web_auth.session_days` | `14` (1–365) | Lifetime of new sessions |
| Users list | `web_auth.users` | empty | Local accounts; managed in Admin, not by hand |
| **Require API authentication** (Admin → Integrations → API Tokens) | `api_auth.enabled` | `false` | Bearer tokens are required; cannot be on without a token |
| **Serve SurvNG over HTTPS** | `tls.enabled` | `false` | Terminate TLS in SurvNG; applied at restart |
| **Hostname** | `tls.hostname` | empty | Name used for a generated self-signed certificate |
| **TLS port** | `tls.port` | `0` | Listen port while HTTPS is on; `0` keeps the `--port` value |

Sign-in, user and session changes apply without a restart. Usernames are 3–64 characters and start with a letter; passwords need at least 8 characters. Sign-in cannot be saved as enabled with users but no administrator.

Password hashes, the session signing key and API-token hashes are stored in the encrypted secrets sidecar, not in `config.json` (see [Current-only compatibility](current-only.md)).

## Network binding

`python -m survng.app` refuses to start when it would listen on a non-loopback address while both `web_auth.enabled` and `api_auth.enabled` are false. Loopback means `127.0.0.1`, `::1` or `localhost`; any other address or hostname, including `0.0.0.0`, counts as remote.

To start anyway, set `SURVNG_ALLOW_OPEN_BIND` to `1`, `true`, `yes` or `on`. Do this only on an isolated, trusted lab network. The Docker Compose file passes this variable through from the host environment; it is empty by default.

The check, and built-in TLS, run only through `python -m survng.app`, which the Docker image, the unit written by `scripts/install-ubuntu-lxc.sh` and `deploy/survng.service` use. Starting the app directly with `uvicorn survng.app.main:app` skips both. A unit that still starts `.venv/bin/uvicorn survng.app.main:app` gets them when its `ExecStart` is changed to `.venv/bin/python -m survng.app` (same directory and arguments) and systemd is reloaded. Turn on sign-in or API tokens first, or the service refuses to start.

A new `config.json` written by `scripts/install-ubuntu-lxc.sh` has `web_auth.enabled` set to `true`. On an existing configuration, the script reads `config.json` before it updates the checkout, the Python packages and the web interface, and stops if SurvNG would refuse to start. It checks the rule again with the new code before it replaces the unit. `--enable-sign-in` sets `web_auth.enabled` to `true` instead of stopping. A `SURVNG_ALLOW_OPEN_BIND` value in a systemd drop-in for `survng.service` counts in that check. The script never sets it.

## Roles and API scopes

Browser roles map to API scopes: **Admin** has `admin`, **Viewer** has `read`. API tokens carry one or more scopes. `admin` includes every other scope.

| Request | Scope needed |
| --- | --- |
| `GET /api/health`, `GET /api/auth/session`, `POST /api/auth/login`, `POST /api/auth/logout`, `POST /api/auth/bootstrap`; HomeKit encoder-node routes (`GET`/`POST /api/homekit/enroll/{token}`, `POST /api/homekit/nodes/sync`, `/media`, `/snapshot`; `GET /api/homekit/nodes/releases`, `/agent`, `/ffmpeg`, `/runtime`), which check their own one-time enrollment token or node secret | None |
| Other `GET` requests | `read` |
| `POST /api/semantic-search`, `/visual`, `/visual-frame` (queries only) | `read` |
| `POST /api/incidents/{id}/analysis` (starts analysis of a server-chosen window, once) | `read` |
| Camera start/stop, recording and detection switches, per-camera and zone notification switches, `PUT /api/incident-notifications` | `camera:control` |
| Everything else that changes state | `admin` |
| `/api/logs`, `/api/support-bundle`, `/api/config/changes`, `/api/tls*`, `/api/speech/segments*`, `/api/face-capture*`, `/api/face-groups*`, `/api/face-people*`, other `/api/homekit*`, other `/api/auth/*` | `admin`, even for `GET` |

A request without credentials gets 401 when authentication is on; a credential without the scope gets 403.

## Sessions

- The session cookie `survng_session` is `HttpOnly`, `SameSite=Lax`, `Secure` when the request is HTTPS (directly or through a trusted proxy), and scoped to the web base path.
- State-changing requests made with a session cookie must echo the `survng_csrf` cookie in the `X-SurvNG-CSRF` header. Login and bootstrap are exempt.
- Changing a user's password ends that user's other sessions. Ending a session in **Sessions** revokes it; revocations survive a restart.
- While sign-in is required and another administrator exists, you cannot delete your own account. Deleting the last administrator turns sign-in off. The last administrator cannot be demoted while sign-in is on.

### Sign-in rate limit

Within a 15-minute window, 8 failed attempts for one username (case-insensitive) from one client address, or 20 failed attempts in total from one client address, block further attempts with HTTP 429 until older failures age out. The client address comes from the trusted-proxy rules.

### Password hashing

Passwords are hashed with scrypt (N = 2^14, r = 8, p = 1, 32-byte key). Stored hashes with parameters above N = 2^16, r = 16, p = 4, a 64-byte key or a 64-byte salt are rejected.

## First administrator

When sign-in is enabled and no user exists, SurvNG writes a random setup token to `{storage_dir}/bootstrap.token` (mode 0600) and logs the path. A client whose address is loopback may create the first administrator without it; every other client must supply it. The file is deleted once a user exists or sign-in is turned off. With the Docker image, `storage_dir` is `/media`, so the file is at the host's media directory (`SURVNG_MEDIA_DIR`, default `/srv/survng/media`).

Behind a reverse proxy on the same computer, the proxy's address is loopback. Keep it in **Proxy addresses** (Admin → Users & Access → Trusted proxies) so SurvNG sees the real client address and still asks remote clients for the token.

## Built-in HTTPS

Certificates live in `{storage_dir}/tls/` as `fullchain.pem` and `privkey.pem`. **Generate self-signed** creates a certificate for **Hostname**; uploads accept PEM files or pasted PEM text up to 256 KB each, and a full chain is accepted. The certificate and key are checked as a pair before they are stored. HTTPS starts at the next start of `python -m survng.app`. **Restart with HTTPS** restarts SurvNG the way **Restart Server** does, through its supervisor (see [Restarting from the web interface](operations.md#restarting-from-the-web-interface)); when SurvNG cannot restart itself it answers 409 and the page shows why. The page then waits up to 2 minutes for the restarted server and reloads. When the scheme or port changes, it shows the new address (`https://` and the **TLS port**) as a link while it waits, and opens it once a request from the page reaches that address. A browser does not show a certificate warning for such a request, it just fails, and it blocks `http://` requests from an `https://` page. So with a certificate the browser does not trust yet, such as a self-signed one, or when turning HTTPS off, the page cannot open the new address by itself: once the old address stops answering it says to open the link, and to accept the certificate warning there. With HTTPS turned off while the page is open on the TLS port, it cannot know the plain HTTP port, so if the wait runs out it asks you to open SurvNG with `http://` on that port. While HTTPS is on, the port serves HTTPS only. A process started with plain `uvicorn` ignores these settings and keeps serving HTTP (see [Network binding](#network-binding)).

## Security headers

Every response carries `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`, `X-Frame-Options: SAMEORIGIN` and a `Permissions-Policy` that denies camera, microphone and geolocation. `/api/` responses are `Cache-Control: no-store` unless the route sets its own caching. HTTPS responses carry `Strict-Transport-Security: max-age=31536000; includeSubDomains`.

## Sign-out and the browser cache

Incident thumbnails and observation snapshots whose URL names the file version (`s=`) are served with `Cache-Control: private, max-age=2592000, immutable`, so the browser reuses them for up to 30 days without asking SurvNG. Other incident pictures are revalidated on each use; some recording and face images are cached for up to a day. `private` keeps shared proxies from storing them.

SurvNG answers with `Clear-Site-Data: "cache"` when a browser:

- signs out;
- ends its own session under **Sessions**;
- deletes its own account; or
- next reads its session after the session was ended elsewhere (terminated by an administrator, user deleted, or password changed). That response also removes the stale cookie.

Sign-out first leaves the page and stops its loads, then logs out and reloads. Only the HTTP cache is cleared, not cookies or local storage, because those belong to the whole origin and would also sign the user out of other applications on the same host and reset per-browser settings such as theme and font. Clearing the cache does refetch other applications' cached files on the same host and port.

Browsers act on `Clear-Site-Data` only over HTTPS or on `localhost`, and support varies by browser and version. Over plain HTTP from another computer, after a session simply expires, or when a browser whose session was ended never contacts SurvNG again, cached pictures remain until their 30 days expire.
