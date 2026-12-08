"""The start card's agents (BOSSAPP-1568, T5): who BOSS picked for every step of THIS start, why,
and the person's swaps — on top of T4's proposal (step_staffing.py), never a second decider.

WHAT THE CARD SHOWS (POST /v1/projects/{id}/work/staffing, `card`)
-------------------------------------------------------------------
For each step of the workflow Start would run: the agent, a few words on why (`why_short`), the
full reason and its signals (template, prompt fit, step fit, past runs here, skills, Passport,
default, model), whether it may be swapped (`swappable`, else `locked_why`), every project agent
as a candidate (`candidates`, eligible first, the others with `blocked_by`: sod | skill |
passport | paused and the reason), and — when nobody here fits the prompt — `weak` with one
Agency template to suggest (`suggest_template`).

The proposal is T4's own: `step_staffing.settle_for_start`, the SAME durable store keyed by
(project, version, prompt, fingerprint) the start door reads. A card settled for a prompt is the
proposal Start then reuses, so the run does what the card said and the model is asked once. A
caller who may not start work (no workflow:run:start) never makes the model be asked: the card
shows what was already judged, else the rule's pick.

THE PERSON'S SWAPS (`step_agents`: {step_id: role_key}) are this run's only (G6). A swap is
VALID only on a step T4 may restaff (a catalogue's soft default, or an agent step naming nobody),
to an agent that is on duty, does the step's kind of work (or holds its skills) and whose
Passport covers what the step's tools are checked against. NOTHING IS GRANTED.

`apply_picks` then RE-PLANS THE REST (A8), deterministically and without a model:
* a FOLLOWS step (Preview follows Build) moves with the step it follows, unless swapped itself;
* SEPARATION OF DUTIES: whoever builds never checks. A step on the other side holding the picked
  agent moves to its best other eligible agent; a fixed one (or no other agent) refuses the swap.
`start_agents` is what Start records on the run (`input.step_agents`, step_agents.RUN_STEP_AGENTS,
which beats the proposal in `with_run_agent`): the swaps, the steps they moved, and every
swappable step on the other side of a swap, pinned, so no later judgment can cross the line.

Behind `BOSS_START_CARD_AGENTS` (Settings.start_card_agents_enabled, on by default, every
edition) and T4's `BOSS_STEP_STAFFING`. Off: the card shows nothing and Start ignores no swap —
a swap sent while off is refused with the reason.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from sqlalchemy.engine import Connection

from . import step_agents, step_staffing as T4

_log = logging.getLogger(__name__)

#: G5: a step whose best eligible agent fits the prompt under this, while an Agency template for
#: the step's kind of work fits it at least this well, is a weak match.
WEAK_FIT = 0.15
#: How many skills a candidate row lists.
SKILLS_SHOWN = 4
#: How long the card's read waits for the model's judgment before answering by rule, `pending`
#: (the console reads again). Start's own door waits T4.JUDGE_SECONDS; a read never does.
READ_WAIT_SECONDS = 3.0
#: Create from template: how much a template's fit to the STEP (its kind of work) weighs against
#: its fit to the prompt. Above 1: the step's purpose outweighs incidental words in the prompt.
STEP_PURPOSE_WEIGHT = 2.0

#: How T4 decided each step → the card's tag (wireframe legend).
TAGS = {"model": "prompt", "ranked": "prompt", "default": "default", "only_holder": "default",
        "follows": "follows", "named": "fixed", "role_agent": "fixed", "not_staffed": "fixed",
        "gate": "you", "person_only": "you", "run_actor": "you", "at_run_time": "auto",
        "picked": "picked", "moved": "moved"}
#: T4 hows a swap may replace (the step itself must also be a soft default or a free agent step).
SWAPPABLE_HOWS = frozenset({"default", "model", "ranked", "follows", "only_holder",
                            "at_run_time"})


class PickRefused(ValueError):
    """A swap the card cannot make: {step_id, role_key, reason} per refused swap."""

    def __init__(self, refused: list[dict[str, Any]]):
        self.refused = refused
        super().__init__("; ".join(r["reason"] for r in refused))


def enabled(settings: Any) -> bool:
    """The start card's agents. With T4's proposal off (BOSS_STEP_STAFFING) the card still shows
    each step's own agent and checks a swap: the rule's plan, no prompt, no model."""
    return bool(getattr(settings, "start_card_agents_enabled", True))


# ── What a step is, for the card ─────────────────────────────────────────────────────────────


def swappable(step: dict[str, Any], entry: dict[str, Any]) -> bool:
    """G2: only what T4 may restaff — a catalogue's soft default, or an agent step that names
    nobody — and never a gate, a role agent's judgement or a person-only step."""
    if not isinstance(step, dict) or step_agents.is_gate(step):
        return False
    if str(entry.get("how") or "") not in SWAPPABLE_HOWS:
        return False
    binding = step.get("binding") if isinstance(step.get("binding"), dict) else {}
    if binding.get("custom_step"):
        return False
    if binding.get("agent_work"):
        return not step_agents.named_agent(step)
    return step_agents.is_default_captain(step)


