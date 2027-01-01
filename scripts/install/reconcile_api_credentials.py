#!/usr/bin/env python3
"""Bind Community owner and worker credentials without losing operator-added keys.

The installer calls this on its temporary .env after restoring the previous
credentials. It never reads values as shell code or writes credential values to
stdout/stderr. A validation failure leaves the live .env untouched.
"""

from __future__ import annotations

import os
import secrets
import sys
import tempfile
from pathlib import Path


#: Internal service-to-service tokens this script mints when missing (never rotates). Must equal
#: internal_tokens.INTERNAL_TOKENS (guard test); kept literal because this runs by path, stdlib only.
INTERNAL_SERVICE_TOKENS = ("BOSS_KG_MCP_HTTP_TOKEN", "BOSS_MCP_TOOLS_TOKEN")


def _values(lines: list[str]) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in lines:
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key and not key.startswith("#"):
            values.setdefault(key, value)
    return values


def _key_list(value: str) -> list[str]:
    return [key.strip() for key in value.split(",") if key.strip()]


def _principal_map(value: str) -> dict[str, str]:
    bindings: dict[str, str] = {}
    for raw in value.split(","):
        entry = raw.strip()
        if not entry:
            continue
        delimiter = "=" if "=" in entry else ":"
        token, found, principal = entry.partition(delimiter)
        if not found or not token.strip() or not principal.strip():
            raise ValueError("Existing API principal map is malformed")
        bindings[token.strip()] = principal.strip()
    return bindings


def _set(lines: list[str], key: str, value: str) -> list[str]:
    replacement = f"{key}={value}"
    result: list[str] = []
    found = False
    for line in lines:
        if line.startswith(f"{key}="):
            if not found:
                result.append(replacement)
                found = True
        else:
            result.append(line)
    if not found:
        result.append(replacement)
    return result


