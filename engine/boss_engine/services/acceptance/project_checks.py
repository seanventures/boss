"""THE PROJECT'S OWN CHECKS, RUN AS EVIDENCE (BOSSAPP-1229 AA-N follow-up).

On the Northgate v1 replay both live engines read the code, ran the linter on the EXAMPLES, and
never ran it on the files the project SHIPS: "the shipped tenant configs fail gwlint" (RC-9) was
missed on every engine. A person checking the work runs the project's own validators on what it
ships first; the Acceptance Agent now does the same, before it plans, on every engine:

  DECLARED, NEVER GUESSED. A check is what the project declares:
    1. `.boss/validators.yaml` in the delivered tree (the same file the build's repo checks and
       the onboarding chain read): each validator runs on EVERY tracked file its `applies_to`
       matches, not only the files the change touched;
    2. the project's acceptance settings (`checks:` on the acceptance policy — the project's
       pipeline profile or the workflow step): `{id, run, applies_to}` in the same shape, for a
       project whose validator is not (yet) declared in its tree;
    3. the conventional entry points of the tree's own manifests: a `lint` / `validate` script
       of the tracked package.json, a `lint` / `validate` target of the tracked Makefile.
  BOSS RUNS THEM, IN THE SEALED CLONE, AND RECORDS THEM. Each run is an ordinary recorded
    command (E1, E2, ...) — the plan and the judge see the results, and verdict checks citations
    of them like any other command.
  A FAILURE IS A FINDING, WHATEVER THE MODEL SAYS. A declared check that fails on a shipped
    file is a MAJOR finding written by BOSS (`findings`), in the ledger beside the agent's own.
  A MISSING TOOL IS NOT A FAILURE. A check that could not run here (the tool or a dependency is
    not installed, the executable is not allowed) is said as "couldn't check" (`env_failure`),
    never a finding and never MISSING.
"""
from __future__ import annotations

import fnmatch
import json
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

#: At most this many files per declared check, and this many check runs in all.
FILES_PER_CHECK = 12
MAX_RUNS = 20
#: Each check run gets at most this long (a linter on one file; the whole run is also bounded by
#: the session's own time limit).
CHECK_TIMEOUT = 60
#: Conventional manifest entry points that ARE a project's own check (never `test`: the suite is
#: the work's tests, judged per item).
ENTRY_NAMES = ("lint", "validate")


@dataclass
class Check:
    """One declared check: what runs, on which file, and where it was declared."""
    id: str
    command: str
    source: str
    file: Optional[str] = None

    def label(self) -> str:
        return f"{self.id} on {self.file}" if self.file else self.id


@dataclass
class CheckRun:
    check: Check
    command_id: str
    exit: Optional[int]
    passed: bool
    env_failure: Optional[str] = None
    excerpt: str = ""


@dataclass
class ChecksResult:
    runs: list[CheckRun] = field(default_factory=list)
    #: Problems with a declaration itself (an unreadable .boss/validators.yaml), said plainly.
    notes: list[str] = field(default_factory=list)

    @property
    def findings(self) -> list[str]:
        """FINDING lines (the reviewer's format, review_comments.parse_findings) for every
        declared check that FAILED on a shipped file — written by BOSS, not by the model."""
        out = []
        for r in self.runs:
            if r.passed or r.env_failure:
                continue
            where = f"{r.check.file}:1" if r.check.file else r.command_id
            what = (f"Shipped file {r.check.file} fails the project's own check {r.check.id}"
                    if r.check.file else f"The project's own check {r.check.id} fails")
            tail = f": {r.excerpt}" if r.excerpt else ""
            out.append(f"FINDING: MAJOR {where} — {what} — {r.command_id} exit {r.exit}{tail} "
                       "[new]")
        return out

    def prompt_block(self) -> str:
        """The checks as the plan and the judge read them."""
        if not self.runs and not self.notes:
            return ""
        lines = ["THE PROJECT'S OWN CHECKS (BOSS ran these first, on the files the project ships):"]
        for r in self.runs:
            state = ("passed" if r.passed
                     else f"COULDN'T CHECK ({r.env_failure})" if r.env_failure
                     else f"FAILED (exit {r.exit})")
            lines.append(f"  [{r.command_id}] {r.check.label()}: {state}")
        lines.extend(f"  note: {n}" for n in self.notes)
        lines.append("A shipped file that fails the project's own check is a FINDING. A check "
                     "BOSS could not run here is UNCHECKED, never MISSING.")
        return "\n".join(lines)


# ── environment failures ─────────────────────────────────────────────────────────────────────

