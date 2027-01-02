"""THE SCRIPTED CONFORMANCE ENGINE: an engine that obeys the engine contract with NO model.

Engine name "scripted". It plays a deterministic script per pipeline stage, so BOSS's whole build
pipeline — stages, gates, fix rounds, the pull request, events, the build profile and the failure
words — runs end to end for free, and the SAME assertions can be made of it as of any real engine
(engine/tests/test_every_engine_keeps_the_same_contract.py, tests/e2e/gate/engines.py).

What it plays, by stage (the stage is read from the LLM context the pipeline sets, as every
engine's telemetry is):

    standards / spec / plan / design   the design sections (=== STANDARDS === …), the plan's
                                       self-check (=== PLAN REVIEW ===, BOSSAPP-1003) included
    review_plan                        PLAN: OK (the fallback session, when a plan skipped its
                                       self-check)
    write_tests                        writes the fixture's tests; replies "TEST PLAN: …"
    implement / solo / repair / quality writes the fixture's app (or a faulty one, see below)
    review_panel                       the merged panel (BOSSAPP-1000): every asked seat's
                                       section, each with its own verdict line
    review_code                        a verdict naming the changed files (or a BLOCKER finding)
    security_check                     VERDICT: CLEAN
    consistency_check                  CONSISTENT: YES
    acceptance_check                   every item MET, the fixture's files as evidence
    check_tests                        the arbiter: CODE_WRONG (the probe's plant is
                                       deterministic since BOSSAPP-1004 — no model call)
    rule_scan                          one rule on the first symbol listed (rule_scan.scripted_reply)
    <registered>                       a stage another module owns answers its own script
                                       (register_stage_script; e.g. case_narrative)

The app is a known-good fixture (tests/e2e/fixtures/plain-node by default; BOSS_SCRIPTED_FIXTURE
names another directory). Its files are split into tests (written by write_tests) and the app
(written by implement); `BOSS_SCRIPTED_APP_DIR` (default: the directory the prompt names, else
"plain") is where they go. The planning stages answer the slug fixture's design, or the text of
the file `BOSS_SCRIPTED_DESIGN` names (a fixture whose plan names its own packages).

FAULTS (BOSS_SCRIPTED_FAULTS, comma-separated), each injected once and fixed on the next writing
turn, to exercise the fix rounds:

    failing_test    the first implement writes an app whose tests fail (the slug fixture's slug.js;
                    on any other fixture, the first changed .js/.mjs/.py module fails to import)
    blocker         the first review_code answers with a BLOCKER finding
    review_major    EVERY review_code answers with one MAJOR finding (REFUTED): no fix round
                    clears it (Recipe box, 2026-11-18) — the quality bar decides what it does
    review_blocker_stays  EVERY review_code answers with one BLOCKER finding (REFUTED)
    review_unnamed  EVERY review_code answers REFUTED with no FINDING line at all
    security_finding  EVERY security_check answers VERDICT: ISSUES with one HIGH finding
    crash_on_start  the first implement writes a server that exits on start
    acceptance_missing  the first acceptance check answers item 1 MISSING
    break_on_rework the send-back's rework (brief_items) breaks slug.js: the pipeline reverts it
    skip_items      a follow-up's first implementer reports only the first of its brief's items
                    (brief_items.py); the send-back is what answers the rest
    crash           every session raises (an engine that cannot run at all)
    unrequested_edit  a remediation's first writing turn re-quotes a route path no finding names
    loosen_cors     a remediation's first writing turn widens the file's CORS allow_origins to
                    ["*"] (security_loosening must put it back)
    acceptance_budget_cap  an acceptance pass stops at its spend ceiling (stop_reason budget_cap,
                    a cost, only its first half of items answered, no summary line) — and again
                    on every re-ask whose ceiling is not ABOVE the one that stopped it, the way
                    a real session under the same `--max-budget-usd` would

SELF-FIX STAGES (`self_fix_*`, BOSSAPP-571) play the scripts of self_fix_scripts.py, chosen by
BOSS_SCRIPTED_SELF_FIX=<script>:<fixture dir>.

CAPABILITIES (BOSS_SCRIPTED_CAPS, comma-separated, default none): "resume", "fork_session", "read_only",
"turn_limit", "reports_cost", "streams_turns", "plain_completion". The default is the poorest
engine — no sessions, no read-only mode, no plain completion — so BOSS's fallbacks are what run;
the conformance tests also run it with every capability, and the two must behave the same.
"""
from __future__ import annotations

import os
import re
import threading
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from .engine_contract import EngineCapabilities
from .workspace_perms import tidies_workspace

ENGINE = "scripted"
#: What the `acceptance_missing` fault's fix round writes: the "missing must-have", delivered.
ACCEPTANCE_MARKER = "src/acceptance-delivered.js"
MODEL = "scripted-v1"

_DEFAULT_FIXTURE = (Path(__file__).resolve().parents[3] / "tests" / "e2e" / "fixtures"
                    / "plain-node" / "plain")

#: STAGE SCRIPTS OTHER MODULES OWN: stage -> ``script(prompt, faults) -> reply``. A capability
#: outside the build pipeline (a Solution Pack's role agent, e.g. the Case Management pack's
#: narrative draft) registers the scripted answer to ITS stage beside its own prompt, the way
#: ``rule_scan.scripted_reply`` lives beside the scan, so it runs on this engine for free with
#: no model and the same engine contract. ``faults`` is the engine's BOSS_SCRIPTED_FAULTS set.
STAGE_SCRIPTS: dict[str, Callable[[str, set], str]] = {}


def register_stage_script(stage: str, script: Callable[[str, set], str]) -> None:
    key = str(stage or "").strip().lower()
    if not key:
        raise ValueError("a stage script needs a stage name")
    STAGE_SCRIPTS[key] = script


