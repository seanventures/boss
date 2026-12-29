"""A LONG FIX LIST IS SPLIT INTO ROUNDS THAT FIT THE STAGE BUDGET, AND EVERY ITEM IS TRACKED.

marquee-retail (2026-12-27/28): fix notes of 10-15 items went to one attempt with a 25-minute
implement budget. crun_3a565a79 ran out of budget mid-list (code_task.stage_budget_exhausted),
crun_637ebb93 timed out at 90 minutes and pushed nothing, and what was done versus left was only
known by reading the change notes — "Not done: strays still tracked, CodeQL still red, GET still
suppresses, no consent, no registry validation, no purge…".

So a person's note (a retry, an extend, a steer turned into a retry) that lists more items than
one round can carry is split here, in order, into rounds of `round_size(budget)` items:

  * round 1 starts now with ITS items only (and the note's preamble), told that the rest come in
    later rounds so it does not start them;
  * the queue (`finalize_ctx.KEY`) rides on the attempt: every item with its round and status
    (`pending` → `in_round` → `done` | `not_done`), so the run, the card and the next round all
    read one list;
  * when a round's build finishes, `advance` marks its items (done when its gates passed —
    gate_truth — else not_done, carried into the next round first) and the pipeline starts the
    next round on the same branch (governed_code_task_service, after the PR step).
"""
from __future__ import annotations

import math
import re
from typing import Any, Iterable, Mapping, Optional

#: finalize_ctx key.
KEY = "fix_queue"
#: How many minutes of implement one listed item is budgeted (a measured median for the
#: marquee-retail notes: 25 minutes carried ~5 items).
MINUTES_PER_ITEM = 5
MIN_ROUND, MAX_ROUND = 2, 8
DEFAULT_BUDGET_MINUTES = 25

_ITEM_RE = re.compile(r"^\s{0,3}(?:[-*•]|\(?\d{1,3}[.)]|\(?[a-z][.)])\s+(?P<text>\S.*)$")


