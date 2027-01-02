"""THE BUILD CONVERSATION (stream build-chat): talk to the agent while it builds.

While a build runs, the person watching it can ask the building agent a question ("why did you
choose X?", "what are you doing now?") and get a real answer, and give it guidance and get back
"here's how I'll apply it". One thread per code-task run (`build_conversation_messages`), which
people and agents both write to:

    question     a person asks                 → agent_reply/answer      (the agent's answer)
    guidance     a person redirects the build  → agent_reply/will_apply  "I'll apply this at
                                                                          <stage>: <how>"
                                                → agent_reply/applied    "Applied: <what changed>"

ANSWERS COME FROM THE ONE AGENT TURN (BOSSAPP-759), not a second decision engine. The API opens a
turn on the build's subject (`code_task:<run>`) in `discuss` mode; the router answers it in one
tool-less call from the build's record (turn_subject, subject_answer), which for a running build
now holds its live record: the stage it is at, its plan, its recent turns and the files changed
so far (`live_facts`). The turn's answer lands here (`after_agent_turn`). Any engine answers it;
the scripted engine plays it in tests.

GUIDANCE IS ACKNOWLEDGED WITH INTENT. `queue_guidance` (the one steer path) records the guidance
here and the agent replies at once with the stage that will read it (`next_reader`); the API then
asks the agent how it will apply it, and that plan replaces the first words. When the stage reads
it (`guidance_read`, from take_pending_guidance) the agent says so, and when the pass that read it
ends (`guidance_applied`) it says what changed, with the files.

STATELESS. Everything is a row. A reply is `thinking` until its answer lands; it names the agent
turn producing it (`turn_id`, agent_chat_turns), so any API instance reading the thread finishes a
reply another one started (`reconcile`) — a turn whose process died is failed in words, never a
dot that thinks forever.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Iterable, Optional

from sqlalchemy import text

log = logging.getLogger(__name__)

KINDS = ("question", "guidance", "agent_reply")
INTENTS = ("answer", "will_apply", "applied")
TERMINAL = ("completed", "failed", "cancelled")
#: A reply still thinking after this long, with no live turn behind it, has stopped.
STALE_MINUTES = 15
#: How a build's thread is keyed for the one agent turn: its own conversation about the build,
#: beside (never inside) a person's Ask BOSS thread about it (which is keyed on the bare run id).
SUBJECT_PREFIX = "code_task:"

#: What a person reads for the stage a build is at (the pipeline's phases).
STAGE_WORDS = {
    "queued": "waiting to start",
    "provisioning": "setting up its workspace",
    "design": "planning",
    "write_tests": "writing the tests",
    "implement": "writing the code",
    "solo": "writing the code",
    "run_tests": "running the tests",
    "check_tests": "checking the tests",
    "test_arbitration": "checking the tests",
    "serve_check": "checking the app starts",
    "review_panel": "in review",
    "review_code": "in review",
    "iac_verify": "checking the infrastructure",
    "fixture_repair": "fixing a test fixture",
    "waiting_for_ci": "waiting for CI",
    "opening_pr": "opening the pull request",
}
#: Phases before the implementer first runs: guidance given now is read when it starts.
_BEFORE_IMPLEMENT = frozenset({"queued", "provisioning", "design", "write_tests", "coding",
                               "standards", "spec", "plan", "review_plan", "workspace"})


def _json(value: Any, default: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value or "null") or default
        except ValueError:
            return default
    return value if value is not None else default


def _iso(value: Any) -> Any:
    return value.isoformat() if hasattr(value, "isoformat") else value


def stage_words(phase: Optional[str]) -> str:
    phase = str(phase or "").strip()
    return STAGE_WORDS.get(phase, phase.replace("_", " ") or "starting")


def _run(c: Any, run_id: str) -> Optional[dict[str, Any]]:
    row = c.execute(text(
        "SELECT id, project_id, title, status, phase, state, finalize_ctx, spec, "
        "pull_request_url, created_at, updated_at FROM code_task_runs WHERE id = :r"),
        {"r": run_id}).mappings().first()
    if row is None:
        return None
    out = dict(row)
    out["state"] = _json(out.get("state"), {})
    out["finalize_ctx"] = _json(out.get("finalize_ctx"), {})
    out["spec"] = _json(out.get("spec"), {})
    return out


def is_live(run: dict[str, Any]) -> bool:
    return str(run.get("status") or "").lower() not in TERMINAL


def next_reader(run: dict[str, Any]) -> dict[str, Any]:
    """Which stage reads guidance given NOW, in words a first-time user follows.

    Guidance is folded into the implementer's prompt at each implement pass
    (governed_code_task_service.take_pending_guidance): the first one, or a fix round."""
    fctx = run.get("finalize_ctx") or {}
    if not is_live(run):
        return {"stage": None, "words": f"nothing: this build has {run.get('status')}"}
    if fctx.get("past_last_stage_boundary"):
        return {"stage": None,
                "words": "nothing in this build: it has passed its last stage and is opening "
                         "its pull request, so retry it with this as the fix note"}
    phase = str(run.get("phase") or "queued")
    if phase in _BEFORE_IMPLEMENT:
        return {"stage": "implement", "words": "the `implement` stage, when I start writing the code"}
    return {"stage": "implement",
            "words": "the next `implement` pass, when the tests or the review send the code back "
                     "for a fix round"}


def _changed_files(run: dict[str, Any]) -> list[str]:
    state = run.get("state") or {}
    files: list[str] = []
    for key in ("impl_files", "test_files", "files"):
        for path in state.get(key) or []:
            if isinstance(path, str) and path and path not in files:
                files.append(path)
    return files


def _guidance_items(run: dict[str, Any]) -> tuple[list[dict], list[dict]]:
    fctx = run.get("finalize_ctx") or {}
    return (list(fctx.get("pending_guidance") or []), list(fctx.get("applied_guidance") or []))


def live_facts(c: Any, project_id: str, run_id: str) -> dict[str, Any]:
    """A RUNNING build's live record, as facts for its subject block (turn_subject): what it is
    doing now, its plan, its recent turns, the files it has changed and the guidance it holds.
    Empty for a finished build (its record is the ordinary one) or one not in this project."""
    try:
        with c.begin_nested():
            run = _run(c, run_id)
            if run is None or str(run["project_id"]) != str(project_id) or not is_live(run):
                return {}
            turns = [dict(r) for r in c.execute(text(
                "SELECT stage, direction, tool_name, left(coalesce(content, ''), 120) AS content "
                "FROM agent_turns WHERE code_task_run_id = :r AND direction IN "
                "('tool_call', 'completion') ORDER BY created_at DESC, turn_index DESC LIMIT 8"),
                {"r": run_id}).mappings()]
    except Exception as exc:  # noqa: BLE001 — evidence is an aid, never the turn's failure
        log.info("build conversation: live facts unread (%s)", type(exc).__name__)
        return {}
    facts: dict[str, Any] = {
        "now": f"{stage_words(run.get('phase'))} (the `{run.get('phase') or 'queued'}` stage)"}
    design = (run.get("state") or {}).get("design") or {}
    plan = str(design.get("plan") or "").strip() if isinstance(design, dict) else ""
    if plan:
        facts["plan"] = plan
    if turns:
        facts["recent turns"] = "; ".join(
            f"{t.get('stage') or '?'}: {t.get('tool_name') or t.get('direction')}"
            + (f" {' '.join(str(t.get('content') or '').split())[:80]}"
               if t.get("tool_name") else "")
            for t in reversed(turns))
    files = _changed_files(run)
    facts["changed files"] = ", ".join(f"`{f}`" for f in files[:30]) if files else "none yet"
    pending, applied = _guidance_items(run)
    if pending or applied:
        facts["guidance"] = "; ".join(
            [f"waiting for {next_reader(run)['stage'] or 'a stage'}: {i.get('text', '')[:200]}"
             for i in pending]
            + [f"read at {i.get('applied_stage') or '?'}: {i.get('text', '')[:200]}"
               for i in applied[-5:]])
    return facts


# ── references ───────────────────────────────────────────────────────────────────────────────

_TICKED = re.compile(r"`([^`\n]{1,200})`")
_PATHLIKE = re.compile(r"^[\w.\-/@]+\.[A-Za-z0-9]{1,8}$|^[\w.\-@]+/[\w.\-/@]+$")


def references(reply: str, *, files: Iterable[str] = (), plan: str = "") -> list[dict[str, Any]]:
    """What an answer points at, so the console can open it: files (the build's own changed
    files, and any path the reply writes in backticks that the plan or the files name) and
    stages. Deterministic, the same for every engine."""
    known = [f for f in files if f]
    body = str(reply or "")
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def add(kind: str, value: str, **extra: Any) -> None:
        if (kind, value) not in seen:
            seen.add((kind, value))
            out.append({"kind": kind, ("path" if kind == "file" else "name"): value, **extra})

    for path in known:
        if path in body:
            add("file", path, changed=True)
    for token in _TICKED.findall(body):
        token = token.strip()
        if token in STAGE_WORDS:
            add("stage", token)
        elif _PATHLIKE.match(token) and (token in known or token in plan):
            add("file", token, changed=token in known)
    return out[:12]


# ── the rows ─────────────────────────────────────────────────────────────────────────────────

def _view(row: Any) -> dict[str, Any]:
    r = dict(row)
    return {"id": int(r["id"]), "run_id": r["run_id"], "kind": r["kind"],
            "intent": r["intent"] or None, "author": r["author"],
            "author_kind": r["author_kind"], "body": r["body"], "status": r["status"],
            "reply_to": int(r["reply_to"]) if r.get("reply_to") is not None else None,
            "stage": r.get("stage"), "via": r.get("via"), "refs": _json(r.get("refs"), []),
            "meta": _json(r.get("meta"), {}), "created_at": _iso(r["created_at"]),
            "updated_at": _iso(r["updated_at"])}


def post(c: Any, *, project_id: str, run_id: str, kind: str, body: str, author: str,
         author_kind: str = "human", intent: str = "", status: str = "done",
         reply_to: Optional[int] = None, stage: Optional[str] = None,
         turn_id: Optional[str] = None, via: str = "build_chat",
         refs: Optional[list] = None, meta: Optional[dict] = None) -> Optional[dict[str, Any]]:
    """Write one message. A second reply of the same intent to the same message is not written
    (two instances finishing one reply): None, and the first stands."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    if intent and intent not in INTENTS:
        raise ValueError(f"intent must be one of {INTENTS}")
    row = c.execute(text(
        "INSERT INTO build_conversation_messages (project_id, run_id, kind, intent, author, "
        "author_kind, body, status, reply_to, stage, turn_id, via, refs, meta) VALUES (:p, :r, "
        ":k, :i, :a, :ak, :b, :s, :rt, :st, :t, :v, CAST(:refs AS JSONB), CAST(:meta AS JSONB)) "
        "ON CONFLICT (reply_to, intent) WHERE kind = 'agent_reply' DO NOTHING RETURNING *"),
        {"p": project_id, "r": run_id, "k": kind, "i": intent, "a": author[:200],
         "ak": author_kind, "b": str(body or "")[:8000], "s": status, "rt": reply_to,
         "st": stage, "t": turn_id, "v": via, "refs": json.dumps(refs or []),
         "meta": json.dumps(meta or {})}).mappings().first()
    return _view(row) if row is not None else None