def locked_why(entry: dict[str, Any], names: dict[str, str]) -> str:
    how = str(entry.get("how") or "")
    agent = names.get(str(entry.get("agent") or ""), str(entry.get("agent") or ""))
    if how == "gate":
        return "A gate: a person answers it. BOSS never puts an agent on a gate."
    if how == "named":
        return ("Named by the workflow: a choice somebody made is never replaced here. "
                "Change it in Workflows.")
    if how == "role_agent":
        return f"A role agent's judgement: {agent} always takes this step."
    if how in ("person_only", "run_actor"):
        return "Runs as whoever starts the run: " + str(entry.get("why") or "")
    if how == "not_staffed":
        return "A flow step BOSS runs itself; no agent is put on it."
    if how == "at_run_time":
        return str(entry.get("why") or "Settled when the step runs.")
    return "BOSS does not restaff this step."


def why_short(entry: dict[str, Any], labels: dict[str, str]) -> str:
    """A few words (at most four) for the collapsed row."""
    how = str(entry.get("how") or "")
    if how == "picked":
        return "you picked it"
    if how == "moved":
        return "never the builder"
    if how == "follows":
        lead = labels.get(str(entry.get("follows") or ""), "")
        return f"follows {lead}".strip() if lead else "starts what it built"
    if how == "model":
        return "best fit for prompt"
    if how == "ranked":
        return "fits this prompt"
    if how == "only_holder":
        return "only skill holder"
    if how == "at_run_time":
        return "picked when it runs"
    if how == "default":
        return "no agent on duty" if not entry.get("agent") else "workflow default"
    return {"gate": "a person answers", "named": "named by workflow",
            "role_agent": "role agent's judgement", "person_only": "runs as you",
            "run_actor": "runs as you", "not_staffed": "BOSS runs it"}.get(how, "")


def _side(step: dict[str, Any]) -> str:
    return T4._side(T4._capability(step)[0])  # noqa: SLF001 — the one side rule


# ── Who may take a step ──────────────────────────────────────────────────────────────────────


def eligibility(step: dict[str, Any], agents: list[dict[str, Any]], passport: Callable[[str], Any],
                settings: Any, names: dict[str, str]) -> dict[str, tuple[str, str]]:
    """{role_key: (blocked_by, why)} for every project agent: blocked_by "" when it may take the
    step (before separation of duties, which depends on the rest of the run)."""
    from ..identity.consent import step_agent_needs

    binding = step.get("binding") if isinstance(step.get("binding"), dict) else {}
    out: dict[str, tuple[str, str]] = {}
    if binding.get("agent_work"):
        active = [a for a in agents if a["lifecycle"] == "active"]
        skills, mcp = step_agents.step_scope(step)
        # A step scoped to skills or servers is run only by an agent holding all of them; one
        # scoped to nothing can be run by any agent on duty (as a named agent runs it).
        pool = ({a["role_key"] for a in step_agents._agent_work_pool(step, active)}  # noqa: SLF001
                if skills or mcp else {a["role_key"] for a in active})
        need = ", ".join(skills + mcp) or "a skill"
        for a in agents:
            key = a["role_key"]
            if a["lifecycle"] != "active":
                out[key] = ("paused", "Paused")
            elif key not in pool:
                out[key] = ("skill", f"Does not hold {need}")
            else:
                out[key] = ("", "")
        return out
    cap_key, _ = T4._capability(step)  # noqa: SLF001
    default = step_agents.named_agent(step)
    needs = step_agent_needs(cap_key)
    kin = {a["role_key"] for a in T4._kin(default, agents, passport, settings)}  # noqa: SLF001
    for a in agents:
        key = a["role_key"]
        if a["lifecycle"] != "active":
            out[key] = ("paused", "Paused")
        elif key not in kin:
            out[key] = ("skill", "Does other work than "
                        f"{names.get(default, default.replace('_', ' '))}")
        elif not T4._permitted(passport(key), needs):  # noqa: SLF001
            held = set(getattr(passport(key), "ceiling", None) or ())
            missing = ", ".join(sorted(set(needs) - held)) or "what this step needs"
            out[key] = ("passport", f"Passport lacks {missing}")
        else:
            out[key] = ("", "")
    return out


