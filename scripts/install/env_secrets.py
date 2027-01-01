#!/usr/bin/env python3
"""Generated install secrets live in private files, never as values in .env (THREAT_MODEL R11).

The installer generates these secrets once and never replaces them. They used to sit in `.env` as
plaintext. Now each one sits in `<install>/secrets/<name>` (file 0600, directory 0700), and `.env`
holds only a reference, `NAME_FILE=<absolute path>`. Compose hands each file to the one-shot
`secrets-init` service. That service copies it onto the `boss_community_install_secrets` volume
as root:boss 0440, so the `boss` runtime uid can read it and the sandbox uid pool (61000-61999,
never in the boss group) cannot. The services read `NAME_FILE` (engine/boss_engine/secret_env.py).

Every lifecycle path runs `migrate`: install.sh and `boss upgrade` (both through install.sh),
`remote.sh update`, and an archive update. It is idempotent. A value still inline in `.env`
(an older install, or an operator who pasted one) is moved to its file, and the line becomes
the reference. The inline value wins over a different file, because the running services use it.
The differing file is kept beside it as `<name>.replaced-<time>`, so no key is ever lost.

Readers that need the values on the host get them through `hydrate` or `value`. The installer's
carry-forward snapshot and the backup archive use `hydrate`, and reconcile_api_credentials.py
uses `value`. So a secret moved to a file is never taken for a missing one and regenerated.
A regenerated BOSS_KMS_MASTER_KEY would make every stored secret unreadable.

Standard library only; run by path. Nothing here prints a value, except `value` on request, to a
caller that captures it.

    env_secrets.py migrate ENV_FILE        move inline values to files (idempotent)
    env_secrets.py hydrate ENV_FILE OUT    write OUT (0600): ENV_FILE with references resolved
    env_secrets.py check ENV_FILE          exit 1 when a file-backed secret's value is inline
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

#: The generated secrets kept in files. engine/boss_engine/secret_env.py FILE_BACKED and the
#: compose `secrets:` block must name the same set (guard: scripts/tests/test_env_secret_files.py).
FILE_BACKED: tuple[str, ...] = (
    "BOSS_KMS_MASTER_KEY",
    "BOSS_KG_MCP_HTTP_TOKEN",
    "BOSS_CONSOLE_SESSION_SECRET",
)

#: Generated secrets that still sit in .env, and why. Each needs its own consumer change, which
#: docs/security/GAPS.md tracks. The guard test fails if install.sh generates a secret that is in
#: neither list, so nothing new lands in .env by default.
STILL_INLINE: dict[str, str] = {
    "BOSS_DB_PASSWORD": "interpolated into database URLs of six services and third-party Infisical",
    "BOSS_APP_DB_PASSWORD": "interpolated into DATABASE_URL; the entrypoint sets the role verifier",
    "BOSS_SELFTEST_DB_PASSWORD": "interpolated into the self-fix test database URL",
    "BOSS_BACKUP_DB_PASSWORD": "interpolated into the backup database URL",
    "BOSS_API_KEY": "pre-claim bootstrap key; the claim removes it from .env (BOSSAPP-1536)",
    "BOSS_WORKER_API_KEY": "static bridge key; replaced by vault-minted worker credentials",
    "BOSS_MCP_TOOLS_TOKEN": "read by host CLI helpers as well as three services",
    "INFISICAL_ENCRYPTION_KEY": "third-party image configured by environment only",
    "INFISICAL_AUTH_SECRET": "third-party image configured by environment only",
}

SECRETS_DIRNAME = "secrets"


def file_name(name: str) -> str:
    return name.lower()


def secrets_dir(env_path: Path) -> Path:
    return env_path.resolve().parent / SECRETS_DIRNAME


def _read_lines(env_path: Path) -> list[str]:
    return env_path.read_text(encoding="utf-8").splitlines()


def _first(lines: list[str], key: str) -> str | None:
    prefix = f"{key}="
    for line in lines:
        if line.startswith(prefix):
            return line[len(prefix):]
    return None


def _read_secret_file(path: Path) -> str:
    return path.read_text(encoding="utf-8").strip()


def _ref_path(env_path: Path, raw: str) -> Path:
    path = Path(os.path.expanduser(raw.strip()))
    return path if path.is_absolute() else env_path.resolve().parent / path


def value(env_path: Path, name: str) -> str:
    """Return NAME's value for this install: the inline value, else the referenced file, else ""."""
    lines = _read_lines(env_path)
    inline = (_first(lines, name) or "").strip()
    if inline:
        return inline
    ref = (_first(lines, f"{name}_FILE") or "").strip()
    if ref:
        path = _ref_path(env_path, ref)
        if path.is_file():
            return _read_secret_file(path)
        # A reference whose file is gone is broken, not empty. Treating it as "no key" would let
        # a caller mint a new master key over data encrypted with the old one.
        raise FileNotFoundError(f"{name}_FILE names a file that does not exist ({path.name})")
    conventional = secrets_dir(env_path) / file_name(name)
    if conventional.is_file():
        return _read_secret_file(conventional)
    return ""


