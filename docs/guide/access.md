# Access

**Access** covers who can open SurvNG in a browser and whether the console is served over HTTPS.

Sign-in is optional in the saved config, but SurvNG **refuses to listen on a remote-facing address** (`0.0.0.0`, LAN IPs, etc.) while both browser sign-in and API authentication are off. Use `--host 127.0.0.1`, turn sign-in (or an API token) on, or set `SURVNG_ALLOW_OPEN_BIND=1` only on a trusted lab network.

## Roles

| Role | Can do |
| --- | --- |
| **Admin** | Everything in the browser, including cameras, detection, storage, users, and HTTPS |
| **Viewer** | Live, Property, Incidents, Timeline, Exports, Search, and People. Admin and the assistant are hidden. Property placement and imagery download stay with Admin |

Home Assistant and other automations still use **API tokens** under [Integrations](integrations.md). Those bearer tokens are separate from browser users.

## Turn on sign-in

1. Open **Admin → Access**.
2. Enable **Require sign-in for the browser console**.
3. **Save settings**.
4. If no users exist yet, SurvNG asks you to **create the administrator**. Otherwise, sign in with an existing account.

You can also add Admin and Viewer accounts on the Access page before enabling sign-in. User create, role, password, and delete still apply immediately; requiring sign-in and session length wait for Save.

The next visit shows the sign-in screen. Sessions stay on the device as an HTTP-only cookie for the number of days set under **Session length** (default 14). Changing that length and saving applies to the next sign-in.

To go back to an open LAN console, turn off **Require sign-in** and Save, then demote or delete accounts. Deleting the last administrator also turns sign-in off. While sign-in is required, the last administrator cannot be changed to Viewer.

Passwords are stored as scrypt hashes. SurvNG never writes the password itself into `config.json`. Changing a password signs out that user’s other browsers.

## Sign-out and cached pictures

To keep the incident gallery fast, the browser keeps incident thumbnails and observation snapshots whose address names the picture's file version, and shows them again **for up to 30 days** without asking SurvNG. Those copies are private to the browser profile; shared proxies are told not to keep them. Other incident pictures are checked with SurvNG on every use, and some recording and face images are kept for up to a day.

**Sign out** removes the session cookie and tells the browser to empty its HTTP cache for the SurvNG address (`Clear-Site-Data: "cache"`), then reloads the page. The cache is also emptied when you terminate your own session under **Admin → Access → Sessions**, or delete your own account. A browser whose session was ended elsewhere also empties it: an administrator may have terminated it from another browser or removed the user, or a password change may have signed it out. This happens the next time that browser contacts SurvNG, when it is sent to the sign-in screen and its leftover session cookie is removed. Sign-out clears only the cache, not cookies or saved browser storage: those belong to the whole address, so clearing them would also sign you out of other applications served from the same host under another path and reset per-browser settings such as theme, text size and font. Emptying the cache does affect other applications on the same host and port: their cached files are fetched again.

Browsers act on `Clear-Site-Data` only over **HTTPS** or on `localhost`. Over plain HTTP from another computer, sign-out still ends the session, but pictures already in the cache stay there until they expire. Pictures also stay cached, for at most 30 days, when a session simply expires (the cookie then expires with it, so SurvNG cannot tell that browser), or when a browser whose session was ended elsewhere never contacts SurvNG again. Support for `Clear-Site-Data` depends on the browser and its version; older browsers ignore it, and the 30-day limit still applies. On a shared computer, use HTTPS and sign out, or use a private window.

## Internet and nginx

Sign-in must be on before the port is public. SurvNG trusts `X-Forwarded-Proto` and `X-Forwarded-For` only from the addresses in **Trusted reverse proxies** (default: this computer’s localhost). If nginx is on another server, list that server’s IP there, and do not bind SurvNG to loopback.

Full nginx config, Docker networks, firewall, and the first-admin **setup token**: [Reverse proxy](reverse-proxy.md).

## HTTPS

SurvNG can serve the UI over TLS without a reverse proxy.

1. Set a **hostname** such as `survng.local` or the server’s LAN DNS name.
2. **Generate self-signed** for a private LAN, or **upload** a PEM certificate and private key from your CA (files or pasted PEM text).
3. Enable **Serve SurvNG over HTTPS**.
4. **Restart with HTTPS**. The process reads the stored certificate on startup.

A self-signed certificate will warn in the browser until you trust it. That is expected on a home LAN.

Start SurvNG with `python -m survng.app` (or the packaged systemd/Docker command) so TLS settings are applied. Plain `uvicorn survng.app.main:app` does not attach the certificate files.

## Related

- [Admin](admin.md)
- [Integrations](integrations.md)
- [HTTP API](api.md)
