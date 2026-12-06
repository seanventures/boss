"""Who should run each step of THIS run: a proposal from the prompt, the project's agents and
their templates (BOSSAPP-1567, docs/design/DYNAMIC_WORKFLOW_DESIGN.md §4.2).

WHY THIS EXISTS
---------------
A standard workflow staffs its steps from a static dict (workflow_catalogue.DEFAULT_STEP_AGENTS),
so a "React dashboard" and a "Kafka consumer" got the same agents: the Engineering Captain built
both, whatever specialists the project had. The prompt counted only when the drafting model
happened to name a captain, or when several agents held a custom step's skills.

`propose(connection, settings, project_id, spec, brief)` answers, for every step of the spec:
the agent, how it was decided, why, and the alternatives — computed once when a run starts and
recorded on the run's input under RUN_STAFFING, so a start card (T5) can show "who and why" and
offer a swap, and the design meeting (T8) can reuse the same ranker (`rank_for_brief`).

WHAT IS STAFFED, AND WHAT IS NEVER TOUCHED
------------------------------------------
* A gate is answered by a person. It is never staffed.
* An agent the workflow or the operator NAMED is a real choice and is kept (`named`). Only a
  catalogue's SOFT default (`step_agents.is_default_captain`) or an agent step naming nobody is
  re-staffed — and a start card's pick (`step_agents.RUN_STEP_AGENTS`) still beats the proposal.
* A built-in step whose tool needs a permission no agent may hold runs as the person who started
  the run (`person_only`), exactly as `step_agents.resolve` already does.
* A built-in step the catalogue gives no agent runs as the run's actor (`run_actor`), as today;
  a custom step runs as whoever holds its skill, decided at run time (`at_run_time`).
* A step that is a role agent's judgement (Capability.role_agent: the Acceptance Agent, the AML
  Analyst, ...) keeps that agent (`role_agent`).

THE CANDIDATES for a soft-default step are the agents that do the same kind of work as its
default: the same team AND the same Passport preset (the Engineering Captain's kin are the
Frontend, Backend and Software Engineers), plus any agent whose T1 template was written for one
of those roles. Each must be on duty and — when it has a Passport — hold every delegable
permission the step's tools are checked against (identity.consent._capability_needs). An agent
step's candidates are the agents holding every skill it is scoped to (`_agent_work_pool`).
NOTHING IS GRANTED: a proposal only chooses among agents who can already do the step.

THE RANKING is deterministic and spends nothing. Each candidate is scored by TF-IDF similarity
(weights from the Agency template catalogue, as agent_templates does) of the agent — its name,
mission, outcomes, team and its LINKED template — against the brief and against the step, plus a
small prior for the catalogue default (so a specialist must earn the step from the brief) and a
small bonus or malus from its own finished and failed runs of this step on this project.

* One candidate, no brief, or a clear lead: the rule decides (`default`, `ranked`, `only_holder`).
* Two or more within CLOSE_MARGIN of each other: those steps are put to the decision model in
  ONE batched call for the whole workflow (never one per step), bounded to MAX_MODEL_STEPS
  steps and MODEL_CHOICES agents each. With no model, the catalogue default is kept (`default`),
  else the rule's best.

AT RUN TIME NOTHING NEW DECIDES. `step_agents.with_run_agent` applies the recorded proposal as a
soft captain (a paused or deleted proposed agent hands the step back to Auto) and
`step_agents.resolve` stays the single run-time decider, writing the proposal's reason into
`ran_as.why`.

Behind `BOSS_STEP_STAFFING` (Settings.step_staffing_enabled, on by default). Off, runs start
exactly as before.
"""
from __future__ import annotations

import logging
import math
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

from . import step_agents

_log = logging.getLogger(__name__)

#: The run-input key the proposal is recorded under. Server-only: workflows.start_run writes it,
#: and a caller's own is dropped (workflows.SERVER_ONLY_INPUTS).
RUN_STAFFING = step_agents.RUN_STAFFING
VERSION = 1

#: The catalogue default's head start. A specialist takes the step only when the brief says
#: more about it than about the default by at least this much.
DEFAULT_PRIOR = 0.06
#: How much a candidate's fit to the STEP counts beside its fit to the brief.
STEP_WEIGHT = 0.1
#: Two candidates scoring within this of each other are a judgement, not a rule.
CLOSE_MARGIN = 0.02
#: A candidate's own record on this step: at most this much either way.
EXPERIENCE_WEIGHT = 0.03
#: The one batched decision: at most this many steps, and this many agents for each.
MAX_MODEL_STEPS = 12
MODEL_CHOICES = 4
#: How many alternatives a proposal lists for a start card's swap.
ALTERNATIVES = 4