def _file_backed_present(path: Path, values: dict[str, str]) -> dict[str, str]:
    """Count a generated secret that sits in secrets/ (env_secrets.py, THREAT_MODEL R11) as
    present. Otherwise the checks below would see "missing" and mint a new one, and a new
    BOSS_KMS_MASTER_KEY strands every stored secret. A broken reference raises."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("env_secrets", Path(__file__).with_name("env_secrets.py"))
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    merged = dict(values)
    for name in module.FILE_BACKED:
        if not merged.get(name, "").strip() and module.value(path, name):
            merged[name] = "<in secrets file>"
    return merged


def reconcile(path: Path, *, ensure_worker: bool = False) -> None:
    lines = path.read_text(encoding="utf-8").splitlines()
    values = _file_backed_present(path, _values(lines))
    for key in (
        "BOSS_API_KEY", "BOSS_WORKER_API_KEY", "BOSS_API_KEYS",
        "BOSS_API_KEY_PRINCIPALS", "BOSS_WORKER_PRINCIPAL",
    ):
        previous = [line.split("=", 1)[1] for line in lines if line.startswith(f"{key}=")]
        if len(set(previous)) > 1:
            raise ValueError("Conflicting Community API credential settings")
    owner = values.get("BOSS_API_KEY", "").strip()
    worker = values.get("BOSS_WORKER_API_KEY", "").strip()
    claimed = values.get("BOSS_INSTALL_CLAIMED", "").strip() == "1"
    if ensure_worker and not worker:
        worker = secrets.token_hex(24)
    if owner and worker and owner == worker:
        raise ValueError("Separate owner and worker API keys are required")
    if not claimed and not owner:
        raise ValueError("Separate owner and worker API keys are required")
    if ensure_worker and (not owner or not worker):
        raise ValueError("Separate owner and worker API keys are required")
    # API key syntax is intentionally narrower than arbitrary .env syntax:
    # commas separate keys and ':'/'=' separate principal bindings.
    if any(char in key for key in (owner, worker) if key for char in ",:=\n\r"):
        raise ValueError("Owner or worker API key cannot be represented in the principal map")

    extra_keys = [k for k in (owner, worker) if k]
    keys = list(dict.fromkeys([*_key_list(values.get("BOSS_API_KEYS", "")), *extra_keys]))
    bindings = _principal_map(values.get("BOSS_API_KEY_PRINCIPALS", ""))
    if owner:
        bindings[owner] = "ceo"
    if worker:
        bindings[worker] = "system"
    updates: list[tuple[str, str]] = []
    if owner:
        updates.append(("BOSS_API_KEY", owner))
    if worker:
        updates.append(("BOSS_WORKER_API_KEY", worker))
    else:
        updates.append(("BOSS_WORKER_EPHEMERAL_CREDENTIALS", values.get("BOSS_WORKER_EPHEMERAL_CREDENTIALS", "").strip() or "true"))
    if keys:
        updates.append(("BOSS_API_KEYS", ",".join(keys)))
    if bindings:
        updates.append(("BOSS_API_KEY_PRINCIPALS", ",".join(f"{key}:{principal}" for key, principal in bindings.items())))
    updates.append(("BOSS_WORKER_PRINCIPAL", "system"))
    for key, value in updates:
        lines = _set(lines, key, value)
    # INTERNAL SERVICE-TO-SERVICE TOKENS (engine/boss_engine/services/internal_tokens.py): one BOSS
    # container presents it, another requires it. Minted when missing on every path that passes
    # through here (a fresh install, `boss upgrade` / an installer rerun, `remote.sh update`) and
    # NEVER rotated: an existing value is kept as it is.
    #   BOSS_KG_MCP_HTTP_TOKEN: kg-mcp listens on the compose network, so it refuses to start
    #     without one; an archive update does not run install.sh.
    #   BOSS_MCP_TOOLS_TOKEN: BOSSAPP-1532 (35a42e529) made the bundled mcp-tools servers refuse
    #     any caller without a credential, and no installer ever wrote this, so every install's
    #     built-in MCP servers answered 401 to BOSS ("Token rejected").
    # A guard test (scripts/tests/test_internal_service_tokens.py) keeps this list equal to the
    # registry's.
    for key in INTERNAL_SERVICE_TOKENS:
        if not values.get(key, "").strip():
            lines = _set(lines, key, secrets.token_hex(24))
    # THE SECRET STORE'S MASTER KEY, kept out of the database (BOSSAPP-897). No installer wrote it
    # before, so every database-store install kept its key in Postgres and refused to store a
    # Claude sign-in. Both an install (install.sh) and an archive update (remote.sh) pass through
    # here, so a missing key is written on either; an existing one is never replaced, because the
    # stored secrets were encrypted with it. 32 bytes, urlsafe base64 (secret_backends).
    if not values.get("BOSS_KMS_MASTER_KEY", "").strip():
        import base64
        lines = _set(lines, "BOSS_KMS_MASTER_KEY", base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii"))
    # THE DATABASE'S APPLICATION ROLES (BOSSAPP-1535). The api and worker connect as boss_app
    # (rows only) and self-fix's test suite as boss_selftest; the API's entrypoint creates both,
    # as the database owner, from these passwords. Minted once, on a fresh install or the first
    # update that knows them, and never replaced (the roles' stored verifiers follow .env on the
    # next start, so a replaced value would still work, but nothing needs it to change). Hex, so
    # each is safe inside a database URL.
    # BOSS_BACKUP_DB_PASSWORD is the scheduled dump's read-only BYPASSRLS role (boss_backup).
    for key in ("BOSS_APP_DB_PASSWORD", "BOSS_SELFTEST_DB_PASSWORD", "BOSS_BACKUP_DB_PASSWORD"):
        if not values.get(key, "").strip():
            lines = _set(lines, key, secrets.token_hex(24))
    # THE INSTALL'S ID (BOSSAPP-1157). Every container, image, volume and backup BOSS makes carries
    # `boss.install_id`, and the Infra Agent's host helper deletes ONLY what carries this id. A
    # fresh install mints it (install.sh); an archive update of an older install gets one here.
    # Random, stable, never replaced: the labels already written depend on it.
    if not values.get("BOSS_INSTALL_ID", "").strip():
        lines = _set(lines, "BOSS_INSTALL_ID", f"inst_{secrets.token_hex(8)}")
    # Remote archive updates apply this to the live .env; replace it atomically
    # so a failed write cannot leave the previous install without credentials.
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=f"{path.name}.credentials.", delete=False,
        ) as output:
            temporary = Path(output.name)
            output.write("\n".join(lines) + "\n")
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        if len(sys.argv) == 2:
            reconcile(Path(sys.argv[1]))
        elif len(sys.argv) == 3 and sys.argv[1] == "--ensure-worker":
            reconcile(Path(sys.argv[2]), ensure_worker=True)
        else:
            raise ValueError("Expected [--ensure-worker] ENV_FILE")
    except (IndexError, OSError, UnicodeError, ValueError) as error:
        # Error messages above contain no credential values.
        print(f"Community API credential reconciliation failed: {error}", file=sys.stderr)
        sys.exit(1)
