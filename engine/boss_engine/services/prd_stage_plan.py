"""Turn a PRD's plan section into typed stages.

A staged build (`incremental_build`) runs one `for_each` over a parsed plan rather than a
hand-expanded `## Increment k` sequence capped at a fixed count. `parse_stage_plan` is how the
plan at the end of a PRD becomes that list: a fenced JSON/YAML block under a `## Plan` (or
`## Build plan`) heading first, then heading fallbacks — `#### Stage N — name` and the legacy
`## Increment k` — then a numbered list under a heading containing "plan". Regex-based; nothing
here calls a model.

Unreadable is never a silent empty list: `parse_stage_plan` always returns a `question` when it
could not find stages, so the caller asks rather than running nothing.

`enforce_ceiling` refuses an over-long plan before anything is spent, naming the ceiling in the
refusal so the operator knows what to raise.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Optional

_PLAN_HEADING_RE = re.compile(
    r"^#{1,6}\s*(Plan|Build plan)\s*$", re.IGNORECASE | re.MULTILINE)

_FENCED_BLOCK_RE = re.compile(r"```(?:json|ya?ml)?\s*\n(.*?)\n```", re.DOTALL)

_STAGE_HEADING_RE = re.compile(
    r"^#{1,6}\s*Stage\s+(\d+)\s*[—–\-]\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)

_INCREMENT_HEADING_RE = re.compile(
    r"^#{1,6}\s*Increment\s+(\d+)\s*[:\-—–]?\s*(.*?)\s*$", re.IGNORECASE | re.MULTILINE)

_SCOPE_RE = re.compile(r"^\s*Scope\s*:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_ACCEPTANCE_RE = re.compile(r"^\s*Acceptance tests?\s*:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_DEPENDENCIES_RE = re.compile(r"^\s*Dependencies\s*:\s*(.+)$", re.IGNORECASE | re.MULTILINE)

_PLAN_LIST_HEADING_RE = re.compile(
    r"^#{1,6}[^\n]*\bplan\b[^\n]*$", re.IGNORECASE | re.MULTILINE)
_NUMBERED_ITEM_RE = re.compile(r"^\s*\d+[.)]\s*(.+)$", re.MULTILINE)


@dataclass
class Stage:
    index: int
    title: str
    scope: str = ""
    acceptance_tests: list[str] = field(default_factory=list)
    dependencies: list[str] = field(default_factory=list)


@dataclass
class StagePlan:
    stages: list[Stage]
    source: Optional[str] = None
    question: Optional[str] = None


def _split_tests(raw: str) -> list[str]:
    raw = (raw or "").strip()
    if not raw:
        return []
    return [t.strip() for t in raw.split(",") if t.strip()]


def _split_dependencies(raw: str) -> list[str]:
    raw = (raw or "").strip()
    if not raw or raw.lower() in ("none", "n/a", "-"):
        return []
    return [d.strip() for d in raw.split(",") if d.strip()]


def _section_after(markdown: str, start: int, next_start: Optional[int]) -> str:
    end = next_start if next_start is not None else len(markdown)
    return markdown[start:end]


def _field_from_section(section: str, pattern: re.Pattern) -> str:
    match = pattern.search(section)
    return match.group(1).strip() if match else ""


def _parse_fenced_plan_block(markdown: str) -> Optional[list[Stage]]:
    """A fenced JSON/YAML block under a `## Plan` / `## Build plan` heading. Returns the stages
    it describes, or None when there is no plan heading or no fenced block under it. An empty
    or unparseable block is also "no stages" (the caller treats both the same as unreadable)."""
    heading = _PLAN_HEADING_RE.search(markdown)
    if not heading:
        return None
    rest = markdown[heading.end():]
    fenced = _FENCED_BLOCK_RE.search(rest)
    if not fenced:
        return None
    raw = fenced.group(1)
    data: Any = None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        try:
            import yaml  # type: ignore

            data = yaml.safe_load(raw)
        except Exception:  # noqa: BLE001 — an unparsable block is unreadable, not fatal
            return []
    if not isinstance(data, list) or not data:
        return []
    stages: list[Stage] = []
    for i, item in enumerate(data, start=1):
        if not isinstance(item, dict):
            continue
        stages.append(Stage(
            index=int(item.get("index") or i),
            title=str(item.get("title") or item.get("name") or f"Stage {i}").strip(),
            scope=str(item.get("scope") or "").strip(),
            acceptance_tests=[str(t).strip() for t in (item.get("acceptance_tests") or [])
                              if str(t).strip()],
            dependencies=[str(d).strip() for d in (item.get("dependencies") or [])
                         if str(d).strip()],
        ))
    return stages


def _parse_stage_headings(markdown: str) -> list[Stage]:
    matches = list(_STAGE_HEADING_RE.finditer(markdown))
    stages: list[Stage] = []
    for i, match in enumerate(matches):
        next_start = matches[i + 1].start() if i + 1 < len(matches) else None
        section = _section_after(markdown, match.end(), next_start)
        stages.append(Stage(
            index=int(match.group(1)),
            title=match.group(2).strip(),
            scope=_field_from_section(section, _SCOPE_RE),
            acceptance_tests=_split_tests(_field_from_section(section, _ACCEPTANCE_RE)),
            dependencies=_split_dependencies(_field_from_section(section, _DEPENDENCIES_RE)),
        ))
    return stages


def _parse_increment_headings(markdown: str) -> list[Stage]:
    matches = list(_INCREMENT_HEADING_RE.finditer(markdown))
    stages: list[Stage] = []
    for i, match in enumerate(matches):
        next_start = matches[i + 1].start() if i + 1 < len(matches) else None
        section = _section_after(markdown, match.end(), next_start)
        title = match.group(2).strip() or f"Increment {match.group(1)}"
        stages.append(Stage(
            index=int(match.group(1)),
            title=title,
            scope=_field_from_section(section, _SCOPE_RE),
            acceptance_tests=_split_tests(_field_from_section(section, _ACCEPTANCE_RE)),
            dependencies=_split_dependencies(_field_from_section(section, _DEPENDENCIES_RE)),
        ))
    return stages


def _parse_numbered_plan_list(markdown: str) -> list[Stage]:
    heading = _PLAN_LIST_HEADING_RE.search(markdown)
    if not heading:
        return []
    rest = markdown[heading.end():]
    # Stop at the next heading of equal-or-higher level, if any.
    next_heading = re.search(r"^#{1,6}\s", rest, re.MULTILINE)
    section = rest[:next_heading.start()] if next_heading else rest
    items = _NUMBERED_ITEM_RE.findall(section)
    stages: list[Stage] = []
    for i, item in enumerate(items, start=1):
        stages.append(Stage(index=i, title=item.strip()))
    return stages


_UNREADABLE_QUESTION = (
    "I could not find a readable build plan in this PRD. Add a '## Plan' section with either "
    "a fenced JSON list of stages, '#### Stage N — title' headings (each with Scope, "
    "Acceptance tests, and Dependencies), or '## Increment k' headings — so I know how to "
    "stage the build. What is the plan?"
)


def parse_stage_plan(prd_markdown: str) -> StagePlan:
    """The PRD's plan, as typed stages — in the order tried:

    1. A fenced JSON/YAML block under a `## Plan` / `## Build plan` heading.
    2. `#### Stage N — title` headings (source="heading").
    3. Legacy `## Increment k` headings (source="increment").
    4. A numbered list under any heading containing "plan" (source="list").

    Never a silent empty list: when nothing above found stages, `question` carries a
    non-empty string asking for the plan, and `stages == []`.
    """
    markdown = prd_markdown or ""

    fenced = _parse_fenced_plan_block(markdown)
    if fenced:
        return StagePlan(stages=fenced, source="fenced")
    if fenced is not None:
        # A plan heading existed with a fenced block, but it described zero (or no) stages.
        # That is unreadable too — not a reason to fall through to a weaker heuristic that
        # might accidentally find something elsewhere in the same document.
        return StagePlan(stages=[], source=None, question=_UNREADABLE_QUESTION)

    headings = _parse_stage_headings(markdown)
    if headings:
        return StagePlan(stages=headings, source="heading")

    increments = _parse_increment_headings(markdown)
    if increments:
        return StagePlan(stages=increments, source="increment")

    numbered = _parse_numbered_plan_list(markdown)
    if numbered:
        return StagePlan(stages=numbered, source="list")

    return StagePlan(stages=[], source=None, question=_UNREADABLE_QUESTION)


def enforce_ceiling(count: int, ceiling: int) -> Optional[str]:
    """None when `count` is within `ceiling`; otherwise a refusal naming the ceiling, so an
    over-long plan is refused before anything is spent building it."""
    if count <= ceiling:
        return None
    return (f"This plan has {count} stages, more than the {ceiling}-stage ceiling for a staged "
            f"build. Split it into separate PRDs, or raise staged_build_max_stages above "
            f"{ceiling} if this really is one build.")