#: The words of a run's input that are its prompt.
BRIEF_KEYS = ("title", "directive", "instructions", "brief", "description", "idea", "goal")

#: How each step was staffed. Every one comes with a `why` an operator can read.
HOWS = ("gate", "named", "person_only", "run_actor", "at_run_time", "role_agent", "default",
        "only_holder", "ranked", "model", "follows", "not_staffed")

#: A step that FOLLOWS another's agent rather than being ranked on its own: the builder starts
#: the app it built (workflow_catalogue.DEFAULT_STEP_AGENTS, "preview").
FOLLOWS: dict[str, frozenset[str]] = {
    "preview": frozenset({"build", "retry_build", "security_fix"}),
}

#: Said on every soft step when no model is connected: the run starts exactly as before.
NO_MODEL_WHY = ("the workflow's default; no model is connected, so the prompt does not change "
                "who runs it")


def enabled(settings: Any) -> bool:
    return bool(getattr(settings, "step_staffing_enabled", True))


def brief_of(run_input: Any) -> str:
    """The prompt a run was started with: its title, directive and instructions."""
    if not isinstance(run_input, dict):
        return ""
    parts: list[str] = []
    for key in BRIEF_KEYS:
        value = run_input.get(key)
        if isinstance(value, str) and value.strip() and value.strip() not in parts:
            parts.append(value.strip())
    return "\n".join(parts)[:4000]


# ── Similarity (the template catalogue sets the weights) ─────────────────────────────────────


def _idf(settings: Any) -> tuple[dict[str, float], float]:
    try:
        from . import agent_templates

        idf, unseen, _ = agent_templates._index(agent_templates._root(settings))  # noqa: SLF001
        if idf:
            return idf, unseen
    except Exception:  # noqa: BLE001 — no catalogue: every word weighs the same
        _log.debug("step staffing: no template catalogue for weights", exc_info=True)
    return {}, 1.0


def _words(*parts: Any) -> list[str]:
    from .agent_templates import _words as words

    return words(*parts)


def _unit(words: Iterable[str], idf: dict[str, float], unseen: float) -> dict[str, float]:
    bag = Counter(words)
    vec = {w: (1.0 + math.log(c)) * idf.get(w, unseen) for w, c in bag.items()}
    norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
    return {w: v / norm for w, v in vec.items()}


def _cos(a: dict[str, float], b: dict[str, float]) -> float:
    if len(a) > len(b):
        a, b = b, a
    return sum(v * b.get(w, 0.0) for w, v in a.items())


def agent_words(agent: dict[str, Any]) -> list[str]:
    """What an agent IS, in words: its name, mission, outcomes, team and linked template."""
    template = agent.get("template") if isinstance(agent.get("template"), dict) else {}
    outcomes = agent.get("outcomes") if isinstance(agent.get("outcomes"), list) else []
    return _words(agent.get("name"), agent.get("name"), agent.get("mission"),
                  " ".join(str(o) for o in outcomes), agent.get("team"),
                  agent.get("role_key"), template.get("name"), template.get("name"),
                  template.get("description"), template.get("division_label"),
                  template.get("vibe"))


def step_words(step: dict[str, Any]) -> list[str]:
    """What a step NEEDS, in words: its capability's label and summary, its skills, its ask."""
    binding = step.get("binding") if isinstance(step.get("binding"), dict) else {}
    label = summary = ""
    skills: list[str] = []
    capability = str(binding.get("capability") or "")
    if capability:
        try:
            from . import workflow_capabilities

            cap = workflow_capabilities.get(capability)
            label, summary, skills = cap.label, cap.summary, list(cap.skills or ())
        except Exception:  # noqa: BLE001 — an unknown capability: its key still says something
            label = capability
    scoped, mcp = step_agents.step_scope(step)
    inputs = binding.get("inputs") if isinstance(binding.get("inputs"), dict) else {}
    ask = inputs.get("instructions") if isinstance(inputs.get("instructions"), str) else ""
    return _words(label, label, summary, " ".join(skills + scoped + mcp), step.get("label"),
                  step.get("id"), ask)


