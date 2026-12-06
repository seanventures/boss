"""A PERSON APPROVES A WORKFLOW BOSS DESIGNED, OR REJECTS IT (BOSSAPP-1572, T9;
docs/design/DYNAMIC_WORKFLOW_DESIGN.md §3.3, §4.1, §5).

A fork or a design meeting (T8, services/workflow_design.py) leaves an UNPUBLISHED draft: a
`draft` workflow definition hidden from the library and a `workflow_design_drafts` row holding the
spec and its provenance. Nothing BOSS designed runs or joins the library until a person says so.
This module is that "says so":

THE CARD. `raise_card` raises ONE decision per draft through the existing decision machinery
("New workflow: <name>"), with the diff against the nearest standard, the fit, the dissent, the
missing grants, the estimate and the meeting's cost on it. It waits for a person in every
environment (autonomy class `explicit_stop`, and `explicit_stop` on the card): dev autonomy never
answers it, a setting never approves it (autonomy_gate.SETTING_NEVER_APPROVES), and
`require_a_person` refuses an agent, a job, BOSS itself and anything inside an agent's run, at the
approval itself (DecisionService.transition), before anything is recorded.

APPROVE. The card's Approve (or the API's, which answers the same card) runs `on_approved`:
the draft row is locked (FOR UPDATE) and moved from `pending` exactly once — a second approve,
concurrent or later, finds it approved and publishes nothing — then the draft is published
through `workflow_design.publish_approved_draft`, the ONE door a designed workflow is published
through, which needs that approving decision. The version's provenance is written beside it
(`workflow_version_provenance`), never into the spec, so content_hash still dedupes. Approving may
also start a run on the new version (the API's `start_run`).

AN EDIT BEFORE APPROVING. A person may change the meeting's draft before approving it (the API's
`spec`). The edit is checked like every publish (`workflows.spec_problems`, which runs the
mandatory gates of `workflow_guardrails`), and also may never drop a gate the meeting's draft had
(`workflow_guardrails.removed_gate_problems`, the fork's superset rule, against the draft). What
changed — steps added, removed, reordered or changed — is recorded on the version's provenance.

REJECT. The reason is recorded on the draft (a card's Reject needs a note), the draft is closed,
and the project keeps running the standard workflow it fell back to while the design ran.

Everything is Community, behind the `dynamic_workflow_design` switch: with it off no card is
raised and nothing is approved (reading and rejecting still work, so a draft can be cleared).
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import logging
from typing import Any, Iterator, Mapping, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

_log = logging.getLogger(__name__)

#: The card's action (decision_actions.CARRIED_OUT_ON_APPROVAL, autonomy_gate.ACTIONS).
ACTION = "approve_designed_workflow"
#: The legacy (not identity-enforced) member permission an approver needs: the one every
#: workflow save, fork and publish route already requires.
MANAGE_PERMISSION = "workflow_manage"
#: The catalogue permission an approver needs under enforced identity.
PUBLISH_PERMISSION = "workflow:publish"
#: Why the card waits for a person, in words (it is also its `explicit_stop`).
WHY_A_PERSON = ("A workflow BOSS designed joins the library only when a person approves it; "
                "until then the project keeps running its standard workflow.")
PENDING, APPROVED, REJECTED = "pending", "approved", "rejected"

_MACHINE = frozenset({"boss", "system", "worker", "scheduler", "metatron", "workflow",
                      "workflow-policy", "capability-runner", "auto_approval", "agent",
                      "start_door"})


class ReviewRefused(ValueError):
    """The approval or rejection cannot happen, in words a person can act on."""

    def __init__(self, message: str, *, problems: Optional[list[dict[str, Any]]] = None,
                 status: int = 409):
        super().__init__(message)
        self.problems = list(problems or [])
        self.status = status


class NotAPerson(ReviewRefused):
    """Only a person approves a workflow BOSS designed: never an agent, a job or a policy."""

    def __init__(self, message: str):
        super().__init__(message, status=403)


# ── who may approve ─────────────────────────────────────────────────────────────────────────

def _not_a_person_why(connection: Connection, project_id: str, actor: str, *,
                      system_policy: bool = False) -> str:
    from .quality_bar import is_person_actor

    who = str(actor or "").strip()
    lowered = who.lower()
    if system_policy or lowered.startswith("autonomy:"):
        return f"'{who or 'a policy'}' is a setting answering, not a person"
    if not is_person_actor(who) or lowered in _MACHINE:
        return f"'{who or 'nobody'}' is BOSS acting by itself, not a person"
    if lowered.startswith(("agent:", "agent_", "role:")):
        return f"'{who}' is an agent"
    try:
        from .architecture_docs import _is_agent  # noqa: PLC2701 — the one "is it an agent" rule

        with connection.begin_nested():
            if _is_agent(connection, project_id, lowered):
                return f"'{who}' is an agent of this project"
    except Exception:  # noqa: BLE001 — unreadable: refused, never assumed to be a person
        _log.warning("designed-workflow approval: could not tell whether %r is an agent", who,
                     exc_info=True)
        return f"BOSS could not confirm that '{who}' is a person"
    try:
        from ..identity import lineage

        acting = lineage.current()
    except Exception:  # noqa: BLE001
        acting = None
    if acting is not None and (getattr(acting, "run_id", None) or getattr(acting, "chain", None)):
        return "this approval comes from an agent's run, not from a person"
    if acting is not None and getattr(acting, "system", False) is True:
        # BOSS's own background work (lineage.SYSTEM_ACTING): a job authorizes nothing.
        return "this approval comes from BOSS's own background work, not from a person"
    return ""


def require_a_person(connection: Connection, decision: Mapping[str, Any], actor: str, *,
                     system_policy: bool = False) -> None:
    """SEPARATION OF DUTIES, at the approval (DecisionService.transition): a designed workflow's
    card is approved only by a person. No-op for any other card. Raised BEFORE anything is
    recorded. There is no dev-autonomy exception: BOSS designed it, so BOSS never approves it."""
    rec = _rec(decision)
    if rec.get("action") != ACTION:
        return
    why = _not_a_person_why(connection, str(decision.get("project_id") or ""), actor,
                            system_policy=system_policy)
    if why:
        raise NotAPerson(f"A workflow BOSS designed is approved only by a person: {why}. Open "
                         "the draft, read it, and approve it there yourself.")


def require_approver(connection: Connection, project_id: str, actor: str) -> None:
    """The approver is a person who may manage this project's workflows: under enforced identity
    the request's own principal is that person and holds workflow:publish (the PDP decides);
    otherwise a project member with workflow_manage."""
    why = _not_a_person_why(connection, project_id, actor)
    if why:
        raise NotAPerson(f"A workflow BOSS designed is approved only by a person: {why}.")
    from ..identity import lineage, viewer

    allowed = viewer.decide(project_id, PUBLISH_PERMISSION, db=connection)
    if allowed is not None:
        principal = getattr(lineage.current_context(), "principal", None)
        names = {str(getattr(principal, "id", "") or "")} | {
            str(m) for m in (getattr(principal, "legacy_member_ids", None) or ())}
        if (not allowed or principal is None or not getattr(principal, "is_person", False)
                or str(actor) not in names):
            raise NotAPerson(f"Approving it needs {PUBLISH_PERMISSION} at this project, as "
                             "yourself.")
        return
    from ..config import get_settings
    from .members import (MemberDirectoryService, ProjectMemberNotFoundError,
                          ProjectMemberPermissionError)

    try:
        MemberDirectoryService(get_settings()).require_member(
            connection, project_id, str(actor), permission=MANAGE_PERMISSION)
    except (ProjectMemberNotFoundError, ProjectMemberPermissionError) as refused:
        raise NotAPerson(f"Approving it needs the {MANAGE_PERMISSION} permission at this "
                         f"project: {refused}") from refused


# ── reading ─────────────────────────────────────────────────────────────────────────────────

def _rec(decision: Mapping[str, Any]) -> dict[str, Any]:
    rec = decision.get("recommendation")
    if isinstance(rec, str):
        try:
            rec = json.loads(rec)
        except ValueError:
            rec = None
    return rec if isinstance(rec, dict) else {}


def _json(value: Any, default: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return default
    return default if value is None else value


def _artifact(connection: Connection, project_id: str, artifact_id: Any) -> dict[str, Any]:
    if not artifact_id:
        return {}
    content = connection.execute(text(
        "SELECT content FROM artifacts WHERE id = :a AND project_id = :p"),
        {"a": str(artifact_id), "p": project_id}).scalar()
    content = _json(content, {})
    return content if isinstance(content, dict) else {}


def _step_rows(spec: Mapping[str, Any], rationale: list[Any],
               staffing: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The draft's steps in order, each with what it is, who proposed it and why, and who T4
    would staff it with (advice only: never frozen into the version)."""
    why = {str(r.get("step_id")): r for r in rationale if isinstance(r, Mapping)}
    out = []
    for step in spec.get("steps") or []:
        if not isinstance(step, Mapping) or not step.get("id"):
            continue
        sid = str(step["id"])
        binding = step.get("binding") if isinstance(step.get("binding"), Mapping) else {}
        approval = step.get("approval") if isinstance(step.get("approval"), Mapping) else {}
        what = (binding.get("capability") or binding.get("custom_step")
                or ("agent step" if binding.get("agent_work") else None)
                or step.get("kind") or step.get("capability") or "step")
        out.append({
            "id": sid, "name": step.get("name") or step.get("title") or sid.replace("_", " "),
            "what": what, "kind": step.get("kind") or "capability",
            "gate": bool(step.get("kind") == "decision" or approval),
            "approval": dict(approval) or None,
            "skills": list(binding.get("skills") or step.get("skills") or []),
            "next": list(step.get("next") or []),
            "proposed_by": (why.get(sid) or {}).get("proposed_by"),
            "why": (why.get(sid) or {}).get("why"),
            "staffing": staffing.get(sid) if isinstance(staffing, Mapping) else None,
        })
    return out


