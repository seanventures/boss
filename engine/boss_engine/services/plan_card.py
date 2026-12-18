"""A PLAN GATE READS AS A PLAN APPROVAL (video 2, laptop run 4, 2026-12-03).

The build's plan gate (`resume_code_task`, governed_code_task_service._block_for_plan_approval)
was titled "Resume the work" on the Approvals card, with the plan itself behind Details and no
word on why a person had to sign it. Every surface now reads the same three facts off the card's
recommendation, filled here — at creation for a new card, and at display time for a card raised
before this rule:

  * `title`: the task the plan is for ("Lumen Pay tenant onboarding (corrected)");
  * `plan_summary`: the plan in one line ("Changes config/tenants/lumen-pay.yaml — insert …");
  * `risk`: the build's tier and its reason, as the build recorded it (risk_decision.recorded).

Pure apart from `risk`, which reads the build's own record. Never raises.
"""
from __future__ import annotations

import re
from typing import Any, Mapping, Optional

ACTION = "resume_code_task"

_QUOTED_TITLE = re.compile(r"[“\"]([^”\"]{2,120})[”\"]")
_FILE_BULLET = re.compile(r"^\s*[-*]\s+`([^`]{2,200})`\s*(?:[—:-]+\s*(.*))?$")
_HEADING = re.compile(r"^\s*(#+\s|files to change\b|plan\b|steps?\b)", re.I)


def _clause(text: str, n: int) -> str:
    t = re.sub(r"`([^`]*)`", r"\1", str(text or "")).strip()
    t = re.split(r"(?<=[.;:])\s|\n", t, maxsplit=1)[0].rstrip(" .;:,")
    return t if len(t) <= n else t[: n - 1].rstrip() + "…"


def plan_summary(plan: Any, *, limit: int = 140) -> str:
    """The plan in one line: the files it changes (and, for one file, what it does to it), else
    its first sentence. "" for no plan."""
    text = str(plan or "").strip()
    if not text:
        return ""
    files: list[str] = []
    first_action = ""
    for line in text.splitlines():
        m = _FILE_BULLET.match(line)
        if m and ("/" in m.group(1) or "." in m.group(1)) and " " not in m.group(1).strip():
            files.append(m.group(1).strip())
            if not first_action and m.group(2):
                first_action = m.group(2)
    if files:
        uniq = list(dict.fromkeys(files))
        head = (f"Changes {uniq[0]}" if len(uniq) == 1 else
                f"Changes {len(uniq)} files: {', '.join(uniq[:3])}" + (" …" if len(uniq) > 3 else ""))
        if len(uniq) == 1 and first_action:
            rest = limit - len(head) - 3
            if rest > 20:
                head = f"{head} — {_clause(first_action, rest)}"
        return head[:limit]
    for line in text.splitlines():
        if line.strip() and not _HEADING.match(line):
            return _clause(line.lstrip("-* "), limit)
    return ""


def task_title(rec: Mapping[str, Any], question: Optional[str]) -> str:
    """The task's name: the card's own `title`, else the one its question quotes."""
    own = str(rec.get("title") or "").strip()
    if own:
        return own
    m = _QUOTED_TITLE.search(str(question or ""))
    return m.group(1).strip() if m else ""


def risk_words(record: Optional[Mapping[str, Any]]) -> Optional[dict[str, Any]]:
    """{tier, reason} from the build's risk decision record, or None."""
    if not isinstance(record, Mapping) or record.get("tier") is None:
        return None
    out: dict[str, Any] = {"tier": record.get("tier")}
    if record.get("reason"):
        out["reason"] = str(record["reason"])[:400]
    if record.get("rule_tier") is not None:
        out["rule_tier"] = record.get("rule_tier")
    return out


def fill(rec: Mapping[str, Any], *, question: Optional[str] = None, design: Any = None,
         connection: Any = None, risks: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """`rec` with title / plan_summary / risk filled where missing (a plan gate only). `risks`
    ({run_id: risk record}, risk_decision.recorded_many) is a page's one read for all its plan
    gates; without it the record is read for this card."""
    out = dict(rec or {})
    if str(out.get("action") or "") != ACTION:
        return out
    try:
        if not out.get("title"):
            title = task_title(out, question)
            if title:
                out["title"] = title
        if not out.get("plan_summary"):
            plan = (design or {}).get("plan") if isinstance(design, Mapping) else None
            summary = plan_summary(plan if plan is not None else out.get("plan"))
            if summary:
                out["plan_summary"] = summary
        if not out.get("risk") and out.get("run_id") and risks is not None:
            risk = risk_words(risks.get(str(out["run_id"])))
            if risk:
                out["risk"] = risk
        elif not out.get("risk") and connection is not None and out.get("run_id"):
            from .risk_decision import recorded

            risk = risk_words(recorded(connection, str(out["run_id"])))
            if risk:
                out["risk"] = risk
    except Exception:  # noqa: BLE001 — a card without these still shows; it is never refused
        pass
    return out


def extras(*, run_id: str, title: Optional[str], question: Optional[str], design: Any = None,
           connection: Any = None) -> dict[str, Any]:
    """Only the fields `fill` adds (title, plan_summary, risk), for a producer that writes the
    card's own action literally (the autonomy and decision-action scans read it there)."""
    filled = fill({"action": ACTION, "run_id": run_id, "title": str(title or "")[:200]},
                  question=question, design=design, connection=connection)
    return {k: filled[k] for k in ("title", "plan_summary", "risk") if filled.get(k)}


__all__ = ["ACTION", "extras", "fill", "plan_summary", "risk_words", "task_title"]
