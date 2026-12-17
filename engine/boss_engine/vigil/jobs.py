"""Vigil's agent work, run on the WORKER and never inside a step lease or an HTTP request.

THE RULE (laptop re-test of #546, N-1 and N-2). Long agent work used to run synchronously:
inside the ``vigil.root_cause`` workflow step (a Codex root cause outlived the step's lease, the
runner retried the step ~11 times and every retry re-ran and re-spent all three root causes,
minting report v3…v11), and inside HTTP requests (Draft with BOSS / import / Investigate held a
database transaction for ten minutes, then the gateway answered 502). Now:

- ``admit`` STARTS an agent run on the worker (BOSS's agent-run worker path, ``agent_steps.run(
  on_worker=True)``), in its OWN short transaction, committed at once, and returns its id. Each
  run carries an idempotency ``key`` (``agent_step.vigil_key``): asking for the same key again
  returns the run already admitted, in flight or finished — a retried step never starts it again.
- ``state`` reads how a run stands (pending, or ended with its ``Answer``) from its row.
- The workflow steps (``vigil.validate``, ``vigil.root_cause``) admit what they need and WAIT
  (``CapabilityWaitError``) until every run has ended; no agent work runs while the step's lease
  is held, and each wait is a short tick.
- HTTP routes answer 202 with the run id; the work finishes on the worker, and
  ``on_agent_run_settled`` (agent_run_worker's after-commit hook) completes what the run was
  for — a health-skill proposal, an on-demand root-cause card — in its own transaction.

THE FINAL-ANSWER TURN. A run that ended without the fields it was asked for (it ran out of steps
reading a large result, or stopped mid-investigation) gets ONE follow-up run keyed
``<key>:final`` that is told to answer now with what it found; only if that also gives nothing
is the result "no answer", with the reason and the partial findings.
"""
from __future__ import annotations

import dataclasses
import json
from typing import Any, Callable, Mapping, Optional, Sequence

from .agents import Answer

#: How an agent run that is still going is waited on by a workflow step.
WAIT_SECONDS = 45
#: Agent runs in these states have ended.
ENDED = ("completed", "failed", "cancelled", "rolled_back", "denied", "stopped", "drained")
#: A Vigil agent gets this many tool steps; the follow-up final-answer run gets FINAL_STEPS.
FINAL_STEPS = 2


def _jsonb(v: Any) -> Any:
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return {}
    return v or {}


def find(connection: Any, project_id: str, key: str) -> Optional[dict[str, Any]]:
    """The agent run admitted under ``key`` (the newest), or None."""
    from sqlalchemy import text

    row = connection.execute(text(
        "SELECT id, status, output_text, usage, finalize_ctx, error, updated_at FROM agent_runs "
        "WHERE project_id = :p AND finalize_ctx->'agent_step'->>'vigil_key' = :k "
        "ORDER BY created_at DESC LIMIT 1"), {"p": project_id, "k": key}).mappings().first()
    return dict(row) if row else None


def lock(connection: Any, project_id: str, name: str) -> None:
    """Serialize everyone working on ``name`` in this project until the transaction ends (a
    transaction-scoped advisory lock; nothing to release, nothing held past the commit)."""
    from sqlalchemy import text

    if getattr(getattr(connection, "dialect", None), "name", "") != "postgresql":
        return
    connection.execute(text("SELECT pg_advisory_xact_lock(hashtext(:n))"),
                       {"n": f"vigil.job:{project_id}|{name}"})


class EngineBusy(Exception):
    """Every slot of this engine is taken by other Vigil agent runs: nothing was started; try
    again later (a workflow step waits, a person is told)."""

    def __init__(self, engine: str, slots: int, busy: int):
        super().__init__(f"the {engine} engine is running {busy} Vigil agent run(s), its limit "
                         f"at once ({slots}); this one starts when one ends")
        self.engine, self.slots, self.busy = engine, slots, busy


#: The advisory-lock namespace of the per-engine agent slots (two-int form: key, engine hash).
ENGINE_SLOT_KEY = 0x56474D   # "VGM"
#: A run still "in flight" after this long holds no slot (a run a dead worker left behind).
SLOT_STALE_HOURS = 3