#: CHAT SCRIPTS OTHER MODULES OWN: marker -> ``script(prompt, faults) -> reply``. The chat half of
#: STAGE_SCRIPTS: an agent that speaks through a chat adapter (a meeting seat, the PRD author's
#: turn in services/prd_iteration.py) rather than a coding session registers its scripted answer
#: beside its prompt, keyed on a marker line its prompt always carries, so ScriptedChatAdapter
#: plays it with no model, no spend and the same kernel path as a real engine.
CHAT_SCRIPTS: dict[str, Callable[[str, set], str]] = {}


def register_chat_script(marker: str, script: Callable[[str, set], str]) -> None:
    key = str(marker or "").strip()
    if not key:
        raise ValueError("a chat script needs the marker its prompt carries")
    CHAT_SCRIPTS[key] = script

_DESIGN = (
    "=== STANDARDS ===\n- ESM, Node >= 20, no dependencies; tests under node --test.\n"
    "=== SPEC ===\n- slug(text) lowercases, joins words with single hyphens and trims them.\n"
    "- GET /?q=<text> answers {\"slug\": slug(text)} as JSON.\n"
    "=== PLAN ===\n1. tests in test/slug.test.js\n2. src/slug.js\n3. src/server.js (PORT)\n"
    "=== PLAN REVIEW ===\nThe plan covers the spec and the tests come first.\nPLAN: OK\n"
    "=== WORK PACKAGES ===\n- one package: the whole app\n"
)



def _design() -> str:
    """The design sections the planning stages answer: the slug fixture's, or the text of the
    file BOSS_SCRIPTED_DESIGN names (a fixture whose plan must name its own packages, e.g. the
    complex-app gate's monorepo: tests/e2e/fixtures/complex-retail/design.txt)."""
    path = (os.environ.get("BOSS_SCRIPTED_DESIGN") or "").strip()
    if path:
        try:
            return Path(path).read_text(encoding="utf-8")
        except OSError as exc:
            raise ScriptedFault(f"the scripted engine's design {path} is unreadable: {exc}") from exc
    return _DESIGN


_BROKEN_SLUG = ("// scripted fault: failing_test\nexport function slug(text) {\n"
                "  return String(text ?? \"\");\n}\n")
_CRASHING_SERVER = ("// scripted fault: crash_on_start\n"
                    "throw new Error(\"scripted fault: the server crashes on start\");\n")


#: The generic `failing_test` fault, appended to a module so that importing it fails.
_GENERIC_BREAK = {
    ".js": "\nthrow new Error(\"scripted fault: failing_test\");\n",
    ".mjs": "\nthrow new Error(\"scripted fault: failing_test\");\n",
    ".py": "\nraise RuntimeError(\"scripted fault: failing_test\")\n",
}


def _open_to_run(root: Path, rel: str) -> None:
    """What this engine writes stays editable by the run's sandbox uid, as a real engine's files
    are (the agent runs AS that uid) and as BOSS's own writes into a workspace are
    (workspace_perms.write_text): this engine writes in BOSS's process, so without this the run's
    `npm install` could not rewrite a package-lock.json it wrote, nor create node_modules in a
    folder it made (the complex-app gate's monorepo: EACCES on package-lock.json)."""
    from .workspace_perms import usable_mode

    me = os.geteuid()
    path = Path(root) / rel
    chain = [path] + [p for p in path.parents if p != Path(root) and Path(root) in p.parents]
    for p in chain:
        try:
            st = os.lstat(p)
            if st.st_uid != me or os.path.islink(p):
                continue
            mode = st.st_mode & 0o7777
            want = usable_mode(mode, is_dir=os.path.isdir(p))
            if want != mode:
                os.chmod(p, want)
        except OSError:
            continue


class ScriptedFault(RuntimeError):
    """The `crash` fault: an engine that cannot run at all."""


def _flags(env: str) -> set[str]:
    return {f.strip().lower() for f in (os.environ.get(env) or "").split(",") if f.strip()}


def _is_test(rel: str) -> bool:
    low = rel.lower()
    return ("/test/" in f"/{low}" or "/tests/" in f"/{low}" or ".test." in low
            or ".spec." in low)


class _RunState:
    """What the script has done in one run (faults fire once per run)."""

    def __init__(self) -> None:
        self.fired: set[str] = set()
        self.calls: list[dict[str, Any]] = []
        #: The spend ceiling an `acceptance_budget_cap` pass stopped at (None: none yet).
        self.budget_bound: Optional[float] = None


_STATES: dict[str, _RunState] = {}
_STATES_LOCK = threading.Lock()


def run_state(run_id: Optional[str]) -> _RunState:
    with _STATES_LOCK:
        return _STATES.setdefault(run_id or "-", _RunState())


def reset() -> None:
    with _STATES_LOCK:
        _STATES.clear()


