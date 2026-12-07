#!/usr/bin/env python3
"""Owner-only NTFS permissions for BOSS's private files on Windows: the .env (console password,
keys), backups and backup keys.

Windows Python reports every file as mode 0o666, so the POSIX `mode & 0o077` check means nothing
there. This module reads the file's ACL with `icacls` (part of Windows; no new dependency) and
sets an owner-only one when BOSS writes such a file. macOS and Linux never import it.

A file is PRIVATE when every access-allow entry that applies to it names this user, SYSTEM or
Administrators. Entries are read by SID (PowerShell Get-Acl), so localised account names do not
matter; icacls names are the fallback. It is SHARED when an entry grants Everyone, Users, Authenticated Users (and the
like) or another account of this machine. Anything icacls cannot settle (it failed, or it named
an account this module does not know, such as a localised built-in name) is UNVERIFIED: allowed
with a loud warning under %USERPROFILE%, which Windows keeps private by default, and refused
anywhere else (a non-system drive root such as D:\\ usually lets every signed-in user modify).

Usage (from an install directory): python3 scripts/install/windows_acl.py secure|check PATH
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable, Mapping, Optional

SYSTEM_SID = "S-1-5-18"
ADMINISTRATORS_SID = "S-1-5-32-544"
TRUSTED_NAMES = {"nt authority\\system", "system", "builtin\\administrators", "administrators"}
TRUSTED_SIDS = {SYSTEM_SID, ADMINISTRATORS_SID}
# Groups that mean "other people on this machine": never on a private file.
BROAD_SIDS = {
    "S-1-1-0",       # Everyone
    "S-1-2-0",       # LOCAL
    "S-1-5-4",       # INTERACTIVE
    "S-1-5-7",       # ANONYMOUS LOGON
    "S-1-5-11",      # Authenticated Users
    "S-1-5-32-545",  # BUILTIN\Users
    "S-1-5-32-546",  # BUILTIN\Guests
}
BROAD_NAMES = {
    "everyone", "local", "nt authority\\interactive", "interactive",
    "nt authority\\anonymous logon", "anonymous logon",
    "nt authority\\authenticated users", "authenticated users",
    "builtin\\users", "users", "builtin\\guests", "guests",
}
_ACE = re.compile(r"^(?P<who>.+?):(?P<flags>(?:\([^()]*\))+)$")

Runner = Callable[[list], "subprocess.CompletedProcess[str]"]


def _run(argv: list) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=60)


def _account(env: Mapping[str, str]) -> tuple[str, str]:
    return env.get("USERDOMAIN", "").strip(), env.get("USERNAME", "").strip()


def grantees(output: str, path: str) -> list[tuple[str, str]]:
    """The (principal, flags) of every allow entry icacls printed that applies to PATH itself:
    inherit-only (IO) entries apply only to children, and DENY entries take access away."""
    found = []
    for number, raw in enumerate(output.splitlines()):
        line = raw
        if number == 0 and line.startswith(path):
            line = line[len(path):]
        match = _ACE.match(line.strip())
        if not match:
            continue
        flags = match.group("flags").upper()
        if "(IO)" in flags or "(DENY)" in flags:
            continue
        found.append((match.group("who").strip(), flags))
    return found


def classify(output: str, path: str, env: Mapping[str, str]) -> tuple[str, list[str]]:
    """("private" | "shared" | "unverified", the principals that decided it)."""
    domain, user = _account(env)
    me = {user.lower(), f"{domain}\\{user}".lower()} if user else set()
    local = {d.lower() for d in (domain, env.get("COMPUTERNAME", "")) if d}
    entries = grantees(output, path)
    if not entries:
        return "unverified", []
    shared, unknown = [], []
    for who, _flags in entries:
        name = who.lower()
        sid = who.lstrip("*").upper() if who.lstrip("*").upper().startswith("S-1-") else ""
        if sid in TRUSTED_SIDS or name in TRUSTED_NAMES or (name in me):
            continue
        if sid in BROAD_SIDS or name in BROAD_NAMES:
            shared.append(who)
        elif "\\" in name and name.split("\\", 1)[0] in local:
            shared.append(who)  # another account of this machine or domain
        else:
            unknown.append(who)
    if shared:
        return "shared", shared
    if unknown:
        return "unverified", unknown
    return "private", []


# BY SID FIRST: names are localised ("Jeder", "VORDEFINIERT\\Benutzer"), SIDs are not. Get-Acl
# lists each entry with its SID (Translate), allow/deny and propagation; the first line is the
# current user's own SID. icacls (names only) is the fallback when PowerShell gives no answer.
_PS_ACL = (
    "$ErrorActionPreference = 'Stop'; "
    "'ME|' + [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value; "
    "foreach ($r in (Get-Acl -LiteralPath '{path}').Access) {{ "
    "try {{ $sid = $r.IdentityReference.Translate("
    "[System.Security.Principal.SecurityIdentifier]).Value }} catch {{ $sid = '?' }}; "
    "'ACE|' + $sid + '|' + $r.AccessControlType + '|' + $r.PropagationFlags + '|' "
    "+ $r.IdentityReference.Value }}")


def powershell_argv(path: Path) -> list:
    literal = str(path).replace("'", "''")
    return ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            _PS_ACL.format(path=literal)]


def classify_sids(output: str) -> Optional[tuple[str, list[str]]]:
    """Classify Get-Acl's SID listing; None when it is not a usable answer (fall back)."""
    me, entries = "", []
    for line in output.splitlines():
        parts = line.strip().split("|", 4)
        if parts[0] == "ME" and len(parts) == 2:
            me = parts[1].strip().upper()
        elif parts[0] == "ACE" and len(parts) == 5:
            entries.append(parts[1:])
    if not me.startswith("S-1-") or not entries:
        return None
    shared, unknown = [], []
    for sid, kind, propagation, name in entries:
        sid = sid.strip().upper()
        if kind.strip().lower() != "allow" or "inheritonly" in propagation.replace(" ", "").lower():
            continue
        who = name.strip() or sid
        if sid == me or sid in TRUSTED_SIDS:
            continue
        if sid in BROAD_SIDS or sid.startswith("S-1-5-21-"):
            shared.append(who)  # a broad group, or another user or group account
        else:
            unknown.append(who)
    if shared:
        return "shared", shared
    if unknown:
        return "unverified", unknown
    return "private", []