def rank(brief: str, step: dict[str, Any], candidates: Iterable[dict[str, Any]], *,
         default: str = "", experience: Optional[dict[str, tuple[int, int]]] = None,
         settings: Any = None, weights: Optional[tuple[dict[str, float], float]] = None,
         ) -> list[dict[str, Any]]:
    """THE RANKER, pure: `candidates` best first, as [{role_key, score, brief_fit, step_fit,
    signals}]. Deterministic: equal scores keep the default first, then role_key order.

    `experience` is {role_key: (finished, failed)} for this step on this project."""
    idf, unseen = weights if weights is not None else _idf(settings)
    want = _unit(_words(brief), idf, unseen) if brief.strip() else {}
    need = _unit(step_words(step), idf, unseen)
    out: list[dict[str, Any]] = []
    for agent in candidates:
        key = str(agent["role_key"])
        mine = _unit(agent_words(agent), idf, unseen)
        brief_fit = _cos(want, mine) if want else 0.0
        step_fit = _cos(need, mine)
        score = brief_fit + STEP_WEIGHT * step_fit
        signals = [f"fits the brief {brief_fit:.2f}", f"fits the step {step_fit:.2f}"]
        if key == default:
            score += DEFAULT_PRIOR
            signals.append("the workflow's default for this step")
        done, failed = (experience or {}).get(key, (0, 0))
        if done or failed:
            score += EXPERIENCE_WEIGHT * (done - failed) / (done + failed + 2)
            signals.append(f"ran this step here {done} time(s) to the end, {failed} failed")
        template = agent.get("template") if isinstance(agent.get("template"), dict) else {}
        if template.get("name"):
            signals.append(f"template: {template['name']}")
        out.append({"role_key": key, "score": round(score, 4), "brief_fit": round(brief_fit, 4),
                    "step_fit": round(step_fit, 4), "signals": signals})
    out.sort(key=lambda c: (-c["score"], c["role_key"] != default, c["role_key"]))
    return out


def is_close(ranked: list[dict[str, Any]]) -> bool:
    """Is the lead too small for a rule to call? Only with two or more candidates."""
    return len(ranked) >= 2 and ranked[0]["score"] - ranked[1]["score"] < CLOSE_MARGIN


def rank_for_brief(connection: Connection, settings: Any, project_id: str, brief: str, *,
                   limit: int = 2, linked_only: bool = True) -> list[dict[str, Any]]:
    """The agents most relevant to a brief, best first — the same ranker, for a design meeting's
    specialist seats (T8). Only on-duty agents, and with `linked_only` only agents with a T1
    template link. No step, no default: ties are dropped, so a tie seats nobody."""
    agents = [a for a in _profiles(connection, settings, project_id)
              if a["lifecycle"] == "active" and (a.get("template") or not linked_only)]
    if not agents or not brief.strip():
        return []
    ranked = rank(brief, {"id": "brief"}, agents, settings=settings)
    ranked = [r for r in ranked if r["brief_fit"] > 0]
    if len(ranked) > limit and ranked[limit - 1]["score"] == ranked[limit]["score"]:
        ranked = [r for r in ranked if r["score"] > ranked[limit]["score"]]
    return ranked[:limit]


# ── The project's agents, as the ranker reads them ───────────────────────────────────────────


def _profiles(connection: Connection, settings: Any, project_id: str) -> list[dict[str, Any]]:
    """Every agent of the project: its words, team, lifecycle, linked template and holdings."""
    from .agent_persona import persona_of

    rows = connection.execute(text(
        "SELECT role_key, display_name, spec, lifecycle FROM roles WHERE project_id = :p "
        "ORDER BY role_key"), {"p": project_id}).mappings().all()
    templates = _linked_templates(connection, settings, project_id)
    held = {a["role_key"]: a for a in step_agents.project_agents(connection, project_id, settings)}
    out = []
    for row in rows:
        key = str(row["role_key"])
        if key == step_agents.HUMAN:
            continue
        spec = row["spec"] if isinstance(row["spec"], dict) else {}
        outcomes = spec.get("primary_outcomes") if isinstance(spec.get("primary_outcomes"),
                                                              list) else []
        mine = held.get(key) or {}
        out.append({
            "role_key": key,
            "name": str(row["display_name"] or key.replace("_", " ")),
            "mission": str(spec.get("mission") or ""),
            "outcomes": [str(o) for o in outcomes],
            "team": str(spec.get("team") or ""),
            "lifecycle": str(row["lifecycle"] or "active"),
            "callsign": str(persona_of({"role_key": key, "spec": spec}).get("callsign") or ""),
            "template": templates.get(key),
            "holds": list(mine.get("holds") or []),
            "unrunnable": list(mine.get("unrunnable") or []),
            "granted": list(mine.get("granted") or []),
            "mcp": list(mine.get("mcp") or []),
            "mcp_ids": list(mine.get("mcp_ids") or []),
        })
    return out


def _linked_templates(connection: Connection, settings: Any,
                      project_id: str) -> dict[str, dict[str, Any]]:
    """{role_key: template card} for every agent with a LINKED template (T1). A suggestion is
    nobody's decision yet and says too little to staff from."""
    try:
        from . import agent_templates

        if not agent_templates.enabled(settings):
            return {}
        with connection.begin_nested():
            links = agent_templates.list_links(connection, settings, project_id)
    except Exception:  # noqa: BLE001 — no links table or catalogue: staff from missions alone
        _log.debug("step staffing: template links unavailable", exc_info=True)
        return {}
    out = {}
    for link in links:
        card = link.get("template")
        if link.get("state") == "linked" and isinstance(card, dict) and card.get("in_catalogue"):
            out[str(link["role_key"])] = {
                "template_id": card.get("template_id"), "name": card.get("name") or "",
                "description": card.get("description") or "",
                "division_label": card.get("division_label") or "",
                "role_key": card.get("template_role_key") or "", "vibe": ""}
    return out