# ── Swaps, and the rest re-planned ───────────────────────────────────────────────────────────


def apply_picks(spec: dict[str, Any], entries: dict[str, dict[str, Any]],
                picks: dict[str, str], *, swappable_ids: set[str],
                eligible: dict[str, dict[str, tuple[str, str]]],
                ranked: dict[str, list[str]], names: dict[str, str],
                labels: dict[str, str]) -> tuple[dict[str, dict[str, Any]], dict[str, str],
                                                 list[dict[str, Any]]]:
    """PURE: (the final entries, the map Start records, the refused swaps).

    `eligible[sid][role]` is `eligibility`'s verdict; `ranked[sid]` the step's candidates best
    first. Every refusal says why, in words a person can act on."""
    final = {sid: dict(e) for sid, e in entries.items()}
    refused: list[dict[str, Any]] = []
    steps = {str(s.get("id")): s for s in spec.get("steps") or [] if isinstance(s, dict)
             and s.get("id")}

    def name(key: str) -> str:
        return names.get(key, key.replace("_", " "))

    valid: dict[str, str] = {}
    for sid, role in picks.items():
        sid, role = str(sid), str(role or "").strip().lower()
        if sid not in steps:
            refused.append({"step_id": sid, "role_key": role,
                            "reason": f"'{sid}' is not a step of this workflow"})
        elif sid not in swappable_ids:
            refused.append({"step_id": sid, "role_key": role,
                            "reason": f"{labels.get(sid, sid)} is fixed: its agent is not swapped"})
        elif role not in eligible.get(sid, {}):
            refused.append({"step_id": sid, "role_key": role,
                            "reason": f"{role} is not an agent of this project"})
        elif eligible[sid][role][0]:
            refused.append({"step_id": sid, "role_key": role,
                            "reason": f"{name(role)} cannot run {labels.get(sid, sid)}: "
                                      f"{eligible[sid][role][1]}"})
        else:
            valid[sid] = role
    for sid, role in valid.items():
        before = final[sid].get("agent")
        final[sid].update({"agent": role, "how": "picked", "previous": before,
                           "why": "you picked it for this run"
                                  + (f" (BOSS's pick was {name(before)})" if before and before != role
                                     else "")})
        for key in ("weak", "suggested", "suggested_template"):
            final[sid].pop(key, None)
    # G7: a FOLLOWS step moves with the step it follows, unless swapped itself.
    for sid, step in steps.items():
        cap_key = T4._capability(step)[0]  # noqa: SLF001
        if cap_key not in T4.FOLLOWS or sid in valid or sid not in swappable_ids:
            continue
        lead = next((lid for lid, ls in steps.items() if lid in valid
                     and T4._capability(ls)[0] in T4.FOLLOWS[cap_key]), None)  # noqa: SLF001
        if lead is None:
            continue
        role = valid[lead]
        if role != final[sid].get("agent") and not (eligible.get(sid, {}).get(role) or ("x",))[0]:
            final[sid].update({"agent": role, "how": "follows", "follows": lead,
                               "why": f"starts the app it built: {name(role)} has "
                                      f"{labels.get(lead, lead)} in this run"})
    for sid in valid:
        if T4._capability(steps[sid])[0] in T4.FOLLOWS:  # noqa: SLF001
            final[sid]["why"] += "; it no longer follows the step before it"
    # SEPARATION OF DUTIES across the run: whoever builds never checks.
    sides = {sid: _side(step) for sid, step in steps.items()}
    moved: set[str] = set()
    pinned: set[str] = set()

    def undo(sid: str, role: str) -> None:
        final[sid] = dict(entries[sid])
        valid.pop(sid, None)
        for o in [o for o in moved if final[o].get("previous") == role]:
            final[o] = dict(entries[o])
            moved.discard(o)

    for sid, role in list(valid.items()):
        side = sides.get(sid)
        if not side:
            continue
        for other, other_side in sides.items():
            if other == sid or not other_side or other_side == side:
                continue
            pinned.add(other)
            entry = final[other]
            if not entry.get("agent") and entry.get("how") == "at_run_time" \
                    and other in swappable_ids:
                # AN AGENT STEP SETTLED WHEN IT RUNS could pick the swapped agent then: it is
                # pinned now to its best other holder, so no run-time pick can cross the line.
                alt = next((r for r in ranked.get(other, []) if r != role
                            and not eligible.get(other, {}).get(r, ("x",))[0]
                            and not _crosses(r, other, sides, final)), None)
                if alt:
                    entry.update({"agent": alt, "how": "moved", "previous": None,
                                  "why": f"pinned to {name(alt)}: {name(role)} has "
                                         f"{labels.get(sid, sid)} in this run, and whoever "
                                         "builds never checks"})
                    moved.add(other)
                continue
            if acting(other, final, sides) != role:
                continue
            if other in valid:
                refused.append({"step_id": sid, "role_key": role, "reason":
                                f"{name(role)} cannot take both {labels.get(sid, sid)} and "
                                f"{labels.get(other, other)}: whoever builds never checks"})
                undo(sid, role)
                break
            alt = next((r for r in ranked.get(other, []) if r != role
                        and not eligible.get(other, {}).get(r, ("x",))[0]
                        and not _crosses(r, other, sides, final)), None)
            if other not in swappable_ids or alt is None:
                refused.append({"step_id": sid, "role_key": role, "reason":
                                f"{name(role)} has {labels.get(other, other)} in this run"
                                + (" (fixed by the workflow)" if other not in swappable_ids
                                   else " and nobody else here can take it")
                                + ": whoever builds never checks"})
                undo(sid, role)
                break
            final[other].update({"agent": alt, "how": "moved", "previous": role,
                                 "why": f"{name(role)} has {labels.get(sid, sid)} in this run, "
                                        f"so {name(alt)} takes it: whoever builds never checks"})
            moved.add(other)
    # A step that followed a swap later refused follows nothing: back to the proposal.
    for sid, e in list(final.items()):
        if e.get("how") == "follows" and e.get("follows") and e["follows"] not in valid:
            final[sid] = dict(entries[sid])
    # What Start records: the swaps, what they moved, and the other side of a swap, pinned.
    start: dict[str, str] = {}
    if valid:
        followers = {sid for sid, e in final.items()
                     if e.get("how") == "follows" and e.get("follows") in valid}
        for sid in sorted(set(valid) | moved | pinned | followers):
            agent = final[sid].get("agent")
            if sid in swappable_ids and agent:
                start[sid] = str(agent)
    return final, start, refused