def inspect(path: Path, run: Runner, env: Mapping[str, str]) -> tuple[str, list[str]]:
    """("private" | "shared" | "unverified", principals): by SID, else by icacls names."""
    try:
        done = run(powershell_argv(path))
        if done.returncode == 0:
            found = classify_sids(done.stdout or "")
            if found is not None:
                return found
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        done = run(["icacls", str(path)])
    except (OSError, subprocess.SubprocessError):
        return "unverified", []
    if done.returncode != 0:
        return "unverified", []
    return classify(done.stdout or "", str(path), env)


def within_profile(path: Path, env: Mapping[str, str]) -> bool:
    profile = env.get("USERPROFILE", "").strip()
    if not profile:
        return False
    child = os.path.normcase(os.path.abspath(str(path)))
    parent = os.path.normcase(os.path.abspath(profile)).rstrip("\\/")
    return child == parent or child.startswith(parent + "\\") or child.startswith(parent + "/")


def verdict(path: Path, *, run: Runner = _run,
            env: Optional[Mapping[str, str]] = None) -> tuple[str, str]:
    """("ok" | "warn" | "refuse", why) for one private file or directory on Windows."""
    env = os.environ if env is None else env
    state, who = inspect(path, run, env)
    named = ", ".join(who)
    if state == "private":
        return "ok", ""
    if state == "shared":
        return "refuse", (f"{path} is readable by other accounts ({named}). Make it private: "
                          f"python3 scripts/install/windows_acl.py secure \"{path}\"")
    reason = (f"could not verify that only you can read {path}"
              + (f" (it names {named})" if named else " (Get-Acl and icacls gave no answer)"))
    if within_profile(path, env):
        return "warn", (f"WARNING: {reason}. It is under %USERPROFILE%, which Windows keeps "
                        "private by default, so BOSS goes on. Check it with: icacls "
                        f"\"{path}\"")
    return "refuse", (f"{reason}, and it is outside %USERPROFILE%, where other users usually "
                      "have access. Make it private: python3 scripts/install/windows_acl.py "
                      f"secure \"{path}\"")


_WARNED: set = set()


def shared(path: Path, *, run: Runner = _run, env: Optional[Mapping[str, str]] = None,
           stream=None) -> bool:
    """Whether PATH must be treated as readable by others (refused). An unverified file under
    the profile is allowed, with the warning printed once per process."""
    state, why = verdict(path, run=run, env=env)
    if state == "warn" and why not in _WARNED:
        _WARNED.add(why)
        print(why, file=stream or sys.stderr)
    if state == "refuse":
        print(why, file=stream or sys.stderr)
    return state == "refuse"


def secure_argvs(path: Path, env: Mapping[str, str], directory: bool) -> list:
    """The icacls calls that make PATH owner-only: first full control for this user, SYSTEM and
    Administrators with every inherited entry dropped (the usual one-line idiom), then the broad
    groups' own explicit entries removed. Inherited by what a directory will hold."""
    domain, user = _account(env)
    if not user:
        raise RuntimeError("USERNAME is not set, so the owner-only permissions cannot name you")
    me = f"{domain}\\{user}" if domain else user
    inherit = "(OI)(CI)" if directory else ""
    return [["icacls", str(path), "/inheritance:r", "/grant:r", f"{me}:{inherit}(F)",
             f"*{SYSTEM_SID}:{inherit}(F)", f"*{ADMINISTRATORS_SID}:{inherit}(F)"],
            ["icacls", str(path), "/remove:g", *(f"*{sid}" for sid in sorted(BROAD_SIDS))]]


def secure(path: Path, *, run: Runner = _run, env: Optional[Mapping[str, str]] = None) -> None:
    """Set the owner-only ACL on PATH and check it took; raises when it did not."""
    env = os.environ if env is None else env
    path = Path(path)
    for argv in secure_argvs(path, env, path.is_dir()):
        done = run(argv)
        if done.returncode != 0:
            raise RuntimeError(f"icacls could not make {path} private: "
                               f"{((done.stdout or '') + (done.stderr or '')).strip()[-300:]}")
    state, who = inspect(path, run, env)
    if state == "shared":
        raise RuntimeError(f"{path} is still readable by {', '.join(who)} after icacls")


def main(argv: list) -> int:
    if len(argv) != 3 or argv[1] not in ("secure", "check"):
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    if os.name != "nt":
        print("windows_acl.py is for Windows; on macOS and Linux use chmod 600.", file=sys.stderr)
        return 2
    path = Path(argv[2])
    if argv[1] == "secure":
        try:
            secure(path)
        except RuntimeError as error:
            print(error, file=sys.stderr)
            return 1
        print(f"{path}: only you, SYSTEM and Administrators can open it now.")
        return 0
    state, why = verdict(path)
    print(why or f"{path} is private.", file=sys.stdout if state == "ok" else sys.stderr)
    return 0 if state == "ok" else (0 if state == "warn" else 1)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