def take_engine_slot(connection: Any, project_id: str, engine: str) -> None:
    """THE INSTALL-WIDE ENGINE BUDGET (#549 re-test, like the CPU slots): at most
    ``settings.agent_slots(engine)`` Vigil agent runs of one engine are in flight at once —
    validator, root cause and skill author alike. Counted under a transaction-scoped advisory
    lock on the engine, in the admitting transaction, so the count and the start are one step;
    raises EngineBusy when every slot is taken."""
    from sqlalchemy import text

    from . import settings_store
    from .settings import agent_slots

    if getattr(getattr(connection, "dialect", None), "name", "") != "postgresql":
        return
    name = str(engine or "").strip().lower()
    connection.execute(text("SELECT pg_advisory_xact_lock(:k, hashtext(:e))"),
                       {"k": ENGINE_SLOT_KEY, "e": name})
    org = connection.execute(text(
        "SELECT w.org_id FROM projects p JOIN workspaces w ON w.id = p.workspace_id "
        "WHERE p.id = :p"), {"p": project_id}).scalar()
    try:
        slots = agent_slots(settings_store.resolved(connection, str(org)), name) if org \
            else agent_slots(settings_store.to_settings({}), name)
    except Exception:  # noqa: BLE001 — unreadable settings: the engine's default
        from .settings import VigilSettings

        slots = agent_slots(VigilSettings(), name)
    busy = int(connection.execute(text(
        "SELECT count(*) FROM agent_runs WHERE finalize_ctx->'agent_step'->>'vigil_key' IS NOT "
        "NULL AND lower(finalize_ctx->'agent_step'->'engine_pin'->>'engine') = :e "
        "AND NOT (status = ANY(:ended)) AND created_at > now() - make_interval(hours => :h)"),
        {"e": name, "ended": list(ENDED), "h": SLOT_STALE_HOURS}).scalar() or 0)
    if busy >= slots:
        raise EngineBusy(name, slots, busy)


def newest_base(connection: Any, project_id: str, prefix: str) -> Optional[dict[str, Any]]:
    """The newest agent run whose key starts with ``prefix`` and is not a final-answer
    follow-up (``<key>:final``), or None."""
    from sqlalchemy import text

    row = connection.execute(text(
        "SELECT id, status, finalize_ctx->'agent_step'->>'vigil_key' AS vigil_key "
        "FROM agent_runs WHERE project_id = :p "
        "AND starts_with(finalize_ctx->'agent_step'->>'vigil_key', :k) "
        "AND NOT (finalize_ctx->'agent_step'->>'vigil_key') LIKE :fin "
        "ORDER BY created_at DESC LIMIT 1"),
        {"p": project_id, "k": prefix, "fin": "%:final"}).mappings().first()
    return dict(row) if row else None


def admit(connection: Any, app_settings: Any, project_id: str, *, key: str, role: str,
          engine: str, model: str, ask: str, facts: Optional[Mapping[str, Any]] = None,
          produces: Sequence[str] = (), skills: Sequence[str] = (), max_steps: int = 12,
          job: Optional[Mapping[str, Any]] = None, actor: str = "vigil",
          lock_name: str = "", reuse: Optional[Callable[[Any], Optional[str]]] = None,
          max_usd: Optional[float] = None, kg_scope: Optional[Sequence[str]] = None) -> str:
    """Start (or find) the agent run for ``key`` on the worker; returns its id. Runs in its own
    transaction, committed before returning: the caller's transaction never holds agent work,
    and a caller that then rolls back (a waiting step) does not lose the admission.

    Two admits of the same key never start two runs: the find-then-start runs under an advisory
    lock on (project, ``lock_name`` or ``key``), so the second waits for the first's commit and
    then finds its run. ``reuse`` (under the same lock) may name a run to return instead of
    starting one — Investigate's "one in flight per problem"."""
    from ..services import agent_steps
    from . import agents
    from .engines import refuse_real_in_tests

    if not str(engine or "").strip():
        raise agents.AgentError(f"no engine is set for the Vigil {role.replace('_', ' ')}")
    refuse_real_in_tests(engine, role)
    engine_db = getattr(connection, "engine", None)
    own_ctx = engine_db.begin() if engine_db is not None else _Same(connection)
    with own_ctx as own:
        lock(own, project_id, lock_name or key)
        if reuse is not None:
            reused = reuse(own)
            if reused:
                return str(reused)
        found = find(own, project_id, key)
        if found is not None:
            return str(found["id"])
        take_engine_slot(own, project_id, engine)
        role_key = agents.ensure_role(own, project_id, role, actor=actor, skills=skills)
        scope_skills: Optional[list[str]] = None
        if role in agents.READ_ONLY_ROLES:
            scope_skills = agents.task_scoped_skills(agent_steps.held_skills(
                own, app_settings, project_id, role_key), skills)
        trusted = {k: v for k, v in (facts or {}).items() if k not in agents.UNTRUSTED_FACTS}
        untrusted = {k: v for k, v in (facts or {}).items() if k in agents.UNTRUSTED_FACTS}
        # WHO THE RUN ACTS FOR (#549 re-test P-1). A request (Investigate, Draft with BOSS)
        # carries its person; a workflow step or an after-commit hook on the worker carries
        # nobody, so the run's own authority is entered: the person who pressed Run now, the
        # schedule's standing grant, or the first run's identity for a final-answer turn.
        from ..identity import lineage

        who = None if lineage.current() is not None else acting_for_key(own, project_id, key)
        import contextlib

        try:
            with (lineage.acting(who) if who is not None else contextlib.nullcontext()):
                got = agent_steps.run(
                    own, app_settings, project_id,
                    instructions=(f"{agents.MARK} {ask}\n\n{budget_note(max_steps)} End with ONE "
                                  f"JSON object holding the outcome and these fields: "
                                  f"{', '.join(produces) or 'reason'}."
                                  + agents.reference_block(untrusted)),
                    role_key=role_key, actor=actor,
                    context={f"vigil_{k}": v for k, v in trusted.items()},
                    max_steps=max_steps, produces=list(produces), skills=scope_skills,
                    # No workflow_run_id: the run is not held on the workflow's row (the admit
                    # happens beside the step's transaction, not inside it).
                    route_ref={"step_id": key[:200], "vigil_key": key, "vigil_role": role,
                               **({"vigil_job": dict(job)} if job else {})},
                    engine_pin=agents.engine_pin(role, engine, model),
                    mcp_reads_only=role in agents.READ_ONLY_ROLES,
                    max_usd=max_usd,
                    # The task's facts only: no project memory or knowledge-graph pack, and
                    # knowledge-graph answers cut to the task's own services/signals/regions.
                    memory=False,
                    kg_scope=list(kg_scope) if kg_scope is not None else None,
                    on_worker=True)
        except agent_steps.AgentStepError as error:
            raise agents.AgentError(str(error)) from error
        except lineage.PrincipalRequired:
            raise agents.AgentError(
                "this run acts for nobody: it was not started by a person, and its schedule "
                "has no standing grant (link one by saving the task's schedule while signed "
                "in)") from None
        return str(got.get("agent_run_id") or "")


