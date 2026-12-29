"""AN OPERATOR'S GUIDANCE OUTLIVES THE ATTEMPT IT WAS GIVEN TO (G28, marquee-retail 2026-12-27).

crun_637ebb93 was a fix round with a fix note listing what to do. Its agent timed out, BOSS
auto-retried it (crun_6d29ff8c) with ONLY "agent timed out" — the note was gone, and the
operator had to steer the retry by hand to put it back. The note lived in one attempt's brief
and in `feedback_history`, and an automatic retry composes its brief from the parent's error
and findings, never from what a person asked for.

So the guidance a person gave a lineage is a list on the lineage (`finalize_ctx.KEY`), carried
by every attempt: each operator fix note (a retry, an extend, a follow-up a person started) and
each steer applied to a run of it. Every AUTOMATIC attempt — an infra retry, a review repair, a
CI repair, a timeout retry — carries the latest of it into its brief, ahead of its own
findings. A person's new note becomes the latest entry; the earlier ones are still shown, as
earlier, so nothing a person said is silently dropped.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional

#: finalize_ctx key: the lineage's operator guidance, oldest first.
KEY = "operator_guidance"
#: How many entries an attempt carries (the latest ones), and how much of each.
KEEP = 6
TEXT_LIMIT = 4000
HEADER = "## Operator guidance still in force (carried from earlier attempts — do not drop it)"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def entry(text: Any, *, source: str, actor: str = "", run_id: str = "",
          at: Optional[str] = None) -> Optional[dict]:
    t = str(text or "").strip()
    if not t:
        return None
    return {"text": t[:TEXT_LIMIT], "source": source, "actor": str(actor or "")[:120],
            "run_id": str(run_id or ""), "at": at or _now()}


def _same(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    return " ".join(str(a.get("text") or "").split()) == " ".join(str(b.get("text") or "").split())


def in_force(fctx_prev: Optional[Mapping[str, Any]], *, parent_run_id: str = "") -> list[dict]:
    """The lineage's guidance as the parent left it: its carried list, plus every steer applied
    to (or still queued on) the parent, deduplicated, latest KEEP."""
    fctx = fctx_prev or {}
    out: list[dict] = [dict(e) for e in fctx.get(KEY) or [] if isinstance(e, Mapping)
                       and str(e.get("text") or "").strip()]
    for src_key in ("applied_guidance", "pending_guidance"):
        for g in fctx.get(src_key) or []:
            if not isinstance(g, Mapping):
                continue
            e = entry(g.get("text"), source="steer", actor=str(g.get("actor") or ""),
                      run_id=str(g.get("carried_from") or parent_run_id), at=g.get("at"))
            if e and not any(_same(e, o) for o in out):
                out.append(e)
    return out[-KEEP:]


def add(entries: Iterable[Mapping[str, Any]], new: Optional[Mapping[str, Any]]) -> list[dict]:
    out = [dict(e) for e in entries]
    if new and not any(_same(new, o) for o in out):
        out.append(dict(new))
    return out[-KEEP:]


def block(entries: Iterable[Mapping[str, Any]], *, exclude_text: str = "") -> str:
    """The brief section an attempt reads: "" when there is nothing to carry."""
    skip = " ".join(str(exclude_text or "").split())
    lines = []
    for e in entries:
        t = str(e.get("text") or "").strip()
        if not t or (skip and " ".join(t.split()) == skip):
            continue
        who = "steer" if e.get("source") == "steer" else "fix note"
        lines.append(f"- ({who}{', ' + str(e['actor']) if e.get('actor') else ''}) {t}")
    if not lines:
        return ""
    return HEADER + "\n" + "\n".join(lines)


__all__ = ["HEADER", "KEEP", "KEY", "add", "block", "entry", "in_force"]