def _transcript(minutes: Mapping[str, Any]) -> dict[str, Any]:
    """The meeting as a person reads it: who sat, what each said in each round, and the
    facilitator's synthesis. Empty for a fork (no meeting)."""
    if not minutes:
        return {}
    rounds = []
    for key, label, gists in (("round1_perspectives", "Proposals", "round1_gists"),
                              ("round2_debate", "Critique", "round2_gists")):
        said = minutes.get(key) if isinstance(minutes.get(key), Mapping) else {}
        short = minutes.get(gists) if isinstance(minutes.get(gists), Mapping) else {}
        rounds.append({"round": label, "turns": [
            {"seat": seat, "gist": short.get(seat), "said": words}
            for seat, words in said.items()]})
    return {"participants": list(minutes.get("participants") or []), "rounds": rounds,
            "synthesis": minutes.get("synthesis")}


def _fit_rows(fit: Any) -> list[dict[str, Any]]:
    """The fit check's top three with their reasons: the score as words a person reads, why,
    and what was missing (workflow_fit's bands)."""
    out = []
    for entry in fit if isinstance(fit, list) else []:
        if not isinstance(entry, Mapping):
            continue
        try:
            score = int(entry.get("score"))
        except (TypeError, ValueError):
            score = None
        words = (None if score is None else "Fits well" if score >= 80
                 else "Fits with changes" if score >= 55 else "Doesn't fit")
        out.append({"key": entry.get("key"), "score": score, "words": words,
                    "because": entry.get("because"), "missing": list(entry.get("missing") or [])})
    return out