def acting_for_run(connection: Any, vigil_run_id: str) -> Any:
    """The Acting a Vigil run's agents are admitted under on the worker: Run now / rerun / dry
    run → the person who pressed it (recorded at start, with their grant when their session had
    one, which must still be usable); a scheduled run → its schedule's standing grant, checked
    live (consent.schedule_acting); else the workflow run's own recorded authority. None when
    the run has none (under enforcement the admission is then refused, saying so). Raises
    AgentError when the authority it had has ended."""
    from sqlalchemy import text

    from ..identity import consent, grants
    from ..identity.lineage import Acting
    from .agents import AgentError

    row = connection.execute(text(
        "SELECT tr.trigger, tr.on_behalf_of, tr.grant_id, tr.org_id, tr.workflow_run_id, "
        "wr.dedupe_key, t.schedule_id FROM vigil_task_runs tr "
        "LEFT JOIN workflow_runs wr ON wr.id = tr.workflow_run_id "
        "LEFT JOIN vigil_tasks t ON t.id = tr.task_id "
        "WHERE tr.vigil_run_id = :v ORDER BY tr.created_at DESC LIMIT 1"),
        {"v": vigil_run_id}).mappings().first()
    if row is None:
        return None
    if row["on_behalf_of"]:
        if row["grant_id"] and not grants.usable(grants.load(row["grant_id"], db=connection),
                                                 db=connection):
            raise AgentError("the grant of the person who started this run has ended; "
                             "start the run again")
        if not row["grant_id"]:
            # No grant: the person's own standing in the org is what is acted on — re-checked
            # at every admission (a person removed since pressing Run now is no longer acted for).
            who = grants.principal(connection, str(row["on_behalf_of"]))
            if who is None or not who.active or str(who.org_id) != str(row["org_id"]):
                raise AgentError("the person who started this run is no longer an active "
                                 "member of the organization; start the run again")
        return Acting(principal_id=str(row["on_behalf_of"]), org_id=str(row["org_id"]),
                      grant_id=row["grant_id"] or None)
    if row["trigger"] == "schedule":
        dk = str(row["dedupe_key"] or "")
        sid = dk.split(":")[1] if dk.startswith("schedule:") and dk.count(":") >= 2 else \
            str(row["schedule_id"] or "")
        sched = connection.execute(text("SELECT * FROM workflow_schedules WHERE id = :i"),
                                   {"i": sid}).mappings().first() if sid else None
        if sched is not None:
            try:
                got = consent.schedule_acting(connection, sched)
            except consent.AuthorityLost as lost:
                raise AgentError(f"the task's schedule has no live standing grant "
                                 f"({lost.reason}); renew its authority") from None
            if got is not None:
                return got
    return consent.acting_for_workflow_run(connection, str(row["workflow_run_id"] or ""))


def acting_for_key(connection: Any, project_id: str, key: str) -> Any:
    """The Acting for an admission made where nobody is acting (see ``acting_for_run``): a
    final-answer turn acts for whoever its first run acted for; a Vigil run's agent for that
    run's authority; anything else for nobody."""
    from sqlalchemy import text

    from ..identity import lineage

    import re as _re

    m = _re.search(r"(:final|:fix|:r\d+)$", key)
    suffix = m.group(1) if m else ""
    if suffix:
        first = find(connection, project_id, key[:-len(suffix)])
        if first is not None:
            job = connection.execute(text(
                "SELECT payload, on_behalf_of, grant_id, chain, on_behalf_system FROM jobs "
                "WHERE kind = 'agent.run' AND payload->>'run_id' = :r "
                "ORDER BY created_at DESC LIMIT 1"), {"r": str(first["id"])}).mappings().first()
            if job is not None and job["on_behalf_of"] and not job["on_behalf_system"]:
                got = lineage.acting_for_job(dict(job))
                if got is not None and not got.system and \
                        got.principal_id != lineage.SYSTEM_PRINCIPAL:
                    return got
        return acting_for_key(connection, project_id, key[:-len(suffix)])
    if key.startswith("vr_"):
        return acting_for_run(connection, key.split(":", 1)[0])
    return None


