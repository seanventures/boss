"""EVERY STAGE PROMPT FITS THE MODEL'S CONTEXT, AND A FULL CONTEXT IS NEVER A FAILED RUN.

Seen on boss-dogfood (2026-12-27, crun_d5cae457 and its fix round crun_a5606fe4): a repair of a
change to BOSS's own repo had its test author add no file, so the app's existing suite stood as
the oracle — 4,833 test paths. The implement prompt named every one of them inline ("You MUST
NOT edit ... ({tf})"): a 332 KB first message. The session read one file and the engine
answered

    claude code agent exited 1: success — Prompt is too long

which ended both runs as `pipeline_exception`. Nothing between the prompt builders and the
engine counted what a stage carried: the brief, refined spec and plan, findings, evidence and
file lists were joined and sent whatever their size.

Two rules, one module:

* `fit(prompt)` — the budget. A stage prompt over `budget_chars()` is compacted
  DETERMINISTICALLY (same input, same output; no model call): long lists keep their head and
  tail, over-long lines keep their head and tail, then the largest paragraph is trimmed until the
  prompt fits. Every cut says what was cut and that the full material is in the repository, so
  the agent reads files by path instead of being handed them.
* `is_context_overflow(detail)` — the engine's own "the context is full" words, so the caller
  (code_agent.ClaudeCodeAgent.run_role) compacts and retries ONCE instead of failing the run.
"""
from __future__ import annotations

import os
import re
from typing import Optional

#: Characters per token for BUDGETING. Paths, code and JSON tokenize far worse than prose
#: (~3 chars/token, not 4), and an under-estimate is what overflows: budget pessimistically.
CHARS_PER_TOKEN = 3

#: The model's context (every Claude model BOSS routes a stage to has at least 200k tokens).
MODEL_CONTEXT_TOKENS = 200_000

#: A stage's first message may use at most this many tokens. The rest of the window is the
#: engine's own preamble and tool schemas (~34k for Claude Code) and the WORK: every file read and
#: command output the session accumulates before its own compaction runs.
DEFAULT_STAGE_PROMPT_TOKENS = 50_000

#: A compacted retry runs on half the budget: the first attempt proved the session needed room.
RETRY_FACTOR = 0.5

#: Lists longer than this keep LIST_HEAD items and LIST_TAIL items.
LIST_KEEP = 40
LIST_HEAD = 30
LIST_TAIL = 5

#: Lines longer than this keep their head and tail.
LINE_CAP = 4_000

_ENV = "BOSS_STAGE_PROMPT_BUDGET_TOKENS"

#: The engine's words for "the conversation no longer fits": Claude Code's "Prompt is too long",
#: the Messages API's "prompt is too long: N tokens > M maximum", and the generic forms other
#: engines use. Matched on the engine's reported detail, never on the agent's prose.
_OVERFLOW = re.compile(
    r"prompt is too long|context[ _-]?(?:window|length)[^.\n]{0,40}(?:exceed|full|too long)"
    r"|exceeds? (?:the )?(?:model'?s? )?(?:maximum )?context|context_length_exceeded"
    r"|input is too long|too many tokens", re.IGNORECASE)

_LIST_ITEM = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")