def draft_row(connection: Connection, project_id: str, draft_id: str, *,
               for_update: bool = False) -> Optional[dict[str, Any]]:
    row = connection.execute(text(
        "SELECT * FROM workflow_design_drafts WHERE id = :i AND project_id = :p"
        + (" FOR UPDATE" if for_update else "")),
        {"i": draft_id, "p": project_id}).mappings().first()
    return dict(row) if row else None


def _summary(row: Mapping[str, Any]) -> dict[str, Any]:
    spec = _json(row.get("spec"), {}) or {}
    fit = _fit_rows(_json(row.get("fit"), []))
    return {
        "id": row["id"], "name": row.get("name"), "origin": row.get("origin"),
        "status": row.get("status"), "brief": row.get("brief"),
        "steps": len(spec.get("steps") or []) if isinstance(spec, dict) else 0,
        "nearest_standard": row.get("nearest_standard"),
        "best_fit": fit[0] if fit else None,
        "fallback": row.get("fallback_workflow"), "fallback_reason": row.get("fallback_reason"),
        "decision_id": row.get("decision_id"), "definition_id": row.get("workflow_definition_id"),
        "published_version_id": row.get("published_version_id"),
        "decided_by": row.get("decided_by"), "decided_at": row.get("decided_at"),
        "reject_reason": row.get("reject_reason"), "cost_usd_micros": row.get("cost_usd_micros"),
        "created_at": row.get("created_at"),
    }