def acting(sid: str, final: dict[str, dict[str, Any]], sides: dict[str, str]) -> str:
    """Who will act on a step for separation of duties: its agent, or — a BUILD step left with
    nobody named — the default builder it resolves to at run time."""
    entry = final.get(sid) or {}
    agent = str(entry.get("agent") or "")
    if not agent and sides.get(sid) == "build":
        agent = str(entry.get("default") or "")
    return agent


def _crosses(role: str, sid: str, sides: dict[str, str], final: dict[str, dict[str, Any]]) -> bool:
    side = sides.get(sid)
    return bool(side) and any(acting(o, final, sides) == role for o, s in sides.items()
                              if s and s != side and o != sid)


# ── The weak match and its template ──────────────────────────────────────────────────────────


def templates_for(settings: Any, brief: str, kin_roles: set[str], linked: set[str],
                  limit: int = 3, *, step: Optional[dict[str, Any]] = None,
                  role: str = "") -> list[dict[str, Any]]:
    """The Agency templates for this step's kind of work, that no agent here is linked to yet:
    what Create from template offers (section D), best first.

    THE STEP'S PURPOSE OUTRANKS THE PROMPT'S WORDS (walk N-6, 2026-12-08). Ranked by the prompt
    alone, a HelpDesk prompt about "AI" and "code" put "AI-Generated Code Security Auditor" BEST
    for the More tests step, ahead of Test Automation Engineer: incidental words beat the kind
    of work. So, in this order:
      1. a template written for the step's own role (`role`: the step's default, e.g. qa for
         More tests, security_reviewer for Security review) comes before any other kin;
      2. then by fit = how well it fits the prompt + STEP_PURPOSE_WEIGHT x how well it fits the
         step itself (its capability's label and summary, its skills, its ask).
    `fit` stays the prompt's fit (what the weak-match rule, G5, compares)."""
    try:
        from . import agent_templates

        root = agent_templates._root(settings)  # noqa: SLF001
        idf, unseen, vectors = agent_templates._index(root)  # noqa: SLF001
        want = T4._unit(T4._words(brief), idf, unseen) if brief.strip() else {}  # noqa: SLF001
        need = T4._unit(T4.step_words(step), idf, unseen) if step else {}  # noqa: SLF001
        role = str(role or "").strip().lower()
        scored = []
        for t in agent_templates._catalogue(root):  # noqa: SLF001
            if (kin_roles and t["role_key"] not in kin_roles) or t["id"] in linked:
                continue
            vec = vectors.get(t["id"]) or {}
            fit = T4._cos(want, vec) if want else 0.0  # noqa: SLF001
            step_fit = T4._cos(need, vec) if need else 0.0  # noqa: SLF001
            own = bool(role) and t["role_key"] == role
            scored.append((own, fit + STEP_PURPOSE_WEIGHT * step_fit, fit, step_fit, t))
    except Exception:  # noqa: BLE001 — no catalogue: nothing to offer
        _log.debug("start card: no template catalogue", exc_info=True)
        return []
    scored.sort(key=lambda x: (not x[0], -x[1], x[4]["id"]))
    return [{"template_id": t["id"], "name": t["name"], "division": t.get("division_label") or "",
             "fit": round(fit, 3), "step_fit": round(step_fit, 3), "own_role": own,
             "role_key": t["role_key"], "why": _about(t.get("description"))}
            for own, _, fit, step_fit, t in scored[:limit]]