def _reply(c: Any, reply_to: int, intent: str) -> Optional[dict[str, Any]]:
    row = c.execute(text(
        "SELECT * FROM build_conversation_messages WHERE reply_to = :m AND intent = :i AND "
        "kind = 'agent_reply'"), {"m": reply_to, "i": intent}).mappings().first()
    return _view(row) if row is not None else None


def _update(c: Any, message_id: int, **fields: Any) -> None:
    sets, params = [], {"id": message_id}
    for key, value in fields.items():
        if key in ("refs", "meta"):
            sets.append(f"{key} = CAST(:{key} AS JSONB)")
            params[key] = json.dumps(value)
        else:
            sets.append(f"{key} = :{key}")
            params[key] = value
    c.execute(text(f"UPDATE build_conversation_messages SET {', '.join(sets)}, updated_at = now() "
                   "WHERE id = :id"), params)


def builder_name(c: Any, run: dict[str, Any]) -> str:
    """Who is building, as the cockpit names them (agent_reference)."""
    try:
        from .agent_reference import agent_display

        fctx = run.get("finalize_ctx") or {}
        with c.begin_nested():
            return str(agent_display(c, run["project_id"],
                                     fctx.get("builder_name") or fctx.get("agent"))["name"]
                       or "The builder")
    except Exception:  # noqa: BLE001 — a name is a courtesy
        return "The builder"


