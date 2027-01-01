#!/usr/bin/env python3
"""BOSS's optional built-in TLS (THREAT_MODEL R9): a bundled Caddy in front of the console and API.

Off by default. HTTP on loopback stays the default for a localhost install. `./install.sh --tls`
(Caddy's own local certificate authority, `tls internal`) or `--tls-cert FILE --tls-key FILE`
(your certificate) turns it on, and these lines in the install's .env are the whole setting:

    BOSS_TLS=internal | files        empty or off: no proxy
    BOSS_TLS_CERT_FILE=/abs/cert.pem  files mode only: PEM chain and key on this machine
    BOSS_TLS_KEY_FILE=/abs/key.pem
    BOSS_TLS_BIND=0.0.0.0             the address the HTTPS ports are published on
    BOSS_TLS_API_PORT=8443            the API over TLS, for remote clients (0 turns it off)

The site address and the HTTPS port come from BOSS_CONSOLE_PUBLIC_ORIGIN (https://host[:port]),
which TLS mode requires: the console already checks every request against that origin.

scripts/install/compose_files.sh, the one compose-file resolver every lifecycle path uses, calls
`render`, which writes <install>/.boss/tls/Caddyfile and <install>/.boss/tls-proxy.compose.yml
from .env, so the proxy survives `boss`, upgrades, rollbacks and remote updates alike.

`warn-binds` prints one warning per BOSS listener published beyond loopback without TLS. The
installer calls it on every install and upgrade; `boss doctor` calls it too. It warns, it never
refuses: an operator may have their own TLS proxy in front.

Reads .env as data (never sourced). Python 3.11.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

# Pinned: an unpinned proxy image would change the thing that holds the TLS keys on any pull.
CADDY_IMAGE = "caddy:2.8.4-alpine"
OVERLAY_NAME = "tls-proxy.compose.yml"
SERVICE = "tls-proxy"
DATA_VOLUME = "boss_community_tls_data"
DEFAULT_API_TLS_PORT = 8443
MODES = ("off", "internal", "files")


class TLSConfigError(ValueError):
    """A TLS setting in .env that cannot be served. The message says which line to fix."""


def read_env(path: Path) -> dict[str, str]:
    """KEY=VALUE lines, last one wins, values kept literal (never expanded or evaluated)."""
    out: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return out
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key] = value
    return out


def tls_mode(env: dict[str, str]) -> str:
    raw = (env.get("BOSS_TLS") or "").strip().lower()
    if raw in ("", "0", "off", "false", "no", "none"):
        return "off"
    if raw in ("internal", "on", "1", "true", "yes", "auto"):
        return "internal"
    if raw in ("files", "file", "cert"):
        return "files"
    raise TLSConfigError(f"BOSS_TLS={raw} is not one of: internal, files (or empty for off). "
                         "docs/community/tls.md")


def is_loopback_bind(value: Optional[str]) -> bool:
    """An address Compose publishes on; empty means the compose default (127.0.0.1)."""
    v = (value or "").strip()
    if not v:
        return True
    if v.lower() == "localhost":
        return True
    v = v.strip("[]")
    try:
        return ipaddress.ip_address(v).is_loopback
    except ValueError:
        return False


def _port(value: Optional[str], default: int, name: str) -> int:
    v = (value or "").strip()
    if not v:
        return default
    if not v.isdigit() or not (0 <= int(v) <= 65535):
        raise TLSConfigError(f"{name}={v} is not a port number (1-65535, or 0 for off)")
    return int(v)


@dataclass(frozen=True)
class TLSPlan:
    mode: str
    host: str            # hostname or IP literal (IPv6 without brackets)
    https_port: int      # host port the console is published on (from the origin)
    api_port: int        # host port of the API over TLS; 0 = not served
    bind: str
    cert_file: str = ""
    key_file: str = ""

    @property
    def host_header(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return host if self.https_port == 443 else f"{host}:{self.https_port}"

    @property
    def site_host(self) -> str:
        return f"[{self.host}]" if ":" in self.host else self.host


def plan_from_env(env: dict[str, str]) -> Optional[TLSPlan]:
    """None when TLS is off; a TLSConfigError when it is on but cannot be served as written."""
    mode = tls_mode(env)
    if mode == "off":
        return None
    origin = (env.get("BOSS_CONSOLE_PUBLIC_ORIGIN") or "").strip()
    if not origin:
        raise TLSConfigError("BOSS_TLS is on but BOSS_CONSOLE_PUBLIC_ORIGIN is empty. Install with "
                             "--console-origin https://<host> so the certificate and the console "
                             "agree on one name. docs/community/tls.md")
    parts = urlsplit(origin)
    if parts.scheme != "https" or not parts.hostname:
        raise TLSConfigError(f"BOSS_TLS needs an https BOSS_CONSOLE_PUBLIC_ORIGIN (got {origin})")
    host = parts.hostname
    if host == "localhost" or is_loopback_bind(host):
        raise TLSConfigError("BOSS_TLS serves other machines; a loopback console origin needs no "
                             "TLS (use http://127.0.0.1 on this machine)")
    if any(c in host for c in "{}\"'` \t\n#"):
        raise TLSConfigError(f"BOSS_CONSOLE_PUBLIC_ORIGIN host is not a plain name: {host!r}")
    https_port = parts.port or 443
    api_port = _port(env.get("BOSS_TLS_API_PORT"), DEFAULT_API_TLS_PORT, "BOSS_TLS_API_PORT")
    if api_port and api_port == https_port:
        raise TLSConfigError("BOSS_TLS_API_PORT must differ from the console origin's port")
    bind = (env.get("BOSS_TLS_BIND") or "0.0.0.0").strip()
    _check_bind(bind)
    cert = key = ""
    if mode == "files":
        cert = (env.get("BOSS_TLS_CERT_FILE") or "").strip()
        key = (env.get("BOSS_TLS_KEY_FILE") or "").strip()
        for name, value in (("BOSS_TLS_CERT_FILE", cert), ("BOSS_TLS_KEY_FILE", key)):
            if not value:
                raise TLSConfigError(f"BOSS_TLS=files needs {name}")
            p = Path(value)
            if not p.is_absolute():
                raise TLSConfigError(f"{name} must be an absolute path (got {value})")
            if not p.is_file():
                raise TLSConfigError(f"{name} does not name a file on this machine: {value}")
    return TLSPlan(mode=mode, host=host, https_port=https_port, api_port=api_port, bind=bind,
                   cert_file=cert, key_file=key)


def _check_bind(bind: str) -> None:
    try:
        ipaddress.ip_address(bind.strip("[]"))
    except ValueError:
        raise TLSConfigError(f"BOSS_TLS_BIND must be an IP address such as 0.0.0.0 (got {bind})") from None


def _tls_directive(plan: TLSPlan) -> str:
    if plan.mode == "internal":
        return "tls internal"
    return "tls /etc/boss-tls/cert.pem /etc/boss-tls/key.pem"


def render_caddyfile(plan: TLSPlan) -> str:
    """The proxy's whole configuration. Forwarded headers are SET, never passed through: the
    console and API believe X-Forwarded-* from this proxy, so a client's own values must not
    survive it (docs/community/hostname.md, "Overwrite the forwarded headers")."""
    tls = _tls_directive(plan)
    lines = [
        "# Generated from the install's .env by scripts/install/tls_proxy.py.",
        "# Rewritten on every lifecycle command; edit .env, not this file. docs/community/tls.md",
        "{",
        "\tadmin off",
        # Only HTTPS is published; there is no port 80 to redirect from.
        "\tauto_https disable_redirects",
        "\tservers {",
        "\t\tprotocols h1 h2",
        "\t}",
        "}",
        "",
        f"https://{plan.site_host}:443 {{",
        f"\t{tls}",
        "\theader Strict-Transport-Security \"max-age=31536000\"",
        "\treverse_proxy web:3000 {",
        f"\t\theader_up Host {plan.host_header}",
        f"\t\theader_up X-Forwarded-Host {plan.host_header}",
        "\t\theader_up X-Forwarded-Proto https",
        "\t\theader_up X-Forwarded-For {remote_host}",
        "\t}",
        "}",
    ]
    if plan.api_port:
        api_host = plan.site_host if plan.api_port == 443 else f"{plan.site_host}:{plan.api_port}"
        lines += [
            "",
            f"https://{plan.site_host}:8443 {{",
            f"\t{tls}",
            "\treverse_proxy api:8000 {",
            f"\t\theader_up Host {api_host}",
            f"\t\theader_up X-Forwarded-Host {api_host}",
            "\t\theader_up X-Forwarded-Proto https",
            "\t\theader_up X-Forwarded-For {remote_host}",
            "\t}",
            "}",
        ]
    return "\n".join(lines) + "\n"


def _yaml_str(value: str) -> str:
    # JSON strings are YAML; `$` is doubled so Compose never interpolates a path.
    return json.dumps(value.replace("$", "$$"))


def render_overlay(plan: TLSPlan, caddyfile_path: Path) -> str:
    bind = plan.bind if ":" not in plan.bind.strip("[]") else f"[{plan.bind.strip('[]')}]"
    ports = [f"{bind}:{plan.https_port}:443"]
    if plan.api_port:
        ports.append(f"{bind}:{plan.api_port}:8443")
    vols = [f"{caddyfile_path}:/etc/caddy/Caddyfile:ro", f"{DATA_VOLUME}:/data"]
    if plan.mode == "files":
        vols += [f"{plan.cert_file}:/etc/boss-tls/cert.pem:ro",
                 f"{plan.key_file}:/etc/boss-tls/key.pem:ro"]
    out = [
        "# Generated from BOSS_TLS in .env by scripts/install/tls_proxy.py (via compose_files.sh).",
        "# Rewritten on every lifecycle command; edit .env, not this file. docs/community/tls.md",
        "services:",
        f"  {SERVICE}:",
        f"    image: {CADDY_IMAGE}",
        "    restart: unless-stopped",
        "    command: [\"caddy\", \"run\", \"--config\", \"/etc/caddy/Caddyfile\", \"--adapter\", \"caddyfile\"]",
        "    read_only: true",
        "    cap_drop: [ALL]",
        "    cap_add: [NET_BIND_SERVICE]",
        "    security_opt: [\"no-new-privileges:true\"]",
        "    mem_limit: ${BOSS_TLS_MEM_LIMIT:-128m}",
        "    tmpfs: [\"/config\", \"/tmp\"]",
        "    depends_on:",
        "      api:",
        "        condition: service_started",
        "    ports:",
    ]
    out += [f"      - {_yaml_str(p)}" for p in ports]
    out.append("    volumes:")
    out += [f"      - {_yaml_str(v)}" for v in vols]
    out += [
        # The API believes X-Forwarded-For only from BOSS_TRUSTED_PROXIES; add this proxy so a
        # remote API client is rate-limited as itself, not as the proxy. An operator's own value
        # in .env still wins.
        "  api:",
        "    environment:",
        "      BOSS_TRUSTED_PROXIES: ${BOSS_TRUSTED_PROXIES:-127.0.0.0/8,::1/128,web,tls-proxy}",
        "volumes:",
        # The local certificate authority lives here: a data volume, so no boss.* labels.
        f"  {DATA_VOLUME}: {{}}",
    ]
    return "\n".join(out) + "\n"


def render(install_dir: Path, env_file: Path) -> Optional[Path]:
    """Write the Caddyfile and the overlay; return the overlay path, or None when TLS is off."""
    plan = plan_from_env(read_env(env_file))
    boss_dir = install_dir / ".boss"
    overlay = boss_dir / OVERLAY_NAME
    if plan is None:
        if overlay.exists():
            overlay.unlink()
        return None
    tls_dir = boss_dir / "tls"
    tls_dir.mkdir(parents=True, exist_ok=True)
    caddyfile = tls_dir / "Caddyfile"
    _atomic_write(caddyfile, render_caddyfile(plan))
    _atomic_write(overlay, render_overlay(plan, caddyfile.resolve()))
    return overlay


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def bind_warnings(env: dict[str, str]) -> list[str]:
    """One line per BOSS listener published beyond loopback in plain HTTP."""
    try:
        plan = plan_from_env(env)
    except TLSConfigError:
        plan = None
    out: list[str] = []
    listeners = (("API", "BOSS_API_BIND", env.get("BOSS_API_PORT") or "8000"),
                 ("Preview", "BOSS_PREVIEW_BIND", env.get("BOSS_PREVIEW_PORT") or "3001"))
    for label, key, port in listeners:
        bind = env.get(key, "")
        if is_loopback_bind(bind):
            continue
        if plan is None:
            out.append(f"{label} is published on {bind}:{port} over plain HTTP ({key}). Anyone on "
                       "that network can read the API key and session cookies in transit. Turn on "
                       "TLS (./install.sh --tls or --tls-cert/--tls-key; docs/community/tls.md), "
                       f"put your own TLS proxy in front, or set {key}=127.0.0.1.")
        else:
            out.append(f"{label} is still published in plain HTTP on {bind}:{port} ({key}) beside "
                       "BOSS's TLS proxy. Remote clients should use the HTTPS port; set "
                       f"{key}=127.0.0.1 to close the plain one.")
    return out


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("render", help="write .boss/tls/Caddyfile and the overlay; print its path")
    r.add_argument("install_dir", type=Path)
    r.add_argument("env_file", type=Path)
    c = sub.add_parser("check", help="validate the TLS lines in .env; print the mode")
    c.add_argument("env_file", type=Path)
    w = sub.add_parser("warn-binds", help="print a warning per plain-HTTP non-loopback listener")
    w.add_argument("env_file", type=Path)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "render":
            overlay = render(args.install_dir, args.env_file)
            if overlay is not None:
                print(overlay)
            return 0
        if args.cmd == "check":
            plan = plan_from_env(read_env(args.env_file))
            print("off" if plan is None else plan.mode)
            return 0
        for line in bind_warnings(read_env(args.env_file)):
            print(line)
        return 0
    except TLSConfigError as exc:
        print(f"TLS: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
