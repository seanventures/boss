"""THE PERSON TAKES PART IN THE PANEL (feat/meeting-participation).

A PRD panel used to be read-only: the person asked, the seats debated among themselves, and the
first the person could say anything was the PRD review. Now the person who asked is a participant:

  * BETWEEN PHASES they post a message (a question, a pushback, an idea or a constraint). It is a
    row of `meeting_person_turns` in Postgres, in the meeting's transcript, marked as theirs.
  * THE SEAT IT IS ABOUT ANSWERS IT, directly. The facilitator names the one seat whose lens the
    point is most about (a model call, never a keyword list) and that seat answers in its own
    voice: a question first gets its answer, a point gets "agree / disagree, because" or options.
  * THE NEXT PHASE RESPONDS TO EVERY POINT explicitly ("On P1 (…): …"), the synthesis marks the
    decisions that came from the person, and the PRD says which requirements came from them.
  * PACING. `constraints.pacing`: "discuss" pauses the panel after each debating phase (round 1,
    round 2, the synthesis) with the run at status `awaiting_person` until the person presses
    Continue; "run" is the panel as it always was. The console defaults a first-time person, and
    every "Add a feature" panel, to "discuss". A caller that says nothing gets "run", so a
    workflow's panel step or an MCP client is never left waiting on a person who is not there.

STATELESS: every fact lives in Postgres — the turns, who claimed one for answering, the pause (the
run's status) and the pacing (the run's constraints). Nothing here is held in process memory, so
any API instance can take the person's message and any worker can answer it.

MODEL-AGNOSTIC: seats speak through meeting_service's one governed `_ask` (the kernel path), on
whatever engine the project routes to. The scripted conformance engine plays these prompts
deterministically (`scripted_reply`), so the whole flow is testable with no model.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Optional

from sqlalchemy import text

from .core import emit_event, make_id
from .jobs import JOB_PRIORITY_INTERACTIVE

PACING_DISCUSS = "discuss"
PACING_RUN = "run"
PACINGS = (PACING_DISCUSS, PACING_RUN)

#: The run's status while the panel waits for the person (no job is queued; the shepherd's
#: no-live-job sweep and the phase-timeout watchdog only look at running/queued runs).
AWAITING = "awaiting_person"
#: The statuses in which the person may speak.
OPEN_STATUSES = ("running", AWAITING)
#: A discussing panel pauses after these phases: the debate, then the agreed direction, so the
#: person can react before the PRD is drafted. Research is not a discussion; after the draft
#: the PRD review takes over (it supports iteration).
PAUSE_AFTER = ("round1", "round2", "synthesis")
#: Too late to speak in the panel: the PRD is being written, or is written.
CLOSED_PHASES = ("draft", "finalize", "done")

KINDS = ("question", "pushback", "idea", "constraint", "note")
MAX_BODY = 2000
MAX_TURNS = 30
#: A claim older than this was held by a step that died; another step may take it.
CLAIM_STALE_SECONDS = 300

PERSON_MARK = "--- WHAT THE PERSON WHO ASKED FOR THIS SAID IN THE MEETING ---"
ROUTE_MARK = "--- WHICH SEAT ANSWERS THE PERSON ---"
REPLY_MARK = "--- ANSWER THE PERSON NOW ---"
#: How a decision that came from the person is marked in the synthesis and the PRD.
FROM_YOU = "[from you]"
PRD_SECTION = "## What you said in the meeting"

PHASE_WORDS = {
    "research": "before the panel spoke", "round1": "after the opening views",
    "round2": "after the debate", "synthesis": "after the agreed direction",
}


class DiscussionRefused(ValueError):
    """The person's message, or their Continue, cannot be taken; `status` is the HTTP answer."""

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


# ── pacing ────────────────────────────────────────────────────────────────────────────────

def normalize_pacing(value: Any) -> Optional[str]:
    return _PACING_OF.get(str(value or "").strip().lower())