def _preset_of(agent: dict[str, Any], passport: Any) -> str:
    from ..identity.passports import preset_for_role

    if passport is not None and getattr(passport, "ceiling_preset", None):
        return str(passport.ceiling_preset)
    return str(preset_for_role(agent.get("callsign") or "") or preset_for_role(agent["role_key"])
               or "")


class _Passports:
    """Each agent's Passport, read once per proposal. None when it has none (no identity yet)."""

    def __init__(self, connection: Connection, project_id: str):
        self.connection, self.project_id = connection, project_id
        self.cache: dict[str, Any] = {}

    def __call__(self, role_key: str) -> Any:
        if role_key not in self.cache:
            found = None
            try:
                from ..identity import passports, runs

                with self.connection.begin_nested():
                    agent_id = runs.agent_for_role(self.connection, self.project_id, role_key)
                    found = passports.get(agent_id, db=self.connection) if agent_id else None
            except Exception:  # noqa: BLE001 — no identity here: nothing to check against
                found = None
            self.cache[role_key] = found
        return self.cache[role_key]


def _permitted(passport: Any, needs: tuple[str, ...]) -> bool:
    """Could this agent's token carry what the step's tools are checked against? An agent with
    no Passport is not checked by identity at all, so it is not refused here either."""
    if not needs or passport is None:
        return True
    return bool(getattr(passport, "active", True)) and set(needs) <= set(passport.ceiling or ())


def _experience(connection: Connection, project_id: str) -> dict[str, dict[str, tuple[int, int]]]:
    """{step_id: {role_key: (finished, failed)}} from the agents' own signed step acts here."""
    out: dict[str, dict[str, tuple[int, int]]] = {}
    try:
        with connection.begin_nested():
            rows = connection.execute(text(
                "SELECT step_id, role_key, "
                "count(*) FILTER (WHERE status = 'complete') AS done, "
                "count(*) FILTER (WHERE status = 'error') AS failed "
                "FROM (SELECT step_id, role_key, status FROM agent_acts WHERE project_id = :p "
                "AND kind = 'step' AND role_key IS NOT NULL AND step_id IS NOT NULL "
                "ORDER BY started_at DESC LIMIT 500) recent GROUP BY step_id, role_key"),
                {"p": project_id}).mappings().all()
    except Exception:  # noqa: BLE001 — no acts yet: no experience either way
        return {}
    for row in rows:
        out.setdefault(str(row["step_id"]), {})[str(row["role_key"])] = (
            int(row["done"] or 0), int(row["failed"] or 0))
    return out


# ── One step ─────────────────────────────────────────────────────────────────────────────────


def _entry(agent: Optional[str], how: str, why: str, *, default: str = "",
           alternatives: Iterable[dict[str, Any]] = (), score: Optional[float] = None
           ) -> dict[str, Any]:
    out: dict[str, Any] = {"agent": agent or None, "how": how, "why": why,
                           "default": default or None,
                           "alternatives": [dict(a) for a in alternatives][:ALTERNATIVES]}
    if score is not None:
        out["score"] = score
    return out


def _alternatives(ranked: list[dict[str, Any]], picked: str) -> list[dict[str, Any]]:
    return [{"role_key": r["role_key"], "score": r["score"], "why": "; ".join(r["signals"][:2])}
            for r in ranked if r["role_key"] != picked]


def _capability(step: dict[str, Any]) -> tuple[str, Any]:
    binding = step.get("binding") if isinstance(step.get("binding"), dict) else {}
    key = str(binding.get("capability") or "")
    if not key:
        return "", None
    try:
        from . import workflow_capabilities

        return key, workflow_capabilities.CAPABILITIES.get(key)
    except Exception:  # noqa: BLE001
        return key, None


def _shipped_kin_spec(settings: Any, role_key: str) -> dict[str, Any]:
    """A shipped role's spec, for the kin of a default the project does not have."""
    try:
        from pathlib import Path

        import yaml

        path = Path(settings.specpack_root) / "roles" / f"{role_key}.yaml"
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {} if path.is_file() else {}
    except Exception:  # noqa: BLE001
        return {}