# ── a question ───────────────────────────────────────────────────────────────────────────────

def ask(c: Any, *, project_id: str, run_id: str, question: str, actor: str,
        via: str = "build_chat") -> dict[str, Any]:
    """A person's question, and the agent's reply to it, `thinking` until the turn answers."""
    run = _run(c, run_id)
    if run is None or str(run["project_id"]) != str(project_id):
        raise LookupError(f"There is no build {run_id} in this project.")
    words = " ".join(str(question or "").split())
    if not words:
        raise ValueError("Write a question first.")
    q = post(c, project_id=project_id, run_id=run_id, kind="question", body=words[:4000],
             author=actor, via=via, stage=run.get("phase"))
    reply = post(c, project_id=project_id, run_id=run_id, kind="agent_reply", intent="answer",
                 body="", author=builder_name(c, run), author_kind="agent", status="thinking",
                 reply_to=q["id"], stage=run.get("phase"), via=via)
    return {"question": q, "reply": reply}


def note_turn(c: Any, reply_id: int, turn_id: Optional[str]) -> None:
    """The agent turn producing a reply, so any instance can finish it."""
    if turn_id:
        _update(c, reply_id, turn_id=str(turn_id))


def land(c: Any, reply_id: int, answer: str, *, ok: bool = True) -> Optional[dict[str, Any]]:
    """An answer reaches its reply: the words, what they point at, done (or failed, in words).
    Only a reply still thinking is landed — the first answer stands."""
    row = c.execute(text("SELECT * FROM build_conversation_messages WHERE id = :id FOR UPDATE"),
                    {"id": reply_id}).mappings().first()
    if row is None:
        return None
    reply = _view(row)
    if reply["status"] != "thinking":
        return reply
    run = _run(c, reply["run_id"]) or {}
    design = ((run.get("state") or {}).get("design") or {})
    plan = str(design.get("plan") or "") if isinstance(design, dict) else ""
    words = str(answer or "").strip()
    meta = dict(reply["meta"] or {})
    if reply["intent"] == "will_apply":
        lead = meta.get("lead") or "I'll apply this."
        if ok and words:
            words = f"{lead.rstrip('.').rstrip(':')}: {words}"
        else:
            words, ok = meta.get("default") or lead, True
    if not words:
        words, ok = "I could not answer that just now. Ask again in a moment.", False
    _update(c, reply_id, body=words[:8000], status="done" if ok else "failed",
            refs=references(words, files=_changed_files(run), plan=plan))
    row = c.execute(text("SELECT * FROM build_conversation_messages WHERE id = :id"),
                    {"id": reply_id}).mappings().first()
    return _view(row)


