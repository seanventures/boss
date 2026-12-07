"""What the agents' OWN tests are worth (BOSSAPP-1578): measured by the benchmark, never reported
by an agent.

The held acceptance tests say whether the change works. These numbers say whether the tests the
build wrote would have caught it if it did not:

    tests_added          test cases the change adds (`test(`/`it(` in JS, `def test_` in Python),
                         counted on the diff's added lines in test files
    seeded_bugs_caught   of the task's seeded bugs (bench/harness/seeded_bugs/<task>.yaml), how
                         many the branch's tests catch. Each bug is a set of exact edits on the
                         task's REFERENCE (the fixture overlaid with the scripted solution's
                         non-test files): the branch's test files are put on the reference, must
                         pass there (else they are bound to their own implementation and the bugs
                         are not measured), and catch a bug when they fail with it applied
    mutation_score       mutants killed / mutants made, where cheap: small operator swaps
                         (`<` -> `<=`, `===` -> `!==`, `and` -> `or`, ...) on the lines the change
                         added to its non-test source files, at most `max_mutants` of them, each
                         run against the branch's own test commands (a timeout counts as killed)

Every check runs the task's own `test_commands` in a throwaway copy of the tree: the held
acceptance tests are never in it, and nothing here writes to the branch.
"""
from __future__ import annotations

import contextlib
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Optional

import yaml

#: A command runner: (command, cwd, timeout) -> {"ok": bool, "exit_code", "seconds", "tail"}.
Runner = Callable[[str, Path, int], dict[str, Any]]

#: Where a test case starts, on an added line, per source suffix.
_TEST_CASE = {
    ".js": re.compile(r"^\s*(?:test|it)(?:\.(?:only|skip|todo))?\s*\("),
    ".mjs": re.compile(r"^\s*(?:test|it)(?:\.(?:only|skip|todo))?\s*\("),
    ".cjs": re.compile(r"^\s*(?:test|it)(?:\.(?:only|skip|todo))?\s*\("),
    ".ts": re.compile(r"^\s*(?:test|it)(?:\.(?:only|skip|todo))?\s*\("),
    ".py": re.compile(r"^\s*(?:async\s+)?def\s+test\w*\s*\("),
}
#: Never part of a measured tree: the held tests and the build's litter.
_LEAVE_OUT = ("bench_acceptance", ".git", "node_modules", "__pycache__", ".pytest_cache")
DEFAULT_MAX_MUTANTS = 12
MUTANT_TIMEOUT_S = 60
SUITE_TIMEOUT_S = 180


class SeededBugError(ValueError):
    """A seeded bug that cannot be applied to its reference (a `find` absent or repeated)."""


# ── which files are tests ────────────────────────────────────────────────────────────────────

def is_test_path(rel: str, test_paths: Optional[Iterable[str]] = None) -> bool:
    """A test file: under one of the fixture's `test_paths`, else by the usual names."""
    rel = rel.replace("\\", "/").removeprefix("./")
    paths = [p.rstrip("/") + "/" for p in (test_paths or []) if p.strip()]
    if paths:
        return any(rel.startswith(p) for p in paths)
    low = rel.lower()
    name = low.rsplit("/", 1)[-1]
    return ("/test/" in f"/{low}" or "/tests/" in f"/{low}" or "/__tests__/" in f"/{low}"
            or ".test." in name or ".spec." in name or name.startswith("test_")
            or name.endswith("_test.py"))


# ── the diff ─────────────────────────────────────────────────────────────────────────────────

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def parse_diff(diff: str) -> dict[str, dict[str, Any]]:
    """A `git diff -U0` as {new path: {"added": {line number: text}}} (deleted files left out)."""
    files: dict[str, dict[str, Any]] = {}
    current: Optional[dict[str, Any]] = None
    line_no = 0
    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            target = raw[4:].strip()
            if target == "/dev/null":
                current = None
            else:
                path = target[2:] if target.startswith("b/") else target
                current = files.setdefault(path, {"added": {}})
            continue
        if raw.startswith("--- ") or raw.startswith("diff --git"):
            continue
        m = _HUNK.match(raw)
        if m:
            line_no = int(m.group(1))
            continue
        if current is None:
            continue
        if raw.startswith("+"):
            current["added"][line_no] = raw[1:]
            line_no += 1
        elif raw.startswith(" "):
            line_no += 1
    return files


