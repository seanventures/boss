"""THE ENGINE CONTRACT: what BOSS needs from any coding engine, and what BOSS does when an engine
cannot give it.

BOSS is a harness independent of any model. Its BEHAVIOUR (stages, gates, fix rounds, the pull
request, events, the build profile, failure messages) must be identical on every engine; only
quality and speed may vary with the model. Until this module existed the pipeline had been tuned
and verified on Claude Code alone, and several of its branches quietly depended on what only that
CLI provides:

  * a warm fix round, the implement continuation and the test-budget trim ran only when the
    engine returned a `session_id` (Claude's `--resume`); on every other engine they were skipped;
  * the build profile, the transcript levels and the gates counted tools by Claude's names
    ("Write", "Edit", "Bash", "Read"), so a native or CLI engine's `write_file`/`apply_patch`/
    `shell` were invisible to them;
  * a turn cap was recognised only in Claude's words ("ran out of turns before finishing");
  * a stage's wall-time deadline bounded only the Claude session.

The contract is the minimal interface, the adapter boundary normalises everything an engine
reports into BOSS's common schema, and `ContractedAgent` supplies BOSS-side fallbacks for what an
engine lacks. `make_code_agent` wraps every engine in it, so no caller ever sees a raw adapter.

    run_role(prompt, cwd, *, read_only, model, resume_session_id, max_turns, parallel_agents)
        -> RoleResult (see RESULT_KEYS)

Capabilities an engine may lack, and BOSS's fallback for each:

    resume        -> a NEW session seeded with what the earlier one was asked and reported
                     (`seeded_prompt`); the caller still gets a session id to continue from.
    read_only     -> the reviewer runs on a throwaway COPY of the tree; nothing it writes reaches
                     the build (`_isolated_copy`).
    effort        -> none (the stage still runs; only depth may differ). Mapped per engine where
                     an engine has an equivalent.
    sub_agents    -> none: one session, which is the default anyway; BOSS's own split
                     (parallel_build) is engine-independent.
    turn_limit    -> the wall-time deadline still bounds the session.
    reports_cost  -> `cost_unreported: True`, never an invented number.
    streams_turns -> one prompt row and one completion row per session, so every stage still has
                     a transcript in the common schema.
"""
from __future__ import annotations

import logging
import os
import shutil
import tempfile
import threading
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Protocol, runtime_checkable

from . import readonly_guard

log = logging.getLogger(__name__)

# ── Tool names: one vocabulary for every engine ───────────────────────────────────────────────

#: BOSS's canonical tool names. They are the names the profile, the transcript levels, the
#: gates and the trims were written against, so normalising every engine ONTO them changes
#: nothing for the engine they came from and makes every other engine visible.
READ, WRITE, EDIT, BASH, GREP, GLOB, LS = "Read", "Write", "Edit", "Bash", "Grep", "Glob", "LS"
AGENT, WEB_FETCH, WEB_SEARCH, TODO = "Agent", "WebFetch", "WebSearch", "TodoWrite"
CANONICAL_TOOLS = frozenset({READ, WRITE, EDIT, BASH, GREP, GLOB, LS, AGENT, WEB_FETCH,
                             WEB_SEARCH, TODO, "MultiEdit", "NotebookEdit", "NotebookRead",
                             "TaskOutput"})
WRITE_TOOLS = frozenset({WRITE, EDIT, "MultiEdit", "NotebookEdit"})

#: Every other engine's spelling, lower-cased. NativeCodeAgent (code_agent_tools), Codex
#: (shell/apply_patch/local_shell/exec_command), Aider/Cursor/Grok and generic MCP-style names.
_TOOL_ALIASES: dict[str, str] = {
    # read
    "read": READ, "read_file": READ, "view": READ, "view_file": READ, "open_file": READ,
    "cat": READ, "readfile": READ,
    # write
    "write": WRITE, "write_file": WRITE, "create_file": WRITE, "create": WRITE,
    "writefile": WRITE, "new_file": WRITE,
    # edit
    "edit": EDIT, "edit_file": EDIT, "str_replace": EDIT, "str_replace_editor": EDIT,
    "str_replace_based_edit_tool": EDIT, "apply_patch": EDIT, "patch": EDIT,
    "replace": EDIT, "replace_in_file": EDIT, "search_replace": EDIT, "multiedit": "MultiEdit",
    # shell
    "bash": BASH, "shell": BASH, "sh": BASH, "local_shell": BASH, "exec_command": BASH,
    "run_command": BASH, "run_shell_command": BASH, "terminal": BASH, "execute": BASH,
    "run_terminal_cmd": BASH,
    # search
    "grep": GREP, "search": GREP, "rg": GREP, "ripgrep": GREP, "grep_search": GREP,
    "search_files": GREP, "codebase_search": GREP,
    "glob": GLOB, "find_files": GLOB, "file_search": GLOB,
    "ls": LS, "list_dir": LS, "list_directory": LS, "list_files": LS,
    # sub-agents (Claude Code's `Task` is the older name of `Agent`)
    "task": AGENT, "agent": AGENT, "subagent": AGENT, "spawn_agent": AGENT,
    # web
    "webfetch": WEB_FETCH, "web_fetch": WEB_FETCH, "fetch": WEB_FETCH,
    "websearch": WEB_SEARCH, "web_search": WEB_SEARCH,
    "todowrite": TODO, "todo_write": TODO, "update_plan": TODO,
}