def list_drafts(connection: Connection, project_id: str, *, status: Optional[str] = None,
                limit: int = 50) -> list[dict[str, Any]]:
    """A project's design drafts, newest first: those waiting for a person, and (unless
    `status` narrows it) those approved, rejected or fallen back."""
    rows = connection.execute(text(
        "SELECT * FROM workflow_design_drafts WHERE project_id = :p "
        "AND (CAST(:s AS TEXT) IS NULL OR status = :s) "
        "ORDER BY created_at DESC LIMIT :n"),
        {"p": project_id, "s": status or None, "n": max(1, min(int(limit or 50), 200))}
    ).mappings().all()
    return [_summary(dict(r)) for r in rows]


def get_draft(connection: Connection, project_id: str, draft_id: str) -> Optional[dict[str, Any]]:
    """One draft as the review screen shows it: its steps (who proposed each and why), the
    meeting's transcript and minutes, the fit score with its reasons, the diff against the
    nearest standard, the dissent, the missing grants, the estimate and cost, the card and its
    buttons, and — once decided — who decided, the version and its provenance."""
    row = draft_row(connection, project_id, draft_id)
    if row is None:
        return None
    design = _artifact(connection, project_id, row.get("design_artifact_id"))
    minutes = _artifact(connection, project_id, row.get("minutes_artifact_id"))
    spec = _json(row.get("spec"), {}) or {}
    out = _summary(row)
    decision = None
    if row.get("decision_id"):
        found = connection.execute(text(
            "SELECT id, status, question, approved_by, approved_at, resolution_note, "
            "recommendation FROM decisions WHERE id = :d AND project_id = :p"),
            {"d": row["decision_id"], "p": project_id}).mappings().first()
        if found:
            from . import decision_actions

            decision = {**{k: found[k] for k in ("id", "status", "question", "approved_by",
                                                 "approved_at", "resolution_note")},
                        "actions": decision_actions.allowed_actions(dict(found))}
    provenance = None
    if row.get("published_version_id"):
        provenance = connection.execute(text(
            "SELECT workflow_version_id, edited, edit_diff, decision_id, decisions, approved_by, "
            "approved_at FROM workflow_version_provenance WHERE workflow_version_id = :v"),
            {"v": row["published_version_id"]}).mappings().first()
        provenance = dict(provenance) if provenance else None
    out.update({
        "spec": spec,
        "step_list": _step_rows(spec, list(design.get("steps_rationale") or []),
                                design.get("staffing") or {}) if spec else [],
        "fit": _fit_rows(_json(row.get("fit"), [])),
        "diff_vs_nearest": design.get("diff_vs_nearest"),
        "dissent": list(design.get("dissent") or []),
        "missing_grants": list(design.get("missing_grants") or []),
        "binding_problems": list(design.get("binding_problems") or []),
        "estimate": design.get("estimate"), "risk": list(design.get("risk") or []),
        "model_calls": row.get("model_calls"), "caps_hit": _json(row.get("caps_hit"), []),
        "meeting": {"run_id": row.get("meeting_run_id"),
                    "minutes_artifact_id": row.get("minutes_artifact_id"),
                    "transcript": _transcript(minutes)},
        "decision": decision, "provenance": provenance,
        "started_run_id": row.get("started_run_id"),
    })
    return out


# ── the card ────────────────────────────────────────────────────────────────────────────────

def _diff_words(diff: Any) -> str:
    if not isinstance(diff, Mapping):
        return ""
    parts = []
    for key, label in (("added", "adds"), ("removed", "removes"), ("reordered", "reorders")):
        items = [str(x).replace("_", " ") for x in diff.get(key) or []]
        if items:
            parts.append(f"{label} {', '.join(items[:6])}")
    return "; ".join(parts)