def _about(text_: Any) -> str:
    return T4._about(text_, 140)  # noqa: SLF001


# ── The card ─────────────────────────────────────────────────────────────────────────────────


def _version(connection: Connection, project_id: str, workflow_key: str, work_class: str
             ) -> tuple[Optional[str], dict[str, Any]]:
    from . import workflows

    version_id = T4._start_version(connection, project_id, workflow_key=workflow_key,  # noqa: SLF001
                                   work_class=work_class)
    if not version_id:
        return None, {}
    version = workflows._version_row(connection, project_id, version_id)  # noqa: SLF001
    return version_id, workflows._published_spec(  # noqa: SLF001
        version["spec"], workflows.project_roster(connection, project_id))


def _proposal(engine: Any, settings: Any, project_id: str, run_input: dict[str, Any], *,
              workflow_key: str, work_class: str, may_judge: bool, wait_s: float
              ) -> tuple[Optional[dict[str, Any]], bool]:
    """(T4's proposal for this start, still being judged). The same store Start reads."""
    brief = T4.brief_of(run_input)
    if may_judge and brief:
        got = T4.settle_for_start(engine, settings, project_id, run_input=run_input,
                                  workflow_key=workflow_key, work_class=work_class,
                                  wait_s=wait_s, only_if_free=True)
        if got is not None:
            return got, False
        plain = T4._settle(engine, settings, project_id, brief, workflow_key=workflow_key,  # noqa: SLF001
                           work_class=work_class, decide=None)
        return plain, bool(T4.enabled(settings) and T4.judgment_enabled(settings))
    return T4._settle(engine, settings, project_id, brief, workflow_key=workflow_key,  # noqa: SLF001
                      work_class=work_class, decide=None), False


def card(engine: Any, settings: Any, project_id: str, *, run_input: dict[str, Any],
         workflow_key: str = "", work_class: str = "", picks: Optional[dict[str, str]] = None,
         may_judge: bool = True, wait_s: float = READ_WAIT_SECONDS) -> dict[str, Any]:
    """The start card's Agents panel for this start, with the person's swaps applied.

    A READ THAT NEVER WAITS ON A MODEL (N-4): it waits at most READ_WAIT_SECONDS for the
    judgment (joining one already in flight for this prompt, never starting a second, and none
    at all while every judgment slot is busy), then answers by rule with `pending`, and the
    console reads again. A model that is slow or busy is never a failed read."""
    if not enabled(settings):
        return {"enabled": False, "available": False, "steps": [], "start_agents": {},
                "refused": [], "reason": "Agents are not picked on the start card here "
                "(BOSS_START_CARD_AGENTS or BOSS_STEP_STAFFING is off)."}
    proposal, pending = _proposal(engine, settings, project_id, run_input,
                                  workflow_key=workflow_key, work_class=work_class,
                                  may_judge=may_judge, wait_s=wait_s)
    with engine.connect() as connection:
        version_id, spec = _version(connection, project_id, workflow_key, work_class)
        if not version_id:
            return {"enabled": True, "available": False, "steps": [], "start_agents": {},
                    "refused": [], "reason": "No workflow runs for this work yet."}
        out = build(connection, settings, project_id, spec, proposal or {}, run_input,
                    picks or {})
        if connection.in_transaction():
            connection.commit()
    out.update({"enabled": True, "available": True, "workflow_version_id": version_id,
                "pending": bool(pending), "may_judge": bool(may_judge)})
    return out


