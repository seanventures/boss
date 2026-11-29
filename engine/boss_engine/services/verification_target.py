"""APP-3 (#93) — web-appropriate verification target.

The governed loop's authoritative check was hardcoded to ``python3 -m unittest discover -v`` (spec 09
§2.4). A React/Next/Vite app's *actual* health signals — does it compile, typecheck, lint, render —
were never run, so Amplify (the repair loop) had no web-native signal to optimize against: it could
make a page "more correct" by unittest while it stayed broken as a web app.

This resolves the verification command set from the **project type**:

  - **web / TS** → ``npm run build`` (compiles) → ``tsc --noEmit`` (typechecks) → ``eslint`` (lints) →
    ``playwright test`` (a minimal e2e that loads the primary route and asserts real content). These are
    exactly the scripts APP-1's scaffold defines, so the target is knowable in advance.
  - **python** → the existing ``unittest`` default, unchanged.

Additive and profile-selected: explicit ``test_commands`` on the task always win; Python tasks are
untouched. Because the repair loop re-issues with whatever the authoritative check printed, switching
the command set automatically gives Amplify **build/typecheck/e2e failure evidence** for web tasks.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Optional

from .design_prompts import is_ui_bearing

VERIFY_SCRIPT_STEPS = (
    "typecheck",
    "build",
    "lint",
    "test:api",
    "test:e2e",
    "healthcheck",
)

PYTHON_TEST_CMD = "python3 -m unittest discover -v"
#: The Python default when the repo is a pytest project. ``unittest discover`` finds no tests in
#: a suite of bare ``def test_...`` functions and exits 5 ("NO TESTS RAN") on most such repos —
#: or worse, exits 0 having collected only the few TestCase classes.
PYTEST_CMD = "python3 -m pytest -q"

# SEPARATE COMMANDS, NOT A SHELL CHAIN.
#
# This was one string joined with `&&` — "so it fits the pipeline's single-command model" —
# and the sandbox deliberately runs commands WITHOUT a shell, refusing anything containing
# operators. The two rules met for the first time on a real build and the build lost:
#
#   '[ -d node_modules ] || npm install … && npm run build && …' uses shell syntax, and
#   sandbox commands run WITHOUT a shell.
#
# The sandbox is right — an argv[0]-only check would have run `npm install` and silently
# skipped the tests. And the single-command model was never the contract: `test_commands` is a
# LIST and the runner already does `[sandbox.run(cmd) for cmd in spec.test_commands]`, which
# gives the same short-circuit (the first failure is the one the repair sees) with no shell.
#
# The install guard goes too: `[ -d node_modules ] ||` is shell syntax, and `npm install` on a
# populated tree is already close to a no-op. Keeping the install FIRST is what makes the
# target self-sufficient on a fresh clone — without it `npm run build` exits 127 and the
# failure reads as the task's fault when it is the environment's.
# `--include=dev` because BOSS's own image sets NODE_ENV=production, and npm then skips
# devDependencies — where tsc, vite and every other BUILD tool lives. docs-freshness-board's
# preview died on "tsc: not found" (2026-10-03) for exactly that. Every install BOSS runs to
# build or test an app is this one command; preview_service imports it rather than retyping it.
NPM_INSTALL_CMD = "npm install --include=dev --no-audit --no-fund --loglevel=error"
#: The app's own tests are its oracle: `npm test` is in every web gate whose app defines it.
#: It was missing, so onboarding_path_builder's 16 tests (crun_decc93dbb0154e768871) were never
#: the gate. With a package.json on disk the gate is composed from what it defines
#: (web_gate_for); this full list is the target before there is one.
TEST_STEP = "npm test"
_WEB_STEPS = ["npm run build", "npm run typecheck", "npm run lint", TEST_STEP, "npm run test:e2e"]
WEB_TEST_COMMANDS = [NPM_INSTALL_CMD, *_WEB_STEPS]
#: Display only — the console shows the sequence as one line. Never execute this.
WEB_TEST_CMD = " && ".join(WEB_TEST_COMMANDS)

#: One step of a multi-service plan: an install that downloads a toolchain's dependencies, a
#: Playwright browser install or a full e2e suite.
STACK_STEP_TIMEOUT_SECONDS = 900


def run_until_failure(sandbox, commands):
    """Run verification commands in order and STOP at the first failure.

    These used to be one `&&` chain, which short-circuits for free. Splitting them into a list
    — necessary, because the sandbox refuses shell operators — dropped that property silently:
    `[sandbox.run(c) for c in commands]` runs all of them however badly the first one goes. A
    web build whose compile failed still paid for a typecheck, a lint and a full Playwright
    suite, and buried the one real error under the cascade of a build that produced nothing.

    Returns the results actually run, so `all(t.ok for t in tests)` reads the same as before.
    """
    results = []
    for command in commands:
        result = sandbox.run(command)
        results.append(result)
        if not getattr(result, "ok", False):
            break
    return results


# A DEPENDENCY INSTALL THAT FAILED IS NOT A FAILING TEST.
#
# HelpDesk AI (crun_6eaa478dc33a42c6bdb7) failed BOSS's `npm install` with ERESOLVE three times;
# the fix round was told "the tests are FROZEN ... fix ONLY the implementation" under a
# `$ npm run verify (exit 1)` header, and the run ended "the template's tests did not pass".
# An install failure is named as one: in the fix round's evidence (with what to do) and in the
# run's error. There is deliberately NO --legacy-peer-deps / --force fallback: it would hide a
# broken tree that the app's own installs (a `pretest` script, a deploy) then trip on.
_INSTALL_COMMAND = re.compile(
    r"^\s*(?:npm\s+(?:install|i|ci)\b|pnpm\s+(?:install|i)\b|yarn(?:\s+install)?\s*$"
    r"|python3?\s+-m\s+pip\s+install\b|pip3?\s+install\b|mvn\b.*dependency:"
    r"|go\s+mod\s+download\b)")
#: The one instruction a fix round gets with an install failure.
INSTALL_REPAIR_INSTRUCTION = (
    "Resolve the dependency conflict in package.json (pick versions whose peer dependencies "
    "agree); do not use --force or --legacy-peer-deps, in scripts or in .npmrc.")


def is_install_command(command: str) -> bool:
    """True for a dependency install (npm install/ci, pnpm, yarn, pip, maven go-offline, go mod
    download)."""
    return bool(_INSTALL_COMMAND.match(str(command or "")))


def install_error_summary(output: str) -> str:
    """The install's error in one line: npm's code and the lines that say what conflicted
    ("ERESOLVE unable to resolve dependency tree; Found: eslint@9.39.5; Could not resolve
    dependency: peer eslint@... from eslint-plugin-react-hooks@4.6.2"), else its last line."""
    lines = [ln for ln in _meaningful_lines(output)]
    npm = [re.sub(r"^npm (?:error|ERR!)\s*", "", ln).strip() for ln in lines
           if re.match(r"^npm (?:error|ERR!)", ln)]
    npm = [ln for ln in npm if ln]
    if npm:
        code = next((ln.split(None, 1)[1] for ln in npm if ln.startswith("code ")), "")
        keep = []
        for ln in npm:
            if ln.startswith(("code ", "A complete log", "For a full report", "/", "Fix the upstream",
                              "this command with", "to accept an incorrect", "node_modules/",
                              "While resolving", "Could not resolve dependency:")):
                continue
            if ln.startswith(("Found:", "peer ", "ERESOLVE",
                              "notarget", "404", "gyp ERR! stack Error", "command failed",
                              "path ", "Conflicting peer", "code E")) or not keep:
                keep.append(ln)
        head = (code if code and not code.isdigit() and not any(k.startswith(code) for k in keep)
                else "")
        return "; ".join(([head] if head else []) + keep[:6])[:600]
    return (lines[-1] if lines else "(the install printed nothing)")[:600]


def install_failure(result) -> dict | None:
    """{command, exit_code, summary} when `result` is a FAILED dependency install, else None."""
    if result is None or getattr(result, "ok", True):
        return None
    command = str(getattr(result, "command", "") or "")
    if not is_install_command(command):
        return None
    out = (getattr(result, "stdout", "") or "") + "\n" + (getattr(result, "stderr", "") or "")
    timed_out = bool(getattr(result, "timed_out", False))
    from .suite_environment import classify_install

    return {"command": command, "exit_code": getattr(result, "exit_code", None),
            "timed_out": timed_out,
            "summary": install_error_summary(out),
            # WHY it failed, read from the whole output (suite_environment.classify_install):
            # the registry's certificate, network, credential or policy — or None, the code's.
            "environment": classify_install(out, timed_out=timed_out)}


#: What the coder is told when the registry's policy blocked one package version.
REGISTRY_POLICY_INSTRUCTION = (
    "Your package registry's policy (a curation firewall such as Artifactory Curation or Nexus "
    "Firewall) blocked {package}. Choose a version of that package the registry allows (an "
    "earlier or later release) in the manifest; do not remove the dependency, vendor it, or "
    "bypass the registry (no --registry, .npmrc, pip index-url or GOPROXY changes).")
#: What the coder is told when the install timed out with no sign of a slow network.
INSTALL_TIMEOUT_INSTRUCTION = (
    "The install did not finish in time. If a dependency you added or changed runs a slow or "
    "hanging install script (postinstall, a native build), replace it with one that does not; "
    "do not add --ignore-scripts or skip the install.")


def install_environment(failure: Any) -> Optional[dict]:
    """suite_environment.classify_install's verdict for a recorded install failure (read from
    its whole output when it was recorded, else from its summary)."""
    if not isinstance(failure, dict):
        return None
    env = failure.get("environment")
    if isinstance(env, dict):
        return env
    from .suite_environment import classify_install

    return classify_install(str(failure.get("summary") or ""),
                            timed_out=bool(failure.get("timed_out")))


def install_environment_failure(failure: Any) -> bool:
    """The install failed for its ENVIRONMENT (registry certificate, network, credential, a
    registry or proxy refusing the registry, a timeout on a slow network): no code change can
    fix it, so no repair round runs on it and no test result exists."""
    env = install_environment(failure)
    return bool(env and env.get("environment"))


def registry_policy_blocked(failure: Any) -> Optional[str]:
    """The package@version a registry's curation policy blocked, or None."""
    env = install_environment(failure)
    if env and env.get("kind") == "registry_policy_blocked":
        return env.get("package") or "a package version"
    return None


def install_repair_evidence(failure: dict, output: str = "") -> str:
    """What a fix round is told when BOSS's own install failed: that it was the install, the
    command BOSS runs, npm's error text, and the one instruction."""
    how = "timed out" if failure.get("timed_out") else f"exit {failure.get('exit_code')}"
    tail = "\n".join(_meaningful_lines(output)[-VERIFY_FAILURE_LINES:])
    env = install_environment(failure) or {}
    blocked = registry_policy_blocked(failure)
    then = f" Then run exactly `{failure.get('command')}` yourself and make sure it passes."
    if install_environment_failure(failure):
        instruction = (f"Dependency installation could not complete: {env.get('reason')}. "
                       "Inspect registry connectivity, approved CA trust, registry credentials "
                       "and install logs before retrying. No application test result is "
                       "available; do not change application code to bypass this failure.")
        then = ""
    elif blocked:
        instruction = REGISTRY_POLICY_INSTRUCTION.format(package=blocked)
    elif failure.get("timed_out"):
        instruction = INSTALL_TIMEOUT_INSTRUCTION
    else:
        instruction = INSTALL_REPAIR_INSTRUCTION
    return (f"BOSS's dependency install failed, so nothing else ran: `{failure.get('command')}` "
            f"({how}) in a clean sandbox.\n{tail}\n\n{instruction}{then}")


#: The files whose content decides what an install does: a retry of the same install on the
#: same files is the same install (BOSS never re-runs it in one build); a manifest or lockfile
#: change is a new install.
_INSTALL_INPUTS = ("package.json", "package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml",
                   "yarn.lock", ".npmrc", ".yarnrc.yml", "requirements.txt", "requirements-dev.txt",
                   "pyproject.toml", "poetry.lock", "uv.lock", "Pipfile.lock", "go.mod", "go.sum",
                   "pom.xml")


def install_inputs_hash(cwd: Any) -> str:
    """A hash of the install's manifest and lockfiles in `cwd` (missing files count as absent)."""
    import hashlib

    digest = hashlib.sha256()
    for name in _INSTALL_INPUTS:
        try:
            data = (Path(str(cwd)) / name).read_bytes()
        except OSError:
            continue
        digest.update(name.encode() + b"\0" + hashlib.sha256(data).digest())
    return digest.hexdigest()[:16]


class InstallCircuitBreaker:
    """BOUNDED INSTALL RETRIES, KEYED ON WHAT IS BEING INSTALLED.

    * A timeout is retried ONCE with double the time (a cold cache through a slow proxy can
      exceed the limit once and pass warm) — within `budget_seconds` of retry time per build.
    * A transient network failure (DNS, reset) is retried ONCE after a short backoff.
    * An install that still fails for its environment, or still times out, is not run again
      for the SAME manifest and lockfiles in this build: the first result is replayed (tests did
      not run, and the build says why). A changed package.json or lockfile is a new install.
    * A dependency conflict is never suppressed: it is the coder's to fix and re-check."""

    def __init__(self, *, budget_seconds: int = 1800, backoff_seconds: float = 10.0,
                 sleep: Callable[[float], None] = None):
        import time as _time

        self.failures: dict = {}
        self.budget_seconds = budget_seconds
        self.backoff_seconds = backoff_seconds
        self.sleep = sleep or _time.sleep
        self.retry_seconds_used = 0.0
        self.retries: list[dict] = []

    def _left(self) -> float:
        return self.budget_seconds - self.retry_seconds_used

    def run(self, command, cwd, execute, *, timeout: Optional[int] = None):
        key = (str(cwd), command, install_inputs_hash(cwd))
        if key in self.failures:
            previous = self.failures[key]
            return replace(previous, duration_ms=0, stderr=(previous.stderr or "") +
                           "\n[ boss ] Dependency install retry suppressed for this run after "
                           "an installation timeout or infrastructure failure on the same "
                           "manifest and lockfiles. Tests did not run.\n"), True

        def attempt(limit):
            return execute() if limit is None else execute(limit)

        result = attempt(timeout)
        failure = install_failure(result)
        env = install_environment(failure) or {}
        if failure and failure.get("timed_out") and timeout and self._left() >= 2 * timeout:
            # ONE RETRY WITH DOUBLE THE TIME, within the build's retry budget.
            self.retry_seconds_used += 2 * timeout
            self.retries.append({"why": "timeout", "timeout": 2 * timeout})
            result = attempt(2 * timeout)
        elif env.get("transient") and not (failure or {}).get("timed_out") \
                and self._left() >= self.backoff_seconds:
            self.sleep(self.backoff_seconds)
            self.retry_seconds_used += self.backoff_seconds + (
                getattr(result, "duration_ms", 0) or 0) / 1000
            self.retries.append({"why": env.get("kind"), "backoff": self.backoff_seconds})
            result = attempt(timeout)
        failure = install_failure(result)
        if failure and (install_environment_failure(failure) or failure.get("timed_out")):
            self.failures[key] = result
        return result, False


#: How many times one hand-off may go back to the warm session for BOSS's install alone (the
#: implement budget ends it sooner). The retry of HelpDesk AI (crun_1fdfea1c9c904a8083dd) fixed one
#: conflict, met a second, and fixed that one only after BOSS's last install check had run.
INSTALL_FIX_ROUNDS = 4


def install_fix_prompt(failure: dict, output: str, round_i: int) -> str:
    """The warm session's brief when BOSS's install failed on its hand-off: the evidence, what
    BOSS itself put in package.json (it adds only what is missing, so declaring a compatible
    version keeps it), and that BOSS runs the install again before anything else."""
    added = [a for a in (failure.get("boss_added") or []) if a]
    where = failure.get("cwd") or "."
    return (
        f"--- BOSS'S INSTALL FAILED (round {round_i}) ---\n"
        + install_repair_evidence(failure, output) + "\n"
        + (f"Before installing, BOSS added these missing dev dependencies to package.json: "
           f"{', '.join(added)}. It adds only what is missing: declare a version of each that "
           "agrees with your other packages, or keep them as they are.\n" if added else "")
        + f"Work in `{where}`. BOSS runs the same install again as soon as you stop, before any "
        "test or review; the build cannot finish until it passes. Change only package.json (and "
        "the code a version change needs); end with one line.\n")


def install_rounds(check, ask, *, rounds: int = INSTALL_FIX_ROUNDS, over_budget=lambda: False,
                   emit=lambda kind, data: None) -> bool:
    """The edit -> install -> edit loop, with the pipeline's parts passed in.

    `check()` runs BOSS's exact install and returns None when it passed, else (failure, output);
    `ask(prompt)` sends the prompt to the warm session and returns False when it could not.
    The install is checked again after every reply. Returns True when the install passes."""
    policy_asked: set = set()
    for round_i in range(1, rounds + 2):
        checked = check()
        if checked is None:
            if round_i > 1:
                emit("code_task.install_fixed", {"rounds": round_i - 1})
            return True
        failure, output = checked
        env = install_environment(failure) or {}
        emit("code_task.install_failed", {"round": round_i, "command": failure.get("command"),
                                          "summary": failure.get("summary"),
                                          "boss_added": failure.get("boss_added") or [],
                                          **({"cause": env.get("kind")} if env else {})})
        if install_environment_failure(failure) or round_i > rounds or over_budget():
            return False
        blocked = registry_policy_blocked(failure)
        if blocked:
            # ONE round per blocked package: the coder picks a version the registry allows.
            if blocked in policy_asked:
                return False
            policy_asked.add(blocked)
        if not ask(install_fix_prompt(failure, output, round_i)):
            return False
    return False


#: How much of a verify run is kept as its evidence (code_task_runs.state.last_verify_output).
VERIFY_LOG_LIMIT = 4000
#: When the tail is all BOSS's own bookkeeping, how many of the failing command's last lines are
#: added back, whatever came before them.
VERIFY_FAILURE_LINES = 40
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _meaningful_lines(text: str) -> list[str]:
    """The lines a person would read: no ANSI colour, no blank lines, no BOSS bookkeeping."""
    out = []
    for line in _ANSI.sub("", text or "").splitlines():
        line = line.rstrip()
        if line.strip() and not line.lstrip().startswith("[boss]"):
            out.append(line)
    return out


def verify_log(header: str, results, *, error: str | None = None,
               limit: int = VERIFY_LOG_LIMIT) -> str:
    """THE ONE RECORD of a verify run: what last_verify_output holds and the repair reads.

    A failed HelpDesk build saved "[boss] \n\n\n" (crun_b4613dcfd3a44e5fba3f): a stack plan that
    refused had an empty description, its failure was written from that description instead of
    its error, and every command's output was empty — so the real reason was lost. Here:

      * the header is the plan's description, or its error when the description says nothing;
      * every command's stdout and stderr follow, and the TAIL is kept (errors print last);
      * when what is kept holds no line of the failing command's own output, its last lines and
        its exit (or timeout) are appended, so the record never ends at "[boss]";
      * credentials are redacted (redaction.redact_secrets, which also removes a run's own
        build-service password), never the code or file paths the repair needs.
    """
    from .redaction import redact_secrets

    results = list(results or [])
    head = (header or "").strip() or (error or "").strip()
    body = "".join(((getattr(r, "stdout", "") or "") + "\n" + (getattr(r, "stderr", "") or "") + "\n")
                   for r in results)
    text = (f"[boss] {head}\n" + body)[-limit:]
    failing = next((r for r in reversed(results) if not getattr(r, "ok", False)), None)
    if failing is not None or error:
        own = _meaningful_lines(((getattr(failing, "stdout", "") or "") + "\n"
                                 + (getattr(failing, "stderr", "") or "")) if failing else "")
        if not own or not any(line in text for line in own[-3:]):
            command = (getattr(failing, "command", "") or "").strip() if failing else ""
            if failing is not None and getattr(failing, "timed_out", False):
                how = "timed out"
            elif failing is not None:
                how = f"exit {getattr(failing, 'exit_code', None)}"
            else:
                how = "refused"
            said = own[-VERIFY_FAILURE_LINES:] or [
                (error or "").strip() or "(the command printed nothing)"]
            tail = (f"[boss] {command or 'the check'} {how}:\n" + "\n".join(said) + "\n")
            text = (text.rstrip("\n") + "\n" + tail)[-limit:]
    return redact_secrets(text)


def run_steps_until_failure(sandbox, steps, *, timeout=None):
    """``run_until_failure`` for steps that each name their directory (a manifest plan)."""
    results = []
    for command, cwd in steps:
        result = sandbox.run(command, cwd=str(cwd), timeout=timeout)
        results.append(result)
        if not getattr(result, "ok", False):
            break
    return results


# Live official BugBox/HookWatch/ApproveIt failed because the model rewrote
# package.json away from the scaffold: echo stubs, ESLint 6, bare `playwright
# test` (image-global CLI has no `test` command), and `vite` not listed so
# `vite: not found`. These deps make `npm install` + `npm run verify` honest.
REQUIRED_WEB_DEV_DEPS = {
    "vite": "^5.3.1",
    "@playwright/test": "^1.45.0",
    "typescript": "^5.4.5",
    "@types/react": "^18.3.3",
    "@types/react-dom": "^18.3.0",
    "eslint": "^8.57.0",
    "eslint-plugin-react": "^7.34.3",
    "eslint-plugin-react-hooks": "^4.6.2",
    "@typescript-eslint/eslint-plugin": "^7.13.1",
    "@typescript-eslint/parser": "^7.13.1",
}

#: The lint plugins above are the eslint-8 set (eslint-plugin-react-hooks 4 declares a peer of
#: eslint <= 8, @typescript-eslint 7 of eslint 8). An app that declares eslint 9 or later owns its
#: lint toolchain (flat config; it lists the plugins it uses), so BOSS adds none of them: adding
#: them is an ERESOLVE. HelpDesk AI (crun_6eaa478dc33a42c6bdb7) declared eslint ^9; BOSS added
#: eslint-plugin-react-hooks ^4.6.2 before every install, the agent removed it in its fix round,
#: BOSS put it back, and all three of BOSS's installs failed in 0.7 s.
ESLINT_COMPANIONS = frozenset({"eslint-plugin-react", "eslint-plugin-react-hooks",
                               "@typescript-eslint/eslint-plugin", "@typescript-eslint/parser"})

# Live official follow-ups used `exit 0`, `node -e 'process.exit(0)'`,
# and `playwright test || true` to make verify green. Those are stubs.
_STUB_SCRIPT = re.compile(
    r"""(?:^|[;&|])\s*(?:echo\s+|process\.exit\(0\)|exit\s+0\b)
        |skipping
        |\|\|\s*(?:true|exit\s+0)\b
        |^\s*true\s*$
        |sleep\s+\d+\s*&&\s*kill""",
    re.I | re.X,
)
_BARE_VITE = re.compile(r"(^|[;&|]\s*)vite\b")
_PLAYWRIGHT_BARE = re.compile(
    r"^(?:npx\s+)?playwright(?:\s+test)?$",
    re.I,
)
_VERIFY_DISPROOF = re.compile(
    r"webServer was not able to start"
    r"|webServer exited early"
    r"|Process from config\.webServer exited early"
    r"|Executable doesn.?t exist"
    r"|placeholder passing test"
    r"|expect\(true\)\.toBeTruthy\(\)"
    r"|sleep\s+\d+\s*&&\s*kill"
    r"|Cannot find module"
    r"|Failed to load PostCSS"
    r"|error: unknown command"
    r"|vite: not found"
    r"|ENOENT"
    r"|command not found"
    r"|process\.exit\(0\)"
    r"|^\s*>\s*exit\s+0\b",
    re.I | re.M,
)
PLAYWRIGHT_INSTALL_CMD = (
    "npx --package=@playwright/test playwright install chromium"
)
_STOP_WORDS = {
    "start", "with", "one", "command", "and", "confirm", "the", "it",
    "appears", "on", "for", "after", "refresh", "from", "that", "this",
    "with", "into", "then", "when", "from", "into", "must", "does",
}

_WEB_KINDS = {"web", "spa", "frontend", "site", "landing", "nextjs", "vite"}


def detect_kind(spec: dict[str, Any], title: str = "") -> str:
    """Classify the project as ``web`` or ``python``. An explicit ``project_kind`` wins; otherwise a
    UI-bearing task (APP-2's detector) implies web. Everything else stays Python."""
    pk = str(spec.get("project_kind", "")).lower()
    if pk in _WEB_KINDS:
        return "web"
    if pk in ("python", "py", "backend", "lib"):
        return "python"
    return "web" if is_ui_bearing(spec, title) else "python"


E2E_STEP = "npm run test:e2e"
#: The browser suite run directly, for an app whose package.json names no `test:e2e`.
E2E_STEP_DIRECT = "npx --package=@playwright/test playwright test"


def _playwright_dir(app_dir: Path) -> str | None:
    """"" when `app_dir` holds a Playwright config, the relative folder one or two levels down
    that does (HelpDesk's web/), or None — never inside node_modules."""
    for depth in ("", "*/", "*/*/"):
        for found in sorted(app_dir.glob(f"{depth}playwright.config.*")):
            rel = found.parent.relative_to(app_dir).as_posix()
            if "node_modules" not in rel.split("/"):
                return "" if rel == "." else rel
    return None


def web_test_commands() -> list[str]:
    """BOSS's web gate for this build: install, build, typecheck, lint, and the browser suite
    only where the build runs one (build_scope.gate_runs_e2e: never in a first pass)."""
    from .build_scope import gate_runs_e2e

    return [c for c in WEB_TEST_COMMANDS if c != E2E_STEP or gate_runs_e2e()]


#: The package scripts BOSS's web gate runs, in order, each only where the app defines it.
WEB_GATE_SCRIPTS = ("build", "typecheck", "lint")
#: The finding for an app whose package.json defines no test script at all.
NO_TEST_SCRIPT = ("the app has no test script: add a `test` script to package.json that runs "
                  "the app's own tests (e.g. `node --test`), so BOSS's gate can run them")


#: What the writing stages are told about the gate (FIRST_PASS_CHECKLIST), so nobody adds a
#: script only to satisfy it (onboarding_path_builder's agent bolted a vite build onto a Node app).
WEB_GATE_RULE = ("BOSS's gate runs, in the app directory, its install, then each of `npm run "
                 "build`, `npm run typecheck` and `npm run lint` that package.json defines, then "
                 "`npm test` (the app's own tests; with no `test` script, each `test:*` one that is not a "
                 "browser suite; an app with neither fails the gate). "
                 "Never add a script only to satisfy the gate.")


def package_scripts(app_dir: Path | str) -> dict[str, str] | None:
    """The scripts the app's package.json defines, or None without a readable one."""
    try:
        payload = json.loads((Path(app_dir) / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    scripts = payload.get("scripts")
    return {str(k): str(v) for k, v in scripts.items()} if isinstance(scripts, dict) else {}


def _defines(scripts: dict[str, str], name: str) -> bool:
    """A script that does something: present and not a stub (`echo ... && exit 1`, `|| true`)."""
    raw = str(scripts.get(name) or "").strip()
    return bool(raw) and not _STUB_SCRIPT.search(raw)


def web_gate_for(app_dir: Path | str) -> tuple[list[str], str | None]:
    """VERIFY WHAT THE APP DEFINES. (commands, finding) for BOSS's web gate in `app_dir`.

    onboarding_path_builder (crun_decc93dbb0154e768871), a plain Node ESM app with no build step,
    was gated on `npm run build && npm run typecheck && npm run lint`: npm said `Missing script:
    "build"`, the agent bolted a vite build onto it to please the gate, and its own 16 tests never
    ran. Now: install, then each of build, typecheck and lint the package.json defines, then
    `npm test` whenever it defines one (the app's own oracle) — else each non-e2e `test:*`
    script (sub_test_scripts) — then the browser suite where this
    build runs one (build_scope.gate_runs_e2e) and the app defines it or the pass asked for it.
    An app with no test script at all is a finding (NO_TEST_SCRIPT), not a crash. Without a
    package.json, the full target (web_test_commands)."""
    scripts = package_scripts(app_dir)
    if scripts is None:
        return web_test_commands(), None
    from .build_scope import current, gate_runs_e2e

    commands = [NPM_INSTALL_CMD] + [f"npm run {n}" for n in WEB_GATE_SCRIPTS if _defines(scripts, n)]
    sub_tests = sub_test_scripts(scripts)
    if _defines(scripts, "test"):
        commands.append(TEST_STEP)
    else:
        # ONLY test:* SCRIPTS (`test:api`, `test:unit`): each one runs, or the app's tests never
        # ran while has_tests said they existed (pre-mortem finding 6).
        commands += [f"npm run {n}" for n in sub_tests]
    if gate_runs_e2e() and _defines(scripts, "test:e2e"):
        commands.append(E2E_STEP)
    elif gate_runs_e2e() and bool((current() or {}).get("e2e")):
        # THE PASS ASKED FOR A BROWSER SUITE THE APP DOES NOT NAME. `npm run test:e2e` here failed
        # with `Missing script` and turned a passing More tests pass into "checks failing" plus an
        # 11-minute follow-up build (helpdesk-ai crun_13587ba1, 2026-11-06: its Playwright suite
        # lives in web/). Run Playwright where its config is; with no config there is no suite.
        where = _playwright_dir(Path(app_dir))
        if where is not None:
            commands.append(E2E_STEP_DIRECT if where == "" else f"cd {where} && {E2E_STEP_DIRECT}")
    # TESTS THAT RUN, not tests that exist: a browser suite counts only where this gate runs it.
    has_tests = (_defines(scripts, "test") or bool(sub_tests)
                 or any(c == E2E_STEP or c.endswith(E2E_STEP_DIRECT) for c in commands))
    return commands, (None if has_tests else NO_TEST_SCRIPT)


#: A test:* script the gate never runs in place of `npm test`: the browser suite (its own step,
#: E2E_STEP) and the ones that never exit or open a UI.
_NOT_A_GATE_TEST = re.compile(r"(?i)e2e|playwright|cypress|browser|watch|(?:^|:)ui$|debug")
_BROWSER_RUNNER = re.compile(r"(?i)\b(?:playwright|cypress)\b|--watch\b")


def sub_test_scripts(scripts: dict[str, str]) -> list[str]:
    """The non-e2e `test:*` scripts the app defines, in package.json order."""
    return [n for n in scripts
            if n.startswith("test:") and _defines(scripts, n)
            and not _NOT_A_GATE_TEST.search(n)
            and not _BROWSER_RUNNER.search(str(scripts.get(n) or ""))]


def run_web_gate(run, plan: "GatePlan") -> list:
    """BOSS's web gate: the plan's commands until the first failure (`run(command)` -> result),
    then the plan's finding as a failed check when everything ran green. The pipeline and the
    plumbing gate both run it, so neither can drift from the other."""
    from .sandbox import CommandResult

    results = []
    for command in plan.commands:
        result = run(command)
        results.append(result)
        if not getattr(result, "ok", False):
            return results
    if plan.finding:
        results.append(CommandResult(command=TEST_STEP, argv=[], exit_code=1, duration_ms=0,
                                     timed_out=False, stdout="", stderr=plan.finding))
    return results


#: npm's own prefixes on an error line, and the script echo it prints before running one.
_NPM_PREFIX = re.compile(r"^\s*(?:npm (?:error|ERR!)\s*)+", re.I)
_ERROR_LINE = re.compile(r"\berror\b|\bERR!|\bfailed\b|\bnot found\b|Missing script|\bFAIL\b"
                         r"|✖|✗|AssertionError|not ok\b|Cannot find", re.I)


def failed_check(result: Any) -> dict[str, Any] | None:
    """{command, line} for a failed gate command: what ran and its first error line, in the
    tool's own words ("Missing script: \"build\""). None for a pass."""
    if result is None or getattr(result, "ok", False):
        return None
    command = str(getattr(result, "command", "") or "").strip()
    lines = []
    for line in _meaningful_lines(f"{getattr(result, 'stdout', '') or ''}\n"
                                  f"{getattr(result, 'stderr', '') or ''}"):
        line = _NPM_PREFIX.sub("", line).strip()
        if line and not line.startswith(">"):
            lines.append(line)
    line = ""
    for i, candidate in enumerate(lines):
        if _ERROR_LINE.search(candidate):
            line = candidate
            if line.endswith(":") and i + 1 < len(lines):
                line = f"{line} {lines[i + 1]}"
            break
    if not line:
        line = (lines[-1] if lines else ("timed out" if getattr(result, "timed_out", False)
                                         else f"exit {getattr(result, 'exit_code', None)}"))
    return {"command": command, "line": line[:300]}


def checks_headline(record: Any) -> str:
    """The failed web gate as the ONE line a blocked build shows: "the app's checks failed:
    npm run build — Missing script: \"build\"". `record` is failed_check's dict, or the run's
    `tests` evidence (a list of them, or one) carrying it as `failed_check`. Never "the
    template's tests did not pass" (crun_decc93dbb0154e768871 said that; the template had not
    run)."""
    if isinstance(record, (list, tuple)):
        record = next((r for r in record if isinstance(r, dict) and not r.get("ok", False)),
                      record[0] if record else None)
    rec = record if isinstance(record, dict) else {}
    check = rec.get("failed_check") if isinstance(rec.get("failed_check"), dict) else rec
    command = str(check.get("command") or "").strip()
    line = str(check.get("line") or "").strip()
    if not line and rec.get("exit_code") is not None:
        line = f"exit {rec.get('exit_code')}"
    if command and line:
        return f"the app's checks failed: {command} — {line}"
    if command or line:
        return f"the app's checks failed: {command or line}"
    return "the app's checks failed"


def default_test_commands(spec: dict[str, Any], title: str = "") -> list[str]:
    """The verification target when the task didn't specify one — web command set for web projects,
    the unittest default otherwise. (Callers use this as the fallback for ``spec['test_commands']``.)"""
    return (web_test_commands() if detect_kind(spec, title) == "web"
            else [PYTHON_TEST_CMD])


def resolve_authoritative_test_commands(spec: dict[str, Any], title: str = "") -> list[str]:
    """The command list the quality gate must run, in order.

    ``test_commands`` is a list. Taking ``[0]`` was correct only when the web
    target was one ``&&`` string. After it was split so the sandbox could run
    it, ``[0]`` is ``npm install`` and the rest of the suite never ran.
    """
    raw = spec.get("test_commands")
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    if isinstance(raw, (list, tuple)) and raw:
        return [str(item).strip() for item in raw if str(item).strip()]
    return list(default_test_commands(spec, title))


def _mentions_pytest(path: Path) -> bool:
    try:
        return path.is_file() and "pytest" in path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def is_pytest_project(root: Path | str) -> bool:
    """A repo whose tests are written for pytest: a conftest, a pytest.ini, or pytest named in
    its pyproject/setup.cfg/tox.ini. A bare pyproject without pytest stays on unittest, which
    is all such a repo can be assumed to have installed."""
    base = Path(root)
    if any((base / rel).is_file() for rel in ("conftest.py", "tests/conftest.py", "pytest.ini")):
        return True
    return any(_mentions_pytest(base / name) for name in ("pyproject.toml", "setup.cfg", "tox.ini"))


@dataclass(frozen=True)
class PinnedVerifyManifest:
    """The repo's ``boss.verify.yaml`` as it stood BEFORE any agent touched the checkout.

    The gate must not take its instructions from the tree it is judging: the implementer edits
    that tree, and a manifest re-read from it can be narrowed (``paths: ["nothing/**"]``), have
    its suite deleted or its ``run`` pointed at a no-op — and the gate then passes on the
    agent's own terms. So the manifest is read once, right after the clone, and every verify of
    the run plans from this copy. ``text`` is None when the repo declares none.
    """

    text: str | None
    manifest: Any = None
    error: str | None = None
    #: The folders (repo-relative POSIX, "" for the root) that held a Node or Python app's
    #: manifest in the BASE tree, before any agent wrote a file; None when it was not read.
    #: What the base tree was decides whether a go.mod / pom.xml beside it is the app's stack
    #: (resolve_gate_plan): a file an agent ADDS never flips the gate.
    base_apps: frozenset[str] | None = None


#: A Node or Python app's manifest: one of these beside a go.mod or pom.xml in the base tree
#: makes that folder a Node / Python app with a stray build file (a Hugo site's go.mod).
APP_MANIFESTS = ("package.json", "requirements.txt", "pyproject.toml", "setup.py", "Pipfile")
_BASE_SKIP_DIRS = frozenset({"node_modules", "vendor", "__pycache__", "venv", "dist", "build",
                             "target", "coverage"})
_BASE_WALK_LIMIT = 20000


def base_app_dirs(root: Path | str) -> frozenset[str] | None:
    """The folders under `root` holding a Node or Python app's manifest (APP_MANIFESTS), as
    repo-relative POSIX paths ("" for the root). None when the tree cannot be read or is larger
    than the walk allows: the caller then treats every folder as having none."""
    import os

    base = Path(root)
    found: set[str] = set()
    walked = 0
    try:
        for current, dirs, files in os.walk(base):
            walked += 1
            if walked > _BASE_WALK_LIMIT:
                return None
            dirs[:] = [d for d in dirs if not d.startswith(".") and d not in _BASE_SKIP_DIRS]
            if any(name in files for name in APP_MANIFESTS):
                rel = Path(current).relative_to(base).as_posix()
                found.add("" if rel == "." else rel)
    except (OSError, ValueError):
        return None
    return frozenset(found)


def pin_verify_manifest(root: Path | str) -> PinnedVerifyManifest:
    """Read and parse the manifest of a freshly provisioned checkout, and note which folders
    of it are Node / Python apps (base_apps). Call before any agent."""
    from . import verify_manifest

    apps = base_app_dirs(root)
    path = Path(root) / verify_manifest.MANIFEST_NAME
    if not path.is_file():
        return PinnedVerifyManifest(None, base_apps=apps)
    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        return PinnedVerifyManifest(text, verify_manifest.parse_verify_manifest(text),
                                    base_apps=apps)
    except verify_manifest.VerifyManifestError as exc:
        return PinnedVerifyManifest(text, error=str(exc), base_apps=apps)


def verify_manifest_tampered(pinned: PinnedVerifyManifest, root: Path | str) -> str | None:
    """Why the run's checkout no longer carries the pinned manifest, or None when it does.

    Like a frozen test, the verify declaration is the bar, not part of the change: creating,
    editing or deleting it in a code task is tampering, whatever the gate would have made of it.
    """
    from . import verify_manifest

    path = Path(root) / verify_manifest.MANIFEST_NAME
    try:
        now = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else None
    except OSError:
        now = None
    if now == pinned.text:
        return None
    what = ("created" if pinned.text is None else "deleted" if now is None else "modified")
    return (f"This run {what} {verify_manifest.MANIFEST_NAME}. It declares how the change is "
            "verified, so a code task may not change it: the gate keeps verifying with the base "
            f"commit's version. Restore {verify_manifest.MANIFEST_NAME} exactly as it was; a "
            "change to the verify declaration is its own reviewed pull request.")


#: What the web package contract reports when the repository's own boss.verify.yaml governs.
REPO_DEFINES_VERIFICATION = "repo defines its own verification (boss.verify.yaml)"


def manifest_governs(spec: dict[str, Any], pinned: PinnedVerifyManifest | None,
                     app_id: str | None = None) -> bool:
    """Is the base commit's boss.verify.yaml the authority for this run's verification?

    True when the repo declares one (valid or not: an invalid one fails closed on its own
    terms), no official app is pinned, and the task gave no explicit test_commands. Then the
    greenfield web contract (vite/playwright in a root package.json, the default npm command)
    is not this repository's contract and must not be applied to it."""
    if pinned is None or pinned.text is None or app_id:
        return False
    raw = (spec or {}).get("test_commands")
    explicit = (isinstance(raw, str) and raw.strip()) or (isinstance(raw, (list, tuple)) and raw)
    return not explicit


def manifest_web_contract() -> dict[str, Any]:
    """The web_package_contract evidence for a repo whose boss.verify.yaml governs: skipped."""
    return {"ok": True, "skipped": True, "reason": REPO_DEFINES_VERIFICATION,
            "stubs": [], "missing_runners": []}


@dataclass
class GatePlan:
    """What the authoritative verify runs, where, and why. One decision for every caller.

    ``source`` is ``task`` (explicit test_commands), ``manifest`` (boss.verify.yaml),
    ``manifest_error`` (a boss.verify.yaml that does not validate — the gate fails closed with
    ``error``) or ``default`` (the project-type default).
    """

    commands: list[str]
    cwd: Path
    source: str
    description: str
    timeout_seconds: int | None = None
    error: str | None = None
    suites: list[dict[str, Any]] = field(default_factory=list)
    #: Manifest plans only: (command, absolute directory) in order. Suites may run in
    #: different directories, so one ``cwd`` cannot describe them.
    steps: list[tuple[str, Path]] = field(default_factory=list)
    #: Manifest plans only: changed code files no planned test covers. The gate fails on them.
    uncovered: list[str] = field(default_factory=list)
    #: Multi-service plans only (source "stack"): the services.stacks.StackPlan — each
    #: service's own steps, then the backend started and the e2e run against it
    #: (services.stack_verify).
    stack: Any = None
    #: Default web plans only: what the app's package.json leaves the gate unable to check
    #: (NO_TEST_SCRIPT). The gate fails on it after the commands pass (run_web_gate).
    finding: str | None = None

    @property
    def from_manifest(self) -> bool:
        return self.source in ("manifest", "manifest_error")

    @property
    def needs_human(self) -> bool:
        """The gate cannot run here and no code change makes it run: the project's stack needs a
        toolchain this install lacks, or is one BOSS cannot build. A person turns it on (or
        changes the brief); a repair round never gets it, and nothing may gate it as another
        stack instead."""
        if self.source == "toolchain_missing" and bool(self.error):
            return True
        if (self.source == "stack" and bool(self.error)
                and bool(getattr(self.stack, "toolchain_missing", False))):
            return True
        return False

    @property
    def runs_steps(self) -> bool:
        """Run as `steps` from the repo root, no web scaffold repair: a manifest plan, or a
        stack plan from an opt-in toolchain (services.toolchains), including the one that says
        the toolchain is missing."""
        return self.from_manifest or self.source in ("toolchain", "toolchain_missing", "stack",
                                                     "stack_missing")


_DIR_FLAG = re.compile(r"(?:^|\s)(?:--prefix|--cwd|--dir|-C)(?:=|\s+)\S+")


def names_its_directory(command: str) -> bool:
    """Does this package-manager command already say which directory it runs in?"""
    return named_directory(command) is not None


def named_directory(command: str) -> str | None:
    """The directory a package-manager command names (`npm --prefix X`), or None."""
    head = str(command or "").strip().split(" ", 1)[0]
    if head not in ("npm", "npx", "pnpm", "yarn"):
        return None
    m = _DIR_FLAG.search(command)
    if not m:
        return None
    value = re.split(r"=|\s+", m.group(0).strip(), maxsplit=1)[-1].strip("'\"")
    return value or None


#: The required stacks whose own gate BOSS runs in place of whatever the tree looks like.
#: Node is not here: a Node requirement keeps the tree-driven plan (its scripts decide).
_REQUIRED_GATE_STACKS = ("go", "java", "python")


def required_app_stack(spec: dict[str, Any] | None) -> str | None:
    """The ONE non-Node language the brief or contract REQUIRES of the app ("go", "java",
    "python"), else None.

    Required means declared: the spec's structured ``required_stack`` or a ``Stack:`` line
    (acceptance_gate.required_stack's HARD entries — the same reading the acceptance gate holds
    the build to). Words that merely name a language never count, and a stack of several
    languages (a Go backend and a React front end) is the multi-service planner's, not this."""
    try:
        from .acceptance_gate import required_stack

        hard = {r["stack"] for r in required_stack(spec or {}) if r.get("hard")}
    except Exception:  # noqa: BLE001 — an unreadable spec requires nothing; the tree decides
        return None
    if len(hard) != 1:
        return None
    (key,) = hard
    return key if key in _REQUIRED_GATE_STACKS else None


def lineage_required_stack(connection: Any, root_run_id: str | None) -> str | None:
    """The required stack (required_app_stack) of a lineage: what its BUILDS declared, read
    exactly as the acceptance gate reads a follow-up (acceptance.contract.union_spec of
    lineage_build_rows: the first build's instructions and structured required_stack), else
    the root run's own spec. A follow-up's own spec is only the findings it fixes, so without
    this its gate fell back to npm and BOSS's hardening came back, while the acceptance gate
    still held the lineage to Go. The frozen acceptance contract holds items, not the stack:
    its sources are these same builds. None when nothing is declared or nothing can be read."""
    root = str(root_run_id or "").strip()
    if not root or connection is None:
        return None
    from contextlib import nullcontext

    try:
        from sqlalchemy import text

        from .acceptance.contract import lineage_build_rows, union_spec

        # A savepoint: a failed read never aborts the caller's transaction (the run's insert).
        with (connection.begin_nested() if hasattr(connection, "begin_nested")
              else nullcontext()):
            builds = lineage_build_rows(connection, root)
            found = required_app_stack(union_spec(builds)) if builds else None
            if found is None:
                raw = connection.execute(text("SELECT spec FROM code_task_runs WHERE id = :i"),
                                         {"i": root}).scalar()
                spec = json.loads(raw) if isinstance(raw, str) else raw
                found = required_app_stack(spec if isinstance(spec, dict) else {})
        return found
    except Exception:  # noqa: BLE001 — an unreadable lineage declares nothing; the tree decides
        return None


#: The build files that make a folder an app of each required stack (required_stack_dir).
_REQUIRED_BUILD_FILES = {
    "go": ("go.mod",),
    "java": ("pom.xml", "build.gradle", "build.gradle.kts"),
    "python": ("pyproject.toml", "requirements.txt", "setup.py", "Pipfile"),
}
_REQUIRED_DIR_DEPTH = 3


def required_stack_dir(app_dir: Path | str, required: str) -> Path:
    """The folder under `app_dir` holding the required stack's build file: `app_dir` itself,
    else the shallowest folder below it that has one (`backend/go.mod` of a Go backend beside a
    web/ front end). `app_dir` when none exists yet (an empty repo's first plan): running the
    gate there says what is missing. Never the app's root with no build file when one exists
    deeper: `go vet ./...` at a root with no go.mod fails every round."""
    import os

    base = Path(app_dir)
    names = _REQUIRED_BUILD_FILES.get(required, ())
    if any((base / n).is_file() for n in names):
        return base
    best: tuple[int, str] | None = None
    try:
        for current, dirs, files in os.walk(base):
            rel = Path(current).relative_to(base)
            depth = len(rel.parts)
            dirs[:] = sorted(d for d in dirs if not d.startswith(".")
                             and d not in _BASE_SKIP_DIRS and d not in ("testdata", "e2e"))
            if depth >= _REQUIRED_DIR_DEPTH:
                dirs[:] = []
            if depth and any(n in files for n in names):
                key = (depth, rel.as_posix())
                if best is None or key < best:
                    best = key
    except OSError:
        return base
    return base / best[1] if best is not None else base


def _same_repository(url_owner: str, url_repo: str, owner: str, repo: str) -> bool:
    """Whether a remote URL's last two path parts name this lineage's owner/repo. A LOCAL
    repository is named `local_<project>/<repo>` but lives at `<root>/<project>/<repo>.git`
    (local_repo.bare_path), so its file remote ends `<project>/<repo>`: the same repository."""
    from . import local_repo

    got = (url_owner.lower(), url_repo.lower())
    if got == (owner.lower(), repo.lower()):
        return True
    if local_repo.is_local_owner(owner):
        return got == (local_repo.project_of(owner).lower(), repo.lower())
    return False


def checkout_problem(root: Path | str, *, branch: str = "", owner: str = "",
                     repo: str = "") -> str | None:
    """Why a continuation's workspace is not its lineage's CHECKOUT, or None (BOSSAPP-1324):
    a different repository (its remote names another owner/repo), or not the lineage branch's
    head (the branch's remote head is not in its history). Never the stack, never an empty or
    small tree: a follow-up that rewrites Node into Go, a retry of an empty first build, an empty
    slice branch and a polyglot repo all build on exactly what the branch holds (PR #164 E2).
    None when git cannot say (no checkout, no remote ref): nothing to prove wrong.

    Read-only git on the run's tree (git_safety.tree_git): as the run's uid, so a planted
    objects/info/alternates cannot make BOSS read another repository's objects."""
    from .git_safety import tree_git

    base = Path(root)

    def git(*args: str) -> str | None:
        try:
            got = tree_git(base, *args, timeout=20)
        except Exception:  # noqa: BLE001
            return None
        return got.stdout.strip() if got is not None and got.returncode == 0 else None

    if git("rev-parse", "--is-inside-work-tree") != "true":
        return None
    url = git("remote", "get-url", "origin") or ""
    if url and owner and repo:
        import re as _re

        m = _re.search(r"[/:]([^/:]+)/([^/]+?)(?:\.git)?/?$", url)
        if m and not _same_repository(m.group(1), m.group(2), owner, repo):
            return (f"the workspace is a checkout of {m.group(1)}/{m.group(2)}, not this "
                    f"lineage's {owner}/{repo}. BOSS stopped before planning on another "
                    "repository.")
    if branch:
        ref = f"refs/remotes/origin/{branch}"
        if git("rev-parse", "--verify", "--quiet", ref):
            if git("merge-base", "--is-ancestor", ref, "HEAD") is None:
                return (f"the workspace is not on {branch}: its history does not hold the "
                        "branch's head. BOSS stopped before planning on another branch.")
    return None


def _required_toolchain_plan(required: str, app_dir: Path) -> GatePlan:
    """The Go or Java gate for an app whose brief requires it (required_app_stack), in its
    folder. A package.json, a Vite config or a Playwright harness beside it never makes it npm;
    without the toolchain it is toolchain_missing, a person's to fix (GatePlan.needs_human)."""
    from . import app_root, toolchains

    _, build = app_root.java_build(app_dir) if required == "java" else (None, None)
    if not toolchains.has(required):
        manifest = "go.mod" if required == "go" else toolchains.build_file(build or "maven")
        message = toolchains.missing_message(required, manifest)
        if not (app_dir / manifest).is_file():
            label = toolchains.LABELS.get(required, required)
            message = message.replace(f"(it has a {manifest})", f"(its brief requires {label})")
        return GatePlan([], app_dir, "toolchain_missing", message, error=message)
    # No build file yet (an empty repo's first plan): Maven, the default Java build.
    commands = (list(toolchains.GO_GATE) if required == "go"
                else toolchains.java_gate_commands(build or "maven"))
    return GatePlan(commands, app_dir, "toolchain", " && ".join(commands),
                    timeout_seconds=toolchains.GATE_TIMEOUT_SECONDS,
                    steps=[(c, app_dir) for c in commands])


def resolve_gate_plan(
    spec: dict[str, Any],
    title: str,
    root: Path | str,
    *,
    app_id: str | None = None,
    changed: list[str] | None = None,
    pinned: PinnedVerifyManifest | None = None,
    layout: Any = None,
    lineage: list[str] | None = None,
    recorded: str | None = None,
    finalize_ctx: dict[str, Any] | None = None,
    app_map: Any = None,
    require_map: bool = False,
) -> GatePlan:
    """The verify plan for a provisioned checkout.

    Precedence: explicit task ``test_commands`` > the repo's ``boss.verify.yaml`` > the
    project-type default (pytest for a pytest project). The manifest scopes by the changed
    files and runs from the repo root, because its globs are root-relative. Everything else
    runs where ``resolve_verify_cwd`` puts it, which now sees the changed files too: a change
    under ``apps/web`` in a repo without an official app id verifies in ``apps/web``.

    ``pinned`` is the manifest read before any agent ran (``pin_verify_manifest``). The gate
    always passes it; without it the manifest is read from ``root`` now, which is right only
    for a checkout no agent has touched.

    THE APP'S DIRECTORY is app_root.app_dir, from the run's identity: ``app_id`` (a pinned
    app), else the folder the brief names (app_scope), then ``changed``, then ``lineage`` (the
    files the app's lineage wrote before). Never the shared repository root for an app that
    lives in a subfolder: a pom.xml at boss-sandbox's root made HelpDesk (helpdesk-ai/) "need
    Java" four times. ``recorded`` is the folder BOSS recorded for the app
    (app_root.recorded_app_dir); it outranks every per-attempt guess. Resolved ONCE here and
    every branch below plans inside it; when BOSS cannot place the app in a shared repository
    the plan is the refusal (source "app_unknown"), never the root.
    """
    from . import app_map as _app_map, app_root, verify_manifest

    base = Path(root)
    # What the BASE tree held, read before any agent ran: never the lazily pinned copy below.
    base_apps = pinned.base_apps if pinned is not None else None
    # Stored App Map (BOSSAPP-555): explicit argument, else finalize_ctx.app_map / spec.app_map.
    resolved_map = _app_map.coerce_entry(app_map) or _app_map.entry_from_run_context(
        spec=spec, finalize_ctx=finalize_ctx
    )
    # The named app: the pinned benchmark app, else the one folder the brief names.
    # ``finalize_ctx``: the run's, so a follow-up's findings are never read as its brief.
    named = app_id or app_scope(spec, finalize_ctx)
    where = app_root.resolve(
        base, app_id=named, recorded=recorded, changed=changed, lineage=lineage,
        app_map=resolved_map, require_map=require_map,
    )
    raw = spec.get("test_commands")
    explicit = (isinstance(raw, str) and raw.strip()) or (isinstance(raw, (list, tuple)) and raw)

    def _manifest_plan() -> GatePlan | None:
        # A repository that DECLARES its suites (boss.verify.yaml, scoped by the changed files)
        # is followed wherever its app lives: the repo's own declaration beats BOSS's inference.
        nonlocal pinned
        if pinned is None:
            pinned = pin_verify_manifest(base)
        if pinned.error:
            return GatePlan([], base, "manifest_error", pinned.error, error=pinned.error)
        if pinned.manifest is not None:
            plan = verify_manifest.plan_verify(pinned.manifest, base, changed)
            return GatePlan(plan.commands, base, "manifest", plan.describe(),
                            timeout_seconds=plan.timeout_seconds, suites=plan.suites,
                            steps=[(c, base / d if d != "." else base) for c, d in plan.steps],
                            uncovered=list(plan.uncovered))
        return None

    if where.path is None:
        # A MONOREPO THAT DECLARES ITS OWN VERIFICATION is never "an app BOSS cannot place":
        # BOSS itself holds several apps, so its first plan (made before any file changed)
        # was refused here, the run fell back to the greenfield npm contract at the root, and
        # web_package_honest failed on a root package.json without vite (crun_de5f077a).
        if not explicit and not app_id and not require_map:
            declared = _manifest_plan()
            if declared is not None:
                return declared
        return GatePlan([], base, "app_unknown", where.refusal or "", error=where.refusal)
    # Every branch below plans in the app's folder: the resolved folder IS the named app.
    # A Python command keeps its own rule (it stays at the root it was written for) unless the
    # app was NAMED, RECORDED, or backed by a stored App Map: a JS tools/ folder a change touched
    # is no Python app's home.
    named_python = named or (where.path.relative_to(base).as_posix()
                             if where.source in ("app_map", "named", "recorded") and where.path != base
                             else None)
    in_subfolder = where.path != base
    if in_subfolder:
        named = where.path.relative_to(base).as_posix()

    def _cwd(commands: list[str]) -> Path:
        # resolve_verify_cwd looks for a package.json ancestor of the changed files, which
        # only means something to npm. A Python command stays at the root it was written for.
        npm = bool(commands) and commands[0].split(" ", 1)[0] in ("npm", "npx", "pnpm", "yarn")
        return resolve_verify_cwd(base, app_id=named if npm else named_python,
                                  changed=changed if npm else None,
                                  lineage=lineage if npm else None,
                                  app_map=resolved_map)

    if explicit:
        commands = resolve_authoritative_test_commands(spec, title)
        # A COMMAND THAT NAMES ITS OWN DIRECTORY RUNS FROM THE ROOT IT WAS WRITTEN FOR.
        # `npm --prefix notes-lite test` was run INSIDE notes-lite/, so npm looked for
        # notes-lite/notes-lite; the agent "fixed" that with a symlink to `.` and the sandbox's
        # diff then refused it, failing a build whose code was fine (crun_a936b22f).
        cwd = base if any(names_its_directory(c) for c in commands) else _cwd(commands)
        return GatePlan(commands, cwd, "task", " && ".join(commands))
    # An official/benchmark app is scaffolded and verified by its own package scripts; a
    # sandbox monorepo's manifest is not its contract. A repository that DECLARES its suites
    # (boss.verify.yaml, scoped by the changed files) is followed wherever its app lives: the
    # repo's own declaration beats BOSS's inference.
    if not app_id:
        declared = _manifest_plan()
        if declared is not None:
            return declared
    # A MULTI-SERVICE APP (services.stacks): a backend and a web front end — or two backends —
    # each in its own directory with its own manifest. Each is installed, built and unit-tested
    # in its own toolchain, then the backend is started and the e2e runs against it. Treating
    # it as one npm package is how a FastAPI + React app was tested with a Playwright harness
    # at its root and a backend nobody started (crun_78d197f7614f40f38993). A single-service
    # app never matches and keeps everything below.
    from . import stacks

    # In a subfolder app, only ITS folder can be the multi-service app: the shared root (a
    # pom.xml and a dozen npm apps at boss-sandbox's root) is never asked (crun_cd48617a).
    # The app's folder may be ONE service of a multi-service app (app/api of app/{api,web}):
    # walk up from it, stopping BEFORE the root, to the first folder that is a multi-service app.
    if resolved_map is not None:
        # Stored App Map is authoritative: only check the app's own root_path for multi-service
        # layout, never walking up into a monorepo group folder like `apps/`.
        stack_root = stacks.find_stack_root(base, changed, named, app_map=resolved_map)
    elif in_subfolder:
        stack_root = None
        for d in [where.path, *where.path.parents]:
            if d == base or base not in d.parents:
                break
            if stacks.is_multi_service(stacks.detect_services(d)):
                stack_root = d
                break
    else:
        stack_root = stacks.find_stack_root(base, changed, named, app_map=resolved_map)
    # THE STACK THE BRIEF REQUIRES IS THE GATE (required_app_stack): a Go brief is gated by
    # `go vet` and `go test` whatever other manifests the tree grows. Northgate's brief said
    # "Stack: Go." on an empty repo: the first plan (no go.mod yet) was the npm default, the
    # test author was told "the gate runs npm", wrote a package.json that delegated to Go, and
    # with that package.json beside the go.mod every later verify was npm again
    # (crun_ce0f6332b459476a9768, 2026-11-15). With the toolchain on or off.
    # A MULTI-SERVICE TREE ONE OF WHOSE SERVICES IS THE REQUIRED LANGUAGE keeps the multi-service
    # plan, which gates every service in its own toolchain (a Python api/ beside a web/ front end
    # is never `unittest` at the root with the front end untested). Otherwise the required gate
    # runs in the folder holding that language's build file (required_stack_dir).
    required = required_app_stack(spec)
    if required is not None:
        if stack_root is None and stacks.is_multi_service(stacks.detect_services(where.path)):
            stack_root = where.path
        if stack_root is not None and not any(
                s.language == required for s in stacks.detect_services(stack_root)):
            stack_root = None
        if stack_root is None:
            app_dir = required_stack_dir(where.path, required)
            if required in ("go", "java"):
                return _required_toolchain_plan(required, app_dir)
            commands = [PYTEST_CMD if is_pytest_project(app_dir) else PYTHON_TEST_CMD]
            return GatePlan(commands, app_dir, "default", " && ".join(commands))
    if stack_root is not None:
        stack = stacks.stack_plan(stack_root)
        return GatePlan([c for c, _ in stack.steps + stack.e2e_steps], stack_root, "stack",
                        stack.describe(base), timeout_seconds=STACK_STEP_TIMEOUT_SECONDS,
                        error=stack.error, steps=list(stack.steps), stack=stack)
    if layout is not None:
        # The brief (or the approved architecture) asked for a backend and a front end in their
        # own directories, and the tree does not hold them: the gate says what is missing
        # rather than testing the app as whatever it happens to look like.
        message = (
            "This app is meant to be a "
            f"{stacks.LANGUAGES[layout.backend_language].label} backend in "
            f"{layout.backend_dir}/ and a Node web front end in {layout.frontend_dir}/, each with "
            "its own manifest (requirements.txt / pom.xml / package.json), and the change does "
            "not have both yet. Put each service in its own directory under the app directory.")
        return GatePlan([], base, "stack_missing", message, error=message)
    # A JAVA BUILD in THE APP'S directory (pom.xml / build.gradle) and no Node app there: Maven
    # or Gradle tests and builds it. Without the toolchain the gate says so in words, not "mvn:
    # not found". The app's directory, never the repository root: app_root.java_build.
    from . import toolchains

    app_dir, java = app_root.java_build(base, app_id=named, recorded=recorded, changed=changed,
                                        lineage=lineage, app_map=resolved_map)
    app_dir = app_dir or where.path
    node_here = (app_dir / "package.json").is_file() \
        or str(spec.get("project_kind", "")).lower() in _WEB_KINDS
    compiled = stacks.compiled_stack(app_dir)
    if compiled != "java":
        java = None
    # A STACK THIS INSTALL CANNOT RUN IS NOT GATED AS ANOTHER ONE. Without its toolchain, a Java
    # or Go build in the app's directory is toolchain_missing even with a package.json or a
    # Python manifest beside it: otherwise a repair that adds a package.json flips the gate to
    # npm and "passes" code nobody compiled (the class of the Northgate build, 2026-11-15).
    # toolchain_missing is a person's to fix (GatePlan.needs_human), never a repair's.
    # EXCEPT A NODE OR PYTHON APP WITH A STRAY BUILD FILE: when the BASE tree (pinned before
    # any agent ran) already held a package.json / Python manifest in this folder, the folder
    # is that app (a Hugo site's go.mod) and is gated as it, exactly as it is with the
    # toolchain on. Only the base tree counts, so a file an agent adds never flips the gate.
    try:
        app_rel = app_dir.relative_to(base).as_posix()
    except ValueError:
        app_rel = None
    app_in_base = base_apps is not None and app_rel is not None \
        and ("" if app_rel == "." else app_rel) in base_apps
    if java and not toolchains.has("java"):
        if not app_in_base:
            message = toolchains.missing_message("java", toolchains.build_file(java))
            return GatePlan([], app_dir, "toolchain_missing", message, error=message)
        java = None
    if compiled == "go" and not toolchains.has("go"):
        if not app_in_base:
            message = toolchains.missing_message("go", "go.mod")
            return GatePlan([], app_dir, "toolchain_missing", message, error=message)
        compiled = None
    # WITH THE TOOLCHAIN ON, THE SAME BASE-TREE RULE: a Java or Go build in a folder whose BASE
    # tree held no Node / Python app is that build, so a package.json (or Python manifest) an
    # agent ADDS beside it never flips the gate to npm. Only when the base tree was read: an
    # unpinned plan keeps the tree's word.
    added_manifests = (base_apps is not None and app_rel is not None and not app_in_base
                       and bool(java or compiled == "go"))
    if added_manifests:
        node_here = False
    if java and not node_here:
        commands = toolchains.java_gate_commands(java)
        # A first build downloads its dependencies through egress: give it the manifest's room.
        return GatePlan(commands, app_dir, "toolchain", " && ".join(commands),
                        timeout_seconds=toolchains.GATE_TIMEOUT_SECONDS,
                        steps=[(c, app_dir) for c in commands])
    # A GO MODULE (go.mod) in the app's directory and no Node app there: `go vet` and `go test`.
    # ANY OTHER STACK'S MANIFEST BOSS CANNOT RUN (go.mod without Go turned on, a Cargo.toml, a
    # Gemfile …) and no Node or Python app beside it: the gate says so in words. Never the npm
    # or Python default — Northgate's Go tree was "verified" as a Node package (2026-11-15).
    py_here = any((app_dir / n).is_file()
                  for n in ("requirements.txt", "pyproject.toml", "setup.py", "Pipfile"))
    if compiled == "go" and not node_here and (not py_here or added_manifests):
        commands = list(toolchains.GO_GATE)
        return GatePlan(commands, app_dir, "toolchain", " && ".join(commands),
                        timeout_seconds=toolchains.GATE_TIMEOUT_SECONDS,
                        steps=[(c, app_dir) for c in commands])
    if not node_here and not py_here:
        foreign = stacks.unsupported_manifest(app_dir)
        if foreign is not None:
            label, manifest = foreign
            message = toolchains.unsupported_message(label, manifest)
            return GatePlan([], app_dir, "toolchain_missing", message, error=message)
    commands = default_test_commands(spec, title)
    # THE APP'S OWN FILES SAY WHAT IT IS when the task does not (no explicit project_kind): a
    # folder with a package.json and no Python manifest is a Node app whatever the brief's
    # wording suggested, and the reverse. detect_kind reads only the task text, which once
    # planned `python3 -m unittest` for HelpDesk's npm project.
    if not str(spec.get("project_kind", "")).strip():
        has_node = (where.path / "package.json").is_file()
        has_py = any((where.path / n).is_file()
                     for n in ("requirements.txt", "pyproject.toml", "setup.py"))
        if has_node and not has_py:
            commands = web_test_commands()
        elif has_py and not has_node:
            commands = [PYTHON_TEST_CMD]
    cwd = _cwd(commands)
    if commands == [PYTHON_TEST_CMD] and is_pytest_project(cwd):
        commands = [PYTEST_CMD]
    finding = None
    if commands and commands[0] == NPM_INSTALL_CMD:
        commands, finding = web_gate_for(cwd)
    return GatePlan(commands, cwd, "default", " && ".join(commands), finding=finding)


def manifest_display(root: Path | str, pinned: PinnedVerifyManifest | None = None) -> str | None:
    """How the agent should run the repo's declared checks, for prompts. None without one."""
    from . import verify_manifest

    if pinned is None:
        pinned = pin_verify_manifest(root)
    if pinned.error:
        return f"(the base commit's {verify_manifest.MANIFEST_NAME} is invalid: {pinned.error})"
    manifest = pinned.manifest
    if manifest is None:
        return None
    runs = [
        c.replace(verify_manifest.TESTS_PLACEHOLDER, "<affected test files>")
        for suite in manifest.suites for c in suite.run
    ]
    return " ; ".join(runs)


def verification_profile(spec: dict[str, Any], title: str = "") -> dict[str, Any]:
    """Human-readable profile for the console / run evidence: the kind and the resolved steps."""
    kind = detect_kind(spec, title)
    return {"kind": kind,
            "steps": web_test_commands()[1:] if kind == "web" else [PYTHON_TEST_CMD],
            "command": (" && ".join(web_test_commands()) if kind == "web" else PYTHON_TEST_CMD)}


def resolve_verify_cwd(
    root: Path | str,
    *,
    app_id: str | None = None,
    changed: list[str] | None = None,
    lineage: list[str] | None = None,
    app_map: Any = None,
    require_map: bool = False,
) -> Path:
    """Directory where the authoritative test command must run.

    Official canaries live as subdirectories in a shared sandbox monorepo.
    Running ``npm run verify`` at the clone root either misses the script or
    executes a sibling app. When a stored `app_map` is supplied (BOSSAPP-555),
    it wins unconditionally and never escapes to the repository root for a
    subfolder app. When `require_map=True` and no map is present, raises
    ``AppMapRequiredError`` rather than falling back to the root.
    """
    from . import app_map as _app_map

    base = Path(root)
    entry = _app_map.coerce_entry(app_map)
    if entry is not None:
        target = entry.resolved_dir(base)
        if not entry.is_root():
            # Never escape to repo root: allow a nested package.json strictly inside target, else target.
            prefix = entry.root_path.rstrip("/") + "/"
            for paths in (changed, lineage):
                for rel in paths or []:
                    clean = str(rel or "").lstrip("./")
                    if not clean.startswith(prefix):
                        continue
                    parts = Path(clean).parts
                    for depth in range(len(parts), len(Path(entry.root_path).parts), -1):
                        candidate = base.joinpath(*parts[:depth])
                        if candidate.is_dir() and (candidate / "package.json").is_file():
                            return candidate
            return target
        return target
    if require_map:
        res = _app_map.resolve_for_stage(base, app_id=app_id, require_map=True)
        if res.path is None:
            raise _app_map.AppMapRequiredError(res.refusal or _app_map.NO_MAP_REFUSAL,
                                               candidates=list(res.candidates))
        return res.path
    aid = str(app_id or "").strip().strip("/")
    if aid and (base / aid / "package.json").is_file():
        return base / aid
    # This run's files first, then the files the app's lineage wrote (a repair whose own diff
    # is a README still builds the app its lineage built).
    for paths in (changed, lineage):
        for rel in paths or []:
            parts = Path(str(rel)).parts
            for depth in range(len(parts), 0, -1):
                candidate = base.joinpath(*parts[:depth])
                if candidate.is_dir() and (candidate / "package.json").is_file():
                    return candidate
    return base


#: A package.json dependency that makes an app a bundled front end (vite and its frameworks).
_BUNDLER_DEPS = re.compile(r"^(?:vite|@vitejs/.*|react|react-dom|vue|svelte|@sveltejs/.*|next|"
                           r"nuxt|@angular/core|preact|solid-js)$")


def boss_may_edit_package(payload: Any) -> bool:
    """MAY BOSS WRITE ITS OWN HARDENING INTO THIS APP'S package.json? Only for a bundled front
    end: the build's scope says so (build_scope "bundler"), or the app already declares one.

    BOSS's hardening (REQUIRED_WEB_DEV_DEPS: React types, vite, Playwright, eslint-8 plugins, a
    `preview` script) was written into every web build's tree, so it reached the pull request:
    reviewers on #224, #225 and #227 flagged React types and vite in an Express app, with a stale
    lockfile beside them. Outside a build (no scope) every caller keeps its old behaviour."""
    from .build_scope import current

    scope = current()
    if scope is None or scope.get("bundler"):
        return True
    if not isinstance(payload, dict):
        return False
    declared = {**(payload.get("dependencies") if isinstance(payload.get("dependencies"), dict) else {}),
                **(payload.get("devDependencies") if isinstance(payload.get("devDependencies"), dict) else {})}
    return any(_BUNDLER_DEPS.match(str(name)) for name in declared)


def ensure_verify_script(app_dir: Path | str) -> bool:
    """Add a ``verify`` script that chains existing required scripts. Never overwrites, and
    never in an app that is not a bundled front end (boss_may_edit_package)."""
    pkg_path = Path(app_dir) / "package.json"
    if not pkg_path.is_file():
        return False
    try:
        payload = json.loads(pkg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(payload, dict) or not boss_may_edit_package(payload):
        return False
    scripts = payload.get("scripts")
    if not isinstance(scripts, dict):
        scripts = {}
        payload["scripts"] = scripts
    if str(scripts.get("verify") or "").strip():
        return False
    chain = [name for name in VERIFY_SCRIPT_STEPS if str(scripts.get(name) or "").strip()]
    if not chain:
        return False
    scripts["verify"] = " && ".join(f"npm run {name}" for name in chain)
    pkg_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return True


def official_app_id(spec: dict[str, Any] | None, finalize_ctx: dict[str, Any] | None) -> str | None:
    """Named official/QA app directory, if this run is a pinned benchmark."""
    bench = (finalize_ctx or {}).get("qa_benchmark") if isinstance((finalize_ctx or {}).get("qa_benchmark"), dict) else {}
    for source in (spec or {}, bench):
        value = str(source.get("app_root") or "").strip().strip("/")
        if value:
            return value
    value = str(bench.get("id") or "").strip().strip("/")
    return value or None


#: "in the `helpdesk-ai/` folder", "ONE npm project in `helpdesk-ai/`", "`apps/web/` directory".
_BRIEF_DIR = re.compile(
    r"(?:\bin(?:to)?\s+(?:the\s+)?`(?P<a>[A-Za-z0-9][\w.-]*(?:/[\w.-]+)*)/`)"
    r"|(?:`(?P<b>[A-Za-z0-9][\w.-]*(?:/[\w.-]+)*)/`\s+(?:folder|directory))")


def brief_app_dir(instructions: Any) -> str | None:
    """The app folder the brief itself names ("Build HelpDesk AI ... in the `helpdesk-ai/` folder
    of this repository"), when it names exactly one. Only the brief, never the iteration notes a
    retry appends. None when it names none, or several (then no single app is "the" app)."""
    text = str(instructions or "").split("\n\n=== ITERATION FEEDBACK", 1)[0]
    found = {(m.group("a") or m.group("b")).strip("/") for m in _BRIEF_DIR.finditer(text)}
    found = {d for d in found if d and not d.startswith(".") and ".." not in d.split("/")}
    return found.pop() if len(found) == 1 else None


def app_scope(spec: dict[str, Any] | None, finalize_ctx: dict[str, Any] | None) -> str | None:
    """THE app directory a build's tests belong to: stored App Map (finalize_ctx.app_map /
    spec.app_map), else the pinned benchmark app, else the folder its brief names.
    None: the whole repository is the app (a single-app repo).

    A FINDINGS FOLLOW-UP HAS NO BRIEF. Its instructions are the findings it was sent to fix, and a
    finding quotes folders as evidence: "there is no `schema/` directory at all" made the checks-failing
    follow-up crun_8abe60c6 of northgate-gateway (a Go module at the repository root) verify,
    gate and judge acceptance inside `schema/` — `go vet` found no packages and all 30 must-haves
    read "missing" (BOSSAPP-1307). A follow-up builds on its lineage's app, which BOSS recorded
    (app_root.recorded_app_dir) or the lineage's files place; never on a folder its findings
    happen to name."""
    from . import app_map as _app_map

    stored = _app_map.entry_from_run_context(spec=spec, finalize_ctx=finalize_ctx)
    if stored is not None:
        return stored.rel_or_none()
    named = official_app_id(spec, finalize_ctx)
    if named:
        return named
    if is_continuation_of_findings(finalize_ctx):
        return None
    return brief_app_dir((spec or {}).get("instructions"))


def is_continuation_of_findings(finalize_ctx: dict[str, Any] | None) -> bool:
    """Is this run a FINDINGS follow-up (checks failing, deferred review findings — BOSS wrote
    its instructions from a review), or a retry of one? Its instructions are findings, not the
    app's brief. An OPERATOR's follow-up (start_followup_task: "Add an admin dashboard in
    `apps/admin/`") is a brief in its own right, and the folder it names stands."""
    fctx = finalize_ctx or {}
    return bool(fctx.get("instructions_are_findings") or fctx.get("deferred_from_run"))


def in_app_scope(path: str, scope: str | None) -> bool:
    """Is `path` (repo-relative) inside the app directory `scope` (everything is, with none)?"""
    if not scope:
        return True
    path = str(path or "").lstrip("./")
    return path == scope or path.startswith(scope.rstrip("/") + "/")


def _semver_major(value: str) -> int | None:
    match = re.search(r"(\d+)", str(value or ""))
    return int(match.group(1)) if match else None


def harden_web_package(app_dir: Path | str) -> dict[str, Any]:
    """Make a model-written package.json self-sufficient for ``npm run verify``.

    Does not invent a passing verify. It only restores the env the scaffold
    promised: real runner binaries, no echo stubs, eslint 8+.
    """
    pkg_path = Path(app_dir) / "package.json"
    changed: list[str] = []
    if not pkg_path.is_file():
        return {"changed": changed, "path": str(pkg_path)}
    try:
        payload = json.loads(pkg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"changed": changed, "path": str(pkg_path), "error": "unreadable"}
    if not isinstance(payload, dict):
        return {"changed": changed, "path": str(pkg_path), "error": "not_object"}
    if not boss_may_edit_package(payload):
        # THE PR'S package.json AND LOCKFILE ARE THE APP'S OWN (boss_may_edit_package).
        return {"changed": changed, "path": str(pkg_path),
                "skipped": "not a bundled front end: the app's package.json is left as written"}

    scripts = payload.get("scripts")
    if not isinstance(scripts, dict):
        scripts = {}
        payload["scripts"] = scripts
    deps = payload.get("dependencies")
    if not isinstance(deps, dict):
        deps = {}
        payload["dependencies"] = deps
    dev = payload.get("devDependencies")
    if not isinstance(dev, dict):
        dev = {}
        payload["devDependencies"] = dev

    eslint_major = _semver_major(str(dev.get("eslint") or deps.get("eslint") or ""))
    for name, version in REQUIRED_WEB_DEV_DEPS.items():
        if name in ESLINT_COMPANIONS and eslint_major is not None and eslint_major > 8:
            continue
        if name not in dev and name not in deps:
            dev[name] = version
            changed.append(f"add:{name}")

    for bucket in (dev, deps):
        current = str(bucket.get("eslint") or "")
        major = _semver_major(current)
        if current and major is not None and major < 8:
            bucket["eslint"] = REQUIRED_WEB_DEV_DEPS["eslint"]
            changed.append("upgrade:eslint")

    e2e = str(scripts.get("test:e2e") or "").strip()
    if e2e and _PLAYWRIGHT_BARE.match(e2e):
        scripts["test:e2e"] = "npx --package=@playwright/test playwright test"
        changed.append("pin:playwright")

    for key in ("build", "dev", "preview", "verify"):
        raw = str(scripts.get(key) or "")
        if raw and "npx" not in raw and _BARE_VITE.search(raw):
            scripts[key] = _BARE_VITE.sub(r"\1npx --package=vite vite", raw)
            changed.append(f"pin:vite:{key}")

    stub_replacements = {
        "typecheck": "tsc --noEmit",
        "build": "npx --package=vite vite build",
        "lint": "eslint . --ext .ts,.tsx --max-warnings 0",
        "test:e2e": "npx --package=@playwright/test playwright test",
        "test:api": "node --test",
        "preview": "npx --package=vite vite preview --host 127.0.0.1 --port 4173 --strictPort",
    }
    for key, replacement in stub_replacements.items():
        raw = str(scripts.get(key) or "")
        if raw and _STUB_SCRIPT.search(raw):
            scripts[key] = replacement
            changed.append(f"unstub:{key}")

    if not str(scripts.get("preview") or "").strip():
        scripts["preview"] = stub_replacements["preview"]
        changed.append("add:preview")

    verify_raw = str(scripts.get("verify") or "")
    if verify_raw and _STUB_SCRIPT.search(verify_raw):
        chain = [
            name
            for name in VERIFY_SCRIPT_STEPS
            if str(scripts.get(name) or "").strip()
            and not _STUB_SCRIPT.search(str(scripts.get(name) or ""))
        ]
        if not chain:
            for name in ("typecheck", "build", "test:e2e"):
                if not str(scripts.get(name) or "").strip() or _STUB_SCRIPT.search(
                    str(scripts.get(name) or "")
                ):
                    scripts[name] = stub_replacements[name]
            chain = ["typecheck", "build", "test:e2e"]
        scripts["verify"] = " && ".join(f"npm run {name}" for name in chain)
        changed.append("unstub:verify")

    if changed:
        pkg_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return {"changed": changed, "path": str(pkg_path)}


def verify_output_disproves_pass(output: str | None) -> bool:
    """True when exit 0 still printed a swallowed runner failure."""
    text = str(output or "")
    return bool(text and _VERIFY_DISPROOF.search(text))


_TSC_FILE = re.compile(
    r"(?:^|\n)((?:[\w./-]+/)*[\w.-]+\.(?:ts|tsx|js|jsx))\(\d+,\d+\):",
)


def attach_failing_sources(
    evidence: str,
    root: Path,
    *,
    limit: int = 3,
    max_chars: int = 2000,
) -> str:
    """Append the files tsc named so repair edits the real source, not a guess."""
    text = str(evidence or "")
    paths: list[str] = []
    for match in _TSC_FILE.finditer(text):
        rel = match.group(1).lstrip("./")
        if rel not in paths:
            paths.append(rel)
    chunks: list[str] = []
    for rel in paths[:limit]:
        candidates = [root / rel, *root.glob(f"**/{rel}")]
        found = next((p for p in candidates if p.is_file()), None)
        if found is None:
            continue
        try:
            body = found.read_text(encoding="utf-8")[:max_chars]
        except OSError:
            continue
        shown = str(found.relative_to(root)) if found.is_relative_to(root) else rel
        chunks.append(f"\n--- {shown} ---\n{body}")
    if not chunks:
        return text
    return (
        text
        + "\n\nThe failing files currently contain (fix these; do not invent a new file):\n"
        + "".join(chunks)
    )


def honest_verify_status(
    verify: dict[str, Any] | None,
    output: str | None = None,
) -> str:
    """Exit 0 is not a pass if the log shows a swallowed failure."""
    if not isinstance(verify, dict):
        return "not_recorded"
    if verify.get("timed_out"):
        return "fail"
    if verify.get("exit_code") != 0:
        return "fail"
    if verify_output_disproves_pass(output):
        return "fail"
    return "pass"


def _e2e_is_placeholder(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    return "placeholder passing test" in text or "expect(true).toBeTruthy()" in text


def _existing_e2e_specs(app_dir: Path) -> list[Path]:
    found: list[Path] = []
    for folder in (app_dir / "e2e", app_dir / "tests" / "e2e"):
        if folder.is_dir():
            found.extend(sorted(folder.glob("*.ts")))
            found.extend(sorted(folder.glob("*.js")))
    found.extend(sorted(app_dir.glob("**/*.spec.ts")))
    uniq: list[Path] = []
    seen: set[str] = set()
    for path in found:
        key = str(path)
        if key in seen or "node_modules" in path.parts:
            continue
        seen.add(key)
        uniq.append(path)
    return uniq


def _scenario_pattern(scenario: str) -> str:
    words = [
        w.lower()
        for w in re.findall(r"[A-Za-z]{4,}", scenario or "")
        if w.lower() not in _STOP_WORDS
    ]
    return "|".join(words[:6]) or "app|dashboard|home"


def seed_acceptance_e2e(
    app_dir: Path | str,
    scenarios: list[str] | None = None,
) -> dict[str, Any]:
    """Write missing Playwright config + named JTBD specs. Never overwrite."""
    app = Path(app_dir)
    changed: list[str] = []
    names = [str(item).strip() for item in (scenarios or []) if str(item).strip()]
    if not names:
        return {"changed": changed, "seeded_specs": 0}

    config_path = app / "playwright.config.ts"
    if not config_path.is_file() and not (app / "playwright.config.js").is_file():
        config_path.write_text(
            'import { defineConfig } from "@playwright/test";\n'
            "export default defineConfig({\n"
            '  testDir: "./e2e",\n'
            "  timeout: 30_000,\n"
            '  use: { baseURL: "http://127.0.0.1:4173", headless: true },\n'
            "  webServer: {\n"
            '    command: "npm run preview",\n'
            '    url: "http://127.0.0.1:4173",\n'
            "    reuseExistingServer: true,\n"
            "    timeout: 60_000,\n"
            "  },\n"
            "});\n",
            encoding="utf-8",
        )
        changed.append("add:playwright.config.ts")

    existing = _existing_e2e_specs(app)
    live_specs = [path for path in existing if not _e2e_is_placeholder(path)]
    if live_specs:
        return {"changed": changed, "seeded_specs": 0, "reason": "specs_exist"}
    for path in existing:
        if _e2e_is_placeholder(path):
            path.unlink()
            changed.append(f"delete:{path.name}")

    e2e_dir = app / "e2e"
    e2e_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        'import { test, expect } from "@playwright/test";',
        "",
        "// Official acceptance scenarios. Fail closed if the UI cannot show them.",
        "",
    ]
    for scenario in names[:8]:
        pattern = _scenario_pattern(scenario)
        lines.extend(
            [
                f"test({json.dumps(scenario)}, async ({{ page }}) => {{",
                '  await page.goto("/");',
                "  await expect(page.locator(\"body\")).toBeVisible();",
                f"  await expect(page.getByText(/{pattern}/i).first()).toBeVisible();",
                "});",
                "",
            ]
        )
    (e2e_dir / "acceptance.spec.ts").write_text("\n".join(lines), encoding="utf-8")
    changed.append("add:e2e/acceptance.spec.ts")
    return {"changed": changed, "seeded_specs": min(len(names), 8)}


def prepare_web_verify_env(
    app_dir: Path | str,
    *,
    scenarios: list[str] | None = None,
    app_id: str | None = None,
) -> dict[str, Any]:
    """Harden package.json, seed missing e2e, and name install commands."""
    from .official_canary import restore_official_canary

    restored = restore_official_canary(app_dir, app_id)
    hardened = harden_web_package(app_dir)
    seeded = seed_acceptance_e2e(app_dir, scenarios)
    hardened["seeded"] = seeded
    hardened["restored"] = restored
    hardened["changed"] = list(hardened.get("changed") or []) + list(
        seeded.get("changed") or []
    ) + list(restored.get("changed") or [])
    hardened["install_command"] = NPM_INSTALL_CMD
    hardened["browser_install_command"] = PLAYWRIGHT_INSTALL_CMD
    return hardened


def evaluate_web_package_payload(payload: dict[str, Any] | None, *,
                                 runners: tuple[str, ...] = ("vite", "@playwright/test"),
                                 ) -> dict[str, Any]:
    """Contract over a package.json object. Never invents a pass. `runners`: the build and
    test runners it must carry (a Next.js front end builds with next, not vite)."""
    scripts = payload.get("scripts") if isinstance(payload, dict) and isinstance(payload.get("scripts"), dict) else {}
    deps: dict[str, Any] = {}
    if isinstance(payload, dict):
        if isinstance(payload.get("dependencies"), dict):
            deps.update(payload["dependencies"])
        if isinstance(payload.get("devDependencies"), dict):
            deps.update(payload["devDependencies"])
    stubs = [
        name
        for name, cmd in scripts.items()
        if _STUB_SCRIPT.search(str(cmd or ""))
    ]
    missing = [name for name in REQUIRED_WEB_DEV_DEPS if name not in deps]
    # Fail-closed on the runners that killed official canaries, not every helper.
    required_runners = list(runners)
    missing_runners = [name for name in required_runners if name not in deps]
    ok = not stubs and not missing_runners
    return {
        "ok": ok,
        "stubs": stubs,
        "missing_runners": missing_runners,
        "missing_recommended": missing,
        "has_verify": bool(str(scripts.get("verify") or "").strip()),
    }


#: The runners a Next.js front end must carry: it builds and serves with next, not vite.
NEXT_RUNNERS = ("next", "@playwright/test")


def evaluate_web_package_contract(app_dir: Path | str, *,
                                  runners: tuple[str, ...] = ("vite", "@playwright/test"),
                                  ) -> dict[str, Any]:
    pkg_path = Path(app_dir) / "package.json"
    if not pkg_path.is_file():
        return {
            "ok": False,
            "stubs": [],
            "missing_runners": ["vite", "@playwright/test"],
            "has_verify": False,
            "reason": "package.json missing",
        }
    try:
        payload = json.loads(pkg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {
            "ok": False,
            "stubs": [],
            "missing_runners": ["vite", "@playwright/test"],
            "has_verify": False,
            "reason": "package.json unreadable",
        }
    if not isinstance(payload, dict):
        return {
            "ok": False,
            "stubs": [],
            "missing_runners": ["vite", "@playwright/test"],
            "has_verify": False,
            "reason": "package.json not an object",
        }
    return evaluate_web_package_payload(payload, runners=runners)


# ---- QA's own files against the app's typecheck and lint, before they are frozen --------------

#: The checks of a default web plan that judge a test file's own text (pre-mortem finding 7).
QA_STATIC_SCRIPTS = ("typecheck", "lint")
#: Errors that only say the implementation does not exist yet: QA writes tests FIRST, so an
#: import of a module the implementer has still to write is expected, never QA's to fix.
_NOT_YET_IMPLEMENTED = re.compile(
    r"TS2307|TS2305|TS2724|TS2614|TS2339|TS2551|TS2554|TS2345|TS2322|TS7016|"
    r"Cannot find module|has no exported member|Unable to resolve path|"
    r"import/no-unresolved|n/no-missing-import|node/no-missing-import|import/named", re.I)
_ESLINT_ROW = re.compile(r"^\s+\d+:\d+\s+error\b")
_FILE_HEADER = re.compile(r"^(?:/|\.{0,2}/)?[\w@.\-/]+\.(?:[cm]?[jt]sx?|vue|svelte)\s*$")


def qa_static_findings(output: str, qa_files, *, app_rel: str = "") -> list[str]:
    """The typecheck/lint error lines that are about QA's own test files and QA can fix now.

    tsc names the file on the error line (`tests/a.test.ts(3,7): error TS1005: ...`); eslint's
    stylish format prints the file once, then its rows. A row about an import of code that does
    not exist yet (_NOT_YET_IMPLEMENTED) is left out: the implementer has not run yet."""
    prefix = (str(app_rel or "").strip("/") + "/") if app_rel and app_rel != "." else ""
    names: set[str] = set()
    for f in qa_files or ():
        f = str(f).replace("\\", "/").lstrip("./")
        names.add(f)
        if prefix and f.startswith(prefix):
            names.add(f[len(prefix):])

    def _about_qa(text: str) -> bool:
        t = text.replace("\\", "/")
        return any(n and (n in t) for n in names)

    out: list[str] = []
    current_is_qa, header = False, ""
    for raw in str(output or "").splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        if _FILE_HEADER.match(line.strip()) and not raw.startswith((" ", "\t")):
            current_is_qa, header = _about_qa(line), line.strip()
            continue
        if _NOT_YET_IMPLEMENTED.search(line):
            continue
        if _ESLINT_ROW.match(raw):
            if current_is_qa:
                out.append(f"{header}: {line.strip()}")
            continue
        if re.search(r"\berror\b", line, re.I) and _about_qa(line):
            out.append(line.strip())
    return out[:60]


#: A bare package the code or its tests import that is not installed (Node's own wording, and
#: Python's): `Cannot find package 'jsdom' imported from …`, `Cannot find module 'jsdom'`,
#: `ModuleNotFoundError: No module named 'httpx'`. A relative path ('./x') is the app's own file.
_MISSING_PACKAGE = re.compile(
    r"Cannot find (?:package|module) ['\"](?P<node>(?:@[\w.-]+/)?[\w][\w.-]*)(?:/[^'\"]*)?['\"]"
    r"|No module named ['\"](?P<py>[\w][\w.]*)['\"]")


def missing_packages(output: Any) -> list[str]:
    """The packages a failed run could not load because they are not installed."""
    found = []
    for m in _MISSING_PACKAGE.finditer(str(output or "")):
        name = m.group("node") or (m.group("py") or "").split(".")[0]
        if name and name not in found:
            found.append(name)
    return found[:8]


def missing_package_note(output: Any) -> str:
    """THE BUILD'S OWN TESTS COULD NOT RUN: a package they load is not installed (Recipe box,
    2026-11-18: `node --test` exited before any test ran because jsdom was absent). A floor
    failure the AGENTS fix — declare the package so BOSS's install installs it — never a
    question for a person. "" when nothing is missing."""
    names = missing_packages(output)
    if not names:
        return ""
    listed = ", ".join(f"`{n}`" for n in names)
    return ("\n\nTHE SUITE COULD NOT LOAD " + listed + ": not installed. Declare "
            + ("it" if len(names) == 1 else "them")
            + " in the project's manifest (package.json devDependencies for a test-only package, "
            "or the Python requirements) at a version that works with the code; BOSS's install "
            "step then installs it before the tests run again. Do not remove or skip the tests "
            "that need it.")