def _write_private(path: Path, data: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    os.chmod(path, 0o600)


def _replace_env(env_path: Path, lines: list[str]) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f"{env_path.name}.secrets.", dir=env_path.resolve().parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, env_path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def migrate(env_path: Path) -> list[str]:
    """Move every inline file-backed value into its file; point .env at it. Returns moved names."""
    lines = _read_lines(env_path)
    moved: list[str] = []
    directory = secrets_dir(env_path)
    for name in FILE_BACKED:
        target = directory / file_name(name)
        inline = (_first(lines, name) or "").strip()
        if inline:
            if target.is_file() and _read_secret_file(target) != inline:
                keep = target.with_name(f"{target.name}.replaced-{int(time.time())}")
                os.replace(target, keep)
                os.chmod(keep, 0o600)
            if not target.is_file():
                _write_private(target, inline)
            moved.append(name)
        elif not target.is_file():
            ref = (_first(lines, f"{name}_FILE") or "").strip()
            if ref and _ref_path(env_path, ref).is_file() and _ref_path(env_path, ref) != target:
                # A reference elsewhere (an install directory that moved): bring the file home.
                _write_private(target, _read_secret_file(_ref_path(env_path, ref)))
            else:
                continue  # nothing to move, and no file: this install does not use the secret
        else:
            os.chmod(target, 0o600)
        # Drop every inline line and every old reference, then write the one reference.
        lines = [ln for ln in lines if not ln.startswith(f"{name}=") and not ln.startswith(f"{name}_FILE=")]
        lines.append(f"{name}_FILE={target}")
    if directory.is_dir():
        os.chmod(directory, 0o700)
    _replace_env(env_path, lines)
    return moved


def hydrate(env_path: Path, out_path: Path) -> None:
    """Write out_path (0600): env_path with each file reference replaced by its value."""
    lines = _read_lines(env_path)
    out: list[str] = []
    written: set[str] = set()
    for line in lines:
        key = line.split("=", 1)[0] if "=" in line else ""
        base = key[:-5] if key.endswith("_FILE") else ""
        if base in FILE_BACKED:
            if base not in written:
                resolved = value(env_path, base)
                if resolved:
                    out.append(f"{base}={resolved}")
                    written.add(base)
            continue
        if key in FILE_BACKED:
            if key in written:
                continue
            written.add(key)
        out.append(line)
    for name in FILE_BACKED:
        if name not in written:
            resolved = value(env_path, name)
            if resolved:
                out.append(f"{name}={resolved}")
    fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write("\n".join(out) + "\n")
    os.chmod(out_path, 0o600)


def inline_names(env_path: Path) -> list[str]:
    lines = _read_lines(env_path)
    return [name for name in FILE_BACKED if (_first(lines, name) or "").strip()]


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "migrate":
        moved = migrate(Path(argv[1]))
        if moved:
            print(f"moved {len(moved)} generated secret(s) out of .env into {SECRETS_DIRNAME}/")
        return 0
    if len(argv) == 3 and argv[0] == "hydrate":
        hydrate(Path(argv[1]), Path(argv[2]))
        return 0
    if len(argv) == 2 and argv[0] == "check":
        names = inline_names(Path(argv[1]))
        if names:
            print("still inline in .env: " + ", ".join(names), file=sys.stderr)
            return 1
        return 0
    if len(argv) == 3 and argv[0] == "value":
        sys.stdout.write(value(Path(argv[1]), argv[2]))
        return 0
    print("usage: env_secrets.py migrate|check ENV_FILE | hydrate ENV_FILE OUT | value ENV_FILE NAME",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (OSError, UnicodeError, ValueError) as error:
        # Messages name settings and file names, never values.
        print(f"install secrets: {type(error).__name__}: {error}", file=sys.stderr)
        sys.exit(1)