def _kin(default: str, agents: list[dict[str, Any]], passport: Callable[[str], Any],
         settings: Any) -> list[dict[str, Any]]:
    """The agents that do the same KIND of work as the step's default: its team and Passport
    preset, or a T1 template written for one of those roles."""
    by_key = {a["role_key"]: a for a in agents}
    anchor = by_key.get(default)
    if anchor is None:
        from .agent_persona import persona_of

        spec = _shipped_kin_spec(settings, default)
        anchor = {"role_key": default, "team": str(spec.get("team") or ""),
                  "callsign": str(persona_of({"role_key": default, "spec": spec})
                                  .get("callsign") or "")}
    team = anchor.get("team") or ""
    preset = _preset_of(anchor, passport(default) if default in by_key else None)
    kin_roles = {default}
    if team and preset:
        kin_roles |= {a["role_key"] for a in agents
                      if a.get("team") == team and _preset_of(a, passport(a["role_key"])) == preset}
    out = []
    for agent in agents:
        template = agent.get("template") or {}
        if agent["role_key"] in kin_roles or (template.get("role_key") in kin_roles):
            out.append(agent)
    return out


def _staff_step(step: dict[str, Any], *, brief: str, agents: list[dict[str, Any]],
                passport: Callable[[str], Any], experience: dict[str, dict[str, tuple[int, int]]],
                settings: Any, weights: tuple[dict[str, float], float], model_ready: bool = True,
                leader: Optional[dict[str, Any]] = None,
                ) -> tuple[dict[str, Any], Optional[list[dict[str, Any]]]]:
    """(the entry, the ranked candidates when the rule cannot call it — else None).

    `model_ready` False: every step the prompt could move keeps what it has today. `leader` is
    the entry of the step a FOLLOWS step follows, when the workflow has one before it."""
    binding = step.get("binding") if isinstance(step.get("binding"), dict) else {}
    kind = str(step.get("kind") or "capability")
    named = step_agents.named_agent(step)
    if step_agents.is_gate(step):
        return _entry(None, "gate", "a person answers this gate; no agent is put on it"), None
    if kind == "external_agent":
        return _entry(None, "named", "runs on the external agent the step names"), None
    if kind != "capability":
        return _entry(named or None, "not_staffed",
                      "a flow step BOSS runs itself; it is not staffed from the prompt"), None
    if named and named != step_agents.HUMAN and not step_agents.is_default_captain(step):
        return _entry(named, "named",
                      "named on the workflow; a choice somebody made is never replaced"), None
    person_only = step_agents.person_only_permission(step)
    if person_only:
        title, key = person_only
        return _entry(None, "person_only",
                      f"it needs “{title}” ({key}), which only a person can hold, so it "
                      "runs as whoever starts the run"), None
    if binding.get("custom_step"):
        return _entry(None, "at_run_time",
                      "runs as the agent holding the skill it binds, decided when it runs"), None
    active = [a for a in agents if a["lifecycle"] == "active"]
    exp = experience.get(str(step.get("id") or ""), {})

    if binding.get("agent_work"):
        if not model_ready:
            return _entry(None, "at_run_time", "no model is connected; the agent is settled "
                          "when the step runs, as before"), None
        pool = step_agents._agent_work_pool(step, active)  # noqa: SLF001 — the one pool rule
        if not pool:
            return _entry(None, "at_run_time",
                          "no agent on duty holds what this step is scoped to; it is settled "
                          "when it runs"), None
        if len(pool) == 1:
            return _entry(pool[0]["role_key"], "only_holder",
                          "the only agent on duty holding what this step needs"), None
        ranked = rank(brief, step, pool, experience=exp, weights=weights)
        if brief.strip() and not is_close(ranked):
            top = ranked[0]
            return _entry(top["role_key"], "ranked", _ranked_why(top, ranked, ""),
                          alternatives=_alternatives(ranked, top["role_key"]),
                          score=top["score"]), None
        return _entry(None, "at_run_time",
                      "several agents hold what this step needs and none stands out; one is "
                      "picked when it runs", alternatives=_alternatives(ranked, "")), \
            ranked if brief.strip() else None

    cap_key, cap = _capability(step)
    default = named if named and named != step_agents.HUMAN else ""
    if not default:
        return _entry(None, "run_actor",
                      "a built-in step the workflow gives no agent; it runs BOSS's own tool as "
                      "whoever starts the run"), None
    if cap is not None and getattr(cap, "role_agent", None) == default:
        return _entry(default, "role_agent",
                      f"this step is {default}'s judgement, so it stays with that agent",
                      default=default), None
    if not model_ready:
        return _entry(default, "default", NO_MODEL_WHY, default=default), None
    from ..identity.consent import _capability_needs

    needs, _ = _capability_needs(cap_key)
    if cap_key in FOLLOWS:
        return _follow(default, leader, active, passport, tuple(needs)), None
    pool = [a for a in _kin(default, active, passport, settings)
            if _permitted(passport(a["role_key"]), tuple(needs))]
    if not brief.strip():
        return _entry(default, "default", "the workflow's default; the run has no prompt to "
                      "staff from", default=default), None
    if not pool or [a["role_key"] for a in pool] == [default]:
        return _entry(default, "default", "the workflow's default; no other agent on this "
                      "project does this kind of work", default=default), None
    ranked = rank(brief, step, pool, default=default, experience=exp, weights=weights)
    if not is_close(ranked):
        top = ranked[0]
        how = "default" if top["role_key"] == default else "ranked"
        return _entry(top["role_key"], how, _ranked_why(top, ranked, default), default=default,
                      alternatives=_alternatives(ranked, top["role_key"]),
                      score=top["score"]), None
    near = {r["role_key"] for r in ranked if ranked[0]["score"] - r["score"] < CLOSE_MARGIN}
    pick = default if default in near else ranked[0]["role_key"]
    return _entry(pick, "default" if pick == default else "ranked",
                  "the workflow's default; the closest agents are too near to call by rule"
                  if pick == default else
                  f"the closest fit by rule, too near {', '.join(sorted(near - {pick}))} to call",
                  default=default, alternatives=_alternatives(ranked, pick)), ranked