#: Argument keys the profile reads (`file_path`, `command`), from every engine's spelling.
_PATH_KEYS = ("file_path", "path", "filename", "file", "target_file")
_COMMAND_KEYS = ("command", "cmd", "script")


def canonical_tool_name(name: Any) -> str:
    """BOSS's name for a tool, whatever the engine called it ('' stays '').

    A name BOSS does not know is kept as the engine spelled it (an MCP tool, say): it is still
    counted as a tool call, it simply is not one the profile classifies.
    """
    raw = str(name or "").strip()
    if not raw or raw in CANONICAL_TOOLS:
        return raw
    return _TOOL_ALIASES.get(raw.lower(), raw)


def canonical_tool_input(tool_name: str, args: Any) -> Any:
    """The tool's arguments with the keys the profile reads under BOSS's names.

    Only adds keys; never drops what the engine sent. A non-dict (a clipped string) is
    returned unchanged.
    """
    if not isinstance(args, Mapping):
        return args
    out = dict(args)
    name = canonical_tool_name(tool_name)
    if name in (READ, WRITE, EDIT, "MultiEdit", "NotebookEdit") and "file_path" not in out:
        for key in _PATH_KEYS[1:]:
            if isinstance(out.get(key), str):
                out["file_path"] = out[key]
                break
    if name == BASH and "command" not in out:
        for key in _COMMAND_KEYS[1:]:
            value = out.get(key)
            if isinstance(value, list):
                value = " ".join(str(v) for v in value)
            if isinstance(value, str):
                out["command"] = value
                break
    return out


def normalise_turn(turn: Mapping[str, Any]) -> dict[str, Any]:
    """One transcript turn in the common schema (agent_turns.record_turns writes only these)."""
    out = dict(turn)
    if out.get("tool_name"):
        out["tool_name"] = canonical_tool_name(out["tool_name"])
        if out.get("direction") == "tool_call":
            out["content"] = canonical_tool_input(out["tool_name"], out.get("content"))
    return out


# ── Results ───────────────────────────────────────────────────────────────────────────────────

#: Every engine's run_role returns at least these keys (ContractedAgent fills what is missing).
RESULT_KEYS = ("summary", "usage", "cost_usd_micros", "cost_unreported", "turns", "tool_calls",
               "model", "session_id", "stop_reason", "engine")

#: Why a session stopped. "turn_cap", "budget_cap" and "deadline" are partial attempts, never
#: verdicts. "budget_cap" is a session that reached its spend ceiling (`max_budget_usd`):
#: its spend is recorded and what it said is kept, like a turn cap's.
#: "awaiting_approval" is a build-agent tool call that is waiting, not a finished session
#: and not a failure (tool_gateway): normalise must not rewrite it to "done".
STOP_REASONS = ("done", "turn_cap", "budget_cap", "deadline", "error", "awaiting_approval")

#: The stop reasons that are a PARTIAL attempt (resumable, never a verdict).
PARTIAL_STOPS = ("turn_cap", "budget_cap", "deadline")

#: The phrase every partial attempt carries, whatever stopped it. `check_is_inconclusive` reads it.
PARTIAL_PHRASE = "partial attempt; resume to continue"

#: THE ONE PHRASE a partial attempt carries, whatever engine made it. The pipeline's
#: `check_is_inconclusive` and the implement continuation read it; before this, only Claude's
#: own words were recognised and a native engine's turn cap read as a finished judgement.
PARTIAL_MARKER = "(ran out of turns before finishing — partial attempt; resume to continue)"
#: The same for a session stopped at its spend ceiling.
BUDGET_PARTIAL_MARKER = ("(stopped at the session spend ceiling before finishing — partial "
                         "attempt; resume to continue)")

#: A Claude CLI / Agent SDK result `subtype` that is a partial attempt, and the words it gets
#: when it carries none. `error_max_budget_usd` used to raise, so the session's spend never
#: reached `llm_calls` and an acceptance pass's answers were dropped (crun_9a9a535c).
PARTIAL_SUBTYPES = {"error_max_turns": PARTIAL_MARKER,
                    "error_max_budget_usd": BUDGET_PARTIAL_MARKER}


def partial_stop_reason(subtype: Any) -> str:
    """The common stop reason of a Claude result `subtype`."""
    return {"error_max_turns": "turn_cap",
            "error_max_budget_usd": "budget_cap"}.get(str(subtype or ""), "done")


def stop_words(result: Mapping[str, Any]) -> str:
    """Why a session stopped short, in a few plain words ("" for a finished session)."""
    stop = str((result or {}).get("stop_reason") or "")
    if stop == "budget_cap":
        ceiling = (result or {}).get("budget_ceiling_usd")
        try:
            return (f"stopped at the ${float(ceiling):.2f} session ceiling" if ceiling is not None
                    else "stopped at its session spend ceiling")
        except (TypeError, ValueError):
            return "stopped at its session spend ceiling"
    if stop == "turn_cap":
        return "ran out of turns"
    if stop == "deadline":
        return "reached its time limit"
    return ""

#: The usage fields the ledger, the profile and the gates read.
USAGE_KEYS = ("model", "prompt_tokens", "completion_tokens", "cache_read_tokens",
              "cache_write_tokens", "total_tokens", "cost_usd_micros")