def pacing_of(constraints: Any) -> str:
    """"discuss" or "run" (the default: nobody is waited for unless they asked to be)."""
    if not isinstance(constraints, dict):
        return PACING_RUN
    return normalize_pacing(constraints.get("pacing")) or PACING_RUN


def pauses_after(run: dict, phase: str, next_phase: str) -> bool:
    """Whether a discussing panel waits for the person once `phase` is saved."""
    constraints = run.get("constraints") or {}
    if pacing_of(constraints) != PACING_DISCUSS:
        return False
    if str(constraints.get("meeting_type") or "prd_panel") != "prd_panel":
        return False
    return phase in PAUSE_AFTER and next_phase not in ("finalize", "done")


def pause(connection, run: dict, phase: str) -> None:
    """The panel waits for the person (same transaction as the phase's save)."""
    connection.execute(text(
        "UPDATE meeting_runs SET status = :s, updated_at = now() WHERE id = :id AND status = 'running'"),
        {"s": AWAITING, "id": run["id"]})
    emit_event(connection, run["project_id"], "meeting.awaiting_person", "boss", "meeting_run",
               run["id"], {"phase": phase, "status": AWAITING,
                           "words": f"The panel paused {PHASE_WORDS.get(phase, 'between phases')} "
                                    "for you: say what you think, or Continue."})


def _enqueue_step(jobs, connection, run: dict) -> None:
    jobs.create_job(connection, project_id=run["project_id"], task_id=run.get("task_id"),
                    kind="meeting.step", priority=JOB_PRIORITY_INTERACTIVE,
                    payload={"run_id": run["id"]})


def _locked_run(connection, project_id: str, run_id: str) -> dict:
    row = connection.execute(text(
        "SELECT id, project_id, task_id, status, phase, constraints FROM meeting_runs "
        "WHERE id = :id AND project_id = :p FOR UPDATE"), {"id": run_id, "p": project_id}
    ).mappings().first()
    if not row:
        raise DiscussionRefused("meeting not found", 404)
    out = dict(row)
    if isinstance(out.get("constraints"), str):
        out["constraints"] = json.loads(out["constraints"] or "{}")
    return out


def continue_meeting(connection, jobs, *, project_id: str, run_id: str, actor: str) -> dict:
    """The person's Continue: the panel moves to its next phase. Idempotent — a second press
    while it is already running changes nothing and queues nothing."""
    run = _locked_run(connection, project_id, run_id)
    if run["status"] == "running":
        return {"status": "running", "phase": run["phase"], "already": True}
    if run["status"] != AWAITING:
        raise DiscussionRefused("This panel is not waiting for you.", 409)
    connection.execute(text(
        "UPDATE meeting_runs SET status = 'running', updated_at = now() WHERE id = :id"),
        {"id": run_id})
    _enqueue_step(jobs, connection, run)
    emit_event(connection, project_id, "meeting.continued", actor, "meeting_run", run_id,
               {"phase": run["phase"], "status": "running"})
    return {"status": "running", "phase": run["phase"], "already": False}


def set_pacing(connection, jobs, *, project_id: str, run_id: str, pacing: str, actor: str) -> dict:
    """Switch a panel between "Discuss with me" and "Run it". Switching a waiting panel to "Run
    it" continues it: nobody is waited for any more."""
    chosen = normalize_pacing(pacing)
    if not chosen:
        raise DiscussionRefused("pacing is 'discuss' or 'run'", 422)
    run = _locked_run(connection, project_id, run_id)
    if run["status"] not in OPEN_STATUSES:
        raise DiscussionRefused("This panel has finished.", 409)
    connection.execute(text(
        "UPDATE meeting_runs SET constraints = COALESCE(constraints, '{}'::jsonb) || "
        "jsonb_build_object('pacing', CAST(:v AS text)), updated_at = now() WHERE id = :id"),
        {"v": chosen, "id": run_id})
    emit_event(connection, project_id, "meeting.pacing_changed", actor, "meeting_run", run_id,
               {"pacing": chosen})
    if chosen == PACING_RUN and run["status"] == AWAITING:
        return {"pacing": chosen, **continue_meeting(connection, jobs, project_id=project_id,
                                                      run_id=run_id, actor=actor)}
    return {"pacing": chosen, "status": run["status"], "phase": run["phase"]}


