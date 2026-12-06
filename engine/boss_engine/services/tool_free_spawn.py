"""ONLY A MODEL CALL WITH PROVABLY NO TOOLS RUNS OUTSIDE THE SANDBOX (PR #437 review).

A chat CLI BOSS starts for itself while a build is in progress on the same thread (the PR's
review packet, a panel seat, a decision) is spawned by owned_process AS THE BUILD'S SANDBOX
UID. That uid holds no login (BOSSAPP-1480), so the claude CLI answered "Not logged in"
(laptop chain, 2026-12-01). Running it as BOSS fixes the login — and is safe ONLY when the
model in that process can do nothing but answer: its prompt carries PR and repository content
a third party wrote, and a model with a shell (Codex's `exec --sandbox read-only` still runs
reads) could be talked into `cat ~/boss/.env` as BOSS.

So the decision is made here, from the ACTUAL argv and working directory of the spawn, never
from the adapter's class:

* `claude` with `--tools ""` (no built-in tool), `--strict-mcp-config` and no `--mcp-config`
  (no MCP server), `--disable-slash-commands` (no skills), no permission-widening flag, started
  in an empty scratch directory (no CLAUDE.md, .claude/ or .mcp.json to load) — no tools: it
  may run as BOSS.
* anything else — Codex, any engine without a no-tools mode, a claude argv missing one of the
  switches — keeps the default: sandboxed under the build's uid. Its login there is the proxy's
  business (model_proxy), and an optional call it cannot make moves to a tool-free engine
  (model_routing.optional_call_adapter).
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional, Sequence

#: The program with a provable no-tools mode, by the basename of the executable it runs.
_TOOL_FREE_PROGRAM = "claude"
#: The only wrappers allowed in front of it (scheduling.low_priority): `nice -n <n>`, then
#: optionally `ionice -c <n>`. The program is the first argument after them — never any later
#: argument that happens to be named `claude`.
_WRAPPERS = {"nice": "-n", "ionice": "-c"}

#: AN ALLOWLIST, NOT A DENYLIST (PR #437 follow-up): every flag the chat adapter passes, and
#: nothing else. A flag not named here (`--chrome`, `--ide`, `--setting-sources`,
#: `--mcp-config`, a new one a later CLI adds) makes the spawn not tool-free.
#: flag -> None (no value) | "any" (one value) | a set of the values allowed.
_ALLOWED: dict = {
    "-p": "prompt", "--print": "prompt",
    "--output-format": {"json", "stream-json"},
    "--verbose": None, "--include-partial-messages": None,
    "--max-turns": "int",
    "--strict-mcp-config": None, "--disable-slash-commands": None,
    "--tools": {""},
    "--system-prompt": "any", "--resume": "any", "--model": "any",
}
#: Files a claude process would load from its working directory.
_PROJECT_FILES = ("CLAUDE.md", "CLAUDE.local.md", ".claude", ".mcp.json")


def _program_index(argv: Sequence[str]) -> Optional[int]:
    """Where the program sits: argv[0], or right after the allowed wrappers. None otherwise."""
    i = 0
    while i < len(argv) and Path(argv[i]).name in _WRAPPERS:
        flag = _WRAPPERS[Path(argv[i]).name]
        if i + 2 >= len(argv) or argv[i + 1] != flag or not argv[i + 2].isdigit():
            return None
        i += 3
    if i < len(argv) and Path(argv[i]).name == _TOOL_FREE_PROGRAM:
        return i
    return None


def _flags_allowed(own: Sequence[str]) -> bool:
    """Every argument is an allowed flag with an allowed value; `--tools ""`,
    `--strict-mcp-config` and `--disable-slash-commands` each exactly once."""
    seen: dict = {}
    i = 0
    while i < len(own):
        flag = own[i]
        if flag not in _ALLOWED:
            return False
        seen[flag] = seen.get(flag, 0) + 1
        rule = _ALLOWED[flag]
        if rule is None:
            i += 1
            continue
        if rule == "prompt":
            # `-p <prompt>`, or a bare `-p` (the prompt on stdin) when an allowed flag follows.
            nxt = own[i + 1] if i + 1 < len(own) else None
            if nxt is not None and nxt not in _ALLOWED and nxt.startswith("-"):
                return False            # the CLI reads it as a flag, not as the prompt
            i += 1 if (nxt is None or nxt in _ALLOWED) else 2
            continue
        if i + 1 >= len(own):
            return False
        value = own[i + 1]
        # A VALUE IS NEVER A FLAG. `-p` takes no value and `--resume`'s is optional, so the
        # CLI parses `-p --mcp-config=x.json` or `--resume --settings=hooks.json` as the flag
        # this check would have skipped as a value. Any value starting with `-` fails closed.
        if value.startswith("-"):
            return False
        if rule == "int" and not value.isdigit():
            return False
        if isinstance(rule, set) and value not in rule:
            return False
        i += 2
    if seen.get("-p", 0) + seen.get("--print", 0) != 1:
        return False
    return all(seen.get(f) == 1 for f in ("--tools", "--strict-mcp-config",
                                         "--disable-slash-commands"))


def tool_free(argv: Sequence[Any], cwd: Optional[str]) -> bool:
    """Does this spawn start a model with provably no tools? See the module note."""
    args = [str(a) for a in (argv or [])]
    at = _program_index(args)
    if at is None or not _flags_allowed(args[at + 1:]):
        return False
    if not cwd:
        return False
    try:
        present = set(os.listdir(cwd))
    except OSError:
        return False
    return not (present & set(_PROJECT_FILES))


def spawn_kwargs(argv: Sequence[Any], cwd: Optional[str]) -> dict:
    """owned_process keyword arguments for one chat-CLI spawn: `sandboxed=False` only for a
    tool-free spawn, nothing (the sandboxed default) otherwise. THE ONE PLACE a chat adapter
    may leave the sandbox."""
    return {"sandboxed": False} if tool_free(argv, cwd) else {}