def count_tests_added(diff: dict[str, dict[str, Any]],
                      test_paths: Optional[Iterable[str]] = None) -> int:
    """Test cases on the added lines of test files (a parsed diff, `parse_diff`)."""
    total = 0
    for path, info in diff.items():
        pattern = _TEST_CASE.get(Path(path).suffix)
        if pattern is None or not is_test_path(path, test_paths):
            continue
        total += sum(1 for text in info["added"].values() if pattern.match(text))
    return total


# ── mutants ──────────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Mutant:
    path: str
    line: int
    col: int
    operator: str
    original: str
    replacement: str

    def apply(self, text: str) -> str:
        lines = text.split("\n")
        src = lines[self.line - 1]
        assert src[self.col:self.col + len(self.original)] == self.original, self
        lines[self.line - 1] = src[:self.col] + self.replacement + src[self.col + len(self.original):]
        return "\n".join(lines)

    def describe(self) -> str:
        return f"{self.path}:{self.line} {self.original!r} -> {self.replacement!r}"


# (name, pattern, replacement). Order matters only for the report; overlapping matches at one
# column are de-duplicated by keeping the longest operator (`<=` is not also mutated as `<`).
_JS_OPS = [
    ("eq-flip", r"===", "!=="), ("ne-flip", r"!==", "==="),
    ("le-to-lt", r"<=", "<"), ("ge-to-gt", r">=", ">"),
    ("lt-to-le", r"<(?![=<])", "<="), ("gt-to-ge", r"(?<![=>])>(?![=>])", ">="),
    ("and-to-or", r"&&", "||"), ("or-to-and", r"\|\|", "&&"),
    ("plus-to-minus", r"(?<![+\-=])\+(?![+=])", "-"), ("minus-to-plus", r"(?<![\-+=>])-(?![\-=>])", "+"),
    ("true-to-false", r"\btrue\b", "false"), ("false-to-true", r"\bfalse\b", "true"),
    ("not-dropped", r"!(?!=)", ""),
]
_PY_OPS = [
    ("eq-flip", r"==", "!="), ("ne-flip", r"!=", "=="),
    ("le-to-lt", r"<=", "<"), ("ge-to-gt", r">=", ">"),
    ("lt-to-le", r"<(?![=<])", "<="), ("gt-to-ge", r"(?<![=>-])>(?![=>])", ">="),
    ("and-to-or", r"\band\b", "or"), ("or-to-and", r"\bor\b", "and"),
    ("plus-to-minus", r"(?<![+\-=*/])\+(?![+=])", "-"), ("minus-to-plus", r"(?<![\-+=*/>])-(?![\-=>])", "+"),
    ("true-to-false", r"\bTrue\b", "False"), ("false-to-true", r"\bFalse\b", "True"),
    ("not-dropped", r"\bnot\s+", ""),
]
OPERATORS = {".js": _JS_OPS, ".mjs": _JS_OPS, ".cjs": _JS_OPS, ".py": _PY_OPS}


def code_mask(text: str, suffix: str) -> str:
    """The source with string literals and comments blanked to spaces (same length, newlines
    kept), so an operator is only ever found in code: Python's quotes, triple-quoted strings and
    `#` comments; JS's quotes, template literals and `//` / `/* */` comments."""
    py = suffix == ".py"
    out: list[str] = []
    i, n = 0, len(text)
    end: Optional[str] = None          # what closes the literal or comment we are in
    while i < n:
        ch = text[i]
        if end is not None:
            if text.startswith(end, i):
                out.append("\n" if end == "\n" else " " * len(end))
                i += len(end)
                end = None
                continue
            if ch == "\\" and end not in ("\n", "*/") and i + 1 < n:
                out.append(" " if text[i + 1] != "\n" else " \n")
                i += 2
                continue
            out.append("\n" if ch == "\n" else " ")
            if ch == "\n" and end in ("'", '"'):
                end = None             # an unterminated one-line string ends with its line
            i += 1
            continue
        if py and text.startswith(('"""', "'''"), i):
            end = text[i:i + 3]
        elif (py and ch == "#") or (not py and text.startswith("//", i)):
            end = "\n"
            out.append(" ")
            i += 1
            continue
        elif not py and text.startswith("/*", i):
            end = "*/"
        elif ch in "'\"" or (ch == "`" and not py):
            end = ch
        if end is not None:
            opener = 3 if end in ('"""', "'''") else 2 if end == "*/" else 1
            out.append(" " * opener)
            i += opener
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _is_regex_or_arrow_context(masked: str, col: int, length: int) -> bool:
    # `=>` (arrow), `->` (annotations) and `**` are never mutated as comparisons or arithmetic.
    around = masked[max(0, col - 1):col + length + 1]
    return "=>" in around or "->" in around or "**" in around