# ── guidance ─────────────────────────────────────────────────────────────────────────────────

def guidance_queued(c: Any, *, project_id: str, run_id: str, entry: dict[str, Any],
                    via: str = "steer") -> dict[str, Any]:
    """Guidance was queued on a running build (change_review.queue_guidance): it goes in the
    thread, and the agent answers at once with the stage that will read it. Returns the entry
    with `conversation_id` (the guidance message), so the stage that reads it can answer it."""
    run = _run(c, run_id)
    if run is None:
        return entry
    g = post(c, project_id=project_id, run_id=run_id, kind="guidance",
             body=str(entry.get("text") or "")[:4000], author=str(entry.get("actor") or "someone"),
             via=via, stage=run.get("phase"))
    reader = next_reader(run)
    lead = f"I'll apply this at {reader['words']}"
    default = (f"{lead}: it goes into my instructions for that pass as your direction, and it "
               "wins wherever it conflicts with the brief.") if reader["stage"] else (
        f"This build will not read it: {reader['words']}.")
    post(c, project_id=project_id, run_id=run_id, kind="agent_reply", intent="will_apply",
         body=default, author=builder_name(c, run), author_kind="agent", reply_to=g["id"],
         stage=reader["stage"], via=via, meta={"lead": lead, "default": default,
                                               "reads_at": reader["stage"]})
    return {**entry, "conversation_id": g["id"]}


def plan_question(guidance: str, reader_words: str) -> str:
    """What the agent is asked to say how it will apply guidance (the one agent turn)."""
    return ("The person watching this build just gave it this guidance: "
            f"\"{' '.join(str(guidance).split())[:1500]}\". It will be read at {reader_words}. "
            "In one or two sentences, say how you will apply it: which files or steps you will "
            "change and how. It has not been applied yet.")


def ack_reply(c: Any, guidance_id: int) -> Optional[dict[str, Any]]:
    return _reply(c, guidance_id, "will_apply")


