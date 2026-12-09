"""Every internal service-to-service token a BOSS service requires is provisioned (R4-2).

THE INCIDENT. BOSSAPP-1532 (35a42e529, 2026-11-29) made the bundled mcp-tools servers refuse any
caller without a credential; the API presents BOSS_MCP_TOOLS_TOKEN. Nothing wrote that variable:
not install.sh, not `boss upgrade`, not `remote.sh update`, not community-compose.yml. Every
install, fresh and upgraded, showed its four built-in MCP servers as "Failing · Token rejected" and
"0 of 12 ready" in Skills.

These tests hold the class, not the instance:
  * the installer helpers mint a missing token and keep an existing one (no rotation);
  * compose passes each token to every service that presents or checks it;
  * a GUARD: any BOSS_* token/secret/key a server compares (compare_digest) must be either a
    provisioned internal token (internal_tokens.INTERNAL_TOKENS) or classified below as something
    that is not the installer's to mint — so the next fail-closed token cannot ship unprovisioned;
  * a missing token is named, with the fix, wherever it surfaces (never "Token rejected").

No test prints a token value; the values here are throwaway fixtures.
"""
from __future__ import annotations

import os
import pathlib
import re
import subprocess
import sys

import httpx
import pytest
import yaml

from boss_engine.services import internal_tokens

ROOT = pathlib.Path(__file__).resolve().parents[2]
INSTALL = ROOT / "scripts" / "install"
COMPOSE = INSTALL / "community-compose.yml"
RECONCILE = INSTALL / "reconcile_api_credentials.py"
RESTORE = INSTALL / "restore_preserved_env.sh"

#: BOSS_* secrets a server compares that are NOT internal tokens the installer mints, and why.
#: Adding a new fail-closed internal token means adding it to internal_tokens.INTERNAL_TOKENS
#: (and the install paths this file checks), not here.
NOT_INSTALLER_MINTED = {
    "BOSS_API_KEY": "owner key; install.sh + reconcile bind it (BOSSAPP-1536 lifecycle)",
    "BOSS_WORKER_API_KEY": "legacy worker key; reconcile binds it, ephemeral creds replace it",
    "BOSS_MASTER_KEY": "identity master key; a file on the identity volume the API creates",
    "BOSS_KMS_MASTER_KEY": "secret store key; install.sh + reconcile mint it (BOSSAPP-897)",
    "BOSS_IDENTITY_SERVER_KEY": "identity signing key; optional override of the volume key",
    "BOSS_EGRESS_SERVICE_KEY": "optional override; the API writes the shared key file at boot",
    "BOSS_GITHUB_TOKEN": "operator's GitHub credential",
    "BOSS_GITHUB_APP_CLIENT_SECRET": "operator's GitHub App credential",
    "BOSS_SIGNALS_TOKEN": "per deployment target, kept in the secret store",
    "BOSS_MCP_STATE_KEY": "optional; a per-process key is used when unset",
}


def _env_file(path: pathlib.Path, **values: str) -> pathlib.Path:
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    return path