def find_mutants(path: str, text: str, lines: Optional[Iterable[int]] = None) -> list[Mutant]:
    """Every operator mutant on the given lines of a source file (all lines when None)."""
    suffix = Path(path).suffix
    ops = OPERATORS.get(suffix)
    if not ops:
        return []
    src = text.split("\n")
    masked_lines = code_mask(text, suffix).split("\n")
    wanted = sorted(set(lines)) if lines is not None else list(range(1, len(src) + 1))
    out: list[Mutant] = []
    for ln in wanted:
        if ln < 1 or ln > len(src):
            continue
        line = src[ln - 1]
        if line.strip().startswith(("import ", "from ", "export {")):
            continue
        masked = masked_lines[ln - 1]
        taken: dict[int, Mutant] = {}
        for name, pattern, repl in ops:
            for m in re.finditer(pattern, masked):
                col, original = m.start(), m.group(0)
                if not original or _is_regex_or_arrow_context(masked, col, len(original)):
                    continue
                cur = taken.get(col)
                if cur is None or len(original) > len(cur.original):
                    taken[col] = Mutant(path, ln, col, name, line[col:col + len(original)], repl)
        out.extend(taken[c] for c in sorted(taken))
    return out


def select_mutants(mutants: list[Mutant], cap: int) -> list[Mutant]:
    """At most `cap` mutants, spread evenly over the list (deterministic)."""
    if cap <= 0:
        return []
    if len(mutants) <= cap:
        return list(mutants)
    step = len(mutants) / cap
    return [mutants[int(i * step)] for i in range(cap)]


# ── running a suite in a throwaway tree ──────────────────────────────────────────────────────

#: What a suite run inherits from the environment. HOME is never among them: every run gets its
#: own throwaway HOME (or the sandbox's), so an agent's test never reads or writes the real one.
_SAFE_ENV = ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "PLAYWRIGHT_BROWSERS_PATH")


class IsolationRequired(RuntimeError):
    """The agent's tests would run unisolated on a run that did not accept that."""


def _owned_run(argv: list[str], *, cwd: Path, env: dict[str, str], timeout: int,
               owner_id: Optional[str] = None) -> subprocess.CompletedProcess:
    """One command, OWNED (services/owned_process): its own process group, and on a timeout or
    any exit the WHOLE tree is ended (npm -> sh -> node included), never just the leader. Under
    `owner_id` with a bound sandbox uid it runs as that uid, through boss-sandbox-exec."""
    from ..services import owned_process

    if owner_id is None:
        return owned_process.run(argv, cwd=cwd, env=env, timeout=timeout, capture_output=True,
                                 text=True, sandboxed=False)
    with owned_process.owner_scope("sandbox", owner_id):
        return owned_process.run(argv, cwd=cwd, env=env, timeout=timeout, capture_output=True,
                                 text=True)


class Isolation:
    """Where the measured tests run. Agent-written tests are untrusted code.

    * isolated: a sandbox uid leased for the measurement (sandbox_identity, boss-sandbox-exec):
      every tree is made in its run directory and every command runs as that uid, with the
      sandbox's own HOME and TMPDIR;
    * unisolated (no helper on this host): as this process's user, but each command with a fresh
      throwaway HOME, never the real one. A real-engine run refuses this unless it was started
      with --allow-unisolated (`require=True` raises IsolationRequired).
    """

    def __init__(self, work: Path, ident: Any = None, owner_id: Optional[str] = None):
        self.work = Path(work)
        self.ident = ident
        self.owner_id = owner_id if ident is not None else None

    @property
    def isolated(self) -> bool:
        return self.ident is not None

    def new_dir(self, prefix: str) -> Path:
        if self.ident is not None:
            return Path(self.ident.workspace(prefix))
        self.work.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix=prefix, dir=self.work))

    def run(self, command: str, cwd: Path, timeout: int) -> dict[str, Any]:
        started = time.monotonic()
        env = {k: os.environ[k] for k in _SAFE_ENV if k in os.environ}
        env["CI"] = "1"
        home = None
        if self.ident is None:
            self.work.mkdir(parents=True, exist_ok=True)
            home = tempfile.mkdtemp(prefix="home-", dir=self.work)
            env.update(HOME=home, TMPDIR=home)
        try:
            done = _owned_run(shlex.split(command), cwd=cwd, env=env, timeout=timeout,
                              owner_id=self.owner_id)
            ok, code = done.returncode == 0, done.returncode
            out = (done.stdout or "") + (done.stderr or "")
        except subprocess.TimeoutExpired:
            ok, code, out = False, None, f"timed out after {timeout}s (the whole tree was ended)"
        except OSError as exc:
            ok, code, out = False, None, f"could not run: {exc}"
        finally:
            if home:
                shutil.rmtree(home, ignore_errors=True)
        return {"command": command, "ok": ok, "exit_code": code,
                "seconds": round(time.monotonic() - started, 2), "tail": out[-800:]}