_NODE_MODULE = re.compile(r"Cannot find (?:module|package) '([^']+)'")
_PY_MODULE = re.compile(r"ModuleNotFoundError: No module named '([^']+)'")
_NOT_FOUND = re.compile(r"(?im)(?:^|[\s:])([\w.\-]+): (?:command )?not found\b|"
                        r"exec: \"?([\w.\-]+)\"?: executable file not found")
_DAEMON = re.compile(r"(?i)cannot connect to the docker daemon|docker(?:\.sock)?: (?:no such file|"
                     r"permission denied)")
_GO_MOD = re.compile(r"(?i)missing go\.sum entry|cannot find module providing package|"
                     r"go: downloading|dial tcp: lookup proxy\.golang\.org")
_TOOLS = frozenset({"docker", "docker-compose", "go", "node", "npm", "npx", "python3", "python",
                    "make", "java", "mvn", "gradle", "cargo"})
_NOT_ALLOWED = re.compile(r"(?i)not allowlisted|is not available here")


def env_failure(cmd: Any) -> Optional[str]:
    """Why a recorded command could not run HERE (a tool or dependency missing in the sandbox),
    in a few plain words; None when it ran and its result is about the work.

    Model-agnostic and structural: the sandbox refusing the executable, exit 127, the
    interpreter's own "module not found" errors, a daemon that is not there."""
    get = (lambda k, d=None: cmd.get(k, d)) if isinstance(cmd, Mapping) else (
        lambda k, d=None: getattr(cmd, k, d))
    refused = str(get("refused") or "")
    argv0 = ""
    try:
        argv0 = Path((shlex.split(str(get("cmd") or "")) or [""])[0]).name
    except ValueError:
        pass
    if refused:
        return f"{argv0 or 'the tool'} is not available here" if _NOT_ALLOWED.search(refused) \
            else None
    text = f"{get('stdout') or ''}\n{get('stderr') or ''}"
    code = get("exit")
    if code in (0, None) and not get("timed_out"):
        return None
    m = _NODE_MODULE.search(text) or _PY_MODULE.search(text)
    # A PACKAGE that is not installed is the sandbox's; a missing FILE of the work (a path the
    # command named: '/…/gwlint/src/cli.js', './x') is the work's own gap.
    if m and not m.group(1).startswith(("/", ".")):
        return f"the dependency {m.group(1)} is not installed here"
    if _DAEMON.search(text):
        return "docker is not available here"
    if code == 127:
        return f"{argv0 or 'the tool'} is not installed here"
    m = _NOT_FOUND.search(text)
    tool = (m.group(1) or m.group(2)) if m else None
    if tool and (tool == argv0 or tool in _TOOLS):
        return f"{tool} is not installed here"
    if _GO_MOD.search(text):
        return "Go modules are not downloaded here"
    return None


# ── what the project declares ────────────────────────────────────────────────────────────────

def _matches(path: str, globs: Sequence[str]) -> bool:
    return any(fnmatch.fnmatch(path, g) for g in globs)


def _from_validators(items: Iterable[Mapping[str, Any]], tracked: Sequence[str],
                     source: str) -> list[Check]:
    out: list[Check] = []
    for v in items:
        vid, run = str(v.get("id") or "").strip(), str(v.get("run") or "").strip()
        globs = v.get("applies_to") or []
        globs = [globs] if isinstance(globs, str) else [str(g) for g in globs]
        if not vid or not run:
            continue
        if "{file}" not in run:
            out.append(Check(id=vid, command=run, source=source))
            continue
        files = [p for p in tracked if _matches(p, globs)][:FILES_PER_CHECK]
        out.extend(Check(id=vid, command=run.replace("{file}", shlex.quote(p)), source=source,
                         file=p) for p in files)
    return out


def _entry_points(root: Path, tracked: frozenset) -> list[Check]:
    out: list[Check] = []
    if "package.json" in tracked:
        try:
            scripts = json.loads((root / "package.json").read_text(encoding="utf-8",
                                                                    errors="ignore")
                                 ).get("scripts") or {}
        except (OSError, ValueError, AttributeError):
            scripts = {}
        out.extend(Check(id=f"npm run {n}", command=f"npm run {n}", source="package.json")
                   for n in ENTRY_NAMES if isinstance(scripts, Mapping) and n in scripts)
    if "Makefile" in tracked:
        try:
            text = (root / "Makefile").read_text(encoding="utf-8", errors="ignore")
        except OSError:
            text = ""
        for n in ENTRY_NAMES:
            if re.search(rf"(?m)^{n}\s*::?(?!=)", text):
                out.append(Check(id=f"make {n}", command=f"make {n}", source="Makefile"))
    return out