def normalise_usage(usage: Any, *, model: str = "", cost_usd_micros: int = 0) -> dict[str, Any]:
    """Usage in BOSS's schema, from Claude's, OpenAI's or nothing."""
    u = dict(usage) if isinstance(usage, Mapping) else {}
    out: dict[str, Any] = {k: v for k, v in u.items()}
    out["model"] = str(u.get("model") or model or "")
    out["prompt_tokens"] = int(u.get("prompt_tokens") or u.get("input_tokens") or 0)
    out["completion_tokens"] = int(u.get("completion_tokens") or u.get("output_tokens") or 0)
    out["cache_read_tokens"] = int(u.get("cache_read_tokens")
                                   or u.get("cache_read_input_tokens") or 0)
    out["cache_write_tokens"] = int(u.get("cache_write_tokens")
                                    or u.get("cache_creation_input_tokens") or 0)
    out["total_tokens"] = int(u.get("total_tokens") or (
        out["prompt_tokens"] + out["completion_tokens"] + out["cache_read_tokens"]
        + out["cache_write_tokens"]))
    out["cost_usd_micros"] = int(u.get("cost_usd_micros") or cost_usd_micros or 0)
    return out


def normalise_result(result: Any, *, engine: str, model: Optional[str] = None,
                     caps: Optional["EngineCapabilities"] = None) -> dict[str, Any]:
    """A run_role result in the common schema. Keeps every key the engine returned."""
    r = dict(result) if isinstance(result, Mapping) else {"summary": str(result or "")}
    caps = caps or EngineCapabilities()
    cost = int(r.get("cost_usd_micros") or 0)
    r["model"] = str(r.get("model") or model or "")
    if r["model"].strip().lower() == engine.strip().lower():
        r["model"] = ""   # an engine's name is not a model (see ContractedAgent.run_role)
    r["usage"] = normalise_usage(r.get("usage"), model=r["model"], cost_usd_micros=cost)
    r["cost_usd_micros"] = cost
    r["cost_unreported"] = bool(r.get("cost_unreported", not caps.reports_cost))
    r["turns"] = max(int(r.get("turns") or 0), 1)
    r["tool_calls"] = int(r.get("tool_calls") or 0)
    r.setdefault("session_id", None)
    r["engine"] = str(r.get("engine") or engine)
    summary = str(r.get("summary") or "").strip()
    stop = str(r.get("stop_reason") or "").strip()
    if stop not in STOP_REASONS:
        stop = ("budget_cap" if "session spend ceiling before finishing" in summary.lower()
                else "turn_cap" if "ran out of turns before finishing" in summary.lower()
                else "done")
    if stop in PARTIAL_STOPS and PARTIAL_PHRASE not in summary.lower():
        summary = (summary + "\n" if summary else "") + (
            BUDGET_PARTIAL_MARKER if stop == "budget_cap" else PARTIAL_MARKER)
    r["stop_reason"] = stop
    r["summary"] = summary or f"({engine} produced no summary)"
    return r


# ── Capabilities ──────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class EngineCapabilities:
    """What an engine can do natively. A False is never a failure: BOSS has a fallback for it."""

    #: Continues an earlier session by id (Claude's --resume).
    resume: bool = False
    #: Continues it as a NEW session, leaving the earlier one as it was (Claude's
    #: --fork-session). Without it a fork is a fresh (or seeded) session.
    fork_session: bool = False
    #: Enforces a read-only mode for review seats.
    read_only: bool = False
    #: Honours a per-stage effort level / thinking cap.
    effort: bool = False
    #: Runs sub-agents inside one session.
    sub_agents: bool = False
    #: Obeys a max-turns budget.
    turn_limit: bool = False
    #: Reports what a session cost.
    reports_cost: bool = False
    #: Emits one transcript row per turn/tool call.
    streams_turns: bool = False
    #: Stops itself when a session's spend reaches a ceiling it is given (`max_budget_usd`).
    #: Without it the ceiling is enforced at the caller's next stage boundary.
    budget_limit: bool = False
    #: Its read-only mode still hands the model an UNCONFINED shell in the working tree
    #: (Claude's review seat keeps Bash with auto-approval -- an allowed-tools list is not an
    #: OS sandbox). True sends review seats to the throwaway copy, same as an engine with no
    #: read-only mode at all: a reviewer must never be able to touch the tree it is judging.
    read_only_shell: bool = False
    #: Answers a one-shot, tool-less completion on its own lean prompt (`run_plain`). A
    #: single-turn verdict whose whole context is in the prompt rides it (`run_verdict`) for
    #: ~450 tokens of per-call overhead instead of the ~34k an agentic CLI session carries.
    #: False is never a failure: the verdict runs the old route, a read-only agentic session
    #: in an empty temporary directory.
    plain_completion: bool = False

    def as_dict(self) -> dict[str, bool]:
        return {k: bool(getattr(self, k)) for k in self.__dataclass_fields__}


def capabilities_of(agent: Any) -> EngineCapabilities:
    caps = getattr(agent, "capabilities", None)
    if isinstance(caps, EngineCapabilities):
        return caps
    inner = getattr(agent, "_inner", None)
    if inner is not None and inner is not agent:
        return capabilities_of(inner)
    return EngineCapabilities()


@runtime_checkable
class EngineAdapter(Protocol):
    """The minimal interface every engine adapter satisfies (CLI harnesses, NativeCodeAgent,
    the scripted conformance engine)."""

    engine: str
    capabilities: EngineCapabilities

    def run_role(self, prompt: str, cwd: Path, *, read_only: bool = False,
                 model: Optional[str] = None, resume_session_id: Optional[str] = None,
                 max_turns: Optional[int] = None, parallel_agents: int = 0) -> dict: ...

    def run(self, spec: Any, repo: Any, sandbox: Any) -> Any: ...


