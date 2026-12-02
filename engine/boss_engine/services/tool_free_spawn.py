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

#: Programs that have a provable no-tools mode, by basename.
_TOOL_FREE_PROGRAMS = frozenset({"claude"})
#: Flags that would give the claude process a tool, a server or a permission back.
_WIDENING = ("--mcp-config", "--allowedTools", "--allowed-tools", "--add-dir",
             "--dangerously-skip-permissions", "--permission-mode", "--plugin-dir",
             "--settings", "--agents")
#: Files a claude process would load from its working directory.
_PROJECT_FILES = ("CLAUDE.md", "CLAUDE.local.md", ".claude", ".mcp.json")


def _program_index(argv: Sequence[Any]) -> Optional[int]:
    for i, arg in enumerate(argv):
        if Path(str(arg)).name in _TOOL_FREE_PROGRAMS:
            return i
    return None


def tool_free(argv: Sequence[Any], cwd: Optional[str]) -> bool:
    """Does this spawn start a model with provably no tools? See the module note."""
    args = [str(a) for a in (argv or [])]
    at = _program_index(args)
    if at is None:
        return False
    own = args[at + 1:]
    if any(a == w or a.startswith(w + "=") for a in own for w in _WIDENING):
        return False
    if "--strict-mcp-config" not in own or "--disable-slash-commands" not in own:
        return False
    no_tools = any(own[i] == "--tools" and i + 1 < len(own) and own[i + 1] == ""
                   for i in range(len(own))) or "--tools=" in own
    if not no_tools:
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