def _read_env(path: pathlib.Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.startswith("#"):
            key, value = line.split("=", 1)
            out.setdefault(key, value)
    return out


def _reconcile(env: pathlib.Path, *flags: str) -> None:
    done = subprocess.run([sys.executable, str(RECONCILE), *flags, str(env)],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, "reconcile failed: " + done.stderr[-300:]


def _registry_envs() -> list[str]:
    return [t.env for t in internal_tokens.INTERNAL_TOKENS]


# ---- install / upgrade -------------------------------------------------------------------------

@pytest.mark.parametrize("flags", [(), ("--ensure-worker",)],
                         ids=["install-or-upgrade", "remote-archive-update"])
def test_a_missing_internal_token_is_minted(tmp_path, flags):
    env = _env_file(tmp_path / ".env", BOSS_API_KEY="ownerkeyfixture0001",
                    BOSS_WORKER_API_KEY="workerkeyfixture0002")
    _reconcile(env, *flags)
    values = _read_env(env)
    for name in _registry_envs():
        assert re.fullmatch(r"[0-9a-f]{48}", values.get(name, "")), f"{name} was not minted"
    assert values["BOSS_MCP_TOOLS_TOKEN"] != values["BOSS_KG_MCP_HTTP_TOKEN"]


@pytest.mark.parametrize("flags", [(), ("--ensure-worker",)],
                         ids=["install-or-upgrade", "remote-archive-update"])
def test_an_existing_internal_token_is_never_rotated(tmp_path, flags):
    kept = {name: f"existing-fixture-{i}" for i, name in enumerate(_registry_envs())}
    env = _env_file(tmp_path / ".env", BOSS_API_KEY="ownerkeyfixture0001",
                    BOSS_WORKER_API_KEY="workerkeyfixture0002", **kept)
    _reconcile(env, *flags)
    _reconcile(env, *flags)
    values = _read_env(env)
    for name, value in kept.items():
        assert values.get(name) == value, f"{name} was replaced"


def test_an_installer_rerun_carries_the_previous_token_forward(tmp_path):
    """install.sh rewrites .env from its heredoc, then restore_preserved_env.sh, then reconcile.
    The previous value must survive that sequence (an upgrade runs the same installer)."""
    kept = {name: f"previous-fixture-{i}" for i, name in enumerate(_registry_envs())}
    old = _env_file(tmp_path / "old.env", BOSS_API_KEY="ownerkeyfixture0001", **kept)
    new = _env_file(tmp_path / "new.env", BOSS_API_KEY="ownerkeyfixture0001",
                    BOSS_KG_MCP_HTTP_TOKEN="previous-fixture-0")
    done = subprocess.run(["sh", str(RESTORE), str(old), str(new)], capture_output=True,
                          text=True, timeout=60, env={**os.environ, "BOSS_PUBLIC_URL_EXPLICIT": "0"})
    assert done.returncode == 0, done.stderr[-300:]
    _reconcile(new)
    values = _read_env(new)
    for name, value in kept.items():
        assert values.get(name) == value, f"{name} was not carried forward"


def test_every_install_path_knows_every_internal_token():
    source = RECONCILE.read_text(encoding="utf-8")
    minted = re.search(r"INTERNAL_SERVICE_TOKENS = \(([^)]*)\)", source)
    assert minted, "reconcile_api_credentials.py lost INTERNAL_SERVICE_TOKENS"
    assert set(re.findall(r'"([A-Z0-9_]+)"', minted.group(1))) == set(_registry_envs())
    keep = re.search(r'KEEP_PREVIOUS="(.*?)"', RESTORE.read_text(encoding="utf-8"), re.S)
    assert keep
    for name in _registry_envs():
        assert name in keep.group(1).split(), f"restore_preserved_env.sh would drop {name}"
    # install.sh reconciles every .env it writes (fresh and rerun), and upgrade.sh runs install.sh.
    installer = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert re.search(r'python3 "\$INSTALL_DIR/scripts/install/reconcile_api_credentials.py" "\$_new_env"',
                     installer)
    assert "reconcile_api_credentials.py --ensure-worker" in (INSTALL / "remote.sh").read_text()
    assert ':install.sh"' in (INSTALL / "upgrade.sh").read_text()


# ---- compose -----------------------------------------------------------------------------------

def test_compose_passes_each_token_to_every_service_that_needs_it():
    services = (yaml.safe_load(COMPOSE.read_text(encoding="utf-8")) or {})["services"]
    for token in internal_tokens.INTERNAL_TOKENS:
        for service, var in token.services:
            env = services[service].get("environment") or {}
            assert str(env.get(var, "")).startswith("${" + token.env), \
                f"compose does not pass {token.env} to {service} as {var}"
        for caller in token.callers:
            assert caller in {s for s, _ in token.services}, f"{caller} presents {token.env}"


# ---- the guard ---------------------------------------------------------------------------------

def _compared_secrets() -> dict[str, set[str]]:
    """BOSS_* token/secret/key names referenced by any server module that compares a secret."""
    found: dict[str, set[str]] = {}
    for base in ("engine/boss_engine", "apps", "tools"):
        for path in (ROOT / base).rglob("*.py"):
            if "node_modules" in path.parts or "tests" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if "compare_digest" not in text:
                continue
            for name in re.findall(r'"(BOSS_[A-Z0-9_]*(?:TOKEN|SECRET|KEY))"', text):
                found.setdefault(name, set()).add(str(path.relative_to(ROOT)))
    return found


def test_every_secret_a_service_requires_is_provisioned_or_classified():
    provisioned = set(_registry_envs())
    provisioned |= {var for t in internal_tokens.INTERNAL_TOKENS for _s, var in t.services}
    unknown = {name: sorted(files) for name, files in _compared_secrets().items()
               if name not in provisioned and name not in NOT_INSTALLER_MINTED}
    assert not unknown, (
        "A service compares a secret no install path provisions. If it is an internal "
        "service-to-service token, add it to internal_tokens.INTERNAL_TOKENS, mint it in "
        "reconcile_api_credentials.py, keep it in restore_preserved_env.sh and pass it in "
        f"community-compose.yml; else classify it in NOT_INSTALLER_MINTED. {unknown}")
    assert "BOSS_MCP_TOOLS_TOKEN" in _compared_secrets(), "the guard no longer sees mcp_auth"


# ---- a missing token is named, never "Token rejected" ------------------------------------------

def _refused(url: str) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", url)
    response = httpx.Response(401, request=request)
    return httpx.HTTPStatusError("401", request=request, response=response)


def test_the_mcp_check_names_the_missing_variable_and_the_fix(monkeypatch):
    from boss_engine.services.kit_connections import short_error
    from boss_engine.services.mcp_client import describe_failure

    monkeypatch.delenv("BOSS_MCP_TOOLS_TOKEN", raising=False)
    monkeypatch.delenv("BOSS_MCP_TOOLS_REQUIRE_AUTH", raising=False)
    said = describe_failure(_refused("http://mcp-tools:8765/mcp"))
    assert "BOSS_MCP_TOOLS_TOKEN is not set on this install" in said
    assert "boss upgrade" in said
    assert short_error(said) == "BOSS_MCP_TOOLS_TOKEN not set"

    # An outside server's 401 is still about that server's own token.
    outside = describe_failure(_refused("https://mcp.example.com/mcp"))
    assert "BOSS_MCP_TOOLS_TOKEN" not in outside and short_error(outside) == "Token rejected"

    # With the token present, a 401 from mcp-tools is a real rejection.
    monkeypatch.setenv("BOSS_MCP_TOOLS_TOKEN", "fixture-token")
    assert "BOSS_MCP_TOOLS_TOKEN" not in describe_failure(_refused("http://mcp-tools:8765/mcp"))


def test_the_console_short_label_matches_the_server():
    ts = (ROOT / "apps" / "web" / "app" / "skills" / "kit-copy.ts").read_text(encoding="utf-8")
    assert "is not set on this install" in ts and "not set`" in ts


def test_doctor_and_setup_name_the_missing_token(monkeypatch):
    from boss_engine.services import system_doctor

    monkeypatch.delenv("BOSS_MCP_TOOLS_TOKEN", raising=False)
    monkeypatch.delenv("BOSS_MCP_TOOLS_REQUIRE_AUTH", raising=False)
    assert [t.env for t in internal_tokens.missing()] == ["BOSS_MCP_TOOLS_TOKEN"]
    (finding,) = system_doctor.internal_token_findings(["BOSS_MCP_TOOLS_TOKEN"])
    assert finding["kind"] == "internal_token_missing:BOSS_MCP_TOOLS_TOKEN"
    assert "BOSS_MCP_TOOLS_TOKEN" in finding["title"] and "boss upgrade" in finding["detail"]

    monkeypatch.setenv("BOSS_MCP_TOOLS_TOKEN", "fixture-token")
    assert internal_tokens.missing() == []
    monkeypatch.delenv("BOSS_MCP_TOOLS_TOKEN")
    monkeypatch.setenv("BOSS_MCP_TOOLS_REQUIRE_AUTH", "off")
    assert internal_tokens.missing() == []


def test_with_the_token_bosss_calls_reach_mcp_tools(monkeypatch):
    """Both sides read the same variable: the client attaches it, the server accepts it."""
    from boss_engine.services.mcp_auth import mcp_tools_client_headers, verify_mcp_tools_caller

    monkeypatch.setenv("BOSS_MCP_TOOLS_TOKEN", "fixture-token")
    monkeypatch.delenv("BOSS_MCP_TOOLS_REQUIRE_AUTH", raising=False)
    headers = mcp_tools_client_headers("http://mcp-tools:8770/mcp")
    assert verify_mcp_tools_caller(headers).kind == "service_token"
    # A BOSS run outside compose names its own mcp-tools host.
    monkeypatch.setenv("BOSS_MCP_TOOLS_HOST", "tools.internal")
    assert "Authorization" in mcp_tools_client_headers("http://tools.internal:8770/mcp")
    assert "Authorization" not in mcp_tools_client_headers("https://mcp.example.com/mcp")