def budget_tokens() -> int:
    """The stage-prompt budget in tokens (BOSS_STAGE_PROMPT_BUDGET_TOKENS overrides it). Never
    more than half the model's context, never under 4k."""
    raw = os.environ.get(_ENV, "").strip()
    try:
        value = int(raw) if raw else DEFAULT_STAGE_PROMPT_TOKENS
    except ValueError:
        value = DEFAULT_STAGE_PROMPT_TOKENS
    return max(4_000, min(value, MODEL_CONTEXT_TOKENS // 2))


def budget_chars(*, retry: bool = False) -> int:
    chars = budget_tokens() * CHARS_PER_TOKEN
    return int(chars * RETRY_FACTOR) if retry else chars


def estimate_tokens(text: Optional[str]) -> int:
    return (len(text or "") + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN


def is_context_overflow(detail: Optional[str]) -> bool:
    """Whether an engine's failure detail says the context is full."""
    return bool(_OVERFLOW.search(str(detail or "")))


def _omitted(n: int, what: str) -> str:
    return (f"[... {n} {what} omitted by BOSS to fit the model's context; the full material is "
            "in the repository — read it by path when you need it ...]")


def _collapse_lists(lines: list[str]) -> tuple[list[str], int]:
    out: list[str] = []
    cut = 0
    i = 0
    while i < len(lines):
        if not _LIST_ITEM.match(lines[i]):
            out.append(lines[i])
            i += 1
            continue
        j = i
        while j < len(lines) and _LIST_ITEM.match(lines[j]):
            j += 1
        run = lines[i:j]
        if len(run) > LIST_KEEP:
            indent = re.match(r"^\s*", run[0]).group(0)
            dropped = len(run) - LIST_HEAD - LIST_TAIL
            out.extend(run[:LIST_HEAD])
            out.append(f"{indent}{_omitted(dropped, 'more items')}")
            out.extend(run[-LIST_TAIL:])
            cut += dropped
        else:
            out.extend(run)
        i = j
    return out, cut


def _trim_text(text: str, keep: int) -> str:
    """Head and tail of `text` in at most ~`keep` characters, with the cut named."""
    if len(text) <= keep:
        return text
    marker = _omitted(len(text) - keep, "characters")
    room = max(0, keep - len(marker))
    head = (room * 4) // 5
    tail = room - head
    return text[:head] + "\n" + marker + "\n" + (text[-tail:] if tail else "")


def compact(text: str, limit: int) -> tuple[str, dict]:
    """`text` compacted to at most `limit` characters (deterministic). Returns (text, report);
    the report is empty when nothing was cut."""
    before = len(text or "")
    if before <= limit:
        return text, {}
    steps: list[str] = []
    lines, cut = _collapse_lists(text.split("\n"))
    if cut:
        steps.append(f"lists: {cut} items")
    long_lines = 0
    for k, line in enumerate(lines):
        if len(line) > LINE_CAP:
            lines[k] = _trim_text(line, LINE_CAP)
            long_lines += 1
    if long_lines:
        steps.append(f"long lines: {long_lines}")
    out = "\n".join(lines)
    if len(out) > limit:
        # The largest paragraph gives way first, again and again, until the prompt fits. Small
        # paragraphs — the stage's own rules — survive; the bulk material is what is trimmed.
        blocks = out.split("\n\n")
        trimmed = 0
        for _ in range(4 * len(blocks) + 8):
            total = sum(len(b) for b in blocks) + 2 * (len(blocks) - 1)
            if total <= limit:
                break
            k = max(range(len(blocks)), key=lambda n: (len(blocks[n]), -n))
            over = total - limit
            new_len = max(400, len(blocks[k]) - over - 200)
            if new_len >= len(blocks[k]):
                break
            blocks[k] = _trim_text(blocks[k], new_len)
            trimmed += 1
        out = "\n\n".join(blocks)
        if trimmed:
            steps.append(f"paragraphs: {trimmed} trims")
    if len(out) > limit:
        out = _trim_text(out, limit)
        steps.append("whole prompt")
    return out, {"before_chars": before, "after_chars": len(out), "limit_chars": limit,
                 "steps": steps}


def fit(prompt: str, *, retry: bool = False) -> tuple[str, dict]:
    """The stage prompt within its budget (`retry` uses the tighter compacted-retry budget)."""
    return compact(prompt, budget_chars(retry=retry))


def retry_note() -> str:
    """Said to the session that replaces one whose context filled up."""
    return ("\n\n--- CONTEXT NOTE ---\nA previous session on this stage ran out of context and "
            "was replaced by this one, with the task compacted. The working tree may already "
            "hold that session's edits: run `git status` and `git diff` first and continue from "
            "them rather than starting over. Read files by path and only the parts you need; "
            "avoid dumping whole large files or long command outputs.\n")


def cap_lists(text: str) -> str:
    """Every list in `text` (review findings, failing tests) capped at LIST_KEEP entries, its
    head and tail kept and the rest counted — whatever the text's total size."""
    lines, _cut = _collapse_lists(str(text or "").split("\n"))
    return "\n".join(lines)


def name_files(paths, *, limit: int = LIST_KEEP) -> str:
    """A comma-separated list of at most `limit` paths; a longer set is summarised by its
    directories (how many files each), never inlined whole."""
    paths = [str(p) for p in (paths or []) if str(p).strip()]
    if len(paths) <= limit:
        return ", ".join(paths)
    dirs: dict[str, int] = {}
    for p in paths:
        d = p.rsplit("/", 1)[0] if "/" in p else "."
        dirs[d] = dirs.get(d, 0) + 1
    top = sorted(dirs.items(), key=lambda kv: (-kv[1], kv[0]))[:12]
    rest = len(dirs) - len(top)
    where = ", ".join(f"{d}/ ({n})" for d, n in top) + (f", and {rest} more directories"
                                                         if rest else "")
    return (f"{len(paths)} test files — every existing test file in the repository; they live "
            f"in {where}")