# ── the boundary: nothing a request sent goes deeper than these ──────────────────────────────

#: Ids as BOSS makes them (make_id: a prefix, an underscore, hex); anything else is never looked up.
_PROJECT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:\-]{0,127}")
_RUN_ID = re.compile(r"mrun_[A-Za-z0-9]{1,64}")
#: Control characters (newline and tab kept; a carriage return goes) never enter the transcript.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_KIND_OF = {k: k for k in KINDS}
_PACING_OF = {p: p for p in PACINGS}


def known_run(connection, project_raw: Any, run_raw: Any) -> Optional[tuple[str, str]]:
    """(project_id, run_id) AS THE DATABASE HOLDS THEM for the panel a request names, or None.
    The request's strings are held to the id shapes and used only as lookup keys; callers carry
    the returned values, so no request value reaches a job, an event, a log or a store."""
    if not isinstance(project_raw, str) or not isinstance(run_raw, str):
        return None
    project, run = project_raw.strip(), run_raw.strip()
    if not _PROJECT_ID.fullmatch(project) or not _RUN_ID.fullmatch(run):
        return None
    row = connection.execute(text(
        "SELECT id, project_id FROM meeting_runs WHERE id = :r AND project_id = :p"),
        {"r": run, "p": project}).first()
    return (str(row[1]), str(row[0])) if row else None


def normalize_body(value: Any) -> str:
    """The person's words for the transcript: text only, control characters removed, at most
    MAX_BODY characters, surrounding space trimmed ('' when nothing is left)."""
    if not isinstance(value, str):
        return ""
    return _CONTROL.sub("", value).strip()[:MAX_BODY].strip()


def normalize_kind(value: Any) -> str:
    return _KIND_OF.get(str(value or "").strip().lower(), "note")


# ── the person's turns ────────────────────────────────────────────────────────────────────

_TURN_COLUMNS = ("id, run_id, seq, actor, kind, body, after_phase, status, reply_role_key, "
                 "reply_seat, reply_body, created_at, answered_at")


def _turn(row: Any) -> dict:
    r = dict(row)
    for k in ("created_at", "answered_at"):
        v = r.get(k)
        r[k] = v.isoformat() if hasattr(v, "isoformat") else v
    r["label"] = f"P{r['seq']}"
    return r


def turns(connection, run_id: str) -> list[dict]:
    """The person's turns, in order, each with the seat's answer once it has one."""
    rows = connection.execute(text(
        f"SELECT {_TURN_COLUMNS} FROM meeting_person_turns WHERE run_id = :r ORDER BY seq"),  # noqa: S608
        {"r": run_id}).mappings().all()
    return [_turn(r) for r in rows]


def post_message(connection, jobs, *, project_id: str, run_id: str, actor: str, body: str,
                 kind: Optional[str] = None) -> dict:
    """Store the person's message in the meeting's transcript. A waiting panel answers it at
    once (a step is queued; the panel stays paused); a running one answers it before its next
    phase."""
    if isinstance(body, str) and len(body.strip()) > MAX_BODY:
        raise DiscussionRefused(f"Keep it under {MAX_BODY} characters.", 422)
    words = normalize_body(body)
    if not words:
        raise DiscussionRefused("Say something first.", 422)
    run = _locked_run(connection, project_id, run_id)
    if run["status"] not in OPEN_STATUSES:
        raise DiscussionRefused("This panel has finished. Change the PRD in its review instead.", 409)
    if not speakable(run["status"], run["phase"]):
        raise DiscussionRefused("The panel is writing the PRD now. Say it in the PRD review.", 409)
    count = int(connection.execute(text(
        "SELECT count(*) FROM meeting_person_turns WHERE run_id = :r"), {"r": run_id}).scalar() or 0)
    if count >= MAX_TURNS:
        raise DiscussionRefused("This panel has heard enough from one meeting; Continue it.", 409)
    turn_id = make_id("mpt")
    row = connection.execute(text(
        "INSERT INTO meeting_person_turns (id, project_id, run_id, seq, actor, kind, body, after_phase) "
        "VALUES (:id, :p, :r, :seq, :a, :k, :b, :ph) "
        f"RETURNING {_TURN_COLUMNS}"),  # noqa: S608
        {"id": turn_id, "p": project_id, "r": run_id, "seq": count + 1, "a": actor,
         "k": normalize_kind(kind), "b": words,
         "ph": finished_phase(run["phase"], run.get("constraints"))}).mappings().one()
    emit_event(connection, project_id, "meeting.person_spoke", actor, "meeting_run", run_id,
               {"turn_id": turn_id, "seq": count + 1, "kind": row["kind"], "phase": run["phase"]})
    if run["status"] == AWAITING:
        _enqueue_step(jobs, connection, run)
    return _turn(row)