def default_runner(command: str, cwd: Path, timeout: int) -> dict[str, Any]:
    """One command, unisolated, with its own throwaway HOME and its whole tree ended on timeout."""
    return Isolation(Path(tempfile.gettempdir()) / "boss-bench-quality").run(command, cwd, timeout)


@contextlib.contextmanager
def isolation(work: Path, *, require: bool = False) -> Iterator[Isolation]:
    """An Isolation for one measurement: a sandbox uid when this host has boss-sandbox-exec
    (released, with everything it ran, at the end), else unisolated — refused when `require`."""
    from ..services import sandbox_identity

    owner_id = f"bench_quality_{uuid.uuid4().hex[:12]}"
    ident = None
    try:
        ident = sandbox_identity.acquire(owner_id, what="bench quality", seed_logins=False)
    except sandbox_identity.SandboxUnavailable as exc:
        if require:
            raise IsolationRequired(f"the agent's tests cannot be sandboxed here: {exc}") from None
    if ident is None and require:
        raise IsolationRequired(
            "the agent's tests would run UNISOLATED as you (no boss-sandbox-exec on this host): "
            "pass --allow-unisolated to accept that, or run in the worker image")
    try:
        yield Isolation(work, ident, owner_id)
    finally:
        if ident is not None:
            sandbox_identity.release(owner_id)


def run_suite(commands: list[str], cwd: Path, run: Runner, timeout: int) -> dict[str, Any]:
    """Every command in order; the suite passes when all do. Stops at the first failure."""
    seconds = 0.0
    for command in commands:
        r = run(command, cwd, timeout)
        seconds += float(r.get("seconds") or 0)
        if not r.get("ok"):
            return {"ok": False, "failed": command, "seconds": round(seconds, 2),
                    "tail": str(r.get("tail") or "")[-400:]}
    return {"ok": True, "seconds": round(seconds, 2)}


def tree_of(root: Path) -> dict[str, bytes]:
    """{relative path: bytes} of a working tree, the held tests and litter left out."""
    out: dict[str, bytes] = {}
    for path in sorted(Path(root).rglob("*")):
        rel = path.relative_to(root)
        if path.is_file() and not any(p in _LEAVE_OUT for p in rel.parts) \
                and rel.suffix not in (".pyc", ".pyo"):
            out[rel.as_posix()] = path.read_bytes()
    return out


def write_tree(files: dict[str, bytes], dest: Path) -> Path:
    for rel, data in files.items():
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return dest


# ── seeded bugs ──────────────────────────────────────────────────────────────────────────────

def load_bugs(path: Path) -> list[dict[str, Any]]:
    """The seeded bugs file: {"bugs": [{id, class, about, edits: [{file, find, replace}]}]}."""
    try:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise SeededBugError(f"{path}: not a readable seeded bugs file ({type(exc).__name__})") from None
    bugs = raw.get("bugs") if isinstance(raw, dict) else None
    if not isinstance(bugs, list) or not bugs:
        raise SeededBugError(f"{path}: a non-empty `bugs` list is required")
    seen: set[str] = set()
    for b in bugs:
        if not isinstance(b, dict) or not isinstance(b.get("id"), str) or not b["id"].strip():
            raise SeededBugError(f"{path}: every bug needs an id")
        if b["id"] in seen:
            raise SeededBugError(f"{path}: bug {b['id']} is listed twice")
        seen.add(b["id"])
        if not isinstance(b.get("about"), str) or not b["about"].strip():
            raise SeededBugError(f"{path}: bug {b['id']} needs `about` (what is wrong, in words)")
        edits = b.get("edits")
        if not isinstance(edits, list) or not edits or not all(
                isinstance(e, dict) and isinstance(e.get("file"), str)
                and isinstance(e.get("find"), str) and e["find"]
                and isinstance(e.get("replace"), str) and e["find"] != e["replace"]
                for e in edits):
            raise SeededBugError(f"{path}: bug {b['id']} needs edits of {{file, find, replace}} "
                                 "that each change something")
    return bugs


