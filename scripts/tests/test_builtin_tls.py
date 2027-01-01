"""BOSS's optional built-in TLS (THREAT_MODEL R9; docs/community/tls.md).

Off by default; `--tls` / `--tls-cert` + `--tls-key` turn on a bundled, pinned Caddy that the one
compose-file resolver (compose_files.sh) adds from .env on every lifecycle path. The installer and
`boss doctor` warn when a listener is published beyond loopback in plain HTTP. No container runs.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
RESOLVER = ROOT / "scripts/install/compose_files.sh"
TLS = ROOT / "scripts/install/tls_proxy.py"
RESTORE = ROOT / "scripts/install/restore_preserved_env.sh"
COMPOSE = ROOT / "scripts/install/community-compose.yml"

sys.path.insert(0, str(TLS.parent))
import tls_proxy  # noqa: E402


def _install_root(tmp_path: Path) -> Path:
    """A throwaway install dir holding only what the resolver needs (the .boss/ it writes stays
    out of the checkout)."""
    root = tmp_path / "install"
    (root / "scripts/install").mkdir(parents=True)
    for name in ("community-compose.yml", "compose_files.sh", "tls_proxy.py", "config_target_dirs.sh"):
        src = ROOT / "scripts/install" / name
        if src.exists():
            (root / "scripts/install" / name).write_text(src.read_text())
    return root


def _resolve(root: Path, env_file: Path, verb: str = "up") -> subprocess.CompletedProcess:
    env = {**os.environ, "BOSS_COMPOSE_VERB": verb}
    return subprocess.run(["bash", str(root / "scripts/install/compose_files.sh"), str(root), str(env_file)],
                          capture_output=True, text=True, timeout=60, env=env)


def _env(tmp_path: Path, body: str) -> Path:
    p = tmp_path / ".env"
    p.write_text(body)
    return p


def _certs(tmp_path: Path) -> tuple[Path, Path]:
    cert, key = tmp_path / "fullchain.pem", tmp_path / "privkey.pem"
    cert.write_text("-----BEGIN CERTIFICATE-----\nsynthetic\n-----END CERTIFICATE-----\n")
    key.write_text("-----BEGIN PRIVATE KEY-----\nsynthetic\n-----END PRIVATE KEY-----\n")
    key.chmod(0o600)
    return cert, key


# ---- default: off ---------------------------------------------------------------------------

def test_off_by_default_adds_no_proxy_and_removes_a_stale_one(tmp_path):
    root = _install_root(tmp_path)
    (root / ".boss").mkdir()
    stale = root / ".boss/tls-proxy.compose.yml"
    stale.write_text("services: {}\n")
    result = _resolve(root, _env(tmp_path, "BOSS_API_BIND=127.0.0.1\nBOSS_TLS=\n"))
    assert result.returncode == 0, result.stderr
    assert "tls-proxy" not in result.stdout
    assert not stale.exists(), "turning TLS off in .env must take the proxy away"


def test_the_base_compose_file_publishes_no_tls_listener():
    doc = yaml.safe_load(COMPOSE.read_text())
    assert "tls-proxy" not in doc["services"], "the proxy is opt-in: overlay only"


# ---- on: the overlay -------------------------------------------------------------------------

def _overlay(root: Path) -> dict:
    return yaml.safe_load((root / ".boss/tls-proxy.compose.yml").read_text())


def test_internal_mode_adds_a_pinned_hardened_proxy_after_the_base_file(tmp_path):
    root = _install_root(tmp_path)
    env = _env(tmp_path, "BOSS_TLS=internal\nBOSS_CONSOLE_PUBLIC_ORIGIN=https://console.example\n")
    result = _resolve(root, env)
    assert result.returncode == 0, result.stderr
    args = result.stdout.split()
    assert args.index(str(root) + "/.boss/tls-proxy.compose.yml") > args.index(
        str(root) + "/scripts/install/community-compose.yml")
    svc = _overlay(root)["services"]["tls-proxy"]
    assert re.fullmatch(r"caddy:\d+\.\d+\.\d+(-alpine)?", svc["image"]), "the proxy image is pinned exactly"
    assert svc["ports"] == ["0.0.0.0:443:443", "0.0.0.0:8443:8443"]
    assert svc["read_only"] is True and svc["cap_drop"] == ["ALL"]
    assert svc["cap_add"] == ["NET_BIND_SERVICE"]
    assert "no-new-privileges:true" in svc["security_opt"]
    assert "api" in svc["depends_on"]
    base = yaml.safe_load(COMPOSE.read_text())["services"]
    assert "api" in base and "web" in base, "the proxy forwards to services the base file defines"
    # The API believes this proxy's X-Forwarded-For (an operator's own value still wins).
    trusted = _overlay(root)["services"]["api"]["environment"]["BOSS_TRUSTED_PROXIES"]
    assert trusted.startswith("${BOSS_TRUSTED_PROXIES:-") and "tls-proxy" in trusted
    assert tls_proxy.DATA_VOLUME in _overlay(root)["volumes"]


def test_the_caddyfile_terminates_tls_and_overwrites_every_forwarded_header(tmp_path):
    root = _install_root(tmp_path)
    env = _env(tmp_path, "BOSS_TLS=internal\nBOSS_CONSOLE_PUBLIC_ORIGIN=https://console.example:9443\n")
    assert _resolve(root, env).returncode == 0
    caddy = (root / ".boss/tls/Caddyfile").read_text()
    assert "admin off" in caddy
    assert "auto_https disable_redirects" in caddy
    assert caddy.count("tls internal") == 2
    assert "reverse_proxy web:3000" in caddy and "reverse_proxy api:8000" in caddy
    # A non-default port is part of Host, as the console's origin check needs.
    assert "header_up Host console.example:9443" in caddy
    assert "header_up X-Forwarded-Host console.example:9443" in caddy
    assert caddy.count("header_up X-Forwarded-Proto https") == 2
    assert caddy.count("header_up X-Forwarded-For {remote_host}") == 2
    assert _overlay(root)["services"]["tls-proxy"]["ports"][0] == "0.0.0.0:9443:443"


def test_files_mode_mounts_the_operators_certificate_read_only(tmp_path):
    cert, key = _certs(tmp_path)
    root = _install_root(tmp_path)
    env = _env(tmp_path, f"BOSS_TLS=files\nBOSS_TLS_CERT_FILE={cert}\nBOSS_TLS_KEY_FILE={key}\n"
                         "BOSS_CONSOLE_PUBLIC_ORIGIN=https://192.0.2.10\nBOSS_TLS_BIND=192.0.2.10\n"
                         "BOSS_TLS_API_PORT=0\n")
    result = _resolve(root, env)
    assert result.returncode == 0, result.stderr
    svc = _overlay(root)["services"]["tls-proxy"]
    assert f"{cert}:/etc/boss-tls/cert.pem:ro" in svc["volumes"]
    assert f"{key}:/etc/boss-tls/key.pem:ro" in svc["volumes"]
    assert svc["ports"] == ["192.0.2.10:443:443"], "port 0 turns the API listener off"
    caddy = (root / ".boss/tls/Caddyfile").read_text()
    assert "tls /etc/boss-tls/cert.pem /etc/boss-tls/key.pem" in caddy
    assert "api:8000" not in caddy
    assert "https://192.0.2.10:443" in caddy


def test_a_dollar_in_a_path_is_not_interpolated_by_compose(tmp_path):
    d = tmp_path / "a$HOME"
    d.mkdir()
    cert, key = _certs(d)
    plan = tls_proxy.plan_from_env({"BOSS_TLS": "files", "BOSS_TLS_CERT_FILE": str(cert),
                                    "BOSS_TLS_KEY_FILE": str(key),
                                    "BOSS_CONSOLE_PUBLIC_ORIGIN": "https://console.example"})
    text = tls_proxy.render_overlay(plan, tmp_path / "Caddyfile")
    assert "a$$HOME" in text and "a$HOME/" not in text


@pytest.mark.parametrize("env, needle", [
    ({"BOSS_TLS": "internal"}, "BOSS_CONSOLE_PUBLIC_ORIGIN is empty"),
    ({"BOSS_TLS": "internal", "BOSS_CONSOLE_PUBLIC_ORIGIN": "http://console.example"}, "https"),
    ({"BOSS_TLS": "internal", "BOSS_CONSOLE_PUBLIC_ORIGIN": "https://127.0.0.1"}, "loopback"),
    ({"BOSS_TLS": "internal", "BOSS_CONSOLE_PUBLIC_ORIGIN": "https://localhost"}, "loopback"),
    ({"BOSS_TLS": "files", "BOSS_CONSOLE_PUBLIC_ORIGIN": "https://console.example"}, "BOSS_TLS_CERT_FILE"),
    ({"BOSS_TLS": "files", "BOSS_CONSOLE_PUBLIC_ORIGIN": "https://console.example",
      "BOSS_TLS_CERT_FILE": "/nonexistent/c.pem", "BOSS_TLS_KEY_FILE": "/nonexistent/k.pem"}, "does not name a file"),
    ({"BOSS_TLS": "maybe"}, "not one of"),
    ({"BOSS_TLS": "internal", "BOSS_CONSOLE_PUBLIC_ORIGIN": "https://console.example",
      "BOSS_TLS_BIND": "everywhere"}, "BOSS_TLS_BIND"),
    ({"BOSS_TLS": "internal", "BOSS_CONSOLE_PUBLIC_ORIGIN": "https://console.example:8443"}, "must differ"),
])
def test_a_setting_the_proxy_cannot_serve_is_refused_with_the_line_to_fix(env, needle):
    with pytest.raises(tls_proxy.TLSConfigError, match=needle):
        tls_proxy.plan_from_env(env)


def test_a_bad_setting_stops_a_start_but_never_a_stop(tmp_path):
    root = _install_root(tmp_path)
    env = _env(tmp_path, "BOSS_TLS=internal\n")
    up = _resolve(root, env, verb="up")
    assert up.returncode != 0 and "BOSS_CONSOLE_PUBLIC_ORIGIN" in up.stderr
    stop = _resolve(root, env, verb="stop")
    assert stop.returncode == 0, stop.stderr
    assert "Warning" in stop.stderr


# ---- warnings for plain HTTP beyond loopback -------------------------------------------------

@pytest.mark.parametrize("bind", ["", "127.0.0.1", "[::1]", "::1", "localhost"])
def test_loopback_binds_never_warn(bind):
    assert tls_proxy.bind_warnings({"BOSS_API_BIND": bind, "BOSS_PREVIEW_BIND": bind}) == []


@pytest.mark.parametrize("key, label", [("BOSS_API_BIND", "API"), ("BOSS_PREVIEW_BIND", "Preview")])
@pytest.mark.parametrize("bind", ["0.0.0.0", "192.0.2.10", "[::]"])
def test_a_non_local_bind_without_tls_warns(key, label, bind):
    lines = tls_proxy.bind_warnings({key: bind})
    assert len(lines) == 1
    assert lines[0].startswith(f"{label} is published on {bind}") and "plain HTTP" in lines[0]
    assert "--tls" in lines[0] and f"{key}=127.0.0.1" in lines[0]


def test_a_plain_listener_beside_tls_still_warns():
    lines = tls_proxy.bind_warnings({"BOSS_TLS": "internal", "BOSS_API_BIND": "0.0.0.0",
                                     "BOSS_CONSOLE_PUBLIC_ORIGIN": "https://console.example"})
    assert len(lines) == 1 and "beside BOSS's TLS proxy" in lines[0]


def test_warn_binds_cli_prints_one_line_per_listener(tmp_path):
    env = _env(tmp_path, "BOSS_API_BIND=0.0.0.0\nBOSS_PREVIEW_BIND=0.0.0.0\n")
    out = subprocess.run([sys.executable, str(TLS), "warn-binds", str(env)],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0
    assert len(out.stdout.strip().splitlines()) == 2


# ---- the installer ---------------------------------------------------------------------------

def _installer(tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "TERM": "dumb"}
    return subprocess.run(["bash", str(ROOT / "install.sh"), *args], capture_output=True, text=True,
                          timeout=60, env=env, stdin=subprocess.DEVNULL)


def test_installer_help_documents_the_tls_flags(tmp_path):
    out = _installer(tmp_path, "--help")
    assert out.returncode == 0
    for flag in ("--tls ", "--tls-cert", "--tls-key", "--tls-bind", "--tls-api-port", "--no-tls"):
        assert flag in out.stdout, flag
    assert "docs/community/tls.md" in out.stdout


@pytest.mark.parametrize("args, needle", [
    (["--tls-cert", "/nonexistent/c.pem", "--tls-key", "/nonexistent/k.pem"], "not found"),
    (["--tls-cert", "__CERT__"], "go together"),
    (["--tls-api-port", "x"], "port number"),
])
def test_installer_refuses_bad_tls_flags_before_installing_anything(tmp_path, args, needle):
    cert, _ = _certs(tmp_path)
    args = [str(cert) if a == "__CERT__" else a for a in args]
    target = tmp_path / "boss"
    out = _installer(tmp_path, "--dir", str(target), "--yes", *args)
    assert out.returncode != 0
    assert needle in (out.stdout + out.stderr)
    assert not target.exists(), "a refused flag must not start an install"


def test_installer_writes_every_tls_setting_to_env_and_checks_it_before_start():
    text = (ROOT / "install.sh").read_text()
    for key, var in (("BOSS_TLS", "TLS_MODE"), ("BOSS_TLS_CERT_FILE", "TLS_CERT"),
                     ("BOSS_TLS_KEY_FILE", "TLS_KEY"), ("BOSS_TLS_BIND", "TLS_BIND"),
                     ("BOSS_TLS_API_PORT", "TLS_API_PORT")):
        assert f"{key}=${{{var}}}" in text
    assert 'BOSS_TLS_EXPLICIT="$TLS_EXPLICIT"' in text
    check_at = text.index("tls_proxy.py check")
    warn_at = text.index("tls_proxy.py warn-binds")
    first_up = text.index("up -d --no-build db api")
    assert check_at < first_up and warn_at < first_up
    assert "tls_proxy.py" in (ROOT / "scripts/install/checkup.sh").read_text(), "boss doctor warns too"


# ---- reruns and upgrades keep TLS ------------------------------------------------------------

def _restore(tmp_path: Path, old: str, new: str, explicit: bool) -> dict[str, str]:
    o, n = tmp_path / "old.env", tmp_path / "new.env"
    o.write_text(old)
    n.write_text(new)
    env = {**os.environ, "BOSS_TLS_EXPLICIT": "1" if explicit else "0",
           "BOSS_CONSOLE_ORIGIN_EXPLICIT": "0", "BOSS_API_BIND_EXPLICIT": "0"}
    subprocess.run(["sh", str(RESTORE), str(o), str(n)], check=True, env=env, timeout=30)
    return tls_proxy.read_env(n)


OLD_TLS = ("BOSS_TLS=files\nBOSS_TLS_CERT_FILE=/etc/ssl/boss/fullchain.pem\n"
           "BOSS_TLS_KEY_FILE=/etc/ssl/boss/privkey.pem\nBOSS_TLS_BIND=192.0.2.10\nBOSS_TLS_API_PORT=9443\n")
NEW_BLANK = "BOSS_TLS=\nBOSS_TLS_CERT_FILE=\nBOSS_TLS_KEY_FILE=\nBOSS_TLS_BIND=\nBOSS_TLS_API_PORT=\n"


def test_a_rerun_without_tls_flags_keeps_the_previous_tls(tmp_path):
    got = _restore(tmp_path, OLD_TLS, NEW_BLANK, explicit=False)
    assert got["BOSS_TLS"] == "files"
    assert got["BOSS_TLS_CERT_FILE"] == "/etc/ssl/boss/fullchain.pem"
    assert got["BOSS_TLS_BIND"] == "192.0.2.10" and got["BOSS_TLS_API_PORT"] == "9443"


def test_no_tls_on_a_rerun_turns_it_off(tmp_path):
    got = _restore(tmp_path, OLD_TLS, NEW_BLANK, explicit=True)
    assert got["BOSS_TLS"] == "" and got["BOSS_TLS_CERT_FILE"] == ""


def test_a_rerun_that_only_moves_the_bind_keeps_tls_on(tmp_path):
    got = _restore(tmp_path, OLD_TLS, NEW_BLANK.replace("BOSS_TLS_BIND=\n", "BOSS_TLS_BIND=0.0.0.0\n"),
                   explicit=False)
    assert got["BOSS_TLS"] == "files" and got["BOSS_TLS_BIND"] == "0.0.0.0"
    assert got["BOSS_TLS_API_PORT"] == "9443"