def budget_note(max_steps: int) -> str:
    return (f"YOU HAVE AT MOST {int(max_steps)} TOOL CALLS. Read only what you need; tool "
            "results are short on purpose. When you have used most of them, STOP and answer "
            "with what you have — a partial answer with your reason beats no answer.")


class _Same:
    def __init__(self, c: Any) -> None:
        self.c = c

    def __enter__(self) -> Any:
        return self.c

    def __exit__(self, *exc: Any) -> bool:
        return False


def answer_of_row(row: Mapping[str, Any], produces: Sequence[str], *, engine: str = "",
                  model: str = "") -> Answer:
    """An ended run's Answer (the same reading ``agents`` gives an inline run)."""
    from ..services.agent_steps import declared_outcome
    from . import agents

    summary = str(row.get("output_text") or "")
    obj = agents.answer_of(summary)
    if not any(k in obj for k in produces):
        obj = {**agents.lenient_fields(summary, produces), **obj}
    usage = _jsonb(row.get("usage"))
    fctx = _jsonb(row.get("finalize_ctx"))
    pin = ((fctx.get("agent_step") or {}).get("engine_pin") or {}) if isinstance(fctx, dict) \
        else {}
    oc = declared_outcome(summary)
    answered = any(obj.get(k) not in (None, "") for k in produces) if produces else bool(obj)
    status = str(row.get("status") or "")
    got = {"status": status, "agent_outcome": oc}
    if row.get("error"):
        got["agent_outcome"] = {**oc, "reason": oc.get("reason") or str(row["error"])[:240]}
    reason = str(obj.get("reason") or oc.get("reason") or "")
    micros = usage.get("cost_usd_micros")
    return Answer(fields=obj, outcome=str(oc.get("outcome") or obj.get("outcome") or ""),
                  reason=(reason if answered else agents._why_no_answer(got, summary))[:300],
                  engine=str(pin.get("engine") or engine),
                  model=str(usage.get("model") or pin.get("model") or model or ""),
                  agent_run_id=str(row.get("id") or ""),
                  prompt_tokens=int(usage.get("prompt_tokens") or 0),
                  completion_tokens=int(usage.get("completion_tokens") or 0),
                  cost_usd=(int(micros) / 1e6) if micros is not None else 0.0,
                  summary=summary[:4000], status=status, answered=answered)


def state(connection: Any, project_id: str, key: str, produces: Sequence[str]
          ) -> dict[str, Any]:
    """{"status": none | pending | ended, "run_id", "answer"} for ``key``."""
    row = find(connection, project_id, key)
    if row is None:
        return {"status": "none", "run_id": None, "answer": None}
    if str(row["status"] or "") not in ENDED:
        return {"status": "pending", "run_id": str(row["id"]), "answer": None}
    return {"status": "ended", "run_id": str(row["id"]),
            "answer": answer_of_row(row, produces)}


def merged(first: Answer, final: Optional[Answer]) -> Answer:
    """The answer of a run and its final-answer follow-up: the follow-up's fields when it gave
    them, the costs of both, and the first run linked (it did the investigating)."""
    if final is None:
        return first
    best = final if final.answered else first
    return Answer(fields=best.fields, outcome=best.outcome,
                  reason=best.reason if best.answered else
                  f"{first.reason}; asked to answer with what it had: {final.reason}"[:300],
                  engine=first.engine or final.engine, model=first.model or final.model,
                  agent_run_id=first.agent_run_id,
                  prompt_tokens=first.prompt_tokens + final.prompt_tokens,
                  completion_tokens=first.completion_tokens + final.completion_tokens,
                  cost_usd=first.cost_usd + final.cost_usd,
                  summary=best.summary, status=best.status, answered=best.answered,
                  ran_as={**(first.ran_as or {}), "final_answer_run_id": final.agent_run_id})


#: A run that ended on a TRANSIENT provider refusal (rate limit, overload) is run again, at most
#: this many times, keyed ``<key>:r1``, ``<key>:r2`` (#549 re-test 1a: three Codex sessions at
#: once got "429 Too Many Requests" and every card came back incomplete).
TRANSIENT_RETRIES = 2
_TRANSIENT = ("429", "too many requests", "rate limit", "rate_limit", "ratelimit", "overloaded",
              "529", "503 service unavailable", "temporarily unavailable", "try again later")
#: A transient refusal's retry waits BACKOFF_S * 2^(n-1) seconds (or the provider's Retry-After,
#: when it said one), at most BACKOFF_MAX_S, counted from when the refused run ended.
BACKOFF_S = 60
BACKOFF_MAX_S = 900
_RETRY_AFTER = __import__("re").compile(r"(?i)retry[-_ ]after[\"'\s:=]*(\d+(?:\.\d+)?)\s*(ms|s)?")