def start_thinking(c: Any, reply_id: int, turn_id: Optional[str]) -> None:
    """A reply whose words an agent turn is now writing (the will_apply plan)."""
    _update(c, reply_id, status="thinking", **({"turn_id": str(turn_id)} if turn_id else {}))


def _ids(items: Iterable[dict[str, Any]]) -> list[int]:
    out = []
    for item in items or []:
        try:
            out.append(int(item.get("conversation_id")))
        except (TypeError, ValueError):
            continue
    return out


def guidance_read(c: Any, run_id: str, items: list[dict[str, Any]], stage: str) -> None:
    """A stage read the guidance (take_pending_guidance): the agent says it is applying it."""
    ids = _ids(items)
    if not ids:
        return
    run = _run(c, run_id)
    if run is None:
        return
    who = builder_name(c, run)
    for gid in ids:
        post(c, project_id=run["project_id"], run_id=run_id, kind="agent_reply",
             intent="applied", body=f"Applying it now, in the `{stage}` stage.",
             author=who, author_kind="agent", status="thinking", reply_to=gid, stage=stage,
             via="steer")


def guidance_applied(c: Any, run_id: str, items: list[dict[str, Any]], stage: str,
                     files: Iterable[str] = (), commit: Optional[str] = None) -> None:
    """The pass that read the guidance ended: the agent says what changed, with the files."""
    ids = _ids(items)
    if not ids:
        return
    run = _run(c, run_id)
    if run is None:
        return
    changed = [f for f in files if isinstance(f, str) and f][:40]
    shown = ", ".join(f"`{f}`" for f in changed[:8]) + (
        f" and {len(changed) - 8} more" if len(changed) > 8 else "")
    body = (f"Applied in the `{stage}` stage. The change now touches {shown}."
            if changed else f"Applied in the `{stage}` stage; no file changed in that pass.")
    refs = [{"kind": "file", "path": f, "changed": True} for f in changed[:12]]
    meta = {"files": changed, **({"commit": commit} if commit else {})}
    who = builder_name(c, run)
    for gid in ids:
        existing = _reply(c, gid, "applied")
        if existing is None:
            post(c, project_id=run["project_id"], run_id=run_id, kind="agent_reply",
                 intent="applied", body=body, author=who, author_kind="agent", reply_to=gid,
                 stage=stage, via="steer", refs=refs, meta=meta)
        else:
            _update(c, existing["id"], body=body, status="done", refs=refs, meta=meta,
                    stage=stage)


# ── the Ask BOSS handoff and the one agent turn's landing ───────────────────────────────────

def after_agent_turn(c: Any, *, project_id: str, actor: str, external_ref: Optional[str],
                     context: Optional[dict[str, Any]], question: str,
                     reply: str) -> Optional[dict[str, Any]]:
    """Called by the one agent turn (AgentService.answer_turn) once its reply exists.

    * A turn the build conversation started (context `build_chat_reply_id`): its answer lands
      in the thread.
    * An Ask BOSS turn about a RUNNING build (a thread keyed on its bare run id): the question
      and the answer are posted into the build's conversation too, so everyone watching the
      build sees them, and the answer links to it.
    Returns {run_id, message_id} when the turn is now in a build's conversation."""
    ctx = context or {}
    rid = ctx.get("build_chat_reply_id")
    if rid:
        landed = land(c, int(rid), reply)
        return {"run_id": landed["run_id"], "message_id": landed["id"]} if landed else None
    ref = str(external_ref or "").strip()
    if not ref.startswith("crun_"):
        return None
    run = _run(c, ref)
    if run is None or str(run["project_id"]) != str(project_id) or not is_live(run):
        return None
    words = " ".join(str(question or "").split())
    if not words or not str(reply or "").strip():
        return None
    q = post(c, project_id=project_id, run_id=ref, kind="question", body=words[:4000],
             author=actor, via="ask_boss", stage=run.get("phase"))
    a = post(c, project_id=project_id, run_id=ref, kind="agent_reply", intent="answer",
             body="", author=builder_name(c, run), author_kind="agent", status="thinking",
             reply_to=q["id"], stage=run.get("phase"), via="ask_boss")
    if a is not None:
        land(c, a["id"], reply)
    return {"run_id": ref, "message_id": q["id"]}


# ── the thread, read by any instance ─────────────────────────────────────────────────────────