def raise_card(connection: Connection, settings: Any, project_id: str,
               draft_id: str) -> Optional[str]:
    """The decision a person answers for this draft, raised once: an open card already raised
    for it is returned, not raised again. None when the draft is not waiting, or the switch is
    off. Raised through the decision machinery (core.create_blocking_decision, hold default)."""
    from . import workflow_design
    from .core import create_blocking_decision, emit_event

    row = draft_row(connection, project_id, draft_id, for_update=True)
    if row is None or row["status"] != PENDING or not row.get("spec"):
        return None
    if row.get("decision_id"):
        status = connection.execute(text("SELECT status FROM decisions WHERE id = :d"),
                                    {"d": row["decision_id"]}).scalar()
        if status in ("pending", "delegated", "approved", "expired"):
            return str(row["decision_id"])
    if not workflow_design.enabled(connection, project_id, settings):
        return None
    design = _artifact(connection, project_id, row.get("design_artifact_id"))
    spec = _json(row.get("spec"), {}) or {}
    name = str(row.get("name") or "Designed workflow")[:80]
    fit = _fit_rows(_json(row.get("fit"), []))
    best = fit[0] if fit else {}
    steps = len(spec.get("steps") or [])
    diff = design.get("diff_vs_nearest")
    fallback = row.get("fallback_workflow") or "the default workflow"
    nearest = str(row.get("nearest_standard") or "")
    made = ("Designed by an agent panel" if row["origin"] == "designed"
            else f"A copy of {nearest or 'a standard'}")
    changes = _diff_words(diff)
    summary = (f"{made}, with {steps} step{'s' if steps != 1 else ''}"
               + (f"; against {nearest} it {changes}" if changes and nearest else "")
               + (f". Best standard: {best.get('words') or 'scored'} ({best.get('score')})"
                  if best else "") + f". Until you answer, {fallback} runs.")
    recommendation = {
        "action": ACTION, "draft_id": str(row["id"]),
        "workflow_definition_id": row.get("workflow_definition_id"),
        "origin": row.get("origin"), "name": name,
        "explicit_stop": WHY_A_PERSON, "why_a_person": WHY_A_PERSON, "summary": summary,
        "diff_vs_nearest": diff, "nearest_standard": row.get("nearest_standard"),
        "fit": fit, "dissent": list(design.get("dissent") or [])[:12],
        "missing_grants": list(design.get("missing_grants") or [])[:12],
        "estimate": design.get("estimate"), "fallback": row.get("fallback_workflow"),
        "cost_usd_micros": int(row.get("cost_usd_micros") or 0),
    }
    decision_id = create_blocking_decision(
        connection, project_id, None, f"New workflow: {name}", recommendation,
        {"estimated_usd_micros": int(row.get("cost_usd_micros") or 0)},
        "A workflow BOSS designed waits for a person's approval before it joins the library.",
        risk_tier=2, default_action="hold")
    connection.execute(text(
        "UPDATE workflow_design_drafts SET decision_id = :d, updated_at = now() WHERE id = :i"),
        {"d": decision_id, "i": row["id"]})
    emit_event(connection, project_id, "workflow.design_card_raised", "boss", "decision",
               decision_id, {"draft_id": str(row["id"]), "name": name})
    return decision_id


# ── an edit before approving ────────────────────────────────────────────────────────────────

_EDIT: contextvars.ContextVar[Optional[dict[str, Any]]] = contextvars.ContextVar(
    "boss_workflow_design_edit", default=None)


@contextlib.contextmanager
def approving_with(draft_id: str, *, actor: str, spec: Optional[dict[str, Any]] = None,
                   start_run: bool = False) -> Iterator[None]:
    """The API's approval carries a person's edit and "start the run" to the card's follow-on,
    which runs inside DecisionService.transition: for this draft, this person, this call only."""
    token = _EDIT.set({"draft_id": str(draft_id), "actor": str(actor),
                       "spec": spec, "start_run": bool(start_run)})
    try:
        yield
    finally:
        _EDIT.reset(token)