# ── Session fallback ──────────────────────────────────────────────────────────────────────────

#: Session ids BOSS issues for an engine that has no sessions of its own.
SESSION_PREFIX = "boss-sess-"
_SEED_PROMPT_CHARS = 24_000
_SEED_SUMMARY_CHARS = 4_000
_LEDGER_CAP = 512


class SessionLedger:
    """What each session was first asked and what it reported, keyed by session id.

    Process-local and bounded: a fallback, not a store. A session it does not know (another
    process, an evicted entry) is continued cold with the new prompt alone, which is what an
    engine with no sessions would have done anyway.
    """

    def __init__(self, cap: int = _LEDGER_CAP):
        self._cap = cap
        self._lock = threading.Lock()
        self._rows: "OrderedDict[str, dict[str, Any]]" = OrderedDict()

    def get(self, sid: Optional[str]) -> Optional[dict[str, Any]]:
        if not sid:
            return None
        with self._lock:
            row = self._rows.get(sid)
            return {"first_prompt": row["first_prompt"], "reports": list(row["reports"])} if row else None

    def owner(self, sid: Optional[str]) -> Optional[dict[str, Any]]:
        """{engine, writer} of a session this process ran (writer: it, or any session it
        continued, could write), or None for a session it does not know."""
        if not sid:
            return None
        with self._lock:
            row = self._rows.get(sid)
            return {"engine": row.get("engine"), "writer": bool(row.get("writer"))} if row else None

    def record(self, sid: str, *, prompt: str, summary: str, parent: Optional[str] = None,
               engine: Optional[str] = None, writer: bool = False) -> None:
        with self._lock:
            base = self._rows.get(parent) if parent else None
            row = self._rows.get(sid) or {
                "first_prompt": (base or {}).get("first_prompt") or prompt,
                "reports": list((base or {}).get("reports") or []),
            }
            row["engine"] = engine or row.get("engine") or (base or {}).get("engine")
            # A session that ever wrote stays a writer's, whoever continues it.
            row["writer"] = bool(writer or row.get("writer") or (base or {}).get("writer"))
            row["reports"].append(str(summary or "")[:_SEED_SUMMARY_CHARS])
            row["reports"] = row["reports"][-6:]
            self._rows[sid] = row
            self._rows.move_to_end(sid)
            while len(self._rows) > self._cap:
                self._rows.popitem(last=False)


LEDGER = SessionLedger()


def seeded_prompt(prompt: str, prior: Optional[Mapping[str, Any]]) -> str:
    """A new session that carries an earlier one: what it was asked, what it reported, then now."""
    if not prior:
        return prompt
    first = str(prior.get("first_prompt") or "")
    if len(first) > _SEED_PROMPT_CHARS:
        first = first[:_SEED_PROMPT_CHARS] + "\n…(clipped)"
    reports = "\n---\n".join(str(r) for r in prior.get("reports") or [] if str(r).strip())
    return (
        "CONTINUING AN EARLIER SESSION. This engine cannot resume a session, so BOSS gives you "
        "what that session held. The files in your working directory already contain its work.\n"
        "=== WHAT THE EARLIER SESSION WAS ASKED ===\n" + first + "\n"
        "=== WHAT IT REPORTED (most recent last) ===\n" + (reports or "(nothing)") + "\n"
        "=== YOUR TASK NOW ===\n" + prompt
    )


# ── Read-only fallback ────────────────────────────────────────────────────────────────────────

_COPY_IGNORE = shutil.ignore_patterns("node_modules", ".git", ".venv", "venv", "__pycache__",
                                      "dist", ".next", "build")


def _isolated_copy(cwd: Path) -> Path:
    """A throwaway copy of the tree for a reviewer that cannot be made read-only. Heavy
    directories are linked, not copied (a reviewer reads them; anything written through the link
    is a reviewer misbehaving, which the copy cannot fully prevent, and is why an engine with a
    real read-only mode is preferred for review)."""
    # Never beside the workspace: the reviewer's cwd can be an app folder inside the repository,
    # and a copy there would be an untracked tree a parallel writer could commit.
    #
    # INSIDE THE RUN'S SANDBOX DIRECTORY when the run has one (sandbox_identity): the session
    # runs as the run's uid, which can only stand in its own run directory — a copy in the
    # system temp directory was silently swapped for the run's empty HOME, so every reviewer,
    # acceptance check and planner of northgate-gateway started with no tree. The planner then
    # found an old Node checkout under /tmp and planned against it (crun_bbf93235, BOSSAPP-1324)
    # and the acceptance re-check called all 30 must-haves missing (crun_95aca9c7, BOSSAPP-1323).
    dest = _copy_home()
    tree = dest / Path(cwd).name
    shutil.copytree(cwd, tree, symlinks=True, ignore=_COPY_IGNORE, dirs_exist_ok=False)
    return _link_heavy(tree, Path(cwd))