def speakable(status: str, phase: str) -> bool:
    """The person may speak while the panel runs a debating phase, or whenever it waits for them
    (a panel paused after its synthesis is at phase "draft", not yet drafting)."""
    if status == AWAITING:
        return phase not in ("finalize", "done")
    return status == "running" and phase not in CLOSED_PHASES


def has_pending(connection, run_id: str) -> bool:
    return bool(connection.execute(text(
        "SELECT 1 FROM meeting_person_turns WHERE run_id = :r AND (status = 'pending' OR "
        "(status = 'answering' AND claimed_at < now() - make_interval(secs => :s))) LIMIT 1"),
        {"r": run_id, "s": CLAIM_STALE_SECONDS}).first())


def _claim(connection, run_id: str) -> list[dict]:
    """Take the unanswered turns for answering (one step answers each; a dead step's claim is
    taken over once it is stale)."""
    rows = connection.execute(text(
        "UPDATE meeting_person_turns SET status = 'answering', claimed_at = now() "
        "WHERE run_id = :r AND (status = 'pending' OR "
        "(status = 'answering' AND claimed_at < now() - make_interval(secs => :s))) "
        f"RETURNING {_TURN_COLUMNS}"),  # noqa: S608
        {"r": run_id, "s": CLAIM_STALE_SECONDS}).mappings().all()
    return sorted((_turn(r) for r in rows), key=lambda t: t["seq"])


def _release(connection, turn_ids: list[str]) -> None:
    if turn_ids:
        connection.execute(text(
            "UPDATE meeting_person_turns SET status = 'pending', claimed_at = NULL "
            "WHERE id = ANY(:ids) AND status = 'answering'"), {"ids": turn_ids})


# ── prompts ───────────────────────────────────────────────────────────────────────────────

def _quote(words: str, limit: int = 600) -> str:
    one = " ".join(str(words or "").split())
    return one if len(one) <= limit else one[: limit - 1] + "…"


def route_prompt(turn: dict, personas: list[dict]) -> str:
    seats = "\n".join(f"- {p['key']}: {p['title']} — {p.get('lens', '')}" for p in personas)
    return (f"{ROUTE_MARK}\nThe person who asked for this meeting said ({turn['kind']}): "
            f"\"{_quote(turn['body'])}\"\n\nThe seats at the table:\n{seats}\n\n"
            "Which ONE seat is best placed to answer them directly — the one whose lens their "
            "point is most about? Reply with exactly one line: SEAT: <key>")


def reply_prompt(base: str, turn: dict, earlier: list[dict], panel_so_far: str) -> str:
    history = "".join(f"\n{t['label']}: \"{_quote(t['body'], 300)}\""
                      + (f" — answered by {t['reply_seat']}: \"{_quote(t['reply_body'], 300)}\""
                         if t.get("reply_body") else "") for t in earlier)
    return (base + (f"\nWhat the panel has said so far:\n\n{panel_so_far[:6000]}\n" if panel_so_far else "")
            + (f"\nEarlier points from the person:{history}\n" if history else "")
            + f"\n{REPLY_MARK}\nThe person who asked for this said, "
              f"{PHASE_WORDS.get(turn.get('after_phase') or '', 'during the meeting')}"
              f" ({turn['kind']}): \"{_quote(turn['body'], MAX_BODY)}\"\n\n"
              "Answer THEM, directly and briefly (under 120 words), from your role:\n"
              "- If they asked a question, answer it in your first sentence.\n"
              "- Name their point, then say plainly whether you agree or disagree and why, or "
              "give two or three options and the one you recommend.\n"
              "- Say what the panel should change because of it, if anything.\n"
              "No headings, no GIST line.")