def retry_wait_s(row: Mapping[str, Any], attempt: int) -> float:
    """How long after ``row`` (a transiently refused run) its retry ``attempt`` waits."""
    said = f"{row.get('error') or ''} {row.get('output_text') or ''}"
    m = _RETRY_AFTER.search(said)
    if m:
        v = float(m.group(1)) / (1000.0 if (m.group(2) or "").lower() == "ms" else 1.0)
        return float(min(max(v, 1.0), BACKOFF_MAX_S))
    return float(min(BACKOFF_S * (2 ** max(0, attempt - 1)), BACKOFF_MAX_S))


def _too_soon(row: Mapping[str, Any], attempt: int) -> bool:
    from datetime import datetime, timezone

    ended = row.get("updated_at")
    if ended is None:
        return False
    if getattr(ended, "tzinfo", None) is None:
        ended = ended.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - ended).total_seconds() < retry_wait_s(row, attempt)


#: What a final-answer turn is told of the first run's work: each tool result capped, all capped.
NOTE_CAP = 700
NOTES_CAP = 6000


def transient(row: Optional[Mapping[str, Any]]) -> bool:
    """Did this run end on a provider's transient refusal (a rate limit, an overload)?"""
    if not row or str(row.get("status") or "") != "failed":
        return False
    said = f"{row.get('error') or ''} {row.get('output_text') or ''}".lower()
    return any(t in said for t in _TRANSIENT)


def findings_of(connection: Any, run_id: str) -> str:
    """What a run found before it stopped, for its final-answer turn: its own notes (the text it
    wrote between tool calls) and every tool it called with what came back — summarised, each
    capped at NOTE_CAP and the whole at NOTES_CAP. A failed run has no output text; its work is
    in its messages (#549 re-test 1a: the follow-up was told "(none)")."""
    from sqlalchemy import text

    if connection is None or not run_id:
        return ""
    row = connection.execute(text(
        "SELECT messages, transcript, output_text FROM agent_runs WHERE id = :i"),
        {"i": run_id}).mappings().first()
    if row is None:
        return ""
    msgs = _jsonb(row["messages"]) if not isinstance(row["messages"], list) else row["messages"]
    names: dict[str, str] = {}
    parts: list[str] = []
    for m in msgs if isinstance(msgs, list) else []:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role == "assistant":
            for call in m.get("tool_calls") or []:
                fn = (call or {}).get("function") or {}
                names[str((call or {}).get("id") or "")] = (
                    f"{fn.get('name') or '?'}({str(fn.get('arguments') or '')[:160]})")
            said = _text_of(m.get("content"))
            if said.strip():
                parts.append("NOTE: " + said.strip()[:NOTE_CAP])
        elif role == "tool":
            body = _text_of(m.get("content"))
            parts.append(f"TOOL {names.get(str(m.get('tool_call_id') or ''), m.get('name') or '?')}"
                         f" -> {_result_of(body)[:NOTE_CAP]}")
    if not parts:
        for t in _jsonb(row["transcript"]) if not isinstance(row["transcript"], list) \
                else row["transcript"]:
            if isinstance(t, dict) and (t.get("tool") or t.get("tool_name")):
                parts.append(f"TOOL {t.get('tool') or t.get('tool_name')}"
                             f"({json.dumps(t.get('args') or {})[:160]}) -> "
                             f"{_result_of(str(t.get('result_preview') or t.get('preview') or ''))[:NOTE_CAP]}")
    if str(row["output_text"] or "").strip():
        parts.append("NOTE: " + str(row["output_text"]).strip()[-NOTE_CAP:])
    out, used = [], 0
    for p in parts:
        if used + len(p) > NOTES_CAP:
            out.append(f"... ({len(parts) - len(out)} more not shown)")
            break
        out.append(p)
        used += len(p) + 1
    return "\n".join(out)


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(c.get("text") or "") for c in content if isinstance(c, dict))
    return str(content or "")


def _result_of(body: str) -> str:
    """A tool's answer without the invocation envelope (a skill invocation's ``result``)."""
    try:
        got = json.loads(body)
    except (TypeError, ValueError):
        return body
    if isinstance(got, dict):
        for k in ("result", "output", "data"):
            if got.get(k) not in (None, "", {}, []):
                inner = got[k]
                if isinstance(inner, dict) and "summary" in inner:
                    inner = {"summary": inner["summary"], **{x: inner[x] for x in list(inner)[:6]
                                                             if x != "summary"}}
                return json.dumps(inner, default=str)
        if got.get("error") or got.get("reason"):
            return f"failed: {got.get('error') or got.get('reason')}"
    return json.dumps(got, default=str)


def run_ids(ans: Answer) -> list[str]:
    """Every agent run behind an answer: the one that produced it first, then the caller's first
    run, the runs a provider refused, and its final-answer turn."""
    ran = ans.ran_as or {}
    ids = [ans.agent_run_id, ran.get("first_run_id"), *(ran.get("refused_runs") or []),
           ran.get("final_answer_run_id")]
    return [str(i) for i in dict.fromkeys(i for i in ids if i)]