def declared(root: Any, tracked: Iterable[str], *,
             configured: Iterable[Mapping[str, Any]] = ()) -> tuple[list[Check], list[str]]:
    """Every check the project declares for this tree, in order (tree file, project settings,
    manifest entry points), de-duplicated by command; and notes on declarations BOSS could not
    read."""
    from .. import validators as _v

    root = Path(root)
    files = sorted(set(tracked))
    tracked_set = frozenset(files)
    notes: list[str] = []
    checks: list[Check] = []
    if _v.FILE in tracked_set:
        try:
            checks += _from_validators(_v.load(root), files, _v.FILE)
        except Exception as exc:  # noqa: BLE001 — a broken declaration is said, never a crash
            notes.append(f"{_v.FILE} could not be read: {str(exc)[:160]}")
    checks += _from_validators(list(configured or ()), files, "project settings")
    checks += _entry_points(root, tracked_set)
    seen: set[str] = set()
    out = []
    for c in checks:
        if c.command in seen:
            continue
        seen.add(c.command)
        out.append(c)
    return out[:MAX_RUNS], notes


def _json_problems(text: str) -> Optional[str]:
    """A JSON report's problems in a few words: `3 problems: rule-a (line 6), rule-b (line 9)`."""
    try:
        data = json.loads(text)
    except ValueError:
        return None
    lists = [v for v in (data.values() if isinstance(data, Mapping) else [data])
             if isinstance(v, list) and v and all(isinstance(x, Mapping) for x in v)]
    if not lists:
        return None
    rows = lists[0]
    named = []
    for r in rows[:3]:
        rid = r.get("rule_id") or r.get("ruleId") or r.get("rule") or r.get("id") or r.get("code")
        line = r.get("line") or (r.get("location") or {}).get("line") if isinstance(
            r.get("location"), Mapping) else r.get("line")
        if rid:
            named.append(f"{rid}" + (f" (line {line})" if line else ""))
    more = f", +{len(rows) - len(named)} more" if len(rows) > len(named) and named else ""
    return f"{len(rows)} problem{'s' if len(rows) != 1 else ''}" + (
        f": {', '.join(named)}{more}" if named else "")


def _excerpt(cmd: Any) -> str:
    """What the check's report says is wrong, in a line (for the finding)."""
    out = str(getattr(cmd, "stdout", "") or "")
    said = _json_problems(out.strip())
    if said:
        return said
    text = f"{out}\n{getattr(cmd, 'stderr', '') or ''}"
    for line in text.splitlines():
        s = " ".join(line.split())
        if s and re.search(r"(?i)\b(error|fail|violation|invalid|P[0-3]\b|[A-Z]{2,}-[A-Z0-9-]+)",
                           s):
            return s[:200]
    first = next((" ".join(x.split()) for x in text.splitlines() if x.strip()), "")
    return first[:200]


def run(sbx: Any, *, configured: Iterable[Mapping[str, Any]] = (),
        timeout: int = CHECK_TIMEOUT, budget_left: Any = None) -> ChecksResult:
    """Run every declared check in the sandbox (recorded commands). `budget_left()` -> seconds
    left or None; the checks stop when the session's time is spent."""
    result = ChecksResult()
    try:
        tracked = sbx.tracked_files()
    except Exception:  # noqa: BLE001 — no tracked list, no checks (said)
        result.notes.append("the delivered files could not be listed; no project check ran")
        return result
    checks, result.notes = declared(sbx.root, tracked, configured=configured)
    for c in checks:
        left = budget_left() if callable(budget_left) else None
        if left is not None and left <= 1:
            result.notes.append("the time limit was reached before every project check ran")
            break
        t = int(timeout if left is None else max(1, min(timeout, int(left))))
        cmd = sbx.exec(c.command, timeout=t)
        why = env_failure(cmd)
        if cmd.refused and not why:
            why = f"not run here: {cmd.refused[:120]}"
        if getattr(cmd, "timed_out", False) and not why:
            why = "it did not finish in time"
        if hasattr(cmd, "check"):
            cmd.check = c.id
        result.runs.append(CheckRun(check=c, command_id=cmd.id, exit=cmd.exit,
                                    passed=(cmd.exit == 0 and not why), env_failure=why,
                                    excerpt="" if why or cmd.exit == 0 else _excerpt(cmd)))
    return result


__all__ = ["Check", "CheckRun", "ChecksResult", "declared", "env_failure", "run"]