def round_size(budget_minutes: Any = None) -> int:
    try:
        minutes = float(budget_minutes) if budget_minutes else DEFAULT_BUDGET_MINUTES
    except (TypeError, ValueError):
        minutes = DEFAULT_BUDGET_MINUTES
    return max(MIN_ROUND, min(MAX_ROUND, int(minutes // MINUTES_PER_ITEM)))


def items_of(note: Any) -> tuple[str, list[str]]:
    """(preamble, items): the note's top-level list items (bullets / numbers), each with its
    indented continuation lines; the text before the first item is the preamble. A note with
    no list is all preamble."""
    pre: list[str] = []
    items: list[list[str]] = []
    for line in str(note or "").splitlines():
        m = _ITEM_RE.match(line)
        if m and (len(line) - len(line.lstrip())) <= 3:
            items.append([m.group("text").rstrip()])
        elif items and line.strip() and (line.startswith((" ", "\t"))):
            items[-1].append(line.strip())
        elif items and not line.strip():
            continue
        elif items:
            # Prose after the list belongs to the last item (a trailing remark), kept whole.
            items[-1].append(line.strip())
        else:
            pre.append(line)
    return "\n".join(pre).strip(), [" ".join(i).strip() for i in items if " ".join(i).strip()]


def plan(note: Any, budget_minutes: Any = None) -> Optional[dict]:
    """The queue for `note`, or None when it fits one round."""
    preamble, items = items_of(note)
    size = round_size(budget_minutes)
    if len(items) <= size:
        return None
    rounds = math.ceil(len(items) / size)
    return {"preamble": preamble[:3000], "size": size, "round": 1, "rounds": rounds,
            "items": [{"n": i + 1, "text": t[:1500], "round": (i // size) + 1,
                       "status": "in_round" if i < size else "pending"}
                      for i, t in enumerate(items)]}


def round_items(queue: Mapping[str, Any], rnd: Optional[int] = None) -> list[dict]:
    rnd = int(rnd or queue.get("round") or 1)
    return [dict(i) for i in queue.get("items") or [] if int(i.get("round") or 0) == rnd]


def note_for(queue: Mapping[str, Any]) -> str:
    """The fix note the current round's attempt is given."""
    rnd, rounds = int(queue.get("round") or 1), int(queue.get("rounds") or 1)
    lines = [f"{i['n']}. {i['text']}" for i in round_items(queue)]
    later = [i for i in queue.get("items") or [] if int(i.get("round") or 0) > rnd]
    head = str(queue.get("preamble") or "").strip()
    out = ([head, ""] if head else []) + [
        f"FIX ROUND {rnd} OF {rounds} — do these {len(lines)} item(s) now, in order, and push "
        "after each one:"] + lines
    if later:
        out += ["", f"{len(later)} more item(s) are queued for later rounds (BOSS starts them "
                "when this round finishes). Do NOT start them in this round."]
    return "\n".join(out)


def advance(queue: Mapping[str, Any], *, passed: bool) -> dict:
    """The queue after the current round finished: its items done (passed) or not_done, and —
    when a round is left — moved on to it, with the not_done items carried first. After the
    last round it is `finished` and holds the final per-item record (has_next is then False)."""
    q = {**dict(queue), "items": [dict(i) for i in queue.get("items") or []]}
    rnd = int(q.get("round") or 1)
    for i in q["items"]:
        if int(i.get("round") or 0) == rnd and i.get("status") in ("in_round", "pending"):
            i["status"] = "done" if passed else "not_done"
    if rnd >= int(q.get("rounds") or 1):
        q["finished"] = True
        return q
    nxt = rnd + 1
    for i in q["items"]:
        if i.get("status") == "not_done":
            i["round"], i["status"], i["carried"] = nxt, "in_round", True  # carried first
        elif int(i.get("round") or 0) == nxt:
            i["status"] = "in_round"
    q["items"].sort(key=lambda i: (int(i.get("round") or 0), 0 if i.get("carried") else 1,
                                   int(i.get("n") or 0)))
    q["round"] = nxt
    return q


def has_next(queue: Optional[Mapping[str, Any]]) -> bool:
    """Is there a round still to start after the one this queue's attempt runs?"""
    return bool(isinstance(queue, Mapping) and not queue.get("finished")
                and int(queue.get("round") or 1) < int(queue.get("rounds") or 1))


def summary(queue: Optional[Mapping[str, Any]]) -> dict:
    """{done, not_done, pending, in_round} counts — what a card or a report says."""
    out = {"done": 0, "not_done": 0, "pending": 0, "in_round": 0}
    for i in (queue or {}).get("items") or []:
        st = str(i.get("status") or "pending")
        out[st] = out.get(st, 0) + 1
    return out


__all__ = ["KEY", "MINUTES_PER_ITEM", "advance", "has_next", "items_of", "note_for", "plan",
           "round_items", "round_size", "summary"]


def start_next_round(engine: Any, settings: Any, jobs: Any, *, run_id: str, project_id: str,
                     queue: Mapping[str, Any], leftovers: Iterable[Mapping[str, Any]] = ()
                     ) -> Optional[str]:
    """After round k's build finished (its PR step done): record each of its items as done or
    not_done on the run (gate_truth decides: done only when the round passed its gates), then
    start round k+1 on the same branch with its items — the not_done ones first — and this
    round's open findings. Returns the new run id, or None (the list is finished, or the next
    round could not start: the reason is an event on the run). Never raises."""
    import json as _json

    from sqlalchemy import text as _text

    from . import gate_truth
    from .code_task_service import _transaction as transaction
    from .code_task_service import load_code_task_run, retry_code_task
    from .core import emit_event

    try:
        with transaction(engine) as c:
            run = load_code_task_run(c, run_id) or {}
            ok = gate_truth.passed(run, c)
        q = advance(queue, passed=ok)
        with transaction(engine) as c:
            c.execute(_text(
                "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx,'{}'::jsonb) "
                "|| jsonb_build_object(:k, CAST(:q AS JSONB)), updated_at = now() WHERE id = :id"),
                {"k": KEY, "q": _json.dumps({**dict(queue), "items": [
                    i for i in q["items"]], "round_result": "passed" if ok else "red"}),
                 "id": run_id})
            emit_event(c, project_id, "code_task.fix_round_finished", "boss", "code_task_run",
                       run_id, {"round": int(queue.get("round") or 1),
                                "of": int(queue.get("rounds") or 1), "passed": ok,
                                "items": summary(q)})
        if q.get("finished"):
            with transaction(engine) as c:
                emit_event(c, project_id, "code_task.fix_rounds_finished", "boss",
                           "code_task_run", run_id, {"items": summary(q),
                                                     "not_done": [i["n"] for i in q["items"]
                                                                  if i.get("status") != "done"]})
            return None
        note = note_for(q)
        left = [f"- {str(f.get('text') or '')[:300]}" for f in list(leftovers)[:10]
                if isinstance(f, Mapping) and f.get("text")]
        if left:
            note += "\n\nALSO STILL OPEN FROM THE PREVIOUS ROUND'S REVIEW:\n" + "\n".join(left)
        nxt = retry_code_task(engine, settings, jobs, run_id, fix_note=note, automatic=True,
                              fix_queue=q)
        new_id = str((nxt or {}).get("run_id") or "") or None
        with transaction(engine) as c:
            emit_event(c, project_id, "code_task.fix_round_started", "boss", "code_task_run",
                       run_id, {"round": int(q.get("round") or 1), "of": int(q.get("rounds") or 1),
                                "next_run_id": new_id})
        return new_id
    except Exception as exc:  # noqa: BLE001 — the PR is open; the queue is on the run
        try:
            with transaction(engine) as c:
                emit_event(c, project_id, "code_task.fix_round_not_started", "boss",
                           "code_task_run", run_id,
                           {"why": f"{type(exc).__name__}: {exc}"[:400],
                            "next_step": "retry the run with the remaining items as the note"})
        except Exception:  # noqa: BLE001
            pass
        return None