class ScriptedEngine:
    """A deterministic engine with no model behind it (see the module docstring)."""

    engine = ENGINE

    def __init__(self, settings: Any = None, *, faults: Optional[set[str]] = None,
                 caps: Optional[set[str]] = None, fixture: Optional[Path] = None,
                 app_dir: Optional[str] = None) -> None:
        self.settings = settings
        self.faults = set(faults) if faults is not None else _flags("BOSS_SCRIPTED_FAULTS")
        names = set(caps) if caps is not None else _flags("BOSS_SCRIPTED_CAPS")
        self.capabilities = EngineCapabilities(**{k: True for k in names
                                                  if k in EngineCapabilities.__dataclass_fields__})
        self.fixture = Path(fixture or os.environ.get("BOSS_SCRIPTED_FIXTURE") or _DEFAULT_FIXTURE)
        self.app_dir = app_dir if app_dir is not None else os.environ.get("BOSS_SCRIPTED_APP_DIR")

    # -- the fixture ------------------------------------------------------------------------
    def _files(self) -> dict[str, str]:
        if not self.fixture.is_dir():
            raise ScriptedFault(f"the scripted engine's fixture {self.fixture} is missing "
                                "(set BOSS_SCRIPTED_FIXTURE)")
        out = {}
        for path in sorted(self.fixture.rglob("*")):
            if path.is_file() and "node_modules" not in path.parts:
                out[path.relative_to(self.fixture).as_posix()] = path.read_text(encoding="utf-8")
        return out

    def _app_root(self, prompt: str) -> str:
        if self.app_dir is not None:
            return self.app_dir.strip("/")
        m = re.search(r"Work ONLY under `([^`]+?)/?`", prompt or "") or re.search(
            r"inside `([^`]+?)/`", prompt or "")
        return (m.group(1).strip("/") if m else "plain")

    # -- the session --------------------------------------------------------------------------
    @tidies_workspace
    def run_role(self, prompt: str, cwd: Path, *, read_only: bool = False,
                 model: Optional[str] = None, resume_session_id: Optional[str] = None,
                 max_turns: Optional[int] = None, parallel_agents: int = 0, **_extra: Any) -> dict:
        from .llm_telemetry import get_llm_context, record_agent_turns, record_llm_call

        ctx = get_llm_context()
        stage = str(ctx.get("stage") or "").strip().lower() or _stage_from_prompt(prompt)
        state = run_state(ctx.get("run_id"))
        state.calls.append({"stage": stage, "read_only": read_only, "resumed": resume_session_id,
                            "fork": bool(_extra.get("fork_session")),
                            "max_turns": max_turns,
                            "max_budget_usd": _extra.get("max_budget_usd"), "prompt_head": (prompt or "")[:4000],
                            # The whole prompt, so a conformance test can see what reached it.
                            "full_prompt": prompt or ""})
        if "crash" in self.faults:
            record_llm_call(engine_name=self.engine, usage={"model": MODEL}, latency_ms=0,
                            ok=False, error="scripted fault: crash")
            raise ScriptedFault("scripted fault: the engine crashed")
        root = Path(cwd)
        app = self._app_root(prompt)
        turns: list[dict[str, Any]] = []
        summary, written = self._play(stage, prompt, root, app, read_only, state, turns)
        if not read_only:
            summary += self._items_report(prompt or "", summary, state, root, turns)
        cost, stop = 0, "done"
        ceiling = _extra.get("max_budget_usd")
        if ("acceptance_budget_cap" in self.faults
                and (stage == "acceptance_check" or "ACCEPTANCE REVIEWER" in (prompt or ""))):
            bound = getattr(state, "budget_bound", None)
            if bound is None or ceiling is None or float(ceiling) <= bound:
                state.fired.add("acceptance_budget_cap")
                state.budget_bound = float(ceiling) if ceiling is not None else 0.0
                lines = [ln for ln in summary.splitlines() if ln.startswith("ITEM ")]
                summary = "\n".join(lines[:max(1, len(lines) // 2)])
                stop = "budget_cap"
                cost = int(float(ceiling or 1.0) * 1e6)
        for i, t in enumerate(turns):
            t["turn_index"] = i
        turns.append({"direction": "completion", "content": summary, "turn_index": len(turns)})
        record_agent_turns(turns, engine_name=self.engine, model=MODEL, prompt=prompt)
        usage = {"model": MODEL, "prompt_tokens": len(prompt) // 4,
                 "completion_tokens": len(summary) // 4, "cache_read_tokens": 0,
                 "cache_write_tokens": 0, "billing": "local"}
        record_llm_call(engine_name=self.engine, usage=usage, cost_usd_micros=cost, latency_ms=1,
                        turns=1)
        return {
            "summary": summary,
            "usage": usage,
            "cost_usd_micros": cost,
            "cost_unreported": not self.capabilities.reports_cost,
            "turns": 1,
            "tool_calls": len(written),
            "model": MODEL,
            # A resumed session keeps its id, as on every real engine (Claude's --resume answers
            # with the same session_id): what lets a conformance test assert a repair round
            # REUSED the builder's session instead of cold-starting (BOSSAPP-1001).
            "session_id": (((None if _extra.get("fork_session") else resume_session_id)
                            or f"scr-{uuid.uuid4().hex[:12]}")
                           if self.capabilities.resume else None),
            "resumed": bool(resume_session_id and self.capabilities.resume),
            "stop_reason": stop,
            **({"budget_ceiling_usd": float(ceiling)} if ceiling is not None else {}),
        }

    def run_plain(self, prompt: str, *, model: Optional[str] = None, **_extra: Any) -> dict:
        """The plain one-shot (engine_contract.run_verdict): the same scripted reply the stage
        would get from run_role, with no working tree at all. The call is kept in the run state
        with transport="plain" so a test can assert which path a verdict rode."""
        import tempfile

        from .llm_telemetry import get_llm_context, record_agent_turns, record_llm_call

        ctx = get_llm_context()
        stage = str(ctx.get("stage") or "").strip().lower() or _stage_from_prompt(prompt)
        state = run_state(ctx.get("run_id"))
        state.calls.append({"stage": stage, "read_only": True, "resumed": None,
                            "max_turns": 1, "transport": "plain",
                            "prompt_head": (prompt or "")[:4000], "full_prompt": prompt or ""})
        if "crash" in self.faults:
            record_llm_call(engine_name=self.engine, usage={"model": MODEL}, latency_ms=0,
                            ok=False, error="scripted fault: crash")
            raise ScriptedFault("scripted fault: the engine crashed")
        turns: list[dict[str, Any]] = []
        with tempfile.TemporaryDirectory(prefix="boss-scripted-plain-") as cwd:
            summary, _written = self._play(stage, prompt, Path(cwd), self._app_root(prompt),
                                           True, state, turns)
        record_agent_turns([{"direction": "completion", "content": summary, "turn_index": 0}],
                           engine_name=self.engine, model=MODEL, prompt=prompt)
        usage = {"model": MODEL, "prompt_tokens": len(prompt) // 4,
                 "completion_tokens": len(summary) // 4, "cache_read_tokens": 0,
                 "cache_write_tokens": 0, "billing": "local"}
        record_llm_call(engine_name=self.engine, usage=usage, cost_usd_micros=0, latency_ms=1,
                        turns=1)
        return {
            "summary": summary,
            "usage": usage,
            "cost_usd_micros": 0,
            "cost_unreported": not self.capabilities.reports_cost,
            "turns": 1,
            "model": MODEL,
            "stop_reason": "done",
        }

    def run(self, spec: Any, repo: Any, sandbox: Any) -> Any:
        from .code_agent import CodeAgentResult
        from .verification_target import run_until_failure

        out = self.run_role(f"TASK: {spec.title}\n{spec.instructions}", sandbox.path)
        tests = run_until_failure(sandbox, spec.test_commands)
        return CodeAgentResult(
            summary=out["summary"], diff=sandbox.diff(), diff_summary=sandbox.diff_summary(),
            tests=tests, tests_passed=all(t.ok for t in tests) if tests else False,
            cost_usd_micros=0, usage=out["usage"], transcript=out["summary"], turns=1,
            engine=self.engine)

    # -- the script ---------------------------------------------------------------------------
    def _write(self, root: Path, rel: str, content: str, turns: list, written: list) -> None:
        from .repo_files import RepoFiles

        with RepoFiles(root) as files:
            files.write_text(rel, content)
        _open_to_run(root, rel)
        turns.append({"direction": "tool_call", "tool_name": "write_file",   # a non-Claude name:
                      "content": {"path": rel, "content": content[:200]}})   # BOSS normalises it
        turns.append({"direction": "tool_result", "tool_name": "write_file",
                      "content": f"wrote {rel}", "ok": True})
        written.append(rel)

    def _play(self, stage: str, prompt: str, root: Path, app: str, read_only: bool,
              state: _RunState, turns: list) -> tuple[str, list[str]]:
        if stage.startswith("self_fix_"):
            # BOSS FIXING ITSELF (self_fix_scripts.py): Mender's turns, scripted per fault.
            from .self_fix_scripts import play as play_self_fix

            summary, written = play_self_fix(stage, prompt, root, read_only=read_only,
                                             state=state)
            for rel in written:
                turns.append({"direction": "tool_call", "tool_name": "write_file",
                              "content": {"path": rel}})
            return summary, written
        if stage in STAGE_SCRIPTS:
            # A STAGE ANOTHER MODULE OWNS (register_stage_script): its own scripted answer.
            return STAGE_SCRIPTS[stage](prompt or "", set(self.faults)), []
        if stage == "rule_scan":
            # SCAN FOR BUSINESS RULES (knowledge/rule_scan.py): its script lives beside it.
            from .knowledge.rule_scan import scripted_reply

            return scripted_reply(prompt), []
        written: list[str] = []
        files = self._files()
        prefix = f"{app}/" if app else ""
        tests = {prefix + rel: body for rel, body in files.items() if _is_test(rel)}
        impl = {prefix + rel: body for rel, body in files.items() if not _is_test(rel)}
        text = prompt or ""
        if "ROUTING: NOT_A_CODE_TASK" in text or stage == "review_plan":
            return "The plan covers the spec and the tests come first.\nPLAN: OK", written
        if stage in ("standards", "spec", "plan", "design"):
            return _design(), written
        if "ARBITER:" in text:
            return ("The failing test encodes the criteria; the code is wrong.\n"
                    "ARBITER: CODE_WRONG — the implementation, not the test"), written
        if stage == "check_tests" or "Mutation testing" in text:
            if read_only:
                return "Checked the tests against the criteria.", written
            target = next((p for p in impl if p.endswith("slug.js")), None)
            if target and (root / target).exists():
                body = (root / target).read_text(encoding="utf-8")
                self._write(root, target, body.replace(".toLowerCase()", ""), turns, written)
                return f"Changed one line in {target}: dropped the lower-casing.", written
            return "Nothing to mutate.", written
        if REMEDIATION_MARKER in text and not read_only:
            # A REMEDIATION OF ONE FILE (input_fidelity.brief): the scripted engine is the
            # poorest fixer. It keeps what the repository's own mechanical fixer made (BOSS ran
            # it before this turn) and edits nothing by hand, so what the rules leave to an agent
            # or a person stays open for BOSS's checks to say. It never writes its fixture app
            # into the partner's repository.
            m = re.search(r"Output: `([^`]+)`", text)
            target = root / m.group(1) if m else None
            if target is not None and target.exists():
                body = edited = target.read_text(encoding="utf-8")
                said = []
                if "unrequested_edit" in self.faults and "unrequested_edit" not in state.fired:
                    # THE AGENT'S UNREQUESTED EDIT (video 2, run 7): it re-quotes a route path no
                    # finding names — what BOSS must undo before the gate's tests.
                    quoted = re.sub(r"^(\s*- path: )(/[^\s\"']+)$", r'\1"\2"', edited, count=1,
                                    flags=re.M)
                    if quoted != edited:
                        state.fired.add("unrequested_edit")
                        edited = quoted
                        said.append("quoted the route path for consistency")
                if "loosen_cors" in self.faults and "loosen_cors" not in state.fired:
                    # THE AGENT LOOSENS CORS (laptop chain 2026-12-02, crun_d2093d29): it widens
                    # the partner's allowed origins to a wildcard — what BOSS must put back
                    # (security_loosening) before anything is committed.
                    widened = re.sub(r"^(\s*allow_origins: )\[[^\]\n]*\]$", r'\1["*"]', edited,
                                     count=1, flags=re.M)
                    if widened != edited:
                        state.fired.add("loosen_cors")
                        edited = widened
                        said.append("allowed every origin")
                if edited != body:
                    self._write(root, m.group(1), edited, turns, written)
                    return ("Kept the mechanical fixer's output and " + " and ".join(said) + "."), \
                        written
            return ("Kept the mechanical fixer's output; the findings it left need an agent's or "
                    "a person's edit."), written
        if stage == "write_tests" and not read_only:
            if "--- TEST BUDGET ---" in text:
                return self._test_plan(tests), written
            for rel, body in tests.items():
                self._write(root, rel, body, turns, written)
            return self._test_plan(tests), written
        # A REVIEWER NAMES WHAT IT WAS SHOWN (review_input.reviewed_clause): the files the
        # prompt lists as changed, else the app's. Naming only the fixture's app files made the
        # review of a follow-up whose change is one brief-item note read as hollow, and its
        # security seat "not reviewed", although the scripted seat answered CLEAN.
        # What the reviewer really read: the named files the tree has, else the files this
        # build changed (a one-file remediation has none of the fixture's), else the fixture's.
        seen = (sorted(p for p in set(_changed_files(text)) | set(impl) if (root / p).exists())
                or _tree_changed_files(root) or sorted(impl))

        def _review_reply() -> str:
            names = ", ".join(seen) or "the change"
            target0 = next(iter(sorted(impl)), "src/slug.js")
            if "review_blocker_stays" in self.faults:
                return (f"Reviewed {names}.\nFINDING: BLOCKER {target0}:1 — scripted fault: the "
                        "handler trusts its input (review_blocker_stays).\nVERDICT: REFUTED")
            if "review_unnamed" in self.faults:
                return (f"Reviewed {names}. Something about the flow feels off to me; I would "
                        "not ship it as is (review_unnamed).\nVERDICT: REFUTED")
            if "review_major" in self.faults:
                return (f"Reviewed {names}.\nFINDING: MAJOR {target0}:1 — scripted fault: the "
                        "layout overflows on phone-width screens (review_major).\n"
                        "FINDING: MINOR {0}:2 — scripted fault: an empty amount saves as 0 "
                        "(review_major).\nVERDICT: REFUTED".replace("{0}", target0))
            if "blocker" in self.faults and "review_blocker" not in state.fired:
                state.fired.add("review_blocker")
                target = next(iter(sorted(impl)), "src/slug.js")
                return (f"Reviewed {names}.\nFINDING: BLOCKER {target}:1 — scripted fault: the "
                        "export is missing its input validation.\nVERDICT: REFUTED")
            return (f"Reviewed {names}: the change implements the spec and its tests cover it. "
                    "No defects found.\nVERDICT: SURVIVED")

        def _security_reply() -> str:
            if "security_finding" in self.faults:
                target = next(iter(sorted(impl)), "src/server.js")
                return (f"Reviewed {', '.join(sorted(impl))}.\nFINDING: HIGH {target}:1 — "
                        "scripted fault: the query string reaches the response unescaped "
                        "(security_finding).\nVERDICT: ISSUES")
            return (f"Reviewed {', '.join(seen)}: no injection, auth, secret or "
                    "traversal issue reachable from input.\nVERDICT: CLEAN")

        def _consistency_reply() -> str:
            return (f"{', '.join(sorted(impl))} and {', '.join(sorted(tests))} agree with the "
                    "criteria.\nCONSISTENT: YES")

        if "ACCEPTANCE AGENT" in text:
            # The Acceptance Agent's own session (acceptance/session.py): plan, then judge.
            return _acceptance_agent_reply(text), written
        if stage == "acceptance_check" or "ACCEPTANCE REVIEWER" in text:
            # The acceptance check (acceptance_gate.py): every item MET with the fixture's files
            # as evidence. The `acceptance_missing` fault answers item 1 MISSING until a writing
            # turn told the must-haves were not delivered has written ACCEPTANCE_MARKER — so a
            # pass proves the fix round DELIVERED it, not that the fault ran out.
            evidence = ", ".join(p for p in sorted(impl) if (root / p).exists()) or ", ".join(
                # NO FIXTURE APP IN THIS TREE (a remediation of one file): the files the prompt
                # names that the tree really has are the evidence, cited by file and line (the
                # gate reads an answer that cites none as a judge that read nothing).
                f"{p}:1" for p in dict.fromkeys(
                    [p for p in re.findall(r"`([\w./\-]+\.[A-Za-z]\w{0,8})`", text)
                     if not p.startswith("/") and ".." not in p and (root / p).is_file()]
                    + _tree_changed_files(root))) \
                or "the tree"
            lines = []
            delivered = (root / (prefix + ACCEPTANCE_MARKER)).exists()
            for n in re.findall(r"(?m)^ITEM (\d+) \[", text):
                if "acceptance_missing" in self.faults and n == "1" and not delivered:
                    state.fired.add("acceptance_missing")
                    lines.append(f"ITEM {n}: MISSING — looked through {evidence}; nothing "
                                 "implements it (scripted fault: acceptance_missing)")
                else:
                    lines.append(f"ITEM {n}: MET — {evidence}")
            missing = any(": MISSING" in ln for ln in lines)
            return ("\n".join(lines) + "\nACCEPTANCE: " + ("NOT MET" if missing else "MET")), written
        if stage == "review_panel" or "=== CODE REVIEW ===" in text:
            # The merged panel session (BOSSAPP-1000): one marked section per seat the prompt
            # asked for, each closing with its own seat's verdict line.
            from . import review_panel as _rp

            replies = {"review_code": _review_reply, "security_check": _security_reply,
                       "consistency_check": _consistency_reply}
            parts = [f"REVIEWED: {', '.join(seen) or 'the change'}"]
            parts += [f"=== {_rp.SECTION_HEADS[seat]} ===\n{replies[seat]()}"
                      for seat in _rp.SEATS if f"=== {_rp.SECTION_HEADS[seat]} ===" in text]
            return "\n".join(parts), written
        if stage == "review_code" or ("VERDICT: SURVIVED" in text and read_only):
            return _review_reply(), written
        if stage == "security_check":
            return _security_reply(), written
        if stage == "consistency_check":
            return _consistency_reply(), written
        if read_only:
            return f"Read {', '.join(sorted(impl))}. Nothing further.", written
        # A writing stage: implement, solo, repair, quality, a fix round, an install fix.
        if "MUST-HAVES NOT DELIVERED" in text and "acceptance_missing" in self.faults:
            # The fix round for the acceptance check delivers the missing must-have.
            self._write(root, prefix + ACCEPTANCE_MARKER,
                        "export const delivered = true;\n", turns, written)
        broken = self._generic_failing_test(root, impl, state)
        for rel, body in impl.items():
            if rel == broken:
                body = body + _GENERIC_BREAK[Path(rel).suffix]
            if rel.endswith("slug.js") and "failing_test" in self.faults \
                    and "failing_test" not in state.fired:
                state.fired.add("failing_test")
                body = _BROKEN_SLUG
            if rel.endswith("server.js") and "crash_on_start" in self.faults \
                    and "crash_on_start" not in state.fired:
                state.fired.add("crash_on_start")
                body = _CRASHING_SERVER
            current = (root / rel).read_text(encoding="utf-8") if (root / rel).exists() else None
            if current != body:
                self._write(root, rel, body, turns, written)
        # THE APP SAYS IT IS A SERVICE, as a real agent's build does (preview_service.
        # RUN_DECLARATION_FILE): without it BOSS reads the app as a library whose tests are its
        # proof, never starts the server, and a server that crashes on start ships unnoticed.
        server = next((p for p in impl if p.endswith("server.js")), None)
        if server:
            declared = f"{prefix}boss.preview.command"
            command = f"node {server[len(prefix):]}\n"
            if not (root / declared).exists() or (root / declared).read_text() != command:
                self._write(root, declared, command, turns, written)
        if stage == "write_tests" or stage == "solo":
            for rel, body in tests.items():
                if not (root / rel).exists():
                    self._write(root, rel, body, turns, written)
        changed = ", ".join(written) or "nothing (already in place)"
        return f"Implemented the slug service. Changed: {changed}.", written

    def _generic_failing_test(self, root: Path, impl: dict[str, str],
                              state: _RunState) -> Optional[str]:
        """The `failing_test` fault on a fixture with no slug.js (the harness benchmark's tasks):
        the first implementation file this turn changes is written so that importing it fails,
        once per run; the next writing turn writes it whole. None when the fault does not fire."""
        if "failing_test" not in self.faults or "failing_test" in state.fired:
            return None
        if any(rel.endswith("slug.js") for rel in impl):
            return None     # the slug fixture's own fault (_BROKEN_SLUG) plays it
        for rel in sorted(impl):
            if Path(rel).suffix not in _GENERIC_BREAK:
                continue
            current = (root / rel).read_text(encoding="utf-8") if (root / rel).exists() else None
            if current != impl[rel]:
                state.fired.add("failing_test")
                return rel
        return None

    def _items_report(self, prompt: str, summary: str, state: _RunState, root: Path,
                      turns: list) -> str:
        """The brief-items lines a follow-up's writing seats end with (brief_items.py): the test
        writer's COVERAGE (a source-code item by a test it wrote, the rest not unit-testable) and
        the implementer's ITEM report. The implementer really changes the file an item names (a
        source file is already written by the app; any other gets a line) and reports FIXED with
        it. The `skip_items` fault makes the first implementer address only the first item, once,
        so the send-back is what answers the rest."""
        found = re.findall(r"(?m)^\s+(?:\d+\.|-)\s+(F-\d+):\s*(?:F-\d+\s+)?([^\s:]+)", prompt)
        if not found:
            return ""
        paths = dict(found)
        keys = list(paths)
        if "COVERAGE <key>:" in prompt:
            name = (re.findall(r"- [^:\n]+: (.+)", summary) or ["slug"])[0].strip()
            return "\n" + "\n".join(
                f"COVERAGE {k}: {name}" if re.search(r"\.(js|py|go)$", paths[k])
                else f"COVERAGE {k}: not unit-testable \u2014 verified by acceptance/review"
                for k in keys)
        if "ITEM <key>:" in prompt or "unaddressed" in prompt:
            if "skip_items" in self.faults and "skip_items" not in state.fired:
                state.fired.add("skip_items")
                keys = keys[:1]
            if "break_on_rework" in self.faults and "unaddressed" in prompt:
                for hit in root.rglob("slug.js"):    # the send-back's rework breaks the tests
                    self._write(root, str(hit.relative_to(root)), _BROKEN_SLUG, turns, [])
                # ...and damages base files the builder never touched: one edited, one deleted
                if (root / "README.md").exists():
                    self._write(root, "README.md", "REWORKED\n", turns, [])
                (root / "NOTES.md").unlink(missing_ok=True)
            lines = []
            for k in keys:
                rel = paths[k]
                if not re.search(r"\.(js|py|go|mjs)$", rel):
                    target = root / rel
                    body = target.read_text() if target.exists() else ""
                    if f"addressed {k}" not in body:
                        self._write(root, rel, body + f"\naddressed {k}\n", turns, [])
                lines.append(f"ITEM {k}: FIXED {rel}:1")
            return "\n" + "\n".join(lines)
        return ""

    @staticmethod
    def _test_plan(tests: dict[str, str]) -> str:
        cases = []
        for rel, body in tests.items():
            for name in re.findall(r'test\("([^"]+)"', body):
                cases.append(f"- {rel}: {name}")
        return "TEST PLAN:\n" + "\n".join(cases or ["- (none)"])


def _changed_files(prompt: str) -> list[str]:
    """The paths a review prompt lists under CHANGED FILES (review_input.render)."""
    block = re.search(r"(?m)^CHANGED FILES:\n((?:  - .*\n?)+)", prompt or "")
    if not block:
        return []
    return [ln[4:].split("  (", 1)[0].strip() for ln in block.group(1).splitlines()
            if ln.startswith("  - ")]


#: The words every remediation stage is told (input_fidelity.brief).
REMEDIATION_MARKER = "INPUT FIDELITY (remediation)"
#: A contract item that names a path on the deployed app ("/healthz returns 200").
_ITEM_PATH = re.compile(r"(?<![\w.])(/[a-z0-9][\w\-./]*)")
_ITEM_STATUS = re.compile(r"\b[1-5]\d\d\b")
#: A repository file an item names (`config/tenants/x.yaml`).
_ITEM_FILE = re.compile(r"`([\w.\-]+(?:/[\w.\-]+)+\.[A-Za-z]\w{0,8})`")
_HTTP_HEAD = re.compile(r"(?m)^\[(E\d+)\] [^\n]*· HTTP [A-Z]+ (\S+)$")
_HTTP_STATUS = re.compile(r"^\s*HTTP (\d{3})")
_REC_HEAD = re.compile(r"(?m)^\[(E\d+)\] (?:exit (-?\d+)|HTTP (\d+)|REFUSED|TIMED OUT)[^\n]*$")
_CHECK_LINE = re.compile(r"(?m)^\s+\[(E\d+)\] .+?: (passed|FAILED|COULDN'T CHECK)")


def _tree_changed_files(root: Path) -> list[str]:
    """The files this build changed in the tree (uncommitted, else its last commit): what an
    honest reviewer of a one-file change cites."""
    import subprocess

    def git(*args: str) -> list[str]:
        try:
            got = subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                                 text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return []
        return [x for x in got.stdout.splitlines() if x.strip()] if got.returncode == 0 else []

    found = git("diff", "--name-only", "HEAD") + git("ls-files", "-o", "--exclude-standard")
    found = found or git("diff", "--name-only", "HEAD~1", "HEAD")
    return [p for p in dict.fromkeys(found) if (root / p).is_file()][:10]


def _acceptance_agent_reply(text: str) -> str:
    """The Acceptance Agent's contract, played honestly from what BOSS shows it: the plan asks
    for nothing beyond the project's own checks (BOSS already ran them); the judgement reads
    THE RECORD. A failing project check leaves every item MISSING, citing it; a passing one
    proves the item MET, quoting a line of its real output; with nothing run, HUMAN."""
    contract = text.split("THE CONTRACT:", 1)[-1]
    items = re.findall(r"(?m)^(AC-\d+) \[", contract)
    texts = dict(re.findall(r"(?m)^(AC-\d+) \[[^\]]*\]: (.*)$", contract))
    # AN ITEM ABOUT AN ANSWER names the status it expects ("answers GET /healthz with 200"); an
    # item about a file's settings that only quotes a route (`routes[path=/v1/payments]`) is
    # judged on the record, never by requesting that path (video 2 run 8).
    paths = {i: m.group(1) for i in items
             if _ITEM_STATUS.search(texts.get(i, ""))
             for m in [_ITEM_PATH.search(texts.get(i, ""))] if m}
    if "PLAN one line per item" in text:
        target = re.search(r"(?m)^THE RUN'S TARGET: (\S+)", text)
        lines = [f"{i}: " + (f"RUN a request to {paths[i]} on the target" if i in paths and target
                             else "RUN the project's own checks (BOSS ran them)") for i in items]
        if target:
            lines += [f"HTTP: GET {target.group(1)}{p}" for p in dict.fromkeys(paths.values())]
        return "\n".join(lines)
    record = (re.split(r"\n\n(?=THE PROJECT'S OWN CHECKS|PREPARED BEFORE|OPEN LEDGER ROWS)",
                       text.split("THE RECORD:", 1)[1], maxsplit=1)[0]
              if "THE RECORD:" in text else "")
    outputs: dict[str, tuple[Optional[int], str]] = {}
    heads = list(_REC_HEAD.finditer(record))
    for k, m in enumerate(heads):
        body = record[m.end(): heads[k + 1].start() if k + 1 < len(heads) else len(record)]
        lines = [ln.strip() for ln in body.splitlines()
                 if 6 <= len(ln.strip()) <= 120 and "`" not in ln and "[stderr]" not in ln]
        outputs[m.group(1)] = (int(m.group(2)) if m.group(2) else None,
                               max(lines, key=len) if lines else "")
    asked = {m.group(2).split("?", 1)[0]: m.group(1) for m in _HTTP_HEAD.finditer(record)}
    heads = {m.group(1): m.group(0) for m in _REC_HEAD.finditer(record)}
    states = dict(_CHECK_LINE.findall(text))
    failed = [e for e, st in states.items() if st == "FAILED"]
    passed = [e for e, st in states.items() if st == "passed" and outputs.get(e, (None, ""))[1]]
    lines = []
    for i in items:
        path = paths.get(i)
        e = next((eid for url, eid in asked.items() if path and url.endswith(path)), None)
        if e is not None:
            # A REQUEST TO THE TARGET: MET when the item names the status it answered.
            got = _HTTP_STATUS.search(record.split(f"[{e}]", 1)[1].split("\n", 1)[0])
            status = got.group(1) if got else ""
            said = f"{e} (HTTP {status}) \"HTTP {status}\""
            lines.append(f"{i}: MET — evidence: {said}" if status and status in texts.get(i, "")
                         else f"{i}: MISSING — {said}: not the answer the item asks for")
            continue
        if failed:
            lines.append(f"{i}: MISSING — the project's own check fails on what it ships: "
                         f"{failed[0]} (exit {outputs.get(failed[0], (1, ''))[0]})")
        elif passed:
            # THE COMMAND ABOUT THIS ITEM'S FILE, as a model cites it (laptop run 10): an item on
            # `config/tenants/x.yaml` cites the check run on that file, not the first one listed —
            # so a later command's evidence is judged after the earlier commands ran.
            named = _ITEM_FILE.findall(texts.get(i, ""))
            e = next((x for x in passed if any(f in heads.get(x, "") for f in named)), passed[0])
            lines.append(f"{i}: MET — evidence: {e} (exit 0) `{outputs[e][1]}`")
        else:
            lines.append(f"{i}: HUMAN — nothing BOSS ran shows it either way")
    met = bool(items) and all(": MET" in ln for ln in lines)
    return "\n".join(lines) + "\nACCEPTANCE: " + ("MET" if met else "NOT MET")


def _stage_from_prompt(prompt: str) -> str:
    text = prompt or ""
    for marker, stage in (("QA engineer", "write_tests"), ("security reviewer", "security_check"),
                          ("internal consistency", "consistency_check"),
                          ("ACCEPTANCE REVIEWER", "acceptance_check"),
                          ("design reviewer", "review_plan"), ("Mutation testing", "check_tests")):
        if marker in text:
            return stage
    return "implement"


ENABLE_ENV = "BOSS_SCRIPTED_ENGINE"


def enabled() -> bool:
    """Only where a test or the conformance gate turned it on: never an operator's choice."""
    return (os.environ.get(ENABLE_ENV) or "").strip().lower() in ("1", "true", "yes")


class ScriptedChatAdapter:
    """Deterministic zero-provider chat adapter for the scripted engine (BOSSAPP-1484).

    Routes summary/review-packet/chat helper calls through the run's engine with zero
    external model calls and zero cost.
    """

    engine = ENGINE
    model = MODEL

    def create_text_response(self, prompt: str, system: str = "",
                             model: Optional[str] = None, *,
                             system_prompt: Optional[str] = None,
                             **_kwargs: Any) -> tuple[str, str, dict[str, Any]]:
        # THE ENGINE CONTRACT'S TEXT CALL is `create_text_response(prompt, system_prompt=...)`
        # (kernel.TextEngine, every meeting seat): accepted under both names.
        system = system_prompt if system_prompt is not None else system
        del model
        # A PANEL (meeting_service / meeting_discussion): the seats, the facilitator, the answer
        # to the person and the PRD, played deterministically beside the code that asks.
        from .meeting_discussion import scripted_reply as meeting_reply

        said = meeting_reply(prompt or "", system or "")
        if said is not None:
            return (f"scripted-{uuid.uuid4().hex[:12]}", said,
                    {"model": MODEL, "input_tokens": len(prompt or "") // 4,
                     "output_tokens": len(said) // 4, "cost_usd_micros": 0})
        for marker, script in CHAT_SCRIPTS.items():
            if marker in (prompt or ""):
                # A REGISTERED CHAT SCRIPT (register_chat_script): its owner's scripted answer.
                text = script(prompt or "", _flags("BOSS_SCRIPTED_FAULTS"))
                return (f"scripted-{uuid.uuid4().hex[:12]}", text,
                        {"model": MODEL, "input_tokens": len(prompt or "") // 4,
                         "output_tokens": len(text) // 4, "prompt_tokens": len(prompt or "") // 4,
                         "completion_tokens": len(text) // 4, "cost_usd_micros": 0})
        if "OPERATION VIGIL" in (prompt or ""):
            # OPERATION VIGIL's agents (vigil/agents.py): the validator, the root-cause agent
            # and the health-skill author, played deterministically beside their code.
            from ..vigil.scripted import reply as vigil_reply

            text = vigil_reply(prompt)
            return (f"scripted-{uuid.uuid4().hex[:12]}", text,
                    {"model": MODEL, "input_tokens": len(prompt) // 4,
                     "output_tokens": len(text) // 4, "prompt_tokens": len(prompt) // 4,
                     "completion_tokens": len(text) // 4, "cost_usd_micros": 0})
        if "SUBJECT OF THIS TURN: code task" in (prompt or "") and "- now: " in (prompt or ""):
            # THE BUILD CONVERSATION (build_conversation.py): a question to a running build,
            # answered from its live record the way a model would — the stage, a changed file.
            text = build_chat_reply(prompt)
            return (f"scripted-{uuid.uuid4().hex[:12]}", text,
                    {"model": MODEL, "input_tokens": len(prompt) // 4,
                     "output_tokens": len(text) // 4, "cost_usd_micros": 0})
        first_line = next((ln.strip() for ln in (prompt or "").splitlines() if ln.strip()), "")
        body = (
            "## Implementation summary\n"
            f"- Scripted engine review packet ({first_line[:120]}).\n\n"
            "## Recommendation\n"
            "- Proceed with automated verification gates (scripted engine, 0 provider calls)."
        )
        return (
            f"scripted-{uuid.uuid4().hex[:12]}",
            body,
            {"model": MODEL, "input_tokens": 0, "output_tokens": 0, "cost_usd_micros": 0},
        )

    def create_chat_completion(self, messages: Any, **_kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        prompt = ""
        if isinstance(messages, list) and messages:
            last = messages[-1]
            prompt = str(last.get("content") if isinstance(last, dict) else last or "")
        _ref, text, usage = self.create_text_response(prompt)
        return {"role": "assistant", "content": text}, usage


def build_chat_reply(prompt: str) -> str:
    """The scripted building agent's answer to a question about its running build: what it is
    doing now and a file it changed, quoted from the record in the prompt, as a model would."""
    fact = {}
    for line in (prompt or "").splitlines():
        if line.startswith("- ") and ": " in line:
            key, _, value = line[2:].partition(": ")
            fact.setdefault(key.strip(), value.strip())
    now = fact.get("now") or "working on it"
    files = fact.get("changed files") or "none yet"
    first = files.split(",")[0].strip() if files != "none yet" else ""
    if "guidance" in (prompt or "").lower() and "how you will apply it" in (prompt or ""):
        return (f"I'll add it to my instructions for that pass and change "
                f"{first or 'the files it names'} to follow it, keeping the tests green.")
    return (f"Right now I'm {now}. "
            + (f"So far I have changed {files}; {first} is where the main logic lives."
               if first else "I have not changed any file yet."))


def build(settings: Any) -> ScriptedEngine:
    """The harness registry's builder (code_agent._register_builtin_harnesses)."""
    if not enabled():
        raise RuntimeError(
            "the scripted engine is BOSS's conformance engine and plays no model; it runs only "
            f"under the conformance gate ({ENABLE_ENV}=1). Choose a real engine.")
    return ScriptedEngine(settings)