def _turn_outcome(c: Any, turn_id: str) -> Optional[tuple[bool, str]]:
    """(ok, words) for a finished agent turn, or None while it still runs."""
    from . import chat_turns

    turn = chat_turns.read(c, turn_id)
    if turn is None:
        return False, "The agent's turn was lost before it answered. Ask again."
    if turn["status"] == "done":
        return True, str((turn.get("result") or {}).get("reply") or "")
    if turn["status"] == "failed":
        return False, f"I could not answer: {turn.get('error') or 'the turn failed'}."
    return None


def reconcile(c: Any, project_id: str, run_id: str) -> int:
    """Finish what another instance, or a process that died, left thinking. Idempotent."""
    changed = 0
    run = _run(c, run_id)
    if run is None:
        return 0
    thinking = [dict(r) for r in c.execute(text(
        "SELECT id, intent, turn_id, reply_to, stage, "
        "now() - updated_at > make_interval(mins => :m) AS stale "
        "FROM build_conversation_messages WHERE run_id = :r AND status = 'thinking' ORDER BY id"),
        {"r": run_id, "m": STALE_MINUTES}).mappings()]
    for row in thinking:
        if row["turn_id"]:
            try:
                with c.begin_nested():
                    outcome = _turn_outcome(c, row["turn_id"])
            except Exception:  # noqa: BLE001 — a read that fails leaves it for the next one
                log.info("build conversation: turn %s unread", row["turn_id"], exc_info=True)
                continue
            if outcome is not None:
                land(c, int(row["id"]), outcome[1], ok=outcome[0])
                changed += 1
            continue
        if row["intent"] == "applied" and not is_live(run):
            _update(c, int(row["id"]), status="failed",
                    body=f"Read at `{row['stage']}`, but the build {run['status']} before "
                         "that pass finished.")
            changed += 1
        elif row["stale"]:
            land(c, int(row["id"]), "", ok=False)
            changed += 1
    if not is_live(run):
        # GUIDANCE NO STAGE READ: said, with the way to give it to a finished build.
        unread = [dict(r) for r in c.execute(text(
            "SELECT g.id FROM build_conversation_messages g WHERE g.run_id = :r AND "
            "g.kind = 'guidance' AND NOT EXISTS (SELECT 1 FROM build_conversation_messages a "
            "WHERE a.reply_to = g.id AND a.intent = 'applied')"), {"r": run_id}).mappings()]
        read = set(_ids((run.get("finalize_ctx") or {}).get("applied_guidance") or []))
        for row in unread:
            if int(row["id"]) in read:
                continue
            post(c, project_id=project_id, run_id=run_id, kind="agent_reply", intent="applied",
                 body=f"Not applied: the build {run['status']} before any stage read it. Retry "
                      "it with this guidance as the fix note.",
                 author=builder_name(c, run), author_kind="agent", status="failed",
                 reply_to=int(row["id"]), via="steer",
                 meta={"retry": {"method": "POST", "href": f"/v1/code-tasks/{run_id}/retry"}})
            changed += 1
    return changed


def thread(c: Any, project_id: str, run_id: str, *, after: int = 0) -> dict[str, Any]:
    """The build's conversation: its messages (oldest first), whether the agent is thinking, and
    what guidance given now would be read by."""
    run = _run(c, run_id)
    if run is None or str(run["project_id"]) != str(project_id):
        raise LookupError(f"There is no build {run_id} in this project.")
    reconcile(c, project_id, run_id)
    rows = [_view(r) for r in c.execute(text(
        "SELECT * FROM build_conversation_messages WHERE run_id = :r AND id > :a ORDER BY id"),
        {"r": run_id, "a": int(after or 0)}).mappings()]
    spec = run.get("spec") or {}
    fctx = run.get("finalize_ctx") or {}
    return {
        "run_id": run_id, "project_id": project_id, "status": run["status"],
        "phase": run.get("phase"), "stage_words": stage_words(run.get("phase")),
        "live": is_live(run), "reads_guidance_at": next_reader(run),
        "builder": builder_name(c, run), "pull_request_url": run.get("pull_request_url"),
        "repo": "/".join(p for p in (str(spec.get("owner") or ""), str(spec.get("repo") or ""))
                         if p) or None,
        "branch": fctx.get("branch") or spec.get("branch") or None,
        "thinking": any(m["status"] == "thinking" for m in rows),
        "messages": rows,
    }
