# HTTPS built in

BOSS serves plain HTTP on `127.0.0.1` by default. That is right for a laptop install: nothing leaves the machine. To let your team reach Mission Control and the API from other machines, BOSS can run its own TLS proxy, a bundled [Caddy](https://caddyserver.com) (`caddy:2.8.4-alpine`, pinned), so you don't have to set one up yourself.

It is off until you turn it on, and the console and API behind it stay on loopback.

## Turn it on

Pick the name people will type, point DNS or a hosts entry at the install machine, and install with that origin and `--tls`:

```bash
./install.sh --dir "$PWD" --console-origin https://console.example --tls
```

A private IP works too: `--console-origin https://192.0.2.10 --tls`.

You then get:

| Listener | Address | Behind it |
|---|---|---|
| Mission Control | `https://console.example` (the origin's port, 443 by default) | the console on `web:3000` |
| API for remote clients | `https://console.example:8443` | the API on `api:8000` |

`--tls-bind ADDRESS` chooses the interface the HTTPS ports are published on (default `0.0.0.0`). `--tls-api-port N` moves the API port, and `--tls-api-port 0` turns it off. Remote CLI and MCP clients then use `BOSS_API_URL=https://console.example:8443`; see [Call the API from another machine](remote-api.md).

## Certificates

**Local certificate authority (`--tls`).** Caddy issues the certificate from its own local authority (`tls internal`) and renews it. The authority lives in the `boss_community_tls_data` volume, so it survives upgrades. Nothing is fetched from the internet.

### Trust the local certificate

Browsers warn until they trust the local root. Copy it off the install machine:

```bash
docker compose $(bash scripts/install/compose_files.sh .) --env-file .env \
  cp tls-proxy:/data/caddy/pki/authorities/local/root.crt ./boss-local-root.crt
```

Then install `boss-local-root.crt` on each device, or push it through your usual device management. Check its fingerprint on both ends before you trust it.

**Your own certificate (`--tls-cert`, `--tls-key`).** Use a certificate from your company CA or any public CA:

```bash
./install.sh --dir "$PWD" --console-origin https://console.example \
  --tls-cert /etc/ssl/boss/fullchain.pem --tls-key /etc/ssl/boss/privkey.pem
```

The files are mounted read-only, not copied. Keep the key at mode 0600. After a renewal replaces them, run `boss stop` then `boss start` (or `./install.sh` again). The certificate must cover the origin's host name.

## What the proxy does

- It serves HTTPS only. Port 80 is not published, so there is no redirect listener.
- It sets `Host`, `X-Forwarded-Host`, `X-Forwarded-Proto` and `X-Forwarded-For` to fixed values on every request and never passes a client's own values through. The console and API believe only this proxy ([Deploy on your domain](hostname.md#using-nginx) explains why).
- It sends `Strict-Transport-Security` for the console.
- It runs read-only, with all capabilities dropped except binding its ports, and `no-new-privileges`. The admin API is off.
- The settings live in `.env` as `BOSS_TLS`, `BOSS_TLS_CERT_FILE`, `BOSS_TLS_KEY_FILE`, `BOSS_TLS_BIND` and `BOSS_TLS_API_PORT`. `scripts/install/compose_files.sh` writes the proxy's config into `.boss/tls/` and `.boss/tls-proxy.compose.yml` from them on every lifecycle command (`boss`, upgrade, rollback, remote update), so edit `.env`, not those files.

Reruns and upgrades keep your TLS settings unless you pass a TLS flag. `--no-tls` turns the proxy off again.

## Warnings for plain HTTP

The installer (on every install and upgrade) and `boss doctor` warn when a BOSS listener is published beyond loopback over plain HTTP:

- `BOSS_API_BIND` (the `--api-bind` flag) set to anything but loopback, without TLS.
- `BOSS_PREVIEW_BIND` set to anything but loopback, without TLS.
- Either one still published in plain HTTP beside the TLS proxy. Set it back to `127.0.0.1` and use the HTTPS port.

These are warnings, not refusals, because you may run your own TLS proxy in front instead ([Deploy on your domain](hostname.md)). Mission Control's own port always stays on `127.0.0.1`.

## Limits

- The Postgres hop inside Compose is still plain, on the Compose network of one host (THREAT_MODEL R9).
- Previews are not proxied. They stay on loopback unless you publish them, and if you do, the warning above applies.
- For a certificate from a public ACME CA, get it with your usual tooling and pass it with `--tls-cert`/`--tls-key`.
