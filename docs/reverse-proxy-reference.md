# Reverse proxy reference

This page holds the configuration details behind the [Reverse proxy](guide/reverse-proxy.md) guide page: trusted-proxy rules, the headers SurvNG reads, an nginx example, and how to bind and firewall SurvNG. Sign-in, sessions and the open-bind check are in [Access and security reference](access-security.md).

## Trusted proxies

| Interface label | Configuration key | Default | Meaning |
| --- | --- | --- | --- |
| **Trusted reverse proxies** (Admin → Users & Access → Trusted proxies) | `proxy.trusted_proxies` | `["127.0.0.1", "::1"]` | IP addresses or CIDR ranges whose forwarded headers SurvNG honours |

- Entries are single addresses or CIDR ranges, one per line (commas also work). `*` is rejected: it would let any client claim HTTPS or forge its address.
- The list is applied when saved, without a restart.
- When the connecting peer is not in the list, SurvNG ignores `X-Forwarded-Proto` and `X-Forwarded-For` and uses the TCP peer address and the connection's own scheme.

### Headers SurvNG reads from a trusted proxy

| Header | Used for |
| --- | --- |
| `X-Forwarded-Proto` | `https` makes SurvNG treat the request as secure: the session cookie gets `Secure`, and responses carry `Strict-Transport-Security: max-age=31536000; includeSubDomains` |
| `X-Forwarded-For` | The client address used for sign-in rate limits, the first-administrator setup-token check, and the session list |

SurvNG walks `X-Forwarded-For` from the right and takes the first address that is not a trusted proxy, so a client cannot choose its address by prepending a forged value. If any hop is malformed, the header is ignored. If every hop is trusted, the leftmost value is used.

### Origin check

An `/api/` request or WebSocket that carries an `Origin` header must come from an allowed origin, or it is refused (HTTP 403, or WebSocket close 1008). Requests without `Origin`, such as `curl` or Home Assistant, pass unless the browser marks them cross-site. SurvNG derives the allowed origin from the request's `Host` and its (trusted) scheme. If people reach SurvNG at a public origin that differs from the `Host` SurvNG receives, set the environment variable `SURVNG_TRUSTED_ORIGINS` to a comma-separated list of origins, for example `https://survng.example.com`. When it is set, it replaces the `Host`-derived origin. Leave it unset when the proxy passes the public `Host` through, as the example below does.

## nginx example

This assumes the public site `https://survng.example.com/survng/`, the default base path `/survng`, and nginx on the same computer as SurvNG. For nginx on another computer, change `proxy_pass` to SurvNG's private address, for example `http://192.168.1.20:8088`.

```nginx
map $http_upgrade $connection_upgrade {
    default upgrade;
    ''      close;
}

server {
    listen 80;
    listen [::]:80;
    server_name survng.example.com;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl http2;
    listen [::]:443 ssl http2;
    server_name survng.example.com;

    ssl_certificate     /etc/letsencrypt/live/survng.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/survng.example.com/privkey.pem;

    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;

    location = /survng {
        return 301 /survng/;
    }

    location /survng/ {
        proxy_pass http://127.0.0.1:8088;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Real-IP $remote_addr;
        # Replace any client-supplied value.
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $connection_upgrade;
        proxy_buffering off;
        proxy_read_timeout 3600s;
        client_max_body_size 4m;
    }
}
```

Notes:

- No path on `proxy_pass`: nginx forwards `/survng/...` unchanged and SurvNG strips its base path itself.
- `Upgrade` and `Connection` are needed for live-view WebSockets. `proxy_buffering off` and the long read timeout keep live video and event streams from stalling.
- SurvNG cannot redirect HTTP to HTTPS when it only sees plain HTTP from the proxy, so the proxy does it (the port 80 server above).
- Let `Clear-Site-Data` through. SurvNG sends it on sign-out; nginx passes it by default. Do not add `proxy_hide_header Clear-Site-Data`, and check that a CDN in front does not strip it.
- Keep the `Authorization` header out of access logs. nginx's default log format does not record it; do not add it.
- To serve SurvNG at the site root, set **Web Base Path** (Admin → Server, `base_path`) to empty, save, and use `location /` with the same directives.
- Caddy, Traefik and other proxies need the same behaviour: forward `Host`, set `X-Forwarded-Proto` and `X-Forwarded-For`, allow WebSocket upgrades, and do not buffer responses.

## Binding and firewall

SurvNG listens on the address given by `--host` (default `0.0.0.0`) and `--port` (default `8088`). The packaged systemd unit and the Docker image both use `--host 0.0.0.0 --port 8088`.

| Proxy location | SurvNG listen address | Firewall |
| --- | --- | --- |
| Same computer | `--host 127.0.0.1` | Nothing to open for SurvNG; nothing off the computer can reach 8088 |
| Another computer | `--host 0.0.0.0` or the LAN interface | Allow 8088 only from the proxy's address |

The Docker Compose file runs SurvNG with host networking, so it listens on the host's interfaces like a native install and the same rows apply; to bind it to loopback, override the container command with `--host 127.0.0.1`. A proxy in a bridge-networked container reaches SurvNG from the Docker bridge, so list that network (often `172.16.0.0/12`) in **Trusted reverse proxies**.

For a same-computer proxy with the systemd unit, change `--host 0.0.0.0` to `--host 127.0.0.1` in the unit and reload systemd. For a proxy on another computer, for example with `ufw`:

```text
ufw allow from 192.168.1.10 to any port 8088 proto tcp
ufw deny 8088
```

Replace `192.168.1.10` with the proxy's address and list that same address in **Trusted reverse proxies**. Never forward 8088 from the internet.

## Built-in HTTPS instead of a proxy

SurvNG can terminate TLS itself (Admin → Users & Access → HTTPS certificates). This suits a home network with a self-signed certificate. For the internet, prefer a proxy with a publicly trusted certificate. See [Access and security reference](access-security.md#built-in-https).

## API tokens and bots through the proxy

Bearer-token clients (Home Assistant, Grok Bot via `POST /survng/api/mcp`) use the same `location`. Use a `read` token for anything reachable from the internet, and keep `camera:control` and `admin` tokens off public bots. See [Integrations reference](integrations-reference.md#grok-bot-mcp).