def apply_bug(files: dict[str, bytes], bug: dict[str, Any]) -> dict[str, bytes]:
    """`files` with the bug's edits applied in order. Each `find` must occur exactly once."""
    out = dict(files)
    for e in bug["edits"]:
        if e["file"] not in out:
            raise SeededBugError(f"bug {bug['id']}: {e['file']} is not in the reference")
        text = out[e["file"]].decode("utf-8")
        hits = text.count(e["find"])
        if hits != 1:
            raise SeededBugError(f"bug {bug['id']}: its edit of {e['file']} matches {hits} "
                                 "times in the reference (exactly once is required)")
        out[e["file"]] = text.replace(e["find"], e["replace"]).encode("utf-8")
    return out


def reference_tree(fixture: dict[str, bytes], solution: dict[str, bytes],
                   test_paths: Optional[Iterable[str]] = None) -> dict[str, bytes]:
    """The task's reference implementation WITHOUT tests: the fixture overlaid with the scripted
    solution, every test file taken out (the suite under measurement brings its own)."""
    merged = {**fixture, **solution}
    return {rel: data for rel, data in merged.items() if not is_test_path(rel, test_paths)}


def seeded_bug_check(*, reference: dict[str, bytes], tests: dict[str, bytes],
                     bugs: list[dict[str, Any]], commands: list[str], work: Path,
                     run: Optional[Runner] = None, iso: Optional[Isolation] = None,
                     timeout: int = SUITE_TIMEOUT_S) -> dict[str, Any]:
    """How many seeded bugs the given test files catch, on the task's reference."""
    iso = iso or Isolation(work)
    run = run or iso.run
    out: dict[str, Any] = {"total": len(bugs), "caught": 0, "valid": False, "bugs": []}
    base = write_tree({**reference, **tests}, iso.new_dir("ref-"))
    try:
        first = run_suite(commands, base, run, timeout)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    if not first["ok"]:
        out["reason"] = ("the tests fail on the reference implementation, so they are bound to "
                         "their own implementation and catch nothing measurable: "
                         + str(first.get("tail") or "")[-300:])
        return out
    out["valid"] = True
    for bug in bugs:
        tree = write_tree({**apply_bug(reference, bug), **tests},
                          iso.new_dir(f"bug-{bug['id']}-"))
        try:
            r = run_suite(commands, tree, run, timeout)
        finally:
            shutil.rmtree(tree, ignore_errors=True)
        caught = not r["ok"]
        out["caught"] += 1 if caught else 0
        out["bugs"].append({"id": bug["id"], "class": bug.get("class"), "caught": caught})
    return out


def mutation_check(*, tree: dict[str, bytes], diff: dict[str, dict[str, Any]],
                   test_paths: Optional[Iterable[str]], commands: list[str], work: Path,
                   max_mutants: int = DEFAULT_MAX_MUTANTS, run: Optional[Runner] = None,
                   iso: Optional[Isolation] = None,
                   timeout: int = MUTANT_TIMEOUT_S) -> dict[str, Any]:
    """Mutants on the lines the change added to non-test source files, against its own tests."""
    iso = iso or Isolation(work)
    run = run or iso.run
    candidates: list[Mutant] = []
    for path, info in sorted(diff.items()):
        if is_test_path(path, test_paths) or path not in tree or not info["added"]:
            continue
        candidates += find_mutants(path, tree[path].decode("utf-8", "replace"), info["added"])
    chosen = select_mutants(candidates, max_mutants)
    out: dict[str, Any] = {"candidates": len(candidates), "total": 0, "killed": 0, "score": None,
                           "survivors": []}
    if not chosen:
        out["reason"] = "no mutable line in the change's source files"
        return out
    root = write_tree(tree, iso.new_dir("mut-"))
    try:
        first = run_suite(commands, root, run, timeout)
        if not first["ok"]:
            out["reason"] = "the change's own tests fail without any mutant, so none is measured"
            return out
        for m in chosen:
            original = tree[m.path].decode("utf-8")
            (root / m.path).write_text(m.apply(original), encoding="utf-8")
            try:
                r = run_suite(commands, root, run, timeout)
            finally:
                (root / m.path).write_text(original, encoding="utf-8")
            out["total"] += 1
            if r["ok"]:
                out["survivors"].append(m.describe())
            else:
                out["killed"] += 1
    finally:
        shutil.rmtree(root, ignore_errors=True)
    out["score"] = round(out["killed"] / out["total"], 6) if out["total"] else None
    return out


