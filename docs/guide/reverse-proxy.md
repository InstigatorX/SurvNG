# Reverse proxy

A reverse proxy is a web server, such as nginx or Caddy, that sits in front of SurvNG. Use one when you want to reach SurvNG from the internet: it provides a proper HTTPS certificate and is the only thing exposed to the outside.

## The safe default

Out of the box, SurvNG is meant for your home network only. Do not forward SurvNG's own port (8088) on your router. If you only need SurvNG at home, or you can use a VPN to reach home, you do not need a reverse proxy at all; [Access](access.md#serve-survng-over-https) shows how to turn on HTTPS directly.

## Before you open anything to the internet

1. Turn on sign-in and create an administrator, as described in [Access](access.md#turn-on-sign-in). Without sign-in, anyone who finds the address can watch your cameras and change settings.
2. Choose a name for SurvNG, such as `survng.example.com`, and point it at your home connection.
3. Get a certificate for that name. Most reverse proxies can do this for you with Let's Encrypt.

## Set it up

1. Install the reverse proxy. Putting it on the same computer as SurvNG is simplest.
2. Configure it to pass `https://survng.example.com/survng/` to SurvNG. A ready-made nginx configuration is in [Reverse proxy reference](../reverse-proxy-reference.md#nginx-example).
3. Make SurvNG reachable only by the proxy. On the same computer, start SurvNG on the local address `127.0.0.1`. On another computer, allow port 8088 only from the proxy with a firewall. [Reverse proxy reference](../reverse-proxy-reference.md#binding-and-firewall) shows both.
4. Tell SurvNG to trust the proxy. Open **Admin → Users & Access → Trusted proxies** and list the proxy's address, one per line (see the table below).
5. Click **Save changes**. It applies at once.
6. On your router, forward only ports 443 and 80 to the proxy.
7. Open `https://survng.example.com/survng/` from outside your home, for example on a phone with Wi-Fi off, and sign in.

| Where the proxy runs | What to list in Trusted proxies |
| --- | --- |
| On the SurvNG computer | Leave the default, `127.0.0.1` and `::1` |
| In Docker next to SurvNG | The Docker network, often `172.16.0.0/12` |
| On another computer | That computer's address on your network |

## Why the trust list matters

The proxy tells SurvNG who the visitor really is and that the visit used HTTPS. SurvNG believes that only from addresses in **Trusted proxies**, because anyone else could fake it. If the list is wrong, sign-in still works, but SurvNG cannot tell visitors apart. Repeated wrong passwords from one person can block sign-in for everyone for a while, and your browser may send your sign-in over an unencrypted connection.

## Tips

- If SurvNG lives at the top of the site (`https://survng.example.com/`) instead of under `/survng/`, clear **Web Base Path** under **Admin → Server** and save.
- Home Assistant and bots that use API tokens can use the same address. Give those tokens the smallest permission they need; see [Integrations](integrations.md).
- Keep the proxy and SurvNG up to date.

More detail: [Reverse proxy reference](../reverse-proxy-reference.md) and [Access and security reference](../access-security.md).