def _follow(default: str, leader: Optional[dict[str, Any]], active: list[dict[str, Any]],
            passport: Callable[[str], Any], needs: tuple[str, ...]) -> dict[str, Any]:
    """A FOLLOWS step: the agent the step it follows was given, when the prompt moved that one
    off its default and this agent may do this step too; else this step's own default."""
    agent = str((leader or {}).get("agent") or "")
    moved = leader is not None and agent and agent != (leader.get("default") or "")
    if moved and agent != default and agent in {a["role_key"] for a in active} \
            and _permitted(passport(agent), needs):
        return _entry(agent, "follows", f"starts the app it built: {agent} has the build step "
                      "of this run", default=default,
                      alternatives=[{"role_key": default, "score": None,
                                     "why": "the workflow's default"}])
    return _entry(default, "default", "the workflow's default; it follows the build step, "
                  "which keeps its own default" if leader is not None
                  else "the workflow's default", default=default)


def _ranked_why(top: dict[str, Any], ranked: list[dict[str, Any]], default: str) -> str:
    template = next((s[len("template: "):] for s in top["signals"] if s.startswith("template: ")),
                    "")
    lens = f" (template: {template})" if template else ""
    if top["role_key"] == default:
        return (f"the workflow's default fits this prompt best{lens}"
                if len(ranked) > 1 else "the workflow's default")
    others = ", ".join(r["role_key"] for r in ranked[1:3])
    return (f"fits this prompt better than {others}{lens}" if others
            else f"the agent that fits this prompt{lens}")


# ── The one batched decision ─────────────────────────────────────────────────────────────────


def ask_model(connection: Connection, settings: Any, project_id: str, brief: str,
              close: list[dict[str, Any]], *, adapter: Any = None) -> dict[str, Any]:
    """ONE decision through the one agent pipeline (AgentService.decide) for every close step of
    the workflow: {"status": "decided", "assignments": {step_id: role_key}, "reasons": {...}},
    or {"status": "no_model" | "undecided", "reason": ...}."""
    from .agent_decision import Candidate
    from .agent_service import NO_MODEL, AgentService

    lines = []
    for item in close:
        lines.append(f"Step '{item['step_id']}' ({item['label']}):")
        for c in item["candidates"]:
            lines.append(f"  - {c['role_key']}: {c['name']} — {c['mission'][:200]}"
                         + (f" [template: {c['template']}]" if c.get("template") else ""))
    candidates = [
        Candidate("assign", "Put the named agent on each step listed.", label="Assign",
                  arguments={"properties": {
                      "assignments": {"type": "object", "description":
                                      "{step id: role_key}, one of that step's listed agents"},
                      "reasons": {"type": "object",
                                  "description": "{step id: why, in a few words}"}},
                      "required": ["assignments"]}),
        Candidate("keep_defaults", "Keep the workflow's default agents.", acts=False,
                  label="Keep defaults")]
    decision = AgentService(settings).decide(
        connection, project_id=project_id, actor="boss", external_ref="",
        ref=f"step_staffing:{project_id}", agent="BOSS's step staffing",
        situation=("A workflow run is about to start from the prompt below. For each listed "
                   "step, pick the ONE agent from its own list whose work best fits what the "
                   "prompt asks for. Every listed agent can already do the step; choosing grants "
                   "nothing."),
        message=brief[:2000] + "\n\n" + "\n".join(lines), choices=candidates,
        min_confidence=0.0, adapter=adapter)
    if decision.decided and decision.action == "assign":
        args = decision.arguments or {}
        return {"status": "decided", "assignments": dict(args.get("assignments") or {}),
                "reasons": dict(args.get("reasons") or {}),
                "reason": decision.reason or "", "cost_usd_micros": decision.cost_usd_micros}
    if decision.decided:
        return {"status": "decided", "assignments": {}, "reasons": {},
                "reason": decision.reason or "kept the defaults",
                "cost_usd_micros": decision.cost_usd_micros}
    if decision.status == NO_MODEL:
        return {"status": "no_model", "reason": decision.error or "no model answered"}
    return {"status": "undecided", "reason": decision.reason or decision.question or ""}