def build(connection: Connection, settings: Any, project_id: str, spec: dict[str, Any],
          proposal: dict[str, Any], run_input: dict[str, Any], picks: dict[str, str]
          ) -> dict[str, Any]:
    """The card over a proposal already made: rows, candidates, swaps applied."""
    from .project_experience.common import agents as roster_of, face
    from .project_experience.new_work import steps as plan_steps

    brief = T4.brief_of(run_input)
    roster = roster_of(connection, project_id)
    agents = T4._profiles(connection, settings, project_id)  # noqa: SLF001
    passport = T4._Passports(connection, project_id)  # noqa: SLF001
    names = {a["role_key"]: str((roster.get(a["role_key"]) or {}).get("role") or a["name"])
             for a in agents}
    experience = T4._experience(connection, project_id) if brief else {}  # noqa: SLF001
    stack = T4.project_stack(connection, project_id) if brief else {}
    weights = T4._idf(settings)  # noqa: SLF001
    by_id = {str(s.get("id")): s for s in spec.get("steps") or [] if isinstance(s, dict)
             and s.get("id")}
    rows = [r for r in plan_steps(connection, project_id, spec, roster) if r["id"] in by_id]
    labels = {r["id"]: r["label"] for r in rows}
    if not proposal.get("steps") and not T4.enabled(settings):
        # T4's proposal is off: the rule's plan of each step's own agent (no prompt, no model).
        proposal = T4.plan(spec, "", agents, settings=settings, passport=passport,
                           model_ready=False)
    entries = {sid: dict(e) for sid, e in (proposal.get("steps") or {}).items()
               if isinstance(e, dict)}
    for r in rows:
        entries.setdefault(r["id"], {"agent": None, "how": "not_staffed",
                                     "why": "no proposal was made for this step"})
    swap_ids = {sid for sid in entries if sid in by_id and swappable(by_id[sid], entries[sid])}
    eligible: dict[str, dict[str, tuple[str, str]]] = {}
    ranked: dict[str, list[dict[str, Any]]] = {}
    for sid in swap_ids:
        step = by_id[sid]
        eligible[sid] = eligibility(step, agents, passport, settings, names)
        default = step_agents.named_agent(step) if step_agents.is_default_captain(step) else ""
        ranked[sid] = T4.rank(brief, step, agents, default=default,
                              experience=experience.get(sid, {}), settings=settings,
                              weights=weights, stack=stack)
        # BOSS's pick first, then the eligible by fit (G3).
        pick = entries[sid].get("agent")
        ranked[sid].sort(key=lambda r: (r["role_key"] != pick, bool(eligible[sid].get(
            r["role_key"], ("x",))[0])))
    final, start, refused = apply_picks(
        spec, entries, {str(k): str(v) for k, v in picks.items()}, swappable_ids=swap_ids,
        eligible=eligible, ranked={k: [r["role_key"] for r in v] for k, v in ranked.items()},
        names=names, labels=labels)
    sides = {sid: _side(by_id[sid]) for sid in by_id}
    linked = {str((a.get("template") or {}).get("template_id") or "") for a in agents}
    model = proposal.get("model") or {}
    out_rows = []
    for r in rows:
        sid = r["id"]
        entry = final.get(sid) or {}
        how = str(entry.get("how") or "")
        agent = str(entry.get("agent") or "")
        row: dict[str, Any] = {
            "id": sid, "label": r["label"], "you": bool(r.get("you")) or how == "gate",
            "approve": r.get("approve") or "", "agent": face(roster, agent) if agent else None,
            "how": how, "tag": TAGS.get(how, "default"), "why": T4.plain_text(entry.get("why"), 500),
            "why_short": why_short(entry, labels), "default": entry.get("default"),
            "default_agent": face(roster, entry.get("default")) if entry.get("default") else None,
            "follows": entry.get("follows"), "previous": entry.get("previous"),
            "swappable": sid in swap_ids, "side": sides.get(sid) or None,
            "locked_why": "" if sid in swap_ids else locked_why(entry, names),
            "weak": False, "suggest_template": None, "signals": [], "candidates": [],
            "templates": []}
        if sid in swap_ids:
            row["candidates"] = _candidates(ranked[sid], eligible[sid], roster, agents, final,
                                            sid, sides, agent, entry.get("default"), names, labels)
            mine = next((x for x in ranked[sid] if x["role_key"] == agent), None)
            row["signals"] = _signals(mine, entry, agents, passport, by_id[sid], model)
            best = max((x["brief_fit"] for x in ranked[sid]
                        if not eligible[sid].get(x["role_key"], ("x",))[0]), default=0.0)
            row["templates"] = templates_for(
                settings, brief, _kin_roles(by_id[sid], agents, passport, settings), linked,
                step=by_id[sid], role=_own_role(by_id[sid]))
            top = row["templates"][0] if row["templates"] else None
            # G5: nobody here fits the prompt, and a template for this kind of work does.
            if brief.strip() and how != "picked" and best < WEAK_FIT and top \
                    and top["fit"] >= WEAK_FIT:
                row.update({"weak": True, "suggest_template": top, "best_fit": round(best, 3),
                            "why_short": "weak match · kept"})
        out_rows.append(row)
    staffed = [x for x in out_rows if x["agent"] and not x["you"]]
    return {
        "brief": brief[:300], "steps": out_rows, "start_agents": start, "refused": refused,
        "picks": {k: v for k, v in picks.items() if k in start and start[k] == v},
        "counts": {"steps": len(out_rows), "agents": len({x["agent"]["role_key"] for x in staffed}),
                   "staffed": len(staffed), "you": sum(1 for x in out_rows if x["you"]),
                   "moved": sum(1 for x in out_rows if x["tag"] in ("prompt", "picked", "moved")
                                or (x["tag"] == "follows")),
                   "weak": sum(1 for x in out_rows if x["weak"])},
        "model": {"connected": bool(model.get("connected")), "asked": bool(model.get("asked")),
                  "status": str(model.get("status") or "not_needed"),
                  "cached": bool(model.get("cached")) or proposal.get("settled") == "stored",
                  "steps": len(model.get("steps") or [])},
        "settled": proposal.get("settled") or "rule",
    }