def person_block(person_turns: list[dict], phase: str) -> str:
    """What every seat (and the facilitator) of the next phase reads: the person's points, each
    with the answer it already had, and the instruction to respond to each one explicitly."""
    if not person_turns:
        return ""
    lines = []
    for t in person_turns:
        lines.append(f"{t['label']} ({t['kind']}, {PHASE_WORDS.get(t.get('after_phase') or '', 'in the meeting')}): "
                     f"\"{_quote(t['body'], MAX_BODY)}\"")
        if t.get("reply_body"):
            lines.append(f"   Answered by {t['reply_seat']}: \"{_quote(t['reply_body'], 500)}\"")
    ask = ("Respond to EACH of the person's points explicitly: a line starting \"On P<n> (<a few "
           "words naming the point>):\" that agrees, disagrees with your reasons, or proposes "
           "options. The person's own constraints win over the panel's preferences unless they "
           "are unsafe or impossible — then say why.")
    if phase == "synthesis":
        ask += (f" In the decisions, mark every decision that came from the person's input with "
                f"{FROM_YOU[:-1]}: P<n>].")
    elif phase == "draft":
        ask += (" In the PRD, include a section \"Decisions from you\" listing each decision "
                f"that came from the person's points (P1, P2, …), and mark those requirements "
                f"{FROM_YOU}.")
    return f"\n{PERSON_MARK}\n" + "\n".join(lines) + f"\n\n{ask}\n"


def with_person_section(prd: str, person_turns: list[dict]) -> str:
    """The PRD always says, in the person's words, what they said and how the panel answered —
    deterministically, whatever the model wrote."""
    if not person_turns or PRD_SECTION in (prd or ""):
        return prd
    rows = []
    for t in person_turns:
        rows.append(f"- **{t['label']}** ({t['kind']}) {FROM_YOU}: {_quote(t['body'], MAX_BODY)}")
        if t.get("reply_body"):
            rows.append(f"  - {t['reply_seat']}: {_quote(t['reply_body'], 600)}")
    section = f"\n\n{PRD_SECTION}\n\n" + "\n".join(rows) + "\n"
    body = (prd or "").rstrip()
    # Before the BUILD READINESS line, which must stay the PRD's last line.
    lines = body.splitlines()
    if lines and re.match(r"^[\s>*_`#-]*build[\s_-]*readiness", lines[-1], re.I):
        return "\n".join(lines[:-1]).rstrip() + section + "\n" + lines[-1] + "\n"
    return body + section


# ── answering ─────────────────────────────────────────────────────────────────────────────

_SEAT_LINE = re.compile(r"SEAT\s*:\s*\**\s*([A-Za-z0-9_./ -]+?)\s*\**\s*$", re.I | re.M)


def pick_seat(said: str, personas: list[dict]) -> dict:
    """The seat the facilitator named (by key or title); the product seat, else the first,
    when the answer names none."""
    m = _SEAT_LINE.search(said or "")
    if m:
        name = m.group(1).strip().lower()
        for p in personas:
            if name in (str(p["key"]).lower(), str(p["title"]).lower()):
                return p
    for p in personas:
        if str(p["key"]).lower() in ("pm", "product_manager"):
            return p
    return personas[0]