# ── one task ─────────────────────────────────────────────────────────────────────────────────

def quality_config(suite: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    fixture = suite["fixtures"][task["fixture"]]
    q = task.get("quality") or {}
    return {"test_paths": list(fixture.get("test_paths") or []),
            "seeded_bugs": q.get("seeded_bugs"),
            "mutation": bool(q.get("mutation")),
            "max_mutants": int(q.get("max_mutants") or DEFAULT_MAX_MUTANTS)}


def _git_diff(checkout: Path, base_sha: str) -> str:
    done = subprocess.run(["git", "diff", "-U0", "--no-color", "--no-renames", base_sha, "HEAD"],
                          cwd=checkout, capture_output=True, text=True, timeout=60)
    if done.returncode != 0:
        raise RuntimeError(f"git diff: {done.stderr.strip()[:300]}")
    return done.stdout


def empty_metrics() -> dict[str, Any]:
    return {"tests_added": 0, "seeded_bugs_caught": 0, "seeded_bugs_total": 0,
            "mutants_killed": 0, "mutants_total": 0, "mutation_score": None}


def measure_quality(suite: dict[str, Any], task: dict[str, Any], *, checkout: Path, base_sha: str,
                    work: Path, run: Optional[Runner] = None, require_isolation: bool = False,
                    diff_text: Optional[str] = None) -> dict[str, Any]:
    """{"metrics": {...}, "detail": {...}} for the branch checked out at `checkout`. The
    branch's tests are untrusted: they run in a sandbox when the host has one (`isolation`),
    and `require_isolation` refuses to run them otherwise (IsolationRequired)."""
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    with isolation(work, require=require_isolation) as iso:
        out = _measure(suite, task, checkout=checkout, base_sha=base_sha, work=work, run=run,
                       iso=iso, diff_text=diff_text)
    out["detail"]["isolated"] = iso.isolated
    return out


def _measure(suite: dict[str, Any], task: dict[str, Any], *, checkout: Path, base_sha: str,
             work: Path, run: Optional[Runner], iso: Isolation,
             diff_text: Optional[str]) -> dict[str, Any]:
    from .suite import resolve, tree_files

    cfg = quality_config(suite, task)
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    metrics = empty_metrics()
    detail: dict[str, Any] = {}
    diff = parse_diff(diff_text if diff_text is not None else _git_diff(checkout, base_sha))
    metrics["tests_added"] = count_tests_added(diff, cfg["test_paths"])
    tree = tree_of(checkout)
    commands = list(task["test_commands"])
    if cfg["seeded_bugs"]:
        bugs = load_bugs(resolve(suite, cfg["seeded_bugs"]))
        fixture = tree_files(resolve(suite, suite["fixtures"][task["fixture"]]["path"]))
        solution = tree_files(resolve(suite, task["scripted"]["solution"]))
        reference = reference_tree(fixture, solution, cfg["test_paths"])
        tests = {rel: data for rel, data in tree.items() if is_test_path(rel, cfg["test_paths"])}
        sb = seeded_bug_check(reference=reference, tests=tests, bugs=bugs, commands=commands,
                              work=work, run=run, iso=iso)
        metrics["seeded_bugs_caught"], metrics["seeded_bugs_total"] = sb["caught"], sb["total"]
        detail["seeded_bugs"] = sb
    if cfg["mutation"]:
        mu = mutation_check(tree=tree, diff=diff, test_paths=cfg["test_paths"], commands=commands,
                            work=work, max_mutants=cfg["max_mutants"], run=run, iso=iso)
        metrics["mutants_killed"], metrics["mutants_total"] = mu["killed"], mu["total"]
        metrics["mutation_score"] = mu["score"]
        detail["mutation"] = mu
    return {"metrics": metrics, "detail": detail}