#: The one batched decision, as `propose` is handed it: (connection, settings, project_id, brief,
#: the close steps) -> {"status": "decided", "assignments", "reasons"} | {"status": "no_model"}.
Decide = Callable[[Connection, Any, str, str, list[dict[str, Any]]], dict[str, Any]]


# ── The proposal ─────────────────────────────────────────────────────────────────────────────


def propose(connection: Connection, settings: Any, project_id: str, spec: dict[str, Any],
            brief: str, *, decide: Optional[Decide] = None,
            model_ready: Optional[bool] = None) -> dict[str, Any]:
    """Who should run each step of `spec` for a run started from `brief`, and why.

    {"version", "enabled", "brief", "at", "steps": {step_id: {agent, how, why, default,
    alternatives, score?}}, "model": {"connected", "asked", "status", "steps", "reason"}}.

    It reads the project's agents, their links, Passports and acts, and writes nothing.
    `decide` replaces the one batched model call (tests). `model_ready` (read from Setup when
    not given): with no model connected every step keeps what it has today, and says so — the
    run starts exactly as before."""
    if not enabled(settings):
        return plan(spec, brief, [], settings=settings, enabled_=False)
    if model_ready is None:
        model_ready = _model_ready(connection, settings, project_id)
    ask = decide or (lambda c, s, p, b, close: _ask_nested(c, s, p, b, close))

    def one_call(close: list[dict[str, Any]]) -> dict[str, Any]:
        return ask(connection, settings, project_id, brief, close)

    return plan(spec, brief, _profiles(connection, settings, project_id), settings=settings,
                passport=_Passports(connection, project_id),
                experience=_experience(connection, project_id) if brief.strip() else {},
                model_ready=bool(model_ready), decide=one_call)


def _ask_nested(connection: Connection, settings: Any, project_id: str, brief: str,
                close: list[dict[str, Any]]) -> dict[str, Any]:
    with connection.begin_nested():
        return ask_model(connection, settings, project_id, brief, close)


def plan(spec: dict[str, Any], brief: str, agents: list[dict[str, Any]], *, settings: Any,
         passport: Optional[Callable[[str], Any]] = None,
         experience: Optional[dict[str, dict[str, tuple[int, int]]]] = None,
         model_ready: bool = True,
         decide: Optional[Callable[[list[dict[str, Any]]], dict[str, Any]]] = None,
         enabled_: bool = True) -> dict[str, Any]:
    """THE PROPOSAL, over agents already read (`_profiles`): pure, so the staffing matrix is
    tested without a database. `decide(close_steps)` is the ONE batched call, made only when a
    step is close; None is "no model answered"."""
    out: dict[str, Any] = {"version": VERSION, "enabled": enabled_, "brief": brief[:300],
                           "at": datetime.now(timezone.utc).isoformat(), "steps": {},
                           "model": {"connected": bool(model_ready), "asked": False,
                                     "status": "not_needed", "steps": []}}
    if not enabled_:
        return out
    passport = passport or (lambda _key: None)
    weights = _idf(settings)
    by_key = {a["role_key"]: a for a in agents}
    on_duty = {a["role_key"] for a in agents if a["lifecycle"] == "active"}
    close: list[dict[str, Any]] = []
    led: dict[str, dict[str, Any]] = {}
    followers: list[tuple[dict[str, Any], Optional[dict[str, Any]]]] = []

    def staff(step: dict[str, Any], leader: Optional[dict[str, Any]] = None) -> tuple:
        return _staff_step(step, brief=brief, agents=agents, passport=passport,
                           experience=experience or {}, settings=settings, weights=weights,
                           model_ready=model_ready, leader=leader)

    for step in spec.get("steps") or []:
        if not isinstance(step, dict) or not step.get("id"):
            continue
        cap_key, _ = _capability(step)
        leader = next((led[k] for k in FOLLOWS.get(cap_key, ()) if k in led), None)
        entry, ranked = staff(step, leader)
        _absent_default(entry, on_duty)
        sid = str(step["id"])
        out["steps"][sid] = entry
        if cap_key:
            led[cap_key] = entry
        if cap_key in FOLLOWS:
            followers.append((step, leader))
        if ranked and len(close) < MAX_MODEL_STEPS:
            top = ranked[0]["score"]
            near = [r for r in ranked if top - r["score"] < CLOSE_MARGIN][:MODEL_CHOICES]
            close.append({"step_id": sid, "label": _label(step), "candidates": [
                {"role_key": r["role_key"], "name": by_key[r["role_key"]]["name"],
                 "mission": by_key[r["role_key"]]["mission"],
                 "template": (by_key[r["role_key"]].get("template") or {}).get("name") or ""}
                for r in near]})
    if close:
        _decide_close(close, out, decide)
        # A step that follows another follows its FINAL agent, after the decision.
        for step, leader in followers:
            out["steps"][str(step["id"])] = _absent_default(staff(step, leader)[0], on_duty)
    return out