def _link_heavy(tree: Path, cwd: Path) -> Path:
    """The heavy directories the copy skipped, without a way back into the live tree
    (BOSSAPP-1325). `.git` is COPIED: a symlink let a read-only seat write the live repository's
    config and hooks, which BOSS's own git then ran. `node_modules` stays a link only when the
    seat cannot write through it (no write bit for anyone but its owner, BOSS); a node_modules a
    run's uid wrote is left out: the reviewer judges the code, not the installed packages."""
    git = cwd / ".git"
    if git.exists() and not (tree / ".git").exists():
        try:
            if git.is_dir():
                shutil.copytree(git, tree / ".git", symlinks=True)
            else:
                shutil.copy2(git, tree / ".git")          # a worktree's `.git` file
        except OSError:
            pass
    modules = cwd / "node_modules"
    if modules.is_dir() and not (tree / "node_modules").exists():
        try:
            if os.stat(modules).st_mode & 0o022 == 0 and os.stat(modules).st_uid == os.getuid():
                os.symlink(modules, tree / "node_modules")
        except OSError:
            pass
    return tree


def _copy_home() -> Path:
    """A fresh directory for a reviewer's copy: in the bound run's sandbox directory (readable
    by the run's uid), else the system temp directory (no sandbox: nothing to escape)."""
    from . import sandbox_identity

    ident = sandbox_identity.current()
    if ident is not None:
        return ident.workspace("boss-review-copy-")
    return Path(tempfile.mkdtemp(prefix="boss-review-copy-"))


def session_tree_problem(cwd: Path) -> Optional[str]:
    """Why an agent session must not start in `cwd`, or None. A sandboxed session can only
    stand inside its run's directory; a tree outside it is replaced by the run's empty HOME
    (sandbox_identity.cwd), and the agent then judges, plans or builds against whatever it finds
    elsewhere on the machine. Refused instead, in words."""
    from . import sandbox_identity

    ident = sandbox_identity.current()
    if ident is None:
        return None
    try:
        Path(cwd).resolve().relative_to(ident.run_dir.resolve())
        return None
    except (ValueError, OSError):
        return (f"the session's tree ({cwd}) is outside the run's sandbox directory, so it "
                "would start in an empty home instead of the tree it was sent to read")


# ── The wrapper every engine runs in ──────────────────────────────────────────────────────────

#: Said to a read-only seat of a local repository (no pull request on GitHub exists for it).
LOCAL_TREE_NOTE = (
    "\n\nThis repository is LOCAL to BOSS: there is no GitHub repository or pull request to "
    "read, and any http://boss-local/ link is only a label. Do not use a GitHub connector or "
    "fetch anything over the network for it. The change is in the working tree you are in and in "
    "the text above: read it with your file and shell tools.\n")


class EngineSessionFailed(RuntimeError):
    """An engine's session failed (it exited non-zero, or said it errored)."""