def answer_pending(engine, run: dict, personas: list[dict], adapter: Any, seats: dict, *,
                   ask: Callable, persona_system: Callable[[dict], str],
                   facilitator_system: str, base: str, panel_so_far: str) -> tuple[int, Optional[str], int]:
    """Each unanswered point gets its direct answer from the seat it is about: (cost, model,
    how many were answered). A model failure puts the claimed turns back and raises, so the
    panel's usage-limit wait and the person-side failure path apply as to any phase."""
    from ..db import begin

    if not personas:
        return 0, None, 0
    with begin(engine) as c:
        claimed = _claim(c, run["id"])
        answered_before = [t for t in turns(c, run["id"]) if t.get("reply_body")]
    if not claimed:
        return 0, None, 0
    cost, model, done = 0, None, 0
    left = [t["id"] for t in claimed]
    earlier = list(answered_before)
    try:
        for t in claimed:
            if len(personas) > 1:
                said, c1, m1 = ask(adapter, facilitator_system, route_prompt(t, personas))
                cost += c1
                model = m1 or model
            else:
                said = ""
            seat = pick_seat(said, personas)
            reply, c2, m2 = ask(seats.get(seat.get("key"), adapter), persona_system(seat),
                                reply_prompt(base, t, earlier, panel_so_far))
            cost += c2
            model = m2 or model
            reply = str(reply or "").strip() or "_(no answer)_"
            title = seat["title"]
            with begin(engine) as c:
                c.execute(text(
                    "UPDATE meeting_person_turns SET status = 'answered', reply_role_key = :k, "
                    "reply_seat = :s, reply_body = :b, reply_model = :m, answered_at = now() "
                    "WHERE id = :id"),
                    {"k": seat.get("key"), "s": title, "b": reply[:6000], "m": m2, "id": t["id"]})
                emit_event(c, run["project_id"], "meeting.seat_answered", "boss", "meeting_run",
                           run["id"], {"turn_id": t["id"], "seat": title, "phase": run.get("phase")})
            left.remove(t["id"])
            earlier.append({**t, "reply_seat": title, "reply_body": reply})
            done += 1
    finally:
        if left:
            with begin(engine) as c:
                _release(c, left)
    return cost, model, done


def add_usage(connection, run_id: str, cost: int, model: Optional[str]) -> None:
    """What answering cost, on the run's own usage (a paused panel saves no phase)."""
    if not cost and not model:
        return
    connection.execute(text(
        "UPDATE meeting_runs SET usage = jsonb_strip_nulls(COALESCE(usage, '{}'::jsonb) || "
        "jsonb_build_object('cost_usd_micros', COALESCE((usage->>'cost_usd_micros')::bigint, 0) "
        "+ CAST(:c AS bigint), 'model', COALESCE(CAST(:m AS text), usage->>'model'))), "
        "updated_at = now() WHERE id = :id"), {"c": int(cost or 0), "m": model, "id": run_id})


def turns_by_run(connection, run_ids: list[str]) -> dict[str, list[dict]]:
    """Every listed run's turns in one read (the meeting room's list)."""
    out: dict[str, list[dict]] = {}
    if not run_ids:
        return out
    rows = connection.execute(text(
        f"SELECT {_TURN_COLUMNS} FROM meeting_person_turns WHERE run_id = ANY(:ids) "  # noqa: S608
        "ORDER BY run_id, seq"), {"ids": list(run_ids)}).mappings().all()
    for r in rows:
        out.setdefault(r["run_id"], []).append(_turn(r))
    return out


def room(connection, run: dict, person_turns: Optional[list[dict]] = None) -> dict:
    """The meeting room's view of the discussion (meeting_rooms)."""
    constraints = run.get("constraints") or {}
    status, phase = str(run.get("status") or ""), str(run.get("phase") or "")
    return {
        "pacing": pacing_of(constraints),
        "awaiting_person": status == AWAITING,
        "can_speak": speakable(status, phase),
        "paused_after": phase_before(phase, constraints) if status == AWAITING else None,
        "turns": person_turns if person_turns is not None else turns(connection, run["id"]),
    }


_ORDER = ("research", "round1", "round2", "synthesis", "draft", "finalize", "done")