def _absent_default(entry: dict[str, Any], on_duty: set[str]) -> dict[str, Any]:
    """A kept default the project does not have, or has off duty, is proposed as NOBODY: the
    step goes to Auto exactly as `resolve` already sends it, and a consent never asks for an
    agent that will not act."""
    agent = entry.get("agent")
    if agent and agent not in on_duty and entry["how"] in ("default", "role_agent"):
        entry.update({"agent": None, "why": f"the workflow's default, {agent}, is not on duty "
                      "on this project, so the step runs on Auto"})
    return entry


def _model_ready(connection: Connection, settings: Any, project_id: str) -> bool:
    try:
        from .agent_converse import model_ready

        with connection.begin_nested():
            return bool(model_ready(connection, settings, project_id))
    except Exception:  # noqa: BLE001 — an unreadable setup is not a connected model
        return False


def _label(step: dict[str, Any]) -> str:
    _, cap = _capability(step)
    return str(step.get("label") or getattr(cap, "label", "") or step.get("id"))


def _decide_close(close: list[dict[str, Any]], out: dict[str, Any],
                  decide: Optional[Callable[[list[dict[str, Any]]], dict[str, Any]]]) -> None:
    out["model"].update({"asked": decide is not None, "status": "asked",
                         "steps": [c["step_id"] for c in close]})
    try:
        answer = decide(close) if decide is not None else {
            "status": "no_model", "reason": "no model to ask"}
    except Exception as exc:  # noqa: BLE001 — a failed decision keeps the rule's answer
        _log.info("step staffing: the decision failed: %s", exc)
        answer = {"status": "no_model", "reason": f"{type(exc).__name__}"}
    status = str(answer.get("status") or "undecided")
    out["model"].update({"status": status, "reason": str(answer.get("reason") or "")[:300]})
    if answer.get("cost_usd_micros"):
        out["model"]["cost_usd_micros"] = int(answer["cost_usd_micros"])
    if status != "decided":
        for item in close:
            entry = out["steps"][item["step_id"]]
            entry["why"] += (" (no model answered, so the rule's choice stands)"
                             if status == "no_model" else " (the model did not decide)")
        return
    assignments = answer.get("assignments") or {}
    reasons = answer.get("reasons") or {}
    for item in close:
        sid = item["step_id"]
        allowed = {c["role_key"] for c in item["candidates"]}
        picked = str(assignments.get(sid) or "").strip().lower()
        if picked not in allowed:
            continue  # outside the step's own list: never taken, the rule's choice stands
        entry = out["steps"][sid]
        previous = entry.get("agent")
        alternatives = [a for a in entry.get("alternatives") or [] if a["role_key"] != picked]
        if previous and previous != picked:
            alternatives.insert(0, {"role_key": previous, "score": None,
                                    "why": "the rule's choice"})
        entry.update({"agent": picked, "how": "model",
                      "why": str(reasons.get(sid) or "picked by the decision model for this "
                                 "prompt")[:300],
                      "alternatives": alternatives[:ALTERNATIVES]})


# ── At start ─────────────────────────────────────────────────────────────────────────────────


def staff_run(connection: Connection, settings: Any, project_id: str, spec: dict[str, Any],
              run_input: dict[str, Any], *, decide: Optional[Decide] = None) -> dict[str, Any]:
    """The run input with this run's proposal recorded under RUN_STAFFING (workflows.start_run).
    Off, or a run without a prompt: the input unchanged, so the run starts exactly as before.
    Never raises: staffing that fails leaves the workflow's own agents."""
    if not enabled(settings):
        return run_input
    brief = brief_of(run_input)
    if not brief:
        return run_input
    try:
        with connection.begin_nested():
            proposal = propose(connection, settings, project_id, spec, brief, decide=decide)
    except Exception:  # noqa: BLE001 — staffing is advice; the run starts as published
        _log.warning("step staffing failed for %s; the workflow's own agents stand", project_id,
                     exc_info=True)
        return run_input
    return {**run_input, RUN_STAFFING: proposal}