class ContractedAgent:
    """Holds an engine to the contract. Transparent otherwise: attributes read AND written on it
    reach the engine (the pipeline sets `redact` and `command_runner` on the agent it holds)."""

    _OWN = frozenset({"_inner", "engine", "capabilities"})

    def __init__(self, inner: Any):
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "engine", str(getattr(inner, "engine", "") or "unknown"))
        object.__setattr__(self, "capabilities", capabilities_of(inner))

    def __getattr__(self, name: str) -> Any:
        # Called only on a miss. `_inner` itself missing (copy.copy, pickle build the object
        # without __init__) must not recurse through this method for ever.
        if name == "_inner":
            raise AttributeError(name)
        return getattr(self._inner, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in self._OWN:
            object.__setattr__(self, name, value)
        else:
            setattr(self._inner, name, value)

    def run_role(self, prompt: str, cwd: Path, *, read_only: bool = False,
                 model: Optional[str] = None, resume_session_id: Optional[str] = None,
                 max_turns: Optional[int] = None, parallel_agents: int = 0,
                 resume_fallback: str = "seed", fork_session: bool = False,
                 **extra: Any) -> dict:
        """`resume_session_id` continues an earlier session: natively where the engine can
        (Claude's --resume, `codex exec resume`), else — `resume_fallback` — a new session seeded
        with what the earlier one held ("seed", the warm repair paths) or simply a fresh one
        ("fresh": a NEXT STAGE continuing its predecessor, BOSSAPP-1513, whose own prompt is
        complete, so an engine without sessions starts it exactly as it always did).

        `fork_session`: continue it as a NEW session and leave the earlier one exactly as it was
        (a pass whose work may be reverted must not become part of the session the build goes
        on with). Natively only where the engine forks (Claude's --fork-session); elsewhere the
        fallback above runs, since resuming in place would write into the earlier session.

        `session_continued` on the result is the ENGINE's word that it continued natively (its
        `resumed`), never BOSS's request: Codex does not resume a read-only seat, for one.

        INDEPENDENT REVIEW (a product rule): a read-only session never continues a session that
        could write — the builder's — nor one this process cannot vouch for. It starts fresh."""
        caps = self.capabilities
        if model and str(model).strip().lower() == self.engine.lower():
            # An engine's NAME is not a model (a CLI harness used to report its name as the
            # model, and a follow-up turn passed it back as `--model codex`).
            model = None
        if resume_session_id:
            known = LEDGER.owner(resume_session_id)
            if read_only and (known is None or known["writer"]):
                log.warning("%s: a read-only session does not continue %s session %s; it "
                            "starts fresh", self.engine,
                            "a writer's" if known else "an unknown", resume_session_id)
                resume_session_id = None
        native_resume = None
        parent = resume_session_id
        resumed_from = resume_session_id
        run_prompt = prompt
        if resume_session_id:
            known = LEDGER.owner(resume_session_id)
            same_engine = known is None or not known.get("engine") or known["engine"] == self.engine
            if (caps.resume and same_engine and (caps.fork_session or not fork_session)
                    and not str(resume_session_id).startswith(SESSION_PREFIX)):
                native_resume = resume_session_id
            elif resume_fallback == "fresh":
                # NO SESSION TO CONTINUE ON THIS ENGINE: the stage starts fresh on its own prompt.
                parent = resumed_from = None
            else:
                # NO NATIVE SESSION: a new one, seeded with what the earlier one held.
                run_prompt = seeded_prompt(prompt, LEDGER.get(resume_session_id))
        if not read_only and not getattr(self._inner, "adds_working_rules", False):
            # THE SAME WORKING RULES AND SANDBOX FACTS ON EVERY ENGINE. Claude's driver appends
            # them itself; without this, every other engine built without being told the
            # sandbox has no C compiler or that BOSS's install is a clean `npm install`.
            run_prompt = run_prompt + working_rules()
        kwargs: dict[str, Any] = dict(read_only=read_only, model=model,
                                      resume_session_id=native_resume, max_turns=max_turns,
                                      parallel_agents=(int(parallel_agents or 0)
                                                       if caps.sub_agents and not read_only else 0))
        if native_resume and fork_session:
            kwargs["fork_session"] = True
        kwargs.update(extra)
        work = Path(cwd)
        copy: Optional[Path] = None
        hold_id: Optional[str] = None
        holder = getattr(self, "session_budget_holder", None)
        releaser = getattr(self, "session_budget_releaser", None)
        sink = None
        start_profile = None
        try:
            if callable(holder):
                hold_id, held_ceiling = holder(requested_usd=kwargs.get("max_budget_usd"))
                if held_ceiling is not None:
                    if held_ceiling <= 0:
                        raise EngineSessionFailed(
                            "insufficient budget: no cap headroom remains for this session while "
                            "concurrent sessions hold the remaining budget"
                        )
                    if caps.budget_limit or kwargs.get("max_budget_usd") is not None:
                        kwargs["max_budget_usd"] = round(float(held_ceiling), 2)
            elif caps.budget_limit and kwargs.get("max_budget_usd") is None:
                # A DEFAULT SPEND CEILING FOR EVERY SESSION OF THIS AGENT. The CLI has honoured
                # --max-budget-usd all along, but the governed pipeline's forty-odd run_role call
                # sites never passed it, so a runaway session was only stopped at the next stage
                # boundary. The pipeline sets `budget_ceiling` ONCE on the agent it builds
                # (_agent_for_locked) and every session it runs is bounded; an explicit
                # max_budget_usd from a caller still wins.
                ceiling = _default_ceiling(self)
                if ceiling is not None:
                    kwargs["max_budget_usd"] = ceiling
            if read_only and (not caps.read_only or caps.read_only_shell) and (
                    readonly_guard.is_repo(work) or work.resolve() != Path.cwd().resolve()):
                # NO (TRUSTWORTHY) READ-ONLY MODE: the reviewer judges a copy; nothing it writes
                # reaches the build. The engine is told it is a review (its review prompt, timeout
                # and argv) and that BOSS holds the read-only invariant by isolation, so it must
                # not refuse the seat. `read_only_shell` engines land here too: their review seat
                # keeps an unconfined shell, and "read-only" that can `echo >` into the live tree
                # is not read-only.
                copy = _isolated_copy(work)
                work = copy
                kwargs["_contract_read_only_copy"] = True
            if read_only and getattr(self._inner, "local_repo", False):
                # A LOCAL REPOSITORY HAS NO GITHUB (BOSSAPP-1350): its change set's URL is
                # http://boss-local/..., and a reviewer that went to the connector for it got a 404
                # and judged nothing. The tree it was handed is the whole change.
                run_prompt = run_prompt + LOCAL_TREE_NOTE
            guard = None
            if copy is not None:
                # A seat with no inner sandbox: the live tree is fingerprinted before the turn and
                # compared after, and a difference is REPORTED, never acted on (readonly_guard).
                guard = readonly_guard.snapshot(Path(cwd))
            problem = session_tree_problem(work)
            if problem:
                raise EngineSessionFailed(f"{self.engine} not started: {problem}")
            # THE ONE TURN PATH (harness_failures.TurnSink): every streaming engine's turns are
            # checked for the harness answering in a tool's place — its sandbox that cannot start,
            # an organisation's policy holding a writer to read-only — whatever driver produced
            # them. A driver that swallowed the sink's error still stops here.
            from . import harness_failures

            sink = harness_failures.TurnSink(kwargs.get("on_turn"), engine=self.engine,
                                             writer=not read_only)
            kwargs["on_turn"] = sink
            # THE HEAVY-BUILD SLOT FOLLOWS THE WORK (heavy_slot): a read-only session of a thinking
            # stage (design, spec, plan) may give the build's slot back; every other session —
            # a writer, a review seat with its shell, check_tests — works the machine and holds it.
            from . import heavy_slot

            thinking = read_only and heavy_slot.stage_is_light(heavy_slot.stage_now())
            # THE START PATH IS MEASURED ON EVERY ENGINE (start_profile): asked -> process up ->
            # first event -> end, and the gap from the session before.
            from . import start_profile

            try:
                with (heavy_slot.light() if thinking else heavy_slot.heavy()):
                    sink.profile = start_profile.session_asked(
                        stage=heavy_slot.stage_now(), read_only=read_only,
                        resumed=bool(resumed_from))
                    raw = _call(self._inner.run_role, run_prompt, work, kwargs)
            except harness_failures.HarnessFailure:
                raise
            except Exception as exc:
                if sink.failure is not None:
                    raise sink.failure from exc
                raise
        finally:
            if start_profile is not None and sink is not None:
                start_profile.session_ended(getattr(sink, "profile", None))
            if hold_id is not None and callable(releaser):
                try:
                    releaser(hold_id)
                except Exception:  # noqa: BLE001 — short TTL expires on failure; never mask real outcome
                    log.warning("failed to release session budget hold %s", hold_id, exc_info=True)
            if copy is not None:
                shutil.rmtree(copy.parent, ignore_errors=True)
        if sink.failure is not None:
            raise sink.failure
        result = normalise_result(raw, engine=self.engine, model=model, caps=caps)
        if kwargs.get("max_budget_usd") is not None:
            # THE CEILING THIS SESSION RAN UNDER, on its result: a session stopped by it says
            # which limit bound it (stop_words), and an escalation can lift THAT limit.
            result.setdefault("budget_ceiling_usd", float(kwargs["max_budget_usd"]))
        if result["stop_reason"] == "error":
            # A FAILED SESSION IS A FAILURE ON EVERY ENGINE. Claude's driver raises on a non-zero
            # exit; a generic CLI used to hand its error text on as if it were the agent's
            # answer, so the next stage judged a crash as work.
            raise EngineSessionFailed(
                f"{self.engine} failed: {result['summary'][:300]}")
        if copy is not None:
            result["read_only_by"] = "copy"
            # REPORT-ONLY (readonly_guard): never a revert, never a failed seat.
            changed = readonly_guard.compare(guard)
            if changed:
                log.warning("%s: %s", self.engine, readonly_guard.words(changed))
                result["live_tree_changed"] = changed
                if changed["unexplained"] or changed["head_moved"] or changed.get("unverifiable"):
                    result["verdict_suspect"] = readonly_guard.words(changed)
        sid = result.get("session_id")
        if not sid or not caps.resume:
            # A session id for every session, whatever the engine: the pipeline's warm paths
            # (fix rounds, continuation, the test-budget trim) then run on every engine.
            sid = f"{SESSION_PREFIX}{uuid.uuid4().hex[:16]}"
            result["session_id"] = sid
            result["session_fallback"] = True
        LEDGER.record(sid, prompt=prompt, summary=result["summary"], parent=parent,
                      engine=self.engine, writer=not read_only)
        continued = bool(native_resume and result.get("resumed"))
        if continued:
            result["session_continued"] = True
        start_profile.session_resumed(getattr(sink, "profile", None),
                                      continued or (bool(resumed_from) and not native_resume))
        return result

    def run_plain(self, prompt: str, *, model: Optional[str] = None) -> Optional[dict]:
        """The engine's plain one-shot completion in the common result schema, or None when
        the engine has none (the caller keeps the old agentic route — `run_verdict` does
        exactly that). No session bookkeeping: a plain completion is never resumed."""
        fn = getattr(self._inner, "run_plain", None)
        if not callable(fn) or not self.capabilities.plain_completion:
            return None
        if model and str(model).strip().lower() == self.engine.lower():
            model = None   # an engine's NAME is not a model (see run_role)
        from . import heavy_slot

        with heavy_slot.light():       # a one-shot completion only thinks
            raw = fn(prompt, model=model)
        result = normalise_result(raw, engine=self.engine, model=model, caps=self.capabilities)
        if result["stop_reason"] == "error":
            raise EngineSessionFailed(f"{self.engine} failed: {result['summary'][:300]}")
        result["transport"] = "plain"
        return result

    def run_research(self, *args: Any, **kwargs: Any) -> Any:
        fn = getattr(self._inner, "run_research", None)
        if fn is None:
            raise NotImplementedError(f"the {self.engine!r} engine has no research mode")
        from . import heavy_slot

        with heavy_slot.light():       # web research reads; it builds nothing here
            return fn(*args, **kwargs)

    def run(self, spec: Any, repo: Any, sandbox: Any) -> Any:
        from . import heavy_slot

        with heavy_slot.heavy():       # the build agent writes and runs the app's tooling
            return self._inner.run(spec, repo, sandbox)


def _default_ceiling(agent: Any) -> Optional[float]:
    """The agent's standing per-session spend ceiling, in dollars, or None.

    `budget_ceiling` is a zero-argument callable set on the agent by whoever owns the budget
    (the governed pipeline binds it to the run's remaining reservation). Asked per session so
    the ceiling SHRINKS as the run spends. Never raises, and never returns a ceiling of zero or
    less -- the CLI reads 0 as "stop before the first call", which would fail the stage the
    cap was meant to protect; a run that is actually out of money is refused by the budget
    governor at the stage boundary, in its own words."""
    fn = getattr(agent, "budget_ceiling", None)
    if not callable(fn):
        return None
    try:
        ceiling = fn()
    except Exception:  # noqa: BLE001 -- a broken ceiling must not fail the session it bounds
        return None
    if ceiling is None:
        return None
    try:
        ceiling = float(ceiling)
    except (TypeError, ValueError):
        return None
    return round(max(ceiling, 0.01), 2)


def working_rules() -> str:
    """The writing-stage rules and the sandbox's facts BOSS gives every engine."""
    try:
        from .code_agent import _WRITING_RULE, sandbox_facts

        return _WRITING_RULE + sandbox_facts()
    except Exception:  # noqa: BLE001 — facts are guidance, never a reason to fail a stage
        return ""


def _call(fn: Any, prompt: str, cwd: Path, kwargs: dict[str, Any]) -> Any:
    """Call an adapter's run_role with only the keyword arguments it accepts (an adapter written
    before the contract may not take max_turns or parallel_agents)."""
    import inspect

    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return fn(prompt, cwd, **{k: v for k, v in kwargs.items() if not k.startswith("_")})
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        accepted = kwargs
    else:
        accepted = {k: v for k, v in kwargs.items() if k in params}
    return fn(prompt, cwd, **accepted)


def adapter_of(agent: Any) -> Any:
    """The engine adapter itself, under any wrappers (pacing, the contract)."""
    seen = 0
    while seen < 8 and getattr(agent, "_inner", None) is not None:
        agent = agent._inner
        seen += 1
    return agent


def contracted(agent: Any) -> Any:
    """`agent` held to the contract (idempotent)."""
    if isinstance(agent, ContractedAgent):
        return agent
    inner = getattr(agent, "_inner", None)
    if isinstance(inner, ContractedAgent):
        return agent
    return ContractedAgent(agent)


# ── Single-turn verdicts ──────────────────────────────────────────────────────────────────────

def _is_no_direct_answer(error: Exception) -> bool:
    """Whether a plain completion failed only because the model reached for a tool it does
    not have (claude_cli_adapter._judge_generation) — the one failure the agentic route, which
    has turns to recover in, would not have had."""
    try:
        from .model_failures import NO_DIRECT_ANSWER

        return NO_DIRECT_ANSWER in str(error)
    except Exception:  # noqa: BLE001 — classification must never mask the real error
        return False


def run_verdict(agent: Any, prompt: str, *, max_turns: Optional[int] = None,
                model: Optional[str] = None, temp_prefix: str = "boss-verdict-") -> dict:
    """One single-turn structured ask — a judgement/verdict whose WHOLE context is in the
    prompt — on whatever engine `agent` is (KG role judgements, rulebook extraction, the
    regulatory trace judge, rule scans).

    These calls used to each run a full agentic session: a fresh CLI process carrying ~34k
    tokens of coding preamble and tool schemas into an EMPTY temporary directory, to return one
    JSON object. An engine that can answer plainly (capabilities.plain_completion) now answers
    on its own lean completion path (~450 tokens of overhead) in the SAME result schema, with
    its llm_calls row recorded by the engine as before (the stage comes from the ambient
    telemetry context either way). An engine with no plain path — and any test fake that only
    implements run_role — keeps the old route verbatim: a read-only agentic session in an empty
    temporary directory. A plain answer that failed only because the model reached for a tool
    falls back to that same old route, so the degradation only ever re-adds the old cost.

    NOT for multi-turn or tool-using work: a session that must read files or run commands keeps
    run_role and a real working directory.
    """
    plain = getattr(agent, "run_plain", None)
    if callable(plain) and capabilities_of(agent).plain_completion:
        try:
            result = plain(prompt, model=model)
        except Exception as error:  # noqa: BLE001 — only a tool-reach falls back; the rest raise
            if not _is_no_direct_answer(error):
                raise
            log.info("plain verdict on %s reached for a tool; retrying on the agentic route",
                     getattr(agent, "engine", "?"))
            result = None
        if result is not None:
            out = dict(result)
            out["transport"] = "plain"
            return out
    with tempfile.TemporaryDirectory(prefix=temp_prefix) as cwd:
        out = dict(agent.run_role(prompt, Path(cwd), read_only=True,
                                  max_turns=max_turns) or {})
    out["transport"] = "agentic"
    return out


# ── Reasoning effort for chat turns (ent review should-fix 3: BOSS is model-agnostic) ─────────

#: The reasoning efforts a caller may ask a chat turn for. Each engine MAPS one onto its own
#: setting (`set_reasoning_effort`) or says it has none; it is never dropped silently.
REASONING_EFFORTS = ("low", "medium", "high")


def apply_reasoning_effort(adapter: Any, effort: Any, *, engine: str = "") -> dict:
    """Ask ``adapter`` for ``effort``: the adapter's own ``set_reasoning_effort(effort)`` maps
    it (Codex: ``model_reasoning_effort``; Claude Code: its thinking budget) and returns what it
    did, in words; an adapter without one ignores it WITH A NOTE (logged, and returned). The
    answer is {"asked", "applied", "note"}."""
    asked = str(effort or "").strip().lower()
    if asked not in REASONING_EFFORTS:
        return {"asked": None, "applied": False, "note": ""}
    setter = getattr(adapter, "set_reasoning_effort", None)
    if callable(setter):
        note = setter(asked)
        if note is not None and not isinstance(note, str):
            note = None
        return {"asked": asked, "applied": True,
                "note": note or f"{engine or 'the engine'} runs this turn at {asked} effort"}
    note = (f"{engine or 'this engine'} has no reasoning-effort setting: the {asked} effort "
            "asked for is ignored and the turn runs at its default")
    logging.getLogger(__name__).info("reasoning effort: %s", note)
    setattr(adapter, "reasoning_effort_note", note)
    return {"asked": asked, "applied": False, "note": note}