def phase_before(phase: str, constraints: Any = None) -> Optional[str]:
    """The phase that last finished when the run is at `phase` (a run's phase is the one it
    runs NEXT). A compact panel has one round: its synthesis follows round 1."""
    if phase not in _ORDER:
        return None
    if phase == "synthesis" and isinstance(constraints, dict):
        from .meeting_service import is_compact

        if is_compact(constraints):
            return "round1"
    i = _ORDER.index(phase)
    return _ORDER[i - 1] if i else None


def finished_phase(phase: str, constraints: Any = None) -> str:
    """What a turn is said to follow: the last phase the panel finished ("research" before the
    panel first spoke)."""
    return phase_before(phase, constraints) or "research"


# ── the scripted conformance engine's play ───────────────────────────────────────────────

_SEAT_SYSTEM = re.compile(r"You are the (.+?) in a cross-functional product meeting")
_POINT = re.compile(r"^(P\d+) \(([^,]+), [^)]*\): \"(.*)\"$", re.M)


def _clip(words: str, n: int = 60) -> str:
    one = " ".join(str(words or "").split())
    return one if len(one) <= n else one[: n - 1].rstrip() + "…"


def scripted_reply(prompt: str, system: str) -> Optional[str]:
    """The scripted engine's deterministic panel (scripted_engine.ScriptedChatAdapter): the
    routing line, a seat's direct answer, each phase's turn responding to every point, the
    synthesis marking the person's decisions, and a PRD with its readiness line. None for a
    prompt that is not a meeting's."""
    prompt, system = prompt or "", system or ""
    if ROUTE_MARK in prompt:
        said = prompt.split("said", 1)[1].split("The seats at the table:", 1)[0].lower()
        words = set(re.findall(r"[a-z]{4,}", said))
        best, score = None, -1
        for key, title, lens in re.findall(r"^- ([^:\n]+): ([^—\n]+) — (.*)$", prompt, re.M):
            s = len(words & set(re.findall(r"[a-z]{4,}", f"{title} {lens}".lower())))
            if s > score:
                best, score = key.strip(), s
        return f"SEAT: {best or 'pm'}"
    if REPLY_MARK in prompt:
        asked = prompt.split(REPLY_MARK, 1)[1]
        m = re.search(r"\): \"(.*)\"\n", asked)
        point = m.group(1) if m else ""
        seat = (_SEAT_SYSTEM.search(system) or [None, "seat"])[1]
        first = (f"Direct answer: yes — {_clip(point, 80)} is in scope, and here is how. "
                 if "?" in point else "")
        return (f"{first}On your point \"{_clip(point)}\": I agree, as the {seat}. "
                "The panel will adjust the plan to it.")
    points = _POINT.findall(prompt.split(PERSON_MARK, 1)[1]) if PERSON_MARK in prompt else []
    responses = "\n".join(f"- On {label} ({_clip(body, 40)}): agreed, we adjust the plan to it."
                          for label, _kind, body in points)
    if "Facilitator" in system and "CONVERGED OUTPUT" in prompt:
        decisions = "\n".join(f"- {_clip(body, 80)} {FROM_YOU[:-1]}: {label}]"
                              for label, _kind, body in points) or "- Ship the smallest slice first."
        return ("(1) Agreed problem and goals: the brief as asked.\n"
                "(2) Requirements: reconciled across the seats.\n"
                f"(3) Decisions:\n{decisions}\n"
                "(4) Open questions: none.")
    if "Facilitator" in system and "write the complete PRD" in prompt:
        mine = "\n".join(f"- {_clip(body, 80)} ({label}) {FROM_YOU}" for label, _kind, body in points)
        return ("# PRD\n\n## Summary\nThe feature as the panel agreed it.\n\n"
                + (f"## Decisions from you\n{mine}\n\n" if mine else "")
                + "## Acceptance Criteria\n- The feature does what the brief asks.\n\n"
                "BUILD READINESS: READY")
    m = _SEAT_SYSTEM.search(system)
    if m:
        return (f"**{m.group(1)}**\n\n- Priority: keep it small and testable.\n"
                + (responses + "\n" if responses else "")
                + '\nGIST: {"headline": "' + m.group(1) + ' view", "points": ["Keep it small"]}')
    return None