def final_ask(first: Answer, notes: str = "") -> str:
    """The final-answer turn's ask. What the run found is NOT in here: it is passed as the
    untrusted fact ``findings`` (``final_facts``), fenced as reference data — tool results carry
    text from the customer's systems."""
    del notes
    return ("FINAL ANSWER NOW. You were investigating this and stopped before giving your "
            "answer. Do not call any more tools. Using only what you already found — your notes "
            "and tool results are vigil_findings in the reference data below — give the answer "
            "now: fill every field you can, and say plainly in 'reason' what you could not "
            "establish.")


def final_facts(first: Answer, notes: str) -> dict[str, Any]:
    """The final-answer turn's facts: the first run's findings, redacted (credentials, personal
    data, ids, as every Vigil text kept or shown) and passed as UNTRUSTED (fenced)."""
    from .redact import line

    found = notes or first.summary.strip()[-3000:] or "(nothing was recorded)"
    return {"findings": "\n".join(line(x) for x in found.splitlines())[:NOTES_CAP + 500]}


def step(connection: Any, app_settings: Any, project_id: str, *, key: str, role: str,
         engine: str, model: str, ask: str, facts: Mapping[str, Any],
         produces: Sequence[str], skills: Sequence[str] = (), max_steps: int = 12,
         actor: str = "vigil", job: Optional[Mapping[str, Any]] = None,
         max_usd: Optional[float] = None,
         kg_scope: Optional[Sequence[str]] = None) -> dict[str, Any]:
    """One agent's progress for a workflow step, idempotent: admit if not yet admitted; a run
    that ended on a transient provider refusal is run again (``:r1``, ``:r2``); when the run
    ended without an answer, admit its final-answer run, told what the run found; report
    pending or the (merged) answer. Returns {"status": pending | ended, "answer": Answer |
    None, "run_id"} — ``run_id`` and the answer's ``agent_run_id`` are always the FIRST run's
    (the one a caller was given), whatever retries followed."""
    base = state(connection, project_id, key, produces)
    base_id = base["run_id"]
    waiting = {"status": "pending", "run_id": base_id, "answer": None}

    def start(k: str, *, a: str = ask, f: Mapping[str, Any] = facts, steps: int = max_steps
              ) -> dict[str, Any]:
        try:
            rid = admit(connection, app_settings, project_id, key=k, role=role, engine=engine,
                        model=model, ask=a, facts=f, produces=produces, skills=skills,
                        max_steps=steps, actor=actor, job=job, max_usd=max_usd,
                        kg_scope=kg_scope)
        except EngineBusy as busy:
            # Every slot of the engine is taken: nothing started; a later pass starts it.
            return {**waiting, "queued": str(busy)}
        return {"status": "pending", "run_id": base_id or rid, "answer": None}

    cur_key, first = key, base
    for n in range(1, TRANSIENT_RETRIES + 2):
        if first["status"] == "none":
            return start(cur_key)
        if first["status"] == "pending":
            return {**first, "run_id": base_id or first["run_id"]}
        refused = find(connection, project_id, cur_key)
        if n > TRANSIENT_RETRIES or not transient(refused):
            break
        if _too_soon(refused, n):
            return {**waiting, "backoff": retry_wait_s(refused, n)}
        cur_key = f"{key}:r{n}"
        first = state(connection, project_id, cur_key, produces)
    ans: Answer = first["answer"]
    if cur_key != key:
        # EVERY ATTEMPT'S REAL SPEND COUNTS (#549 final acceptance M2): the runs refused before
        # this one (a 429 mid-investigation still spent tokens) are in the answer's cost, so the
        # card, the report appendix and the run's totals agree. The answer links the run that
        # produced it (M3); the caller's first run id stays ``run_id``.
        earlier = [key] + [f"{key}:r{i}" for i in range(1, TRANSIENT_RETRIES + 1)]
        spent = [state(connection, project_id, k, produces).get("answer")
                 for k in earlier[:earlier.index(cur_key)]]
        spent = [a for a in spent if a is not None]
        ans = dataclasses.replace(
            ans, prompt_tokens=ans.prompt_tokens + sum(a.prompt_tokens for a in spent),
            completion_tokens=ans.completion_tokens + sum(a.completion_tokens for a in spent),
            cost_usd=ans.cost_usd + sum(a.cost_usd for a in spent),
            ran_as={**ans.ran_as, "first_run_id": base_id,
                    "refused_runs": [a.agent_run_id for a in spent]})
    if ans.answered or ans.status in ("cancelled", "denied"):
        return {"status": "ended", "run_id": base_id, "answer": ans}
    fkey = f"{cur_key}:final"
    final = state(connection, project_id, fkey, produces)
    if final["status"] == "none":
        return start(fkey, a=final_ask(ans),
                     f=final_facts(ans, findings_of(connection, first["run_id"])),
                     steps=FINAL_STEPS)
    if final["status"] == "pending":
        return {"status": "pending", "run_id": base_id, "answer": None}
    return {"status": "ended", "run_id": base_id, "answer": merged(ans, final["answer"])}


