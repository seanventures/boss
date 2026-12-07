#!/usr/bin/env python3
"""`boss check-onboarding`: check a repository's `.boss/` files before an onboarding run.

    boss check-onboarding [PATH] [--project PROJECT] [--json]
    boss check-onboarding --default-branch [--project PROJECT] [--json]

PATH (default: the current folder) is a working copy of the gateway's repository: its
`.boss/validators.yaml`, `.boss/rulesets/*.yaml` and `.boss/contract_tests.yaml` are sent to
POST /v1/projects/{project}/onboarding/check with the repository's file list, and BOSS checks
them with the same readers a run uses and this install's sandbox allowlist, plus the project's
config targets. `--default-branch` checks what is merged on the project's default branch instead:
what the next run will read. A PATH that is not a folder is an error, and a `.boss` that is a
symlink is refused (a run never reads files from outside the repository).

Nothing runs: not the checker, not a request to a target. Exit codes: 0 no errors, 1 errors
(or refused), 2 usage. AUTH: the person's own token on stdin from boss.sh, never an argument,
never printed. Stdlib only. BOSSAPP-1593.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional

EXIT_ERRORS = 1
EXIT_USAGE = 2
FILES = (".boss/validators.yaml", ".boss/contract_tests.yaml")
RULESETS = ".boss/rulesets"
MAX_BYTES = 256 * 1024
MAX_PATHS = 20000
_SKIP = {".git", "node_modules", "vendor", ".venv", "venv", "__pycache__", "dist", "build"}


def boss_files(root: Path) -> dict[str, Optional[str]]:
    """The `.boss/` files a run reads, as text (a missing one is not sent)."""
    out: dict[str, Optional[str]] = {}
    for rel in FILES:
        p = root / rel
        if p.is_file() and not p.is_symlink():
            out[rel] = p.read_text(encoding="utf-8", errors="replace")[:MAX_BYTES + 1]
    rs = root / RULESETS
    if rs.is_dir():
        for p in sorted(rs.iterdir()):
            if p.is_file() and not p.is_symlink() and p.suffix in (".yaml", ".yml"):
                out[f"{RULESETS}/{p.name}"] = p.read_text(encoding="utf-8",
                                                           errors="replace")[:MAX_BYTES + 1]
    return out


def repo_paths(root: Path) -> list[str]:
    """The repository's files: `git ls-files` in a git working copy, else a bounded walk."""
    try:
        got = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True,
                             timeout=30)
        if got.returncode == 0:
            return [p for p in got.stdout.decode("utf-8", "replace").split("\0") if p][:MAX_PATHS]
    except (OSError, subprocess.SubprocessError):
        pass
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP]
        for name in filenames:
            out.append(str(Path(dirpath, name).relative_to(root)).replace(os.sep, "/"))
            if len(out) >= MAX_PATHS:
                return out
    return out


def call(api: str, token: str, path: str, body: dict) -> tuple[int, Any]:
    req = urllib.request.Request(api.rstrip("/") + path, data=json.dumps(body).encode(),
                                 method="POST")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"null")
        except ValueError:
            return exc.code, None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise SystemExit(f"boss: could not reach BOSS at {api} ({exc}). Is BOSS running?") \
            from None


def said(body: Any, code: int) -> str:
    if isinstance(body, dict):
        detail = body.get("detail")
        if isinstance(detail, dict):
            detail = detail.get("message") or detail.get("headline")
        return str(body.get("message") or detail or body.get("error") or f"HTTP {code}")
    return f"HTTP {code}"


def render(report: dict) -> str:
    problems = report.get("problems") or []
    count = {lvl: sum(1 for p in problems if p.get("level") == lvl)
             for lvl in ("error", "warning", "note")}
    lines = [f"Checked {report.get('source')}: {count['error']} error(s), "
             f"{count['warning']} warning(s), {count['note']} note(s)."]
    v = report.get("validators") or []
    rs = report.get("rulesets") or []
    lines.append(f"  Checkers: {', '.join(v) or 'none'} · Rulesets: "
                 f"{', '.join(str(r.get('id')) for r in rs) or 'none'} · Contract tests: "
                 f"{report.get('contract_cases', 0)} · Config targets: "
                 f"{len(report.get('targets') or [])}")
    for p in problems:
        lines.append(f"{p.get('level', ''):<8}{p.get('file', '')}: {p.get('message', '')}")
        if p.get("fix"):
            lines.append(f"{'':<8}Fix: {p['fix']}")
    if report.get("ok"):
        lines.append("Ready: a run will read these files as they are.")
    else:
        lines.append("Not ready: fix the errors above before you start a run.")
    return "\n".join(lines)


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="boss check-onboarding",
                                description="Check a repository's .boss/ files before a run.")
    p.add_argument("path", nargs="?", default=".",
                   help="a working copy of the repository (default: here); a value that is not "
                        "a folder checks the project's default branch")
    p.add_argument("--project", default=os.environ.get("BOSS_RUNS_PROJECT")
                   or os.environ.get("BOSS_PROJECT") or "")
    p.add_argument("--default-branch", action="store_true", dest="default_branch",
                   help="check what is merged on the project's default branch")
    p.add_argument("--json", action="store_true", help="print the API's JSON")
    return p


def main(argv: Optional[list] = None, *, stdin=None) -> int:
    args = parser().parse_args(argv)
    if not args.project:
        print("boss: which project? Pass --project (its id is in the console's address bar), "
              "or run this inside a working copy from boss clone.", file=sys.stderr)
        return EXIT_USAGE
    root = Path(args.path).expanduser()
    body: dict[str, Any] = {}
    if not args.default_branch and not root.is_dir():
        print(f"boss: {args.path} is not a folder. Give a working copy of the repository, or "
              "--default-branch to check what is merged.", file=sys.stderr)
        return EXIT_USAGE
    if not args.default_branch and (root / ".boss").is_symlink():
        print(f"boss: {root / '.boss'} is a symlink; a run reads .boss/ from the repository "
              "itself. Replace it with the real folder.", file=sys.stderr)
        return EXIT_ERRORS
    if not args.default_branch:
        files = boss_files(root)
        if not files:
            print(f"boss: {root} has no .boss/validators.yaml, .boss/rulesets/ or "
                  ".boss/contract_tests.yaml. Is it the repository's root? (--default-branch "
                  "checks the project's default branch.)", file=sys.stderr)
            return EXIT_ERRORS
        body = {"files": files, "paths": repo_paths(root)}
    token = (stdin or sys.stdin).readline().strip()
    if not token:
        print("boss: no token on stdin (boss check-onboarding is started by boss.sh).",
              file=sys.stderr)
        return EXIT_ERRORS
    api = os.environ.get("BOSS_RUNS_API") or "http://127.0.0.1:8000"
    code, report = call(api, token, f"/v1/projects/{urllib.parse.quote(args.project, safe='')}"
                                    "/onboarding/check", body)
    if code != 200 or not isinstance(report, dict):
        print(f"boss: {said(report, code)}", file=sys.stderr)
        return EXIT_ERRORS
    print(json.dumps(report) if args.json else render(report))
    return 0 if report.get("ok") else EXIT_ERRORS


if __name__ == "__main__":
    sys.exit(main())