def _own_role(step: dict[str, Any]) -> str:
    """The role whose kind of work this step IS: its default agent (More tests: qa), or none for
    an agent step that names nobody."""
    binding = step.get("binding") if isinstance(step.get("binding"), dict) else {}
    if binding.get("agent_work"):
        return ""
    return str(step_agents.named_agent(step) or "")


def _kin_roles(step: dict[str, Any], agents: list[dict[str, Any]], passport: Callable[[str], Any],
               settings: Any) -> set[str]:
    binding = step.get("binding") if isinstance(step.get("binding"), dict) else {}
    if binding.get("agent_work"):
        return set()
    default = step_agents.named_agent(step)
    kin = T4._kin(default, agents, passport, settings)  # noqa: SLF001
    out = {default} | {a["role_key"] for a in kin}
    out |= {str((a.get("template") or {}).get("role_key") or "") for a in kin}
    return {r for r in out if r}


def _candidates(ranked: list[dict[str, Any]], eligible: dict[str, tuple[str, str]],
                roster: dict[str, Any], agents: list[dict[str, Any]],
                final: dict[str, dict[str, Any]], sid: str, sides: dict[str, str], pick: str,
                default: Any, names: dict[str, str], labels: dict[str, str]
                ) -> list[dict[str, Any]]:
    from .project_experience.common import face

    by_key = {a["role_key"]: a for a in agents}
    out = []
    for r in ranked:
        key = r["role_key"]
        a = by_key.get(key) or {}
        blocked, why = eligible.get(key, ("skill", "Not an agent of this project"))
        if not blocked and _crosses(key, sid, sides, final):
            other = next((labels.get(o, o) for o, s in sides.items() if s and s != sides.get(sid)
                          and acting(o, final, sides) == key), "")
            blocked, why = "sod", (f"Has {other} in this run: whoever builds never checks")
        template = a.get("template") or {}
        out.append({
            **(face(roster, key) or {"name": key, "role_key": key}),
            "role": names.get(key, ""),
            "template": {"id": template.get("template_id"), "name": template.get("name")}
            if template.get("name") else None,
            "skills": list(a.get("holds") or [])[:SKILLS_SHOWN],
            "score": r["score"], "brief_fit": r["brief_fit"],
            "eligible": not blocked, "blocked_by": blocked or None, "blocked_why": why or None,
            "boss_pick": key == pick, "is_default": key == default,
        })
    out.sort(key=lambda c: (not c["eligible"], not c["boss_pick"], -float(c["score"] or 0)))
    return out