def spent_on(connection: Any, project_id: str, prefix: str) -> dict[str, float]:
    """Every agent run admitted under keys starting with ``prefix`` (a Vigil run's), whatever
    its state: tokens and dollars, CUMULATIVE across attempts, retries and follow-ups."""
    from sqlalchemy import text

    if connection is None:
        return {"tokens": 0, "tokens_in": 0, "tokens_out": 0, "usd": 0.0, "runs": 0}
    rows = connection.execute(text(
        "SELECT usage FROM agent_runs WHERE project_id = :p AND "
        "finalize_ctx->'agent_step'->>'vigil_key' LIKE :k"),
        {"p": project_id, "k": prefix.replace("%", "") + "%"}).scalars().all()
    tin, tout, usd = 0, 0, 0.0
    for u in rows:
        u = _jsonb(u)
        tin += int(u.get("prompt_tokens") or 0)
        tout += int(u.get("completion_tokens") or 0)
        usd += int(u.get("cost_usd_micros") or 0) / 1e6
    # Every admitted agent run counts, whatever its state: refused, rate-limited (429) and
    # retried attempts spend what they spent.
    return {"tokens": tin + tout, "tokens_in": tin, "tokens_out": tout, "usd": round(usd, 6),
            "runs": len(rows)}


# ── after a run settles (agent_run_worker._after_commit) ──────────────────────────────────────

def on_agent_run_settled(engine_db: Any, run_id: str) -> None:
    """Finish what a Vigil agent run was started for, once it has ended: a health-skill job
    (propose the diff, or record why not) or an on-demand Investigate (write the card, render
    the next report version when it found a cause). Its own transaction; never raises.

    Run in a FRESH context: the worker's after-commit hook runs inside the settled run's own
    identity (its run token, no longer active), and a poll inside its caller's. A follow-up turn
    this admits acts for the job's own authority (``acting_for_key``), never whoever is ambient."""
    import contextvars

    contextvars.Context().run(_settle, engine_db, run_id)


def _settle(engine_db: Any, run_id: str) -> None:
    import logging

    from sqlalchemy import text

    from ..config import get_settings

    log = logging.getLogger("boss.vigil.jobs")
    job: Any = None
    row: Any = None
    step_ctx: dict[str, Any] = {}
    try:
        with engine_db.begin() as c:
            row = c.execute(text(
                "SELECT id, project_id, status, finalize_ctx FROM agent_runs WHERE id = :r"),
                {"r": run_id}).mappings().first()
        if row is None or str(row["status"] or "") not in ENDED:
            return
        step_ctx = (_jsonb(row["finalize_ctx"]).get("agent_step") or {})
        # Before finishing: an Investigate on a sealed run re-seals the folder as it finishes, so
        # the turn summary is written first and sealed with it.
        log_turns(engine_db, run_id, str(row["project_id"]), step_ctx)
        job = step_ctx.get("vigil_job")
        if not isinstance(job, dict):
            return
        kind = str(job.get("kind") or "")
        if kind == "skill":
            from . import skills

            skills.finish_job(engine_db, get_settings(), str(row["project_id"]), job,
                              key=str(step_ctx.get("vigil_key") or ""))
        elif kind == "investigate":
            from . import rootcause

            rootcause.finish_investigation(engine_db, get_settings(), job,
                                           key=str(step_ctx.get("vigil_key") or ""))
    except Exception as error:  # noqa: BLE001 — the run's settlement stands; counted below
        log.warning("vigil: finishing the job of agent run %s failed", run_id, exc_info=True)
        try:
            kind = str((job or {}).get("kind") or "") if isinstance(job, dict) else ""
            if kind == "skill":
                from . import skills

                skills.finish_failed(engine_db, str(row["project_id"]), job,
                                     key=str(step_ctx.get("vigil_key") or ""), error=error)
            elif kind == "investigate":
                from . import rootcause

                rootcause.finish_failed(engine_db, job, key=str(step_ctx.get("vigil_key") or ""),
                                        error=error)
        except Exception:  # noqa: BLE001
            log.warning("vigil: recording the failed finish of %s failed", run_id,
                        exc_info=True)


_ROLE_STEP = {"val": "validate", "rc": "root_cause", "investigate": "investigate"}


