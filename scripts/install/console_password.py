#!/usr/bin/env python3
"""Show or rotate the private single-operator Mission Control password."""
from __future__ import annotations

import argparse
import functools
import os
import secrets
import shlex
import stat
import sys
import tempfile
from pathlib import Path

KEY = "BOSS_CONSOLE_PASSWORD"


def private_env(path: Path) -> list[str]:
    # MISSING IS NOT A SYMLINK. Both failed with one sentence about symlinks, so running this
    # on a laptop checkout — where BOSS was never installed — sent people looking for a link that
    # does not exist. The usual cause is simply the wrong machine.
    if path.is_symlink():
        raise SystemExit(f"{path} must be a regular .env file, not a symlink")
    if not path.is_file():
        # THE COMMONEST CAUSE IS THE RIGHT MACHINE, WRONG DIRECTORY: a development checkout,
        # with BOSS installed beside it in ~/boss. Say so when that install is right there.
        home_install = Path.home() / "boss"
        if (home_install / ".env").is_file() and home_install.resolve() != path.resolve().parent:
            raise SystemExit(
                f"No BOSS install in this directory, but there is one at {home_install}:\n"
                f"  cd {home_install} && python3 scripts/install/console_password.py show")
        raise SystemExit(
            f"No BOSS install here: {path} does not exist. The console password lives on the "
            "server where BOSS is installed. Run this there, in its install directory "
            "(~/boss by default), or from here: "
            "ssh -t user@your-server 'cd ~/boss && python3 scripts/install/console_password.py show'")
    if _on_windows():
        # Windows has no POSIX mode bits (every file reports 0o666): the .env's NTFS ACL decides.
        if _windows_acl().shared(path):
            raise SystemExit(f"{path} must be private (only you, SYSTEM and Administrators) "
                             "before reading credentials; the reason is above")
        return path.read_text().splitlines()
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise SystemExit(f"{path} must be private (chmod 600) before reading credentials")
    return path.read_text().splitlines()


def _on_windows() -> bool:
    return os.name == "nt"


@functools.lru_cache(maxsize=None)
def _windows_acl():
    """scripts/install/windows_acl.py, loaded by path (this script runs from any directory)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "boss_windows_acl", Path(__file__).with_name("windows_acl.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def show_over_ssh(env_file: Path) -> str:
    """How to run `show` from another machine, for THIS install: its own command (boss.sh passes
    BOSS_COMMAND) or its own directory. "cd ~/boss" named the first install on a machine with two
    (stranger test r3)."""
    own = os.environ.get("BOSS_COMMAND", "").strip()
    if own:
        return f"ssh -t user@your-server '{own} password'"
    install_dir = env_file.resolve().parent
    return (f"ssh -t user@your-server 'cd {install_dir} && "
            "python3 scripts/install/console_password.py show'")


def password_from(lines: list[str]) -> str:
    values = [line.split("=", 1)[1] for line in lines if line.startswith(KEY + "=")]
    if len(values) != 1 or len(values[0]) < 32:
        raise SystemExit(f"{KEY} is missing or invalid; rerun install.sh to provision it")
    return values[0]


def reset(path: Path, lines: list[str]) -> None:
    old = password_from(lines)
    new = secrets.token_hex(24)
    assert new != old
    revised = [f"{KEY}={new}" if line.startswith(KEY + "=") else line for line in lines]
    fd, temporary = tempfile.mkstemp(prefix=".env.console-", dir=path.parent)
    try:
        if hasattr(os, "fchmod"):  # not on Windows before Python 3.13
            os.fchmod(fd, 0o600)
        if _on_windows():  # owner-only NTFS ACL before the new password is written
            try:
                _windows_acl().secure(Path(temporary))
            except BaseException:
                # Close it first: Windows cannot unlink an open file, and the cleanup's error
                # would otherwise replace the real one.
                os.close(fd)
                raise
        with os.fdopen(fd, "w") as stream:
            stream.write("\n".join(revised) + "\n")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    print(f"Reset {KEY} in {path}. The value was not printed.")
    compose = path.resolve().parent / "scripts/install/community-compose.yml"
    print(f"Apply it: docker compose -f {shlex.quote(str(compose))} "
          f"--env-file {shlex.quote(str(path.resolve()))} --profile web "
          "up -d --no-deps --force-recreate web")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("show", "reset"))
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    args = parser.parse_args()
    lines = private_env(args.env_file)
    if args.action == "show":
        if not sys.stdout.isatty():
            raise SystemExit(
                "Refusing to print a console password outside a terminal (it would land in a "
                "pipe or a log). Over SSH, add -t: " + show_over_ssh(args.env_file))
        print(password_from(lines))
    else:
        reset(args.env_file, lines)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