def _signals(mine: Optional[dict[str, Any]], entry: dict[str, Any], agents: list[dict[str, Any]],
             passport: Callable[[str], Any], step: dict[str, Any], model: dict[str, Any]
             ) -> list[dict[str, Any]]:
    """A3: the ranker's signals for the step's agent, as {kind, label, value}."""
    out: list[dict[str, Any]] = []
    agent = str(entry.get("agent") or "")
    if not agent:
        return out
    a = next((x for x in agents if x["role_key"] == agent), {})
    template = a.get("template") or {}
    if template.get("name"):
        out.append({"kind": "template", "label": "Template", "value": template["name"]})
    if mine:
        out.append({"kind": "brief_fit", "label": "Fits the prompt", "value": f"{mine['brief_fit']:.2f}"})
        out.append({"kind": "step_fit", "label": "Fits the step", "value": f"{mine['step_fit']:.2f}"})
        for s in mine.get("signals") or []:
            if s.startswith("ran this step here"):
                out.append({"kind": "experience", "label": "Past runs here", "value": s})
    if a.get("holds"):
        out.append({"kind": "skills", "label": "Holds",
                    "value": ", ".join(list(a["holds"])[:SKILLS_SHOWN])})
    from ..identity.consent import step_agent_needs

    needs = step_agent_needs(T4._capability(step)[0])  # noqa: SLF001
    if needs:
        out.append({"kind": "passport", "label": "Passport",
                    "value": "covers " + ", ".join(sorted(needs))
                    if T4._permitted(passport(agent), tuple(needs)) else "not checked"})  # noqa: SLF001
    if entry.get("default") and entry.get("default") != agent:
        out.append({"kind": "default", "label": "Default was", "value": str(entry["default"])})
    if entry.get("how") == "model":
        out.append({"kind": "model", "label": "Decision model",
                    "value": "cached" if model.get("cached") else "one batched call"})
    return out


# ── At Start ─────────────────────────────────────────────────────────────────────────────────


def start_agents(engine: Any, settings: Any, project_id: str, *, run_input: dict[str, Any],
                 workflow_key: str = "", work_class: str = "",
                 picks: dict[str, str], drop_refused: bool = False) -> dict[str, str]:
    """What Start records as `input.step_agents` for these swaps: decided HERE, by the server,
    from the same proposal the card showed (the stored judgment, never a new model call).
    Raises PickRefused with every reason when any swap cannot be made — or, `drop_refused` (a
    conversation's card, whose picks a model proposed), leaves those steps to BOSS's proposal."""
    clean = {str(k): str(v or "").strip().lower() for k, v in (picks or {}).items()
             if str(k).strip()}
    if not clean:
        return {}
    if not enabled(settings):
        if drop_refused:
            return {}
        raise PickRefused([{"step_id": k, "role_key": v, "reason": "Agents are not swapped on "
                            "the start card here (BOSS_START_CARD_AGENTS is off)"}
                           for k, v in clean.items()])
    made = card(engine, settings, project_id, run_input=run_input, workflow_key=workflow_key,
                work_class=work_class, picks=clean, may_judge=False)
    if not made.get("available"):
        if drop_refused:
            return {}
        raise PickRefused([{"step_id": k, "role_key": v, "reason": str(made.get("reason"))}
                           for k, v in clean.items()])
    if made["refused"] and not drop_refused:
        raise PickRefused(made["refused"])
    return dict(made["start_agents"])


def recheck(connection: Connection, settings: Any, project_id: str, version_id: str,
            run_input: dict[str, Any]) -> dict[str, Any]:
    """A run's input COPIED into a new run (a replay of a failure), with its start-card swaps
    checked again against the project as it is NOW: a swap whose agent was paused, lost its
    Passport or its skills since, or that would now cross separation of duties, is dropped and
    the step goes back to BOSS's proposal. The map is never copied unchecked. Never raises: on
    any doubt every swap is dropped."""
    picks = run_input.get(step_agents.RUN_STEP_AGENTS) if isinstance(run_input, dict) else None
    out = {k: v for k, v in (run_input or {}).items() if k != step_agents.RUN_STEP_AGENTS}
    if not isinstance(picks, dict) or not picks or not enabled(settings):
        return out
    try:
        from . import workflows

        with connection.begin_nested():
            version = workflows._version_row(connection, project_id, str(version_id))  # noqa: SLF001
            spec = workflows._published_spec(  # noqa: SLF001
                version["spec"], workflows.project_roster(connection, project_id))
            proposal = run_input.get(T4.RUN_STAFFING)
            if not isinstance(proposal, dict) or not proposal.get("steps"):
                proposal = T4.propose(connection, settings, project_id, spec,
                                      T4.brief_of(run_input), model_ready=False)
            made = build(connection, settings, project_id, spec, proposal, run_input,
                         {str(k): str(v) for k, v in picks.items() if v})
    except Exception:  # noqa: BLE001 — unsure: BOSS's proposal staffs the copy
        _log.warning("start card: swaps of a replayed run not re-checked; dropped", exc_info=True)
        return out
    if made["start_agents"]:
        out[step_agents.RUN_STEP_AGENTS] = dict(made["start_agents"])
    return out