def log_turns(engine_db: Any, agent_run_id: str, project_id: str, step_ctx: Mapping[str, Any]) -> int:
    """The run log's summary of an ended Vigil agent run (runlog.py): one line per tool it used
    (the tool and its short arguments, never the results) and one for how it ended (status,
    tokens, cost), in the Vigil run's folder, linked to the agent run. Never raises; returns the
    number of lines written."""
    try:
        from sqlalchemy import text

        from ..config import get_settings
        from . import runlog, runs

        key = str(step_ctx.get("vigil_key") or "")
        parts = key.split(":")
        if len(parts) < 3 or not parts[0].startswith("vr_"):
            return 0
        vigil_run, kind, subject = parts[0], parts[1], parts[2]
        step = _ROLE_STEP.get(kind, kind)
        with engine_db.begin() as c:
            r = runs.row(c, vigil_run)
            got = c.execute(text(
                "SELECT status, transcript, usage FROM agent_runs WHERE id = :i AND project_id = :p"),
                {"i": agent_run_id, "p": project_id}).mappings().first()
        if not r or got is None or r.get("deleted_at") is not None:
            return 0
        store, prefix = runs.folder_of(get_settings(), r)
        log = runlog.RunLog(store, prefix, f"{step}.agent")
        label = {"val": "validate", "rc": "root cause", "investigate": "investigate"}.get(kind, kind)
        n = 0
        transcript = got["transcript"] if isinstance(got["transcript"], list) else (_jsonb(got["transcript"]) or [])
        for t in transcript if isinstance(transcript, list) else []:
            if not isinstance(t, Mapping):
                continue
            tool = t.get("tool") or t.get("tool_name") or (t.get("name") if t.get("kind") in ("tool_call", "tool_use") else None)
            if not tool:
                continue
            args = t.get("args")
            short = ""
            if isinstance(args, Mapping):
                # Each value REDACTED WHOLE, then shortened (a value cut first could leave part of
                # an email or a token the redactor no longer recognises).
                short = " · ".join(f"{runlog.clip(k, 40)}={runlog.clip(v, 30)}"
                                   for k, v in list(args.items())[:3])
            log.line(f"{label} {subject} · tool {tool}" + (f" · {short}" if short else ""),
                     agent_run=agent_run_id, **({"problem": subject} if kind != "val" else {"finding": subject}))
            n += 1
        usage = _jsonb(got["usage"])
        tokens = int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)
        usd = int(usage.get("cost_usd_micros") or 0) / 1e6
        status = str(got["status"] or "")
        log.line(f"{label} {subject} · agent run {status} · {n} tool call{'s' if n != 1 else ''} · "
                 f"{tokens:,} tok · ${usd:.3f}", level="info" if status in ("completed", "succeeded") else "warn",
                 agent_run=agent_run_id, **({"problem": subject} if kind != "val" else {"finding": subject}))
        log.flush()
        return n + 1
    except Exception:  # noqa: BLE001 — a log line never fails a settlement
        import logging

        logging.getLogger("boss.vigil.jobs").info("vigil: no turn summary for %s", agent_run_id,
                                                  exc_info=True)
        return 0


def owner(connection: Any, project_id: str, run_id: str) -> Optional[dict[str, Any]]:
    """Whose content a Vigil agent run holds, so its reader can be checked BEFORE it is read:
    {"kind": "vigil_run", "vigil_run_id"} for a validator / root cause / Investigate run (its
    turns carry that run's log samples, tickets, changes and metric points), {"kind": "skill"}
    for a skill author's run (no Vigil run), or None when it is not a Vigil agent run here."""
    from sqlalchemy import text

    fctx = connection.execute(text(
        "SELECT finalize_ctx FROM agent_runs WHERE id = :i AND project_id = :p"),
        {"i": run_id, "p": project_id}).scalar()
    step = (_jsonb(fctx).get("agent_step") or {}) if fctx is not None else {}
    key = str(step.get("vigil_key") or "")
    if not key:
        return None
    job = step.get("vigil_job") if isinstance(step.get("vigil_job"), dict) else {}
    if job.get("kind") == "skill" or key.startswith("skill:"):
        return {"kind": "skill"}
    rid = str(job.get("run_id") or "") or key.split(":", 1)[0]
    if not rid.startswith("vr_"):
        return None
    return {"kind": "vigil_run", "vigil_run_id": rid}


def run_view(connection: Any, project_id: str, run_id: str) -> Optional[dict[str, Any]]:
    """A Vigil agent run for a person: status, its turns (trimmed), its answer, its cost."""
    from sqlalchemy import text

    row = connection.execute(text(
        "SELECT id, status, transcript, output_text, usage, finalize_ctx, error, created_at, "
        "updated_at FROM agent_runs WHERE id = :i AND project_id = :p"),
        {"i": run_id, "p": project_id}).mappings().first()
    if row is None:
        return None
    step = (_jsonb(row["finalize_ctx"]).get("agent_step") or {})
    if not step.get("vigil_key"):
        return None
    turns = []
    for t in (_jsonb(row["transcript"]) if not isinstance(row["transcript"], list)
              else row["transcript"]) or []:
        if not isinstance(t, dict):
            continue
        turns.append({k: (str(v)[:600] if isinstance(v, str) else v) for k, v in t.items()
                      if k in ("step", "tool", "tool_name", "name", "status", "preview", "result_preview",
                               "error", "kind", "args", "summary")})
    usage = _jsonb(row["usage"])
    return {"id": row["id"], "status": row["status"], "role": step.get("vigil_role"),
            "engine": (step.get("engine_pin") or {}).get("engine"),
            "model": usage.get("model") or (step.get("engine_pin") or {}).get("model"),
            "turns": turns[-60:], "answer": str(row["output_text"] or "")[-4000:],
            "error": str(row["error"] or "")[:1000] or None,
            "tokens": int(usage.get("prompt_tokens") or 0)
            + int(usage.get("completion_tokens") or 0),
            "usd": round(int(usage.get("cost_usd_micros") or 0) / 1e6, 6),
            "created_at": row["created_at"].isoformat() if row["created_at"] else None,
            "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None}