def _normalized(connection: Connection, project_id: str, spec: Mapping[str, Any]
                ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    from . import workflows

    normal, shape, _binding = workflows.spec_problems(connection, project_id, dict(spec))
    return normal, shape


def _step_map(spec: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(s["id"]): s for s in spec.get("steps") or []
            if isinstance(s, dict) and s.get("id")}


def edit_diff(reviewed: Mapping[str, Any], edited: Mapping[str, Any]) -> dict[str, Any]:
    """What a person changed against the meeting's draft: steps added, removed, reordered and
    changed (same id, different content), and both specs' hashes. Pure."""
    from .core import json_hash
    from .workflow_design import diff_vs
    from .workflow_guardrails import MARKER

    out: dict[str, Any] = dict(diff_vs(reviewed, edited))
    before, after = _step_map(reviewed), _step_map(edited)
    out["changed"] = sorted(sid for sid in before.keys() & after.keys()
                            if json_hash(before[sid]) != json_hash(after[sid]))
    def unmarked(spec: Mapping[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in spec.items() if k != MARKER}

    out["reviewed_hash"] = json_hash(unmarked(reviewed))
    out["published_hash"] = json_hash(unmarked(edited))
    return out


def check_edit(connection: Connection, project_id: str, draft: Mapping[str, Any],
               spec: Mapping[str, Any]) -> dict[str, Any]:
    """A person's edit of the meeting's draft: {spec, diff, problems}. Problems when it is
    malformed, breaks a mandatory gate (the same collector publish runs), or DROPS A GATE the
    meeting's draft had — a step removed, turned to auto, handed to the policy or given another
    approver (workflow_guardrails.removed_gate_problems, against the draft)."""
    from . import workflow_guardrails as guard

    if not isinstance(spec, Mapping) or not isinstance(spec.get("steps"), list):
        return {"spec": None, "diff": None, "problems": [
            {"step_id": None, "field": "spec", "detail": "The edit must be a workflow spec "
                                                         "with steps."}]}
    reviewed = _json(draft.get("spec"), {}) or {}
    # The draft's marker travels with the edit: the gates are judged as BOSS's, whatever the
    # editor sent (publish puts it back from provenance too).
    marker = guard.marker_of(reviewed)
    edited = {**dict(spec), **({guard.MARKER: marker} if marker else {})}
    reviewed_n, _ = _normalized(connection, project_id, reviewed)
    edited_n, shape = _normalized(connection, project_id, edited)
    problems = [p for p in shape if p.get("field") != "grant"]
    problems += guard.removed_gate_problems(
        guard.base_gates(reviewed_n), _step_map(edited_n), who="your edit",
        base="the draft the meeting agreed")
    return {"spec": edited, "diff": edit_diff(reviewed, edited), "problems": problems}


# ── approving ───────────────────────────────────────────────────────────────────────────────

def _decision_row(connection: Connection, decision_id: str) -> Optional[dict[str, Any]]:
    row = connection.execute(text("SELECT * FROM decisions WHERE id = :d"),
                             {"d": decision_id}).mappings().first()
    return dict(row) if row else None


def already(row: Mapping[str, Any]) -> dict[str, Any]:
    return {"already": True, "status": row["status"], "draft_id": row["id"],
            "version_id": row.get("published_version_id"),
            "definition_id": row.get("workflow_definition_id"),
            "decided_by": row.get("decided_by"), "run_id": row.get("started_run_id")}


def _run_input(row: Mapping[str, Any], spec: Mapping[str, Any]) -> dict[str, Any]:
    from .workflows import declared_input_names

    brief = str(row.get("brief") or "")
    title = str(row.get("name") or brief[:80] or "Designed workflow")[:120]
    out: dict[str, Any] = {"title": title, "directive": brief, "instructions": brief,
                           "brief": brief}
    for name in declared_input_names(spec.get("input_schema") or {}):
        out.setdefault(name, brief)
    return out


def _start(connection: Connection, project_id: str, row: Mapping[str, Any],
           version: Mapping[str, Any], actor: str) -> dict[str, Any]:
    """Start a run on the approved version. Never undoes the approval: a refused start (a
    missing grant, an input the workflow needs) is reported in words, the version stays."""
    from . import workflows

    try:
        with connection.begin_nested():
            run = workflows.start_run(
                connection, project_id=project_id, actor=actor,
                input_data=_run_input(row, version.get("spec") or {}),
                dedupe_key=f"designed:{row['id']}", workflow_version_id=str(version["id"]))
    except Exception as refused:  # noqa: BLE001 — the approval stands; the start says why not
        return {"started": False, "why": str(refused)[:500] or refused.__class__.__name__}
    connection.execute(text("UPDATE workflow_design_drafts SET started_run_id = :r "
                            "WHERE id = :i"), {"r": str(run.get("id")), "i": row["id"]})
    return {"started": True, "run_id": str(run.get("id"))}


def _write_provenance(connection: Connection, project_id: str, row: Mapping[str, Any],
                      version: Mapping[str, Any], *, decision_id: str, actor: str,
                      diff: Optional[dict[str, Any]]) -> None:
    """One provenance row per approved version; identical content approved again appends its
    decision to the row (no second version: content_hash)."""
    entry = json.dumps([{"decision_id": decision_id, "approved_by": actor, "draft_id": row["id"],
                         "edited": bool(diff)}])
    existing = connection.execute(text(
        "SELECT 1 FROM workflow_version_provenance WHERE workflow_version_id = :v FOR UPDATE"),
        {"v": version["id"]}).scalar()
    if existing:
        connection.execute(text(
            "UPDATE workflow_version_provenance SET decisions = decisions || CAST(:e AS JSONB) "
            "WHERE workflow_version_id = :v"), {"e": entry, "v": version["id"]})
        return
    connection.execute(text("""
        INSERT INTO workflow_version_provenance (
            workflow_version_id, project_id, draft_id, origin, brief, brief_hash, fit,
            nearest_standard, forked_from_version_id, meeting_run_id, minutes_artifact_id,
            design_artifact_id, prompt_version, models, cost_usd_micros, edited, edit_diff,
            decision_id, decisions, approved_by)
        VALUES (:v, :p, :draft, :origin, :brief, :bh, CAST(:fit AS JSONB), :nearest, :forked,
                :run, :minutes, :art, :pv, CAST(:models AS JSONB), :cost, :edited,
                CAST(:diff AS JSONB), :d, CAST(:e AS JSONB), :a)
    """), {
        "v": version["id"], "p": project_id, "draft": row["id"], "origin": row["origin"],
        "brief": row["brief"], "bh": row["brief_hash"],
        "fit": json.dumps(_json(row.get("fit"), [])), "nearest": row.get("nearest_standard"),
        "forked": row.get("forked_from_version_id"), "run": row.get("meeting_run_id"),
        "minutes": row.get("minutes_artifact_id"), "art": row.get("design_artifact_id"),
        "pv": row["prompt_version"], "models": json.dumps(_json(row.get("models"), {})),
        "cost": int(row.get("cost_usd_micros") or 0), "edited": bool(diff),
        "diff": json.dumps(diff) if diff else None, "d": decision_id, "e": entry, "a": actor})


def on_approved(connection: Connection, settings: Any, decision: Mapping[str, Any],
                actor: str) -> dict[str, Any]:
    """THE APPROVAL (DecisionService._handle_approved_follow_on): the card was approved by
    `actor`, a person (require_a_person ran first). Publishes the draft — or the person's checked
    edit — exactly once, writes its provenance, and starts a run when the API asked to.
    Raises ReviewRefused (the approval is then not recorded: the transition rolls back)."""
    from . import workflow_design
    from .core import emit_event

    rec = _rec(decision)
    project_id = str(decision.get("project_id") or "")
    draft_id = str(rec.get("draft_id") or "")
    require_approver(connection, project_id, actor)
    # ONCE (the same compare-and-set as T8's finalize): the draft is locked, and only a pending
    # draft is approved. A second approve, concurrent or later, waits here and then finds it done.
    row = draft_row(connection, project_id, draft_id, for_update=True)
    if row is None:
        raise ReviewRefused("The draft this card asks about is gone.", status=404)
    if row["status"] == APPROVED:
        return already(row)
    if row["status"] != PENDING:
        raise ReviewRefused(f"This draft is {row['status']}; it can no longer be approved.")
    if str(row.get("decision_id") or "") != str(decision.get("id") or ""):
        raise ReviewRefused("This card is not the one raised for this draft.")
    if not workflow_design.enabled(connection, project_id, settings):
        raise ReviewRefused("Dynamic workflow design is off for this project (Setup › Advanced "
                            "› Each new project); turn it on to approve a designed workflow.")
    edit = _EDIT.get()
    if edit is not None and (edit["draft_id"] != draft_id or edit["actor"] != str(actor)):
        edit = None
    spec = _json(row.get("spec"), {}) or {}
    diff = None
    if edit is not None and edit.get("spec") is not None:
        checked = check_edit(connection, project_id, row, edit["spec"])
        if checked["problems"]:
            raise ReviewRefused(
                "Your edit cannot be approved: " + " ".join(
                    p["detail"] for p in checked["problems"][:6]),
                problems=checked["problems"], status=422)
        spec = checked["spec"]
        d = checked["diff"]
        if d and (d.get("reviewed_hash") != d.get("published_hash")):
            diff = {**d, "edited_by": str(actor)}
    from . import workflows

    try:
        version = workflow_design.publish_approved_draft(
            connection, project_id, str(row["workflow_definition_id"]), actor=str(actor),
            spec=spec, decision_id=str(decision["id"]))
    except workflows.WorkflowValidationError as refused:
        raise ReviewRefused(str(refused), problems=getattr(refused, "problems", None),
                            status=422) from refused
    except workflows.WorkflowBindingBlockedError as refused:
        raise ReviewRefused(str(refused), problems=getattr(refused, "problems", None),
                            status=422) from refused
    _write_provenance(connection, project_id, row, version, decision_id=str(decision["id"]),
                      actor=str(actor), diff=diff)
    moved = connection.execute(text(
        "UPDATE workflow_design_drafts SET status = 'approved', published_version_id = :v, "
        "decided_by = :a, decided_at = now(), updated_at = now() "
        "WHERE id = :i AND status = 'pending'"),
        {"v": version["id"], "a": str(actor), "i": row["id"]}).rowcount
    if moved != 1:  # the lock makes this unreachable; never publish twice silently
        raise ReviewRefused("This draft was answered while you approved it.")
    started = None
    if edit is not None and edit.get("start_run"):
        started = _start(connection, project_id, row, version, str(actor))
    name = str(row.get("name") or "Designed workflow")
    workflow_design.set_status(connection, project_id, {
        "status": APPROVED, "draft_id": row["id"], "definition_id": row["workflow_definition_id"],
        "version_id": version["id"], "name": name, "by": str(actor),
        "run_id": (started or {}).get("run_id"),
        "message": (f"{actor} approved '{name}' into the library"
                    + (" and started a run on it." if (started or {}).get("started") else "."))})
    emit_event(connection, project_id, "workflow.design_approved", str(actor),
               "workflow_version", str(version["id"]),
               {"draft_id": row["id"], "decision_id": decision["id"], "edited": bool(diff),
                "duplicate": bool(version.get("duplicate")),
                "run_id": (started or {}).get("run_id")})
    return {"already": False, "status": APPROVED, "draft_id": row["id"],
            "definition_id": row["workflow_definition_id"], "version_id": version["id"],
            "version": version.get("version"), "edited": bool(diff), "edit_diff": diff,
            "start": started}


# ── rejecting ───────────────────────────────────────────────────────────────────────────────

def on_rejected(connection: Connection, settings: Any, decision: Mapping[str, Any],
                actor: str, note: Optional[str]) -> dict[str, Any]:
    """THE CARD'S REJECTION (DecisionService._handle_non_approved_follow_on): `reject`, with the
    person's note as the reason."""
    del settings
    rec = _rec(decision)
    return reject(connection, str(decision.get("project_id") or ""),
                  str(rec.get("draft_id") or ""), actor=actor, reason=note,
                  decision_id=str(decision.get("id") or "") or None)


def reject(connection: Connection, project_id: str, draft_id: str, *, actor: str,
           reason: Optional[str], decision_id: Optional[str] = None) -> dict[str, Any]:
    """THE REJECTION: the reason is recorded, the draft is closed (locked, pending → rejected
    once), and the project keeps running the standard it fell back to. A reason is required; a
    rejection twice is a no-op. Raised through the card, or directly when the switch was off and
    no card was ever raised."""
    from . import workflow_design
    from .core import emit_event

    said = " ".join(str(reason or "").split())[:1000]
    row = draft_row(connection, project_id, draft_id, for_update=True)
    if row is None:
        return {"already": True, "status": "gone"}
    if row["status"] == REJECTED:
        return already(row)
    if row["status"] != PENDING:
        raise ReviewRefused(f"This draft is {row['status']}; it can no longer be rejected.")
    if not said:
        raise ReviewRefused("Say why you reject it: the reason is kept with the draft and counts "
                            "toward how BOSS designs the next one.", status=422)
    connection.execute(text(
        "UPDATE workflow_design_drafts SET status = 'rejected', reject_reason = :r, "
        "decided_by = :a, decided_at = now(), updated_at = now() "
        "WHERE id = :i AND status = 'pending'"),
        {"r": said, "a": str(actor), "i": row["id"]})
    fallback = row.get("fallback_workflow") or "the default workflow"
    name = str(row.get("name") or "Designed workflow")
    workflow_design.set_status(connection, project_id, {
        "status": REJECTED, "draft_id": row["id"], "name": name, "by": str(actor),
        "reason": said, "fallback": row.get("fallback_workflow"),
        "message": f"{actor} rejected '{name}': {said}. The project keeps running {fallback}."})
    emit_event(connection, project_id, "workflow.design_rejected", str(actor),
               "workflow_design_draft", str(row["id"]),
               {"decision_id": decision_id or row.get("decision_id"), "reason": said,
                "fallback": row.get("fallback_workflow")})
    return {"already": False, "status": REJECTED, "draft_id": row["id"], "reason": said,
            "fallback": row.get("fallback_workflow")}


__all__ = ["ACTION", "NotAPerson", "ReviewRefused", "already", "approving_with", "check_edit",
           "draft_row", "edit_diff", "get_draft", "list_drafts", "on_approved", "on_rejected",
           "raise_card", "reject", "require_a_person", "require_approver"]
