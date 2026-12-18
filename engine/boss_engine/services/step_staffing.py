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
permission the step agent's own token is checked against (identity.consent.step_agent_needs). An agent
step's candidates are the agents holding every skill it is scoped to (`_agent_work_pool`).
NOTHING IS GRANTED: a proposal only chooses among agents who can already do the step.

WORDS SHORTLIST, A MODEL JUDGES. Words alone picked wrong specialists: given the whole Agency
catalogue, a web shopping-list fix went to the Blender Add-on Engineer ("adding an item" shared
"add" with "Add-on"), and every re-weighting opened another hole (a Go service to the WordPress
Shopping Cart Engineer, a SwiftUI screen kept from the Mobile App Builder). So words only make a
SHORTLIST, for recall, and the decision model judges:

* THE SHORTLIST (`rank`, `shortlist`, deterministic, free): TF-IDF similarity (weights from the
  Agency catalogue) of each candidate — name, mission, outcomes, team, LINKED template — to the
  brief and the step, plus SOFT signals from what the project and catalogue already hold
  (`fit`): the project's stack (its dossier, else the code graph's files) against the languages
  a template names; the project's surface (web UI or server code) against the agent's role; and
  whether a template's catalogue division is one the prompt is about. Nothing is ever excluded
  by a heuristic. The top SHORTLIST candidates are kept, and the plain role agent ALWAYS is.
* THE JUDGMENT (`ask_model`): ONE call through the one agent pipeline (AgentService.decide, the
  decision lane, its cost recorded like every decision) for every staffable step of the
  workflow, bounded to MAX_MODEL_STEPS. It gets the prompt, the project's languages and
  surface, each step and each shortlisted candidate's name and one-line description, and
  answers per step a pick or "plain", why, and optionally one suggested template. A pick
  outside the step's shortlist is "plain". Cached per (prompt, stack, shortlists).
* NO JUDGMENT (no model connected, no answer, an error, the switch off, or a start inside a
  transaction): the plain role agent runs the step, `weak`, with NO suggestion — never a guessed
  one. The start never fails or waits for it.

THE MODEL IS NEVER ASKED INSIDE A TRANSACTION. `start_run` holds the workflow_reach advisory
lock, so inside it no judgment is made (`staff_run`): the plain role agents run, `weak`.
A person's start door makes the judgment BEFORE its transaction (`settle_for_start`: committed
connection, every governed call checkpointed, refused when the caller holds a `db.begin`), passes
the proposal to `start_run(staffing=...)` and caches it per (project, version, prompt) so a 409
pressed again never pays twice. Child runs, schedules and retries decide by rule; webhooks and
event triggers (`staffing=False`) record none — words from outside never steer who acts.

SEPARATION OF DUTIES. An agent proposed or named on a build step (BUILDS) is never proposed for
a check step (CHECKS), and the reverse — including a model's pick.

AT RUN TIME NOTHING NEW DECIDES. `step_agents.with_run_agent` applies the recorded proposal as a
soft captain (a paused or deleted proposed agent hands the step back to Auto) and
`step_agents.resolve` stays the single run-time decider, writing the proposal's reason into
`ran_as.why`.

Behind `BOSS_STEP_STAFFING` (Settings.step_staffing_enabled, on by default). Off, runs start
exactly as before. `BOSS_STEP_STAFFING_JUDGMENT` (Settings.step_staffing_judgment_enabled, on by
default) turns the model judgment off alone: every staffable step then runs as its plain role.
"""
from __future__ import annotations

import json
import logging
import math
import re
import threading
from collections import Counter
from datetime import datetime, timezone
from contextlib import contextmanager
from typing import Any, Callable, Iterable, Iterator, Optional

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
#: The one judgment: at most this many steps.
MAX_MODEL_STEPS = 12
#: How many alternatives a proposal lists for a start card's swap.
ALTERNATIVES = 4
#: How many candidates (besides the plain role agent, always listed) the judgment sees per step.
SHORTLIST = 8
#: What the judgment answers to keep the step's plain role agent.
PLAIN = "plain"
#: SOFT signals, for the shortlist's recall only: an agent working on the project's surface, a
#: template naming the project's language, and a template from a division the prompt is not
#: about (DOMAIN_SHARE of the division it fits best, and at least DOMAIN_FLOOR).
SURFACE_BONUS = 0.05
STACK_BONUS = 0.03
DOMAIN_MALUS = 0.05
DOMAIN_SHARE = 0.6
DOMAIN_FLOOR = 0.04
#: The surface an agent (or the role its template was written for) works on.
ROLE_SURFACES = {"frontend_engineer": "ui", "backend_engineer": "backend"}
#: A project that runs as a web page or app (start_project.detect) is a web UI; one with no web UI
#: whose code is in a server language BOSS builds (stacks.LANGUAGES) is backend work. A mobile
#: app, infrastructure code or anything else has no surface.
UI_RUNS_AS = ("Web page", "Web app")
SURFACE_LABELS = {"ui": "a web UI", "backend": "backend code"}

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

#: SEPARATION OF DUTIES. The agent that builds a change never checks it, and the reverse: an
#: agent proposed (or named) on one side is never proposed on the other, in the same run.
BUILDS = frozenset({"build", "retry_build", "security_fix"})
CHECKS = frozenset({"review", "security_rereview", "acceptance"})


def _side(cap_key: str) -> str:
    return "build" if cap_key in BUILDS else "check" if cap_key in CHECKS else ""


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
         stack: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
    """THE SHORTLIST'S ORDER, pure: `candidates` best first, as [{role_key, score, brief_fit,
    step_fit, template, notes, signals}]. Deterministic: equal scores keep the default first,
    then role_key order. For recall only — the judgment picks (`ask_model`).

    `stack` is the project's {languages, surfaces} (`project_stack`, `stack_of_paths`); None
    reads none. The catalogue is `settings`', else get_settings()'s. `notes` are the soft
    signals the judgment is shown. `experience` is {role_key: (finished, failed)} here."""
    idf, unseen = weights if weights is not None else _idf(settings)
    want = _unit(_words(brief), idf, unseen) if brief.strip() else {}
    need = _unit(step_words(step), idf, unseen)
    book = _book(settings)
    candidates = list(candidates)
    domains = _domains(want, book, _home_division(candidates, book))
    out: list[dict[str, Any]] = []
    for agent in candidates:
        key = str(agent["role_key"])
        verdict = fit(agent, stack=stack, domains=domains, book=book)
        mine = _unit(agent_words(agent), idf, unseen)
        brief_fit = _cos(want, mine) if want else 0.0
        step_fit = _cos(need, mine)
        score = brief_fit + STEP_WEIGHT * step_fit
        signals = [f"fits the brief {brief_fit:.2f}", f"fits the step {step_fit:.2f}"]
        score += (SURFACE_BONUS if verdict["surface"] else 0.0) \
            + (STACK_BONUS if verdict["stack"] else 0.0) \
            - (DOMAIN_MALUS if verdict["off_domain"] else 0.0)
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
                    "step_fit": round(step_fit, 4), "template": template.get("name") or None,
                    "notes": verdict["notes"], "signals": signals + verdict["notes"]})
    out.sort(key=lambda c: (-c["score"], c["role_key"] != default, c["role_key"]))
    return out


def shortlist(ranked: list[dict[str, Any]], default: str = "",
              size: int = SHORTLIST) -> list[dict[str, Any]]:
    """What the judgment chooses among: the best `size` candidates other than the default, and
    the default (the plain role agent) whenever it is a candidate. Plain itself is always an
    answer (`PLAIN`)."""
    out = [r for r in ranked if r["role_key"] != default][:size]
    return out + [r for r in ranked if r["role_key"] == default]


# ── Does a candidate fit the project? (stack, domain, surface) ───────────────────────────────


def _book(settings: Any) -> dict[str, Any]:
    """The catalogue as `fit` reads it: each template by id and by name, and each division's
    centroid and label. Empty with no catalogue: nothing is then checked."""
    try:
        from . import agent_templates

        if settings is None:
            from ..config import get_settings

            settings = get_settings()
        root = agent_templates._root(settings)  # noqa: SLF001
        templates = agent_templates._catalogue(root)  # noqa: SLF001
        role_divisions: dict[str, Counter] = {}
        for t in templates:
            role_divisions.setdefault(t["role_key"], Counter())[t["division"]] += 1
        return {"by_id": {t["id"]: t for t in templates}, "role_divisions": role_divisions,
                "by_name": {t["name"].strip().lower(): t for t in templates},
                "labels": {t["division"]: t["division_label"] for t in templates},
                "centroids": agent_templates.division_centroids(root)}
    except Exception:  # noqa: BLE001 — no catalogue: words alone, as before
        _log.debug("step staffing: no template catalogue for fit", exc_info=True)
        return {}


def _home_division(candidates: list[dict[str, Any]], book: dict[str, Any]) -> str:
    """The division the catalogue's templates for the candidates' roles mostly come from: the
    step's ordinary kind of work (Engineering for the builders). '' with no catalogue."""
    roles = set()
    for agent in candidates:
        entry = _template_of(agent, book)
        roles.add(str(entry.get("role_key") or "") if entry else str(agent.get("role_key") or ""))
    counts: Counter = Counter()
    for role in roles:
        counts.update((book.get("role_divisions") or {}).get(role) or {})
    return max(sorted(counts), key=lambda d: counts[d]) if counts else ""


def _domains(want: dict[str, float], book: dict[str, Any], home: str) -> dict[str, Any]:
    """The prompt's domain: {fits: {division: fit}, best: division, home: division} — or {}
    with no prompt or no catalogue (nothing is then checked)."""
    centroids = book.get("centroids") or {}
    if not want or not centroids:
        return {}
    fits = {d: _cos(want, c) for d, c in centroids.items()}
    best = max(fits, key=lambda d: (fits[d], d))
    return {"fits": fits, "best": best, "home": home}


def _template_of(agent: dict[str, Any], book: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The catalogue entry an agent's linked template is (by id, by name), or a catalogue
    template standing as an agent (role_key = its id). None: a plain role agent."""
    template = agent.get("template") if isinstance(agent.get("template"), dict) else None
    by_id = book.get("by_id") or {}
    if template:
        found = by_id.get(str(template.get("template_id") or "")) or \
            (book.get("by_name") or {}).get(str(template.get("name") or "").strip().lower())
        if found:
            return found
    return by_id.get(str(agent.get("role_key") or ""))


def fit(agent: dict[str, Any], *, stack: Optional[dict[str, Any]], domains: dict[str, Any],
        book: dict[str, Any]) -> dict[str, Any]:
    """SOFT signals for one candidate, never a verdict: {surface: "ui" | "backend" | "",
    stack: bool (a template names the project's language), off_domain: bool, notes: [...]}."""
    entry = _template_of(agent, book)
    role = str(entry.get("role_key") or "") if entry else str(agent.get("role_key") or "")
    surface = ROLE_SURFACES.get(role, "")
    surface = surface if surface in set((stack or {}).get("surfaces") or ()) else ""
    notes: list[str] = [f"works on {SURFACE_LABELS[surface]}, as this project is"] if surface \
        else []
    out = {"surface": surface, "stack": False, "off_domain": False, "notes": notes}
    if entry is None:
        return out
    theirs = set(entry.get("languages") or ())
    ours = set((stack or {}).get("languages") or ())
    if theirs and ours:
        out["stack"] = bool(theirs & ours)
        notes.append(f"names {', '.join(sorted(theirs))}; this project is "
                     f"{', '.join(sorted(ours))}")
    if domains:
        fits, best = domains["fits"], domains["best"]
        division = entry.get("division") or ""
        if division != domains.get("home") and division in fits \
                and fits[division] < max(DOMAIN_FLOOR, DOMAIN_SHARE * fits[best]):
            labels = book.get("labels") or {}
            out["off_domain"] = True
            notes.append(f"a {labels.get(division, division)} specialist; the prompt reads as "
                         + (labels.get(best, best) if fits[best] >= DOMAIN_FLOOR
                            else "no one domain"))
    return out


def _language_key(label: Any) -> str:
    """A language as start_project names it ("JavaScript", "C#") as stacks' registry keys it."""
    from . import stacks

    word = str(label or "").strip()
    if not word:
        return ""
    found = stacks.languages_named(word) + stacks.unsupported_named(word)
    return found[0] if found else stacks._normalise_language(word)  # noqa: SLF001


def stack_of_paths(paths: Iterable[str]) -> dict[str, Any]:
    """A project's stack from its file list alone (start_project.detect, the importer's own
    reading): {languages: [registry keys], surfaces: ["ui"] | ["backend"] | []}."""
    from .ambient.dossier import languages
    from .start_project import detect

    paths = [str(p) for p in paths]
    facts = detect(paths)
    found = [facts.get("language")] + [row["language"] for row in languages(paths)]
    langs = sorted({k for k in (_language_key(x) for x in found if x) if k})
    return {"languages": langs, "surfaces": _surfaces(facts.get("runs_as"), langs)}


def _surfaces(runs_as: Any, langs: Iterable[str]) -> list[str]:
    from . import stacks

    if runs_as in UI_RUNS_AS:
        return ["ui"]
    return ["backend"] if set(langs) & set(stacks.LANGUAGES) else []


def stack_of_tree(root: Any) -> dict[str, Any]:
    """`stack_of_paths` over a checkout on disk (a benchmark fixture, a kept checkout)."""
    from pathlib import Path

    from .ambient.dossier import list_files

    return stack_of_paths(list_files(Path(root)))


def project_stack(connection: Connection, project_id: str) -> dict[str, Any]:
    """The project's stack from what BOSS already read: every repository's dossier (Discovery),
    else the code graph's file list. {} when neither has been read: no stack is checked."""
    langs: set[str] = set()
    surfaces: set[str] = set()
    try:
        with connection.begin_nested():
            rows = connection.execute(text(
                "SELECT DISTINCT ON (repo) facts FROM project_dossiers WHERE project_id = :p "
                "ORDER BY repo, built_at DESC"), {"p": project_id}).scalars().all()
        for facts in rows:
            facts = facts if isinstance(facts, dict) else {}
            stack = facts.get("stack") if isinstance(facts.get("stack"), dict) else {}
            for label in [stack.get("language")] + [row.get("language") for row in
                                                    facts.get("languages") or []
                                                    if isinstance(row, dict)]:
                if label and _language_key(label):
                    langs.add(_language_key(label))
            surfaces.update(_surfaces(stack.get("runs_as"), langs))
        if not rows:
            with connection.begin_nested():
                paths = connection.execute(text(
                    "SELECT name FROM kg_nodes WHERE project_id = :p AND kind = 'file' "
                    "AND valid_to IS NULL LIMIT 5000"), {"p": project_id}).scalars().all()
            if paths:
                return stack_of_paths(str(p) for p in paths if p)
    except Exception:  # noqa: BLE001 — nothing read yet: no stack is checked
        _log.debug("step staffing: no stack read for %s", project_id, exc_info=True)
        return {}
    return {"languages": sorted(langs), "surfaces": sorted(surfaces)} if langs or surfaces else {}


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
    ranked = rank(brief, {"id": "brief"}, agents, settings=settings,
                  stack=project_stack(connection, project_id))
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
        # list_links gives each agent's PRIMARY link (agent_templates._primary: a person's, then
        # an install's, then the rule's, by confidence and recency); the first one per agent is
        # kept, never a later row in dict order.
        if str(link["role_key"]) in out:
            continue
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
           alternatives: Iterable[dict[str, Any]] = (), score: Optional[float] = None,
           weak: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    out: dict[str, Any] = {"agent": agent or None, "how": how, "why": why,
                           "default": default or None,
                           "alternatives": [dict(a) for a in alternatives][:ALTERNATIVES]}
    if score is not None:
        out["score"] = score
    if weak:
        # The plain role agent runs the step and no specialist was judged to fit (or no
        # judgment was made); a start card (T5) may offer `suggested`, when the judgment gave one.
        out.update(weak)
    return out


#: The plain role agent runs the step, unjudged: `weak`, and never a guessed suggestion.
UNJUDGED = {"weak": True, "suggested": None, "suggested_template": None}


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
    preset, or a T1 template written for one of those roles AND the same Passport preset."""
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
        if agent["role_key"] in kin_roles:
            out.append(agent)
        elif (preset and template.get("role_key") in kin_roles
              and _preset_of(agent, passport(agent["role_key"])) == preset):
            # A TEMPLATE LINK NEVER WIDENS WHAT AN AGENT MAY DO: one written for a builder's
            # role admits an agent only when its own Passport preset is the builder's too.
            out.append(agent)
    return out


def _staff_step(step: dict[str, Any], *, brief: str, agents: list[dict[str, Any]],
                passport: Callable[[str], Any], experience: dict[str, dict[str, tuple[int, int]]],
                settings: Any, weights: tuple[dict[str, float], float], model_ready: bool = True,
                leader: Optional[dict[str, Any]] = None,
                exclude: frozenset[str] = frozenset(),
                stack: Optional[dict[str, Any]] = None,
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
        if not brief.strip():
            return _entry(None, "at_run_time", "several agents hold what this step needs; one "
                          "is picked when it runs"), None
        short = shortlist(rank(brief, step, pool, experience=exp, weights=weights,
                               settings=settings, stack=stack))
        return _entry(None, "at_run_time", "several agents hold what this step needs; with no "
                      "judgment of this prompt, one is picked when it runs",
                      alternatives=_alternatives(short, ""), weak=UNJUDGED), short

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
        return _entry(default, "default", NO_MODEL_WHY, default=default, weak=UNJUDGED), None
    from ..identity.consent import step_agent_needs

    needs = step_agent_needs(cap_key)
    if cap_key in FOLLOWS:
        return _follow(default, leader, active, passport, tuple(needs)), None
    pool = [a for a in _kin(default, active, passport, settings)
            if _permitted(passport(a["role_key"]), tuple(needs))
            and a["role_key"] not in exclude]
    if default in exclude:
        # The default itself is on the other side of this run (it builds and would check):
        # the best of the rest takes the step, or nobody — Auto, as resolve sends it.
        if not pool:
            return _entry(None, "default", f"{default}, this step's default, is on the other "
                          "side of this run (whoever builds never checks); it runs on Auto",
                          default=default), None
        if not brief.strip():
            return _entry(None, "default", f"{default}, this step's default, is on the other "
                          "side of this run (whoever builds never checks); it runs on Auto",
                          default=default), None
        short = shortlist(rank(brief, step, pool, experience=exp, weights=weights,
                               settings=settings, stack=stack))
        return _entry(None, "default", f"{default}, this step's default, is on the other side "
                      "of this run (whoever builds never checks); with no judgment of this "
                      "prompt it runs on Auto", default=default,
                      alternatives=_alternatives(short, ""), weak=UNJUDGED), short
    if not brief.strip():
        return _entry(default, "default", "the workflow's default; the run has no prompt to "
                      "staff from", default=default), None
    if not pool or [a["role_key"] for a in pool] == [default]:
        return _entry(default, "default", "the workflow's default; no other agent on this "
                      "project does this kind of work", default=default), None
    short = shortlist(rank(brief, step, pool, default=default, experience=exp, weights=weights,
                           settings=settings, stack=stack), default)
    # The judgment (`_decide_close`) may move the step to a shortlisted specialist; until then,
    # and whenever none is made, the plain role agent runs it.
    return _entry(default, "default", "the workflow's default; no judgment of this prompt moved "
                  "it", default=default, alternatives=_alternatives(short, default),
                  weak=UNJUDGED), short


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


# ── The one batched decision ─────────────────────────────────────────────────────────────────


def judgment_enabled(settings: Any) -> bool:
    return bool(getattr(settings, "step_staffing_judgment_enabled", True))


def _about(text_: Any, limit: int = 160) -> str:
    """One line: the first sentence, at most `limit` characters."""
    line = " ".join(str(text_ or "").split())
    cut_at = line.find(". ")
    line = line[:cut_at + 1] if 0 < cut_at < limit else line
    return line[:limit]


def _stack_line(stack: Optional[dict[str, Any]]) -> str:
    langs = ", ".join((stack or {}).get("languages") or ()) or "not read yet"
    surfaces = ", ".join(SURFACE_LABELS.get(x, x) for x in (stack or {}).get("surfaces") or ())
    return f"The project's languages: {langs}." + (f" It is {surfaces}." if surfaces else "")


def ask_model(connection: Connection, settings: Any, project_id: str, brief: str,
              close: list[dict[str, Any]], *, adapter: Any = None) -> dict[str, Any]:
    """THE JUDGMENT: ONE decision through the one agent pipeline (AgentService.decide) for every
    staffable step: {"status": "decided", "assignments": {step_id: role_key | "plain"},
    "reasons": {...}, "suggestions": {step_id: role_key}}, or {"status": "no_model" |
    "undecided", "reason": ...}. Each `close` item is {step_id, label, plain, stack,
    candidates: [{role_key, name, about, notes}]}."""
    from .agent_decision import Candidate
    from .agent_service import NO_MODEL, AgentService

    lines = [_stack_line(close[0].get("stack") if close else None), ""]
    for item in close:
        lines.append(f"Step '{item['step_id']}' ({item['label']}):")
        lines.append(f"  - {PLAIN}: keep the plain role agent "
                     f"({item.get('plain') or 'whoever is on duty'})")
        for c in item["candidates"]:
            notes = f" ({'; '.join(c['notes'])})" if c.get("notes") else ""
            lines.append(f"  - {c['role_key']}: {c['name']} — {c['about']}{notes}")
    candidates = [
        Candidate("assign", "Answer for each step listed: one of its agents, or plain.",
                  label="Assign",
                  arguments={"properties": {
                      "assignments": {"type": "object", "description":
                                      "{step id: role_key from that step's list, or 'plain'}"},
                      "reasons": {"type": "object",
                                  "description": "{step id: why, in one line}"},
                      "suggestions": {"type": "object", "description":
                                      "optional {step id: role_key from that step's list}: for "
                                      "a step kept plain, the one specialist worth offering"}},
                      "required": ["assignments"]}),
        Candidate("keep_defaults", "Keep the plain role agent on every step.", acts=False,
                  label="Keep defaults")]
    decision = AgentService(settings).decide(
        connection, project_id=project_id, actor="boss", external_ref="",
        ref=f"step_staffing:{project_id}", agent="BOSS's step staffing",
        situation=("A workflow run is about to start from the prompt below, on the project "
                   "described. For each listed step, pick the ONE agent from its own list whose "
                   "speciality is what this prompt and this project need, or 'plain' to keep "
                   "the plain role agent. Pick a specialist only when its speciality clearly "
                   "matches the work and the project's stack; a shared word is not a match, and "
                   "a wrong specialist costs more than the plain role. Every listed agent can "
                   "already do the step; choosing grants nothing."),
        message=brief[:2000] + "\n\n" + "\n".join(lines), choices=candidates,
        min_confidence=0.0, adapter=adapter)
    if decision.decided and decision.action == "assign":
        args = decision.arguments or {}
        return {"status": "decided", "assignments": dict(args.get("assignments") or {}),
                "reasons": dict(args.get("reasons") or {}),
                "suggestions": dict(args.get("suggestions") or {}),
                "reason": decision.reason or "", "cost_usd_micros": decision.cost_usd_micros,
                "by": dict(decision.by or {})}
    if decision.decided:
        return {"status": "decided", "assignments": {}, "reasons": {}, "suggestions": {},
                "reason": decision.reason or "kept the defaults",
                "cost_usd_micros": decision.cost_usd_micros, "by": dict(decision.by or {})}
    if decision.status == NO_MODEL:
        return {"status": "no_model", "reason": decision.error or "no model answered"}
    return {"status": "undecided", "reason": decision.reason or decision.question or ""}


_TAG = re.compile(r"<[^>]*>")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def plain_text(value: Any, limit: int = 300) -> str:
    """A model's words as plain text for the run, the API and the console: no markup, no
    control characters, one line, at most `limit` characters."""
    out = _CONTROL.sub(" ", _TAG.sub("", str(value or "")))
    return " ".join(out.split())[:limit]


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

    It reads the project's agents, their links, Passports and acts, and writes nothing. IT NEVER
    ASKS A MODEL BY ITSELF: a close step keeps the rule's choice unless `decide` is given — the
    one batched call, which a caller makes only OUTSIDE any transaction (`settle_for_start`).
    `model_ready` (read from Setup when not given): with no model connected every step keeps
    what it has today, and says so — the run starts exactly as before."""
    if not enabled(settings):
        return plan(spec, brief, [], settings=settings, enabled_=False)
    if model_ready is None:
        model_ready = _model_ready(connection, settings, project_id)
    one_call = None
    if decide is not None and judgment_enabled(settings):
        def one_call(close: list[dict[str, Any]]) -> dict[str, Any]:
            return decide(connection, settings, project_id, brief, close)

    return plan(spec, brief, _profiles(connection, settings, project_id), settings=settings,
                passport=_Passports(connection, project_id),
                stack=project_stack(connection, project_id) if brief.strip() else {},
                experience=_experience(connection, project_id) if brief.strip() else {},
                model_ready=bool(model_ready), decide=one_call, cache=True,
                scope=project_id)


def plan(spec: dict[str, Any], brief: str, agents: list[dict[str, Any]], *, settings: Any,
         passport: Optional[Callable[[str], Any]] = None,
         experience: Optional[dict[str, dict[str, tuple[int, int]]]] = None,
         model_ready: bool = True,
         decide: Optional[Callable[[list[dict[str, Any]]], dict[str, Any]]] = None,
         enabled_: bool = True, stack: Optional[dict[str, Any]] = None,
         cache: bool = False, scope: str = "") -> dict[str, Any]:
    """THE PROPOSAL, over agents already read (`_profiles`): pure, so the staffing matrix is
    tested without a database. `decide(steps)` is the ONE judgment over every staffable step's
    shortlist; None is "no judgment here" (the plain role agents run, `weak`). `cache` reuses a
    judgment of the same prompt, stack and shortlists in `scope` (the project) for
    JUDGED_SECONDS."""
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

    # Who is on each side already: every agent the workflow names on a build or check step.
    sides: dict[str, set[str]] = {"build": set(), "check": set()}
    for step in spec.get("steps") or []:
        if isinstance(step, dict):
            side = _side(_capability(step)[0])
            if side and step_agents.named_agent(step) not in ("", step_agents.HUMAN):
                sides[side].add(step_agents.named_agent(step))

    def other(cap_key: str) -> frozenset[str]:
        side = _side(cap_key)
        return frozenset(sides["check" if side == "build" else "build"]) if side else frozenset()

    def staff(step: dict[str, Any], leader: Optional[dict[str, Any]] = None) -> tuple:
        return _staff_step(step, brief=brief, agents=agents, passport=passport,
                           experience=experience or {}, settings=settings, weights=weights,
                           model_ready=model_ready, leader=leader,
                           exclude=other(_capability(step)[0]), stack=stack)

    for step in spec.get("steps") or []:
        if not isinstance(step, dict) or not step.get("id"):
            continue
        cap_key, _ = _capability(step)
        leader = next((led[k] for k in FOLLOWS.get(cap_key, ()) if k in led), None)
        entry, ranked = staff(step, leader)
        _absent_default(entry, on_duty)
        sid = str(step["id"])
        if _side(cap_key) and entry.get("agent"):
            sides[_side(cap_key)].add(entry["agent"])
        out["steps"][sid] = entry
        if cap_key:
            led[cap_key] = entry
        if cap_key in FOLLOWS:
            followers.append((step, leader))
        if ranked and len(close) < MAX_MODEL_STEPS:
            close.append(_close_item(step, sid, entry, ranked, by_key, stack))
    if close:
        _decide_close(close, out, _cached_judgment(scope, brief, stack, decide)
                      if cache and decide
                      else decide, sides)
        # A step that follows another follows its FINAL agent, after the decision.
        for step, leader in followers:
            out["steps"][str(step["id"])] = _absent_default(staff(step, leader)[0], on_duty)
    return out


def _close_item(step: dict[str, Any], sid: str, entry: dict[str, Any],
                ranked: list[dict[str, Any]], by_key: dict[str, dict[str, Any]],
                stack: Optional[dict[str, Any]]) -> dict[str, Any]:
    """One staffable step as THE JUDGMENT reads it: its shortlist and its plain role agent."""
    return {"step_id": sid, "label": _label(step), "side": _side(_capability(step)[0]),
            "plain": entry.get("agent") or "", "stack": stack or {},
            "candidates": [_candidate(by_key[r["role_key"]], r) for r in ranked],
            "templates": {r["role_key"]: r.get("template") for r in ranked}}


def judge_pools(brief: str, seats: list[dict[str, Any]], *, settings: Any,
                stack: Optional[dict[str, Any]] = None,
                decide: Optional[Callable[[list[dict[str, Any]]], dict[str, Any]]] = None
                ) -> dict[str, Any]:
    """THE SAME PICK `plan` MAKES, over candidate pools the caller already holds (the template
    A/B bench, harness_bench/arms.py, which has catalogue templates rather than a project's
    agents). Each seat is {"step": a workflow step (id, binding.capability), "default": its
    plain role agent, "agents": the candidates, as `_profiles` shapes them}. Per seat: the
    SHORTLIST (`rank`, `shortlist`: the best SHORTLIST plus the plain role agent), then ONE
    judgment (`decide(close)`, e.g. `ask_model`) over every seat at once, applied by
    `_decide_close` exactly as on a run: a pick outside the seat's own shortlist, an agent on
    the other side of the run (separation of duties), "plain", or no answer keeps the plain
    role agent, `weak`. None for `decide` is no judgment: every seat runs plain, `weak`.

    {"steps": {step_id: entry + "shortlist": [role_key, ...]}, "model": {...}} — the entry is
    `plan`'s ({agent, how, why, default, alternatives, weak?, suggested?})."""
    out: dict[str, Any] = {"steps": {}, "model": {"connected": decide is not None,
                                                  "asked": False, "status": "not_needed",
                                                  "steps": []}}
    weights = _idf(settings)
    sides: dict[str, set[str]] = {"build": set(), "check": set()}
    close: list[dict[str, Any]] = []
    for seat in seats:
        step = seat["step"]
        sid = str(step["id"])
        default = str(seat.get("default") or "")
        agents = [a for a in seat.get("agents") or [] if a.get("lifecycle", "active") == "active"]
        side = _side(_capability(step)[0])
        if side and default:
            sides[side].add(default)
        short = shortlist(rank(brief, step, agents, default=default, weights=weights,
                               settings=settings, stack=stack), default) if brief.strip() else []
        entry = _entry(default or None, "default", "the workflow's default; no judgment of this "
                       "prompt moved it", default=default,
                       alternatives=_alternatives(short, default), weak=UNJUDGED)
        entry["shortlist"] = [r["role_key"] for r in short]
        out["steps"][sid] = entry
        if short and len(close) < MAX_MODEL_STEPS:
            close.append(_close_item(step, sid, entry, short,
                                     {a["role_key"]: a for a in agents}, stack))
    if close:
        _decide_close(close, out, decide, sides)
    return out


def _candidate(agent: dict[str, Any], ranked: dict[str, Any]) -> dict[str, Any]:
    """A shortlisted agent as the judgment reads it: name, one line about it, soft notes."""
    template = agent.get("template") if isinstance(agent.get("template"), dict) else {}
    return {"role_key": agent["role_key"], "name": agent.get("name") or agent["role_key"],
            "about": _about(template.get("description") or agent.get("mission")),
            "template": template.get("name") or "", "notes": list(ranked.get("notes") or [])}


#: A judgment is reused for this long for the same prompt, stack and shortlists.
JUDGED_SECONDS = 600
_JUDGED: dict[str, tuple[float, dict[str, Any]]] = {}


def _judgment_key(scope: str, brief: str, stack: Optional[dict[str, Any]],
                  close: list[dict[str, Any]]) -> str:
    import hashlib
    import json

    body = json.dumps({"scope": scope, "brief": brief, "stack": stack or {},
                       "steps": [[c["step_id"], c.get("plain") or "",
                                  [x["role_key"] for x in c["candidates"]]] for c in close]},
                      sort_keys=True, default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _cached_judgment(scope: str, brief: str, stack: Optional[dict[str, Any]],
                     decide: Callable[[list[dict[str, Any]]], dict[str, Any]]
                     ) -> Callable[[list[dict[str, Any]]], dict[str, Any]]:
    """`decide`, answered from the cache when the same judgment was made within JUDGED_SECONDS.
    Only a decided answer is kept: a missing model is asked again next time."""
    import time

    def cached(close: list[dict[str, Any]]) -> dict[str, Any]:
        key = _judgment_key(scope, brief, stack, close)
        now = time.monotonic()
        for stale in [k for k, (at, _) in _JUDGED.items() if now - at >= JUDGED_SECONDS]:
            _JUDGED.pop(stale, None)
        if key in _JUDGED:
            return {**_JUDGED[key][1], "cached": True, "cost_usd_micros": 0}
        answer = decide(close)
        if answer.get("status") == "decided":
            _JUDGED[key] = (now, dict(answer))
        return answer

    return cached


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
                  decide: Optional[Callable[[list[dict[str, Any]]], dict[str, Any]]],
                  sides: Optional[dict[str, set[str]]] = None) -> None:
    """Apply THE JUDGMENT to every staffable step. Each entry was made as its plain role agent,
    `weak` with no suggestion; it moves only to a pick from its OWN shortlist, never to an agent
    on the other side of this run. "plain", an unknown pick, no answer or an error keep it."""
    out["model"].update({"asked": decide is not None, "status": "asked",
                         "steps": [c["step_id"] for c in close]})
    if decide is None:
        # NO JUDGMENT HERE (a start inside a transaction, a schedule, a child run, the switch
        # off): the plain role agents run, and say so.
        out["model"]["status"] = "not_asked"
        for item in close:
            out["steps"][item["step_id"]]["why"] += " (no model judges the prompt here)"
        return
    try:
        answer = decide(close)
    except Exception as exc:  # noqa: BLE001 — a failed judgment keeps the plain role agents
        _log.info("step staffing: the judgment failed: %s", exc)
        answer = {"status": "no_model", "reason": f"{type(exc).__name__}"}
    status = str(answer.get("status") or "undecided")
    out["model"].update({"status": status, "reason": plain_text(answer.get("reason"))})
    if answer.get("cached"):
        out["model"]["cached"] = True
    if answer.get("cost_usd_micros"):
        out["model"]["cost_usd_micros"] = int(answer["cost_usd_micros"])
    if isinstance(answer.get("by"), dict) and answer["by"]:
        # Which model (and route) judged: recorded, never part of a cache key.
        out["model"]["by"] = {k: str(v) for k, v in answer["by"].items()
                              if isinstance(v, (str, int, float))}
    if status != "decided":
        for item in close:
            out["steps"][item["step_id"]]["why"] += (
                " (no model answered, so the plain role agent runs it)" if status == "no_model"
                else " (the model did not decide, so the plain role agent runs it)")
        return
    assignments = answer.get("assignments") or {}
    reasons = answer.get("reasons") or {}
    suggestions = answer.get("suggestions") or {}
    for item in close:
        sid = item["step_id"]
        entry = out["steps"][sid]
        allowed = {c["role_key"] for c in item["candidates"]}
        plain = item.get("plain") or ""
        picked = str(assignments.get(sid) or "").strip().lower()
        side = item.get("side") or ""
        crosses = bool(side and sides and picked in sides["check" if side == "build" else "build"])
        reason = plain_text(reasons.get(sid))
        if not picked:
            # The step left out of the assignments (or none at all, "keep_defaults"): the model
            # chose the plain role agent, and its overall reason says why.
            picked = PLAIN
            reason = reason or plain_text(answer.get("reason"))
        if picked in allowed and picked != plain and not crosses:
            previous = entry.get("agent")
            alternatives = [a for a in entry.get("alternatives") or [] if a["role_key"] != picked]
            if previous:
                alternatives.insert(0, {"role_key": previous, "score": None,
                                        "why": "the plain role agent"})
            if side and sides:
                sides[side].discard(previous or "")
                sides[side].add(picked)
            for key in UNJUDGED:
                entry.pop(key, None)
            entry.update({"agent": picked, "how": "model",
                          "why": reason or "judged the best fit for this prompt and project",
                          "alternatives": alternatives[:ALTERNATIVES]})
            continue
        # Plain: asked for, or an answer outside the shortlist (never taken).
        suggested = str(suggestions.get(sid) or "").strip().lower()
        suggested = suggested if suggested in allowed and suggested != plain else ""
        entry.update({"weak": True, "suggested": suggested or None,
                      "suggested_template": (item.get("templates") or {}).get(suggested)
                      if suggested else None})
        if picked == PLAIN or picked == plain:
            entry["why"] = ("the plain role agent: " + reason) if reason else \
                "judged: no specialist here fits this prompt better than the plain role agent"
        else:
            entry["why"] += " (the judgment named no agent from this step's list)"


# ── Durable proposals ────────────────────────────────────────────────────────────────────────
#
# A JUDGED proposal is kept in `step_staffing_proposals`, keyed by (project, workflow version,
# brief hash, FINGERPRINT). The fingerprint is the project's agents — key, duty, linked template,
# holdings — and its stack, so a link, a pause or a new agent makes the old judgment unusable
# (it is judged again), and a start inside a transaction (a schedule, a child run, an internal
# door) reuses a judgment a person's start door or a schedule's save already made. A schedule's
# judgment is keyed by the schedule (`schedule_key`), since its prompt is filled per firing.

TABLE = "step_staffing_proposals"


def schedule_key(schedule_id: str) -> str:
    return f"schedule:{schedule_id}"


def fingerprint(agents: list[dict[str, Any]], stack: Optional[dict[str, Any]]) -> str:
    """What a judgment depended on, besides the prompt and the workflow version."""
    import hashlib
    import json

    body = json.dumps({
        "agents": sorted([a["role_key"], a.get("lifecycle") or "",
                          str((a.get("template") or {}).get("template_id") or ""),
                          sorted(a.get("holds") or [])] for a in agents),
        "stack": stack or {}}, sort_keys=True, default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:32]


def current_fingerprint(connection: Connection, settings: Any, project_id: str) -> str:
    return fingerprint(_profiles(connection, settings, project_id),
                       project_stack(connection, project_id))


def stored_proposal(connection: Connection, project_id: str, version_id: str, key: str,
                    print_: str, *, touch: bool = False) -> Optional[dict[str, Any]]:
    """The judged proposal kept for exactly this version, prompt (or schedule) and fingerprint.

    A READ WRITES NOTHING AND TAKES NO LOCK (re-walk 3, N-4/M-6: one start card read took 8.48 s;
    the #497 review). The read path used to TOUCH the kept row (`UPDATE … SET used_at`), so the
    start card's POST /work/staffing wrote on every read and queued behind any transaction holding
    the row — a start's own holds it from `staff_run` to its commit. A read is now a plain SELECT
    (it sees the last committed row and never waits on a row lock). `touch=True` is for a run
    that actually starts on the kept judgment (`staff_run`, a schedule's firing): only then is
    `used_at` (what telemetry_retention keeps a judgment by) moved."""
    args = {"p": project_id, "v": version_id, "k": key, "f": print_}
    match = ("project_id = :p AND workflow_version_id = :v AND brief_hash = :k "
             "AND fingerprint = :f")
    sql = (f"UPDATE {TABLE} SET used_at = now() WHERE {match} RETURNING proposal" if touch
           else f"SELECT proposal FROM {TABLE} WHERE {match} LIMIT 1")
    try:
        with connection.begin_nested():
            row = connection.execute(text(sql), args).scalar()
    except Exception:  # noqa: BLE001 — no table yet: nothing kept
        return None
    return dict(row) if isinstance(row, dict) else None


def store_proposal(connection: Connection, project_id: str, version_id: str, key: str,
                   print_: str, proposal: dict[str, Any]) -> None:
    import json

    from .core import make_id

    try:
        with connection.begin_nested():
            connection.execute(text(
                f"INSERT INTO {TABLE} (id, project_id, workflow_version_id, brief_hash, "
                "fingerprint, proposal) VALUES (:id, :p, :v, :k, :f, CAST(:j AS JSONB)) "
                "ON CONFLICT (project_id, workflow_version_id, brief_hash, fingerprint) DO UPDATE "
                "SET proposal = EXCLUDED.proposal, created_at = now(), used_at = now()"),
                {"id": make_id("wss"), "p": project_id, "v": version_id, "k": key, "f": print_,
                 "j": json.dumps(proposal, default=str)})
    except Exception:  # noqa: BLE001 — a judgment not kept is judged again next time
        _log.info("step staffing: the judgment for %s was not kept", project_id, exc_info=True)


def _judged(proposal: Optional[dict[str, Any]]) -> bool:
    return bool(proposal) and (proposal.get("model") or {}).get("status") == "decided"


# ── At start ─────────────────────────────────────────────────────────────────────────────────


def staff_run(connection: Connection, settings: Any, project_id: str, spec: dict[str, Any],
              run_input: dict[str, Any], *, given: Any = None,
              version_id: Optional[str] = None,
              parent_run_id: Optional[str] = None) -> dict[str, Any]:
    """The run input with this run's proposal recorded under RUN_STAFFING (workflows.start_run).

    INSIDE THE START'S TRANSACTION NO MODEL IS EVER ASKED. In order:
    1. `given`: a proposal the start door settled before its transaction (`settle_for_start`),
       or a schedule's (`for_schedule`), made for this very version and prompt;
    2. a judgment KEPT for this version, prompt and the project's current agents and stack;
    3. a child run (`parent_run_id`) inherits its parent's when the version and steps match;
    4. else the plain role agents, `weak`, marked `restaff: pending`: once the start commits,
       `after_start` judges it off the transaction and re-staffs the steps not yet started.
    `given=False` (a webhook, an event trigger: words from outside) records nothing.

    Off, or a run without a prompt: the input unchanged. Never raises: staffing that fails
    leaves the workflow's own agents."""
    if not enabled(settings) or given is False:
        return run_input
    brief = brief_of(run_input)
    if not brief:
        return run_input
    brief_hash = _brief_hash(brief)
    if isinstance(given, dict) and given.get("steps") is not None \
            and given.get("workflow_version_id") == version_id \
            and given.get("brief_hash") == brief_hash:
        return {**run_input, RUN_STAFFING: given}
    try:
        with connection.begin_nested():
            if version_id:
                kept = stored_proposal(connection, project_id, version_id, brief_hash,
                                       current_fingerprint(connection, settings, project_id),
                                       touch=True)
                if kept is not None:
                    return {**run_input, RUN_STAFFING: {**kept, "settled": "stored"}}
            inherited = _inherited(connection, project_id, parent_run_id, version_id, spec)
            if inherited is not None:
                return {**run_input, RUN_STAFFING: inherited}
            proposal = propose(connection, settings, project_id, spec, brief)
    except Exception:  # noqa: BLE001 — staffing is advice; the run starts as published
        _log.warning("step staffing failed for %s; the workflow's own agents stand", project_id,
                     exc_info=True)
        return run_input
    proposal.update({"workflow_version_id": version_id, "brief_hash": brief_hash,
                     "settled": "rule"})
    if (proposal.get("model") or {}).get("steps") and (proposal.get("model") or {}).get(
            "connected") and judgment_enabled(settings):
        proposal["restaff"] = "pending"
    return {**run_input, RUN_STAFFING: proposal}


def _inherited(connection: Connection, project_id: str, parent_run_id: Optional[str],
               version_id: Optional[str], spec: dict[str, Any]) -> Optional[dict[str, Any]]:
    """A child run's staffing: its parent's, when the parent ran this very version, its steps
    are this spec's, and it was judged (or kept, or inherited) — never a plain one."""
    if not parent_run_id or not version_id:
        return None
    row = connection.execute(text(
        "SELECT input FROM workflow_runs WHERE id = :r AND project_id = :p"),
        {"r": parent_run_id, "p": project_id}).scalar()
    staffing = row.get(RUN_STAFFING) if isinstance(row, dict) else None
    if not isinstance(staffing, dict) or staffing.get("workflow_version_id") != version_id:
        return None
    if set((staffing.get("steps") or {})) != {str(s.get("id")) for s in spec.get("steps") or []
                                              if isinstance(s, dict) and s.get("id")}:
        return None
    if staffing.get("settled") == "rule" and staffing.get("restaff") == "pending" \
            and not _stale_pending(staffing):
        return None  # its own judgment is still landing: the child starts plain, re-staffed
    return {**staffing, "settled": "inherited", "inherited_from": parent_run_id}


def _brief_hash(brief: str) -> str:
    import hashlib

    return hashlib.sha256(brief.encode("utf-8")).hexdigest()[:24]


# ── The off-transaction judgment is a WORKER JOB (BOSSAPP-1586) ─────────────────────────────
#
# Re-staffing a run that started plain, and judging a schedule's prompt when it is saved, used to
# run on a short-lived thread spawned when the transaction committed. A thread dies with its
# process: a restart, a deploy or a crash left the run with its plain agents (safe, but the judged
# pick lost) until the stale-pending age-out, and a failure was never retried. Now each is ONE
# governed job, queued INSIDE the same transaction (it commits with the run or the schedule, and
# a rollback leaves nothing queued), leased by a worker, run in the API (which holds the model
# route), deduplicated per run, and retried by the queue.

JOB_KIND = "workflow.staffing.judge"
#: How many times the queue runs one judgment before giving up (the run keeps its plain agents).
JOB_ATTEMPTS = 3
#: A run's re-staff waits this long after its start commits: a start door's own judgment, still
#: landing in the API process that started it, is kept first and read, never asked twice.
RESTAFF_DELAY_SECONDS = 2


def _queue_judgment(connection: Connection, project_id: str, payload: dict[str, Any], *,
                    dedupe_key: str, delay: int = 0) -> Optional[str]:
    """Queue the judgment in the caller's transaction. Never fails the caller's write: a run or a
    schedule that could not queue its judgment keeps its plain agents (and is logged)."""
    from .jobs import JOB_PRIORITY_INTERACTIVE, enqueue_job

    try:
        with connection.begin_nested():
            job = enqueue_job(connection, project_id, JOB_KIND, payload,
                              priority=JOB_PRIORITY_INTERACTIVE, max_attempts=JOB_ATTEMPTS,
                              run_after_seconds=delay, dedupe_key=dedupe_key,
                              data_boundary="internal")
        return (job or {}).get("id")
    except Exception:  # noqa: BLE001 — staffing is advice; the write it rides on must land
        _log.warning("step staffing: the judgment job for %s could not be queued", project_id,
                     exc_info=True)
        return None


def after_start(connection: Connection, settings: Any, project_id: str, run_id: str,
                run_input: Any) -> None:
    """Called by start_run once the run row is written: a run that started plain
    (`restaff: pending`) is queued for its judgment and re-staff (`restaff_run`), in this
    transaction, once per run."""
    staffing = run_input.get(RUN_STAFFING) if isinstance(run_input, dict) else None
    if not isinstance(staffing, dict) or staffing.get("restaff") != "pending":
        return
    _queue_judgment(connection, project_id, {"run_id": run_id},
                    dedupe_key=f"staffing:run:{run_id}", delay=RESTAFF_DELAY_SECONDS)


def execute_job(engine: Any, settings: Any, *, job_id: str, worker_id: str, lease_token: str,
                decide: Optional[Decide] = None) -> dict[str, Any]:
    """The worker's leased `workflow.staffing.judge` job, run here (the API holds the model
    route). {status: succeeded|failed, retry} — a failure the queue should retry says so."""
    from .jobs import JobLeaseService, LeaseNotFoundError

    with engine.begin() as c:
        try:
            job = JobLeaseService(settings).require_active_lease(c, worker_id, job_id, lease_token)
        except LeaseNotFoundError as exc:
            return {"status": "failed", "retry": False, "error": f"lease: {exc}"}
    payload = job.get("payload")
    payload = payload if isinstance(payload, dict) else json.loads(payload or "{}")
    project_id = str(job.get("project_id") or "")
    try:
        if payload.get("run_id"):
            run_id = str(payload["run_id"])
            _wait_judged_elsewhere(engine, project_id, run_id)
            got = restaff_run(engine, settings, project_id, run_id, decide=decide)
            # The job succeeded however the judgment came out; the judgment's own status (decided,
            # skipped, undecided) is `staffing`, never the job's.
            return {"status": "succeeded", "target": "run", "run_id": run_id,
                    "staffing": got.get("status"), "moved": got.get("moved") or [],
                    "reason": got.get("reason")}
        if payload.get("schedule_id"):
            schedule_id = str(payload["schedule_id"])
            got = judge_schedule(engine, settings, project_id, schedule_id, decide=decide)
            return {"status": "succeeded", "target": "schedule", "schedule_id": schedule_id,
                    "judged": bool(_judged(got))}
    except Exception as error:  # noqa: BLE001 — the queue retries; the run stays plain meanwhile
        _log.warning("step staffing: job %s failed", job_id, exc_info=True)
        return {"status": "failed", "retry": True, "error": str(error)[:300]}
    return {"status": "failed", "retry": False, "error": "a staffing job names no run or schedule"}


def _wait_judged_elsewhere(engine: Any, project_id: str, run_id: str) -> None:
    """A start door's judgment of this very run, still running in ANOTHER API process (it took
    over JUDGE_SECONDS, so the run started plain), is waited for and then read from the store,
    never asked a second time. Bounded by INFLIGHT_WAIT_SECONDS; never raises."""
    import time as _time

    try:
        with engine.connect() as c:
            row = c.execute(text(
                "SELECT r.input, d.workflow_key FROM workflow_runs r "
                "JOIN workflow_definitions d ON d.id = r.workflow_definition_id "
                "WHERE r.id = :r AND r.project_id = :p"), {"r": run_id, "p": project_id}
            ).mappings().first()
    except Exception:  # noqa: BLE001
        return
    if row is None:
        return
    run_input = _input_object(row["input"]) or {}
    brief_hash = _brief_hash(brief_of(run_input))
    keys = [(project_id, str(row["workflow_key"] or ""), "", brief_hash)]
    work_class = str(run_input.get("work_class") or "").strip()
    if work_class:
        keys.append((project_id, "", work_class, brief_hash))
    until = _time.monotonic() + INFLIGHT_WAIT_SECONDS
    while any(_judged_elsewhere(k) is not None for k in keys):
        if _time.monotonic() >= until:
            return
        _time.sleep(CLAIM_POLL_SECONDS)


#: A started step: leased, running, waiting or done. Only steps NOT started are re-staffed.
_STARTED_SQL = ("SELECT DISTINCT step_id FROM workflow_step_runs WHERE workflow_run_id = :r "
                "AND project_id = :p AND (started_at IS NOT NULL OR status NOT IN "
                "('pending', 'ready'))")


def _pinned(spec: dict[str, Any], steps: dict[str, Any], keep: set[str]) -> dict[str, Any]:
    """The spec with every step in `keep` NAMED to the agent it already has, so the judgment
    leaves it alone and counts it on its side (whoever builds never checks)."""
    import copy

    out = copy.deepcopy(spec)
    for step in out.get("steps") or []:
        sid = str(step.get("id") or "") if isinstance(step, dict) else ""
        agent = (steps.get(sid) or {}).get("agent")
        if sid in keep and agent:
            step["captain"] = agent
            step.pop("default_captain", None)
    return out


def _covered(connection: Connection, project_id: str, run_id: str, role_key: str) -> bool:
    """May `role_key` act on this run under the grant recorded on it? A step never moves to an
    agent the person did not consent to: a run with no grant, or an agent with no identity, is
    refused too (the step stays as it is, plain)."""
    try:
        from ..identity import consent, grants, runs

        acting = consent.recorded_authority(connection, run_id)
        if acting is None or not acting.grant_id:
            return False
        agent_id = runs.agent_for_role(connection, project_id, role_key)
        if not agent_id:
            return False
        g = grants.load(acting.grant_id, db=connection)
        return g is not None and grants.is_live(g) and agent_id in set(g.agent_ids)
    except Exception:  # noqa: BLE001 — unsure is no
        return False


def _input_object(value: Any) -> Optional[dict[str, Any]]:
    """The run's input as a dict, or None when the value read is not one (a whole-input write
    from anything else would wipe every other key of the run's input)."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return dict(value) if isinstance(value, dict) else None


def restaff_run(engine: Any, settings: Any, project_id: str, run_id: str, *,
                decide: Optional[Decide] = None) -> dict[str, Any]:
    """THE AFTER-COMMIT RE-STAFF of a run that started plain: the one judgment, made with no
    transaction open, then applied under the run's row lock to the steps NOT YET STARTED.
    Never a step that started, never a step the start card named, never across separation of
    duties, never onto an agent outside the run's recorded grant. Returns what it did."""
    from . import workflows

    with engine.connect() as connection:
        run = connection.execute(text(
            "SELECT input, workflow_version_id, status FROM workflow_runs "
            "WHERE id = :r AND project_id = :p"), {"r": run_id, "p": project_id}).mappings().first()
        if run is None or run["status"] in ("completed", "failed", "cancelled"):
            return {"status": "skipped", "reason": "no live run"}
        run_input = run["input"] if isinstance(run["input"], dict) else {}
        staffing = run_input.get(RUN_STAFFING)
        if not isinstance(staffing, dict) or staffing.get("restaff") != "pending":
            return {"status": "skipped", "reason": "nothing pending"}
        if _stale_pending(staffing):
            # Left pending by a restart: the run keeps its plain role agents.
            # Read whole and written whole under the row lock: run data encryption seals the
            # run input, so an in-SQL jsonb_set would merge plaintext into ciphertext (design §5).
            with connection.begin_nested():
                locked = connection.execute(text(
                    "SELECT input FROM workflow_runs WHERE id = :r AND project_id = :p FOR UPDATE"),
                    {"r": run_id, "p": project_id}).scalar()
                locked = _input_object(locked)
                if locked is None:
                    # Not an object we can read (sealed, or not JSON): a whole write would
                    # replace the run's input with only the staffing key. Leave it as it is.
                    return {"status": "skipped", "reason": "run input unreadable"}
                expired = dict(locked.get(RUN_STAFFING) or {})
                expired["restaff"] = "expired"
                connection.execute(text(
                    "UPDATE workflow_runs SET input = CAST(:i AS JSONB) "
                    "WHERE id = :r AND project_id = :p"),
                    {"i": _json_dumps({**locked, RUN_STAFFING: expired}),
                     "r": run_id, "p": project_id})
            connection.commit()
            return {"status": "skipped", "reason": "pending too long"}
        version_id = str(run["workflow_version_id"])
        version = workflows._version_row(connection, project_id, version_id)  # noqa: SLF001
        spec = workflows._published_spec(  # noqa: SLF001
            version["spec"], workflows.project_roster(connection, project_id))
        brief = brief_of(run_input)
        card_map = run_input.get(step_agents.RUN_STEP_AGENTS)
        card_map = {str(k): str(v or "").strip().lower() for k, v in card_map.items()} \
            if isinstance(card_map, dict) else {}
        card = set(card_map)
        started = {str(s) for s in connection.execute(text(_STARTED_SQL),
                                                      {"r": run_id, "p": project_id}).scalars()}
        old = dict(staffing.get("steps") or {})
        keep = started | card
        key = (project_id, version_id, _brief_hash(brief))
        if connection.in_transaction():
            connection.commit()
        _wait_inflight(key)  # a start door's judgment of this very start, still landing
        print_ = current_fingerprint(connection, settings, project_id)
        judged = stored_proposal(connection, project_id, version_id, key[2], print_) \
            if not keep else None
        if connection.in_transaction():
            connection.commit()
        if judged is None:
            judged = propose(connection, settings, project_id, _pinned(spec, old, keep), brief,
                             decide=_outside(decide or ask_model))
            if connection.in_transaction():
                connection.commit()
            if _judged(judged) and not keep:
                judged.update({"workflow_version_id": version_id, "brief_hash": key[2],
                               "settled": "start_door"})
                store_proposal(connection, project_id, version_id, key[2], print_, judged)
                connection.commit()
        status = (judged.get("model") or {}).get("status")
        with connection.begin():
            row = connection.execute(text(
                "SELECT input FROM workflow_runs WHERE id = :r AND project_id = :p FOR UPDATE"),
                {"r": run_id, "p": project_id}).scalar()
            current = _input_object(row)
            if current is None:
                # Never write the input whole from a value we could not read as an object.
                return {"status": "skipped", "reason": "run input unreadable"}
            now_staffing = dict(current.get(RUN_STAFFING) or {})
            if now_staffing.get("restaff") != "pending":
                return {"status": "skipped", "reason": "already re-staffed"}
            started |= {str(s) for s in connection.execute(
                text(_STARTED_SQL), {"r": run_id, "p": project_id}).scalars()}
            steps = dict(now_staffing.get("steps") or {})
            moved: list[str] = []
            if _judged(judged):
                steps, moved = apply_judgment(
                    spec, steps, judged.get("steps") or {}, started=started, card=card_map,
                    covered=lambda agent: _covered(connection, project_id, run_id, agent))
            now_staffing.update({"steps": steps, "restaff": "done" if _judged(judged)
                                 else str(status or "undecided"),
                                 "model": judged.get("model") or now_staffing.get("model"),
                                 "restaffed": moved})
            # The input read whole under FOR UPDATE above, written whole (sealed at rest, §5).
            connection.execute(text(
                "UPDATE workflow_runs SET input = CAST(:i AS JSONB) "
                "WHERE id = :r AND project_id = :p"),
                {"i": _json_dumps({**current, RUN_STAFFING: now_staffing}),
                 "r": run_id, "p": project_id})
            from .core import emit_event

            emit_event(connection, project_id, "workflow.run_restaffed", "boss",
                       "workflow_run", run_id, {"moved": moved, "status": status})
    return {"status": status, "moved": moved}


def apply_judgment(spec: dict[str, Any], steps: dict[str, Any], judged: dict[str, Any], *,
                   started: set[str], card: dict[str, str],
                   covered: Callable[[str], bool]) -> tuple[dict[str, Any], list[str]]:
    """THE RE-STAFF'S APPLY, pure: `steps` (the run's entries) with the judged entries applied
    where they may be, and which steps moved. Never a step that started, never one the start
    card named, never onto an agent `covered` refuses. Then SEPARATION OF DUTIES is checked
    against the agents every step will FINALLY have — started and refused steps keep their
    plain agent, a card's step its card agent — and any applied entry that puts one agent on
    both a build and a check step of this run is dropped, until none crosses."""
    sides = {str(st.get("id")): _side(_capability(st)[0]) for st in spec.get("steps") or []
             if isinstance(st, dict) and st.get("id")}
    applied: dict[str, Any] = {}
    for sid, entry in judged.items():
        if sid in started or sid in card or sid not in steps or entry == steps[sid]:
            continue
        agent = entry.get("agent")
        if agent and agent != steps[sid].get("agent") and not covered(agent):
            continue
        applied[sid] = entry

    def final(sid: str) -> str:
        if sid in card and card[sid]:
            return card[sid]
        return str(((applied.get(sid) or steps.get(sid)) or {}).get("agent") or "")

    while True:
        on = {"build": set(), "check": set()}
        for sid, side in sides.items():
            if side and final(sid):
                on[side].add((final(sid), sid))
        crossing = next((sid for sid in sorted(applied) if sides.get(sid)
                         and any(agent == final(sid) and other != sid for agent, other in
                                 on["check" if sides[sid] == "build" else "build"])), None)
        if crossing is None:
            break
        applied.pop(crossing)
    out = {**steps, **applied}
    return out, sorted(applied)


#: A run left `restaff: pending` longer than this (its judgment job never ran: no worker, or the
#: queue gave up) keeps its plain role agents: it is never re-staffed late, and a child run
#: inherits it as it is.
STALE_PENDING_MINUTES = 30


def _stale_pending(staffing: dict[str, Any]) -> bool:
    if staffing.get("restaff") != "pending":
        return False
    try:
        at = datetime.fromisoformat(str(staffing.get("at")))
    except ValueError:
        return True
    return (datetime.now(timezone.utc) - at).total_seconds() > STALE_PENDING_MINUTES * 60


def _json_dumps(value: Any) -> str:
    import json

    return json.dumps(value, default=str)


# ── A schedule is judged when it is saved, and its judgment is used at every firing ─────────

def judge_schedule_after_commit(connection: Connection, settings: Any, project_id: str,
                                schedule_id: str) -> None:
    """Called by workflow_schedules.create / replace_inputs: the schedule's prompt is queued for
    its judgment in the save's transaction (`judge_schedule`, run by a worker), once per saved
    prompt. The name is kept: the job runs only once the save commits."""
    if not enabled(settings) or not judgment_enabled(settings):
        return
    try:
        with connection.begin_nested():
            row = connection.execute(text(
                "SELECT input FROM workflow_schedules WHERE id = :s AND project_id = :p"),
                {"s": schedule_id, "p": project_id}).mappings().first()
    except Exception:  # noqa: BLE001
        row = None
    brief = brief_of(row["input"]) if row is not None else ""
    if not brief:
        return
    _queue_judgment(connection, project_id, {"schedule_id": schedule_id},
                    dedupe_key=f"staffing:schedule:{schedule_id}:{_brief_hash(brief)}")


def _schedule_version(connection: Connection, project_id: str, workflow_key: str
                      ) -> Optional[str]:
    return connection.execute(text(
        "SELECT active_version_id FROM workflow_definitions WHERE project_id = :p "
        "AND workflow_key = :k"), {"p": project_id, "k": workflow_key}).scalar()


def judge_schedule(engine: Any, settings: Any, project_id: str, schedule_id: str, *,
                   decide: Optional[Decide] = None) -> Optional[dict[str, Any]]:
    """Judge a schedule's prompt for its workflow's active version, with no transaction open,
    and keep the judgment under the schedule (`schedule_key`)."""
    from . import workflows

    with engine.connect() as connection:
        row = connection.execute(text(
            "SELECT workflow_key, input FROM workflow_schedules WHERE id = :s AND project_id = :p"),
            {"s": schedule_id, "p": project_id}).mappings().first()
        if row is None:
            return None
        brief = brief_of(row["input"])
        version_id = _schedule_version(connection, project_id, row["workflow_key"])
        if not brief or not version_id:
            return None
        version = workflows._version_row(connection, project_id, str(version_id))  # noqa: SLF001
        spec = workflows._published_spec(  # noqa: SLF001
            version["spec"], workflows.project_roster(connection, project_id))
        print_ = current_fingerprint(connection, settings, project_id)
        if connection.in_transaction():
            connection.commit()
        proposal = propose(connection, settings, project_id, spec, brief,
                           decide=_outside(decide or ask_model))
        if connection.in_transaction():
            connection.commit()
        if _judged(proposal):
            proposal.update({"workflow_version_id": str(version_id), "settled": "schedule",
                             "schedule_id": schedule_id})
            store_proposal(connection, project_id, str(version_id), schedule_key(schedule_id),
                           print_, proposal)
            connection.commit()
        return proposal


def for_schedule(connection: Connection, settings: Any, project_id: str, schedule_id: str,
                 version_id: str, run_input: Any) -> Optional[dict[str, Any]]:
    """At a firing (inside its transaction): the schedule's kept judgment, when it was made for
    this version and the project's current agents and stack, as `start_run(staffing=...)`
    takes it. None: the firing starts plain and is re-staffed after it commits."""
    brief = brief_of(run_input)
    if not enabled(settings) or not brief:
        return None
    try:
        with connection.begin_nested():
            kept = stored_proposal(connection, project_id, version_id, schedule_key(schedule_id),
                                   current_fingerprint(connection, settings, project_id),
                                   touch=True)
    except Exception:  # noqa: BLE001
        return None
    if kept is None:
        return None
    return {**kept, "brief_hash": _brief_hash(brief), "workflow_version_id": version_id}


# ── At a person's start door: the one model call, OUTSIDE any transaction, bounded ──────────

#: How long a person's start waits for the judgment. Past it the run starts plain, and the
#: judgment, still running, is kept and applied by the after-commit re-staff.
JUDGE_SECONDS = 12.0
#: The longest a read by rule (the start card's, the proposal in hand) waits on any lock.
READ_LOCK_TIMEOUT_MS = 1500
_INFLIGHT: dict[tuple[str, str, str], threading.Event] = {}
_INFLIGHT_LOCK = threading.Lock()
#: How long a re-staff waits for a judgment of the same start still in flight.
INFLIGHT_WAIT_SECONDS = 300.0
#: This process's own start-door judgment threads, one per (project, workflow, work class,
#: prompt): {key: (thread, its result box)}. A caller here for a key already here joins that
#: thread. WHETHER A JUDGMENT IS IN FLIGHT ANYWHERE is the shared claim (`_claim`, BOSSAPP-1642):
#: a caller on another API worker process waits for that one's kept judgment, never asks the
#: model a second time.
_STARTING: dict[tuple[str, str, str, str], tuple[threading.Thread, dict[str, Any]]] = {}
_STARTING_LOCK = threading.Lock()
#: A start card's read starts no new judgment while this many are running in this process
#: (each holds a pooled connection for its model call): it answers by rule and reads again.
MAX_JUDGMENTS = 4


#: A claim outlives no judgment by more than this (a process that died mid-judgment).
CLAIM_TTL_SECONDS = 600.0
#: How often a caller waiting on another process's judgment looks again.
CLAIM_POLL_SECONDS = 0.5


def _claim_key(key: tuple[str, str, str, str]) -> str:
    return "staffing_judgment:" + ":".join(key)


def _alive(process_id: str) -> bool:
    from ..shared_state import _connection
    from .api_processes import is_alive, live_ids

    with _connection(None) as c:
        return is_alive(process_id, live_ids(c))


def _claim(key: tuple[str, str, str, str]) -> Optional[str]:
    """Take the judgment for `key` for this process. None when taken here; else the id of the
    live process judging it now. Liveness is read BEFORE any write (never on a connection opened
    inside another), and the claim is one compare-and-set (shared_state.swap): a read never
    re-stamps a claim's ttl, so only its holder keeps it alive."""
    from .. import shared_state
    from .api_processes import current_id

    me = current_id()
    for _ in range(3):
        current = shared_state.get(_claim_key(key))
        by = current.get("by") if isinstance(current, dict) else None
        if by and by != me and _alive(by):
            return by
        if by == me:
            return None
        if shared_state.swap(_claim_key(key), current, {"by": me}, ttl=CLAIM_TTL_SECONDS):
            return None
    holder = shared_state.get(_claim_key(key))
    by = holder.get("by") if isinstance(holder, dict) else None
    return by if by and by != me else None


#: A release of the claim that failed is retried this often, for at most CLAIM_TTL_SECONDS (the
#: claim's own ttl ends it after that anyway).
UNCLAIM_RETRY_SECONDS = 2.0


def _unclaim(key: tuple[str, str, str, str]) -> None:
    """Give the judgment's claim up. NEVER FIRE-AND-FORGET: retried in the background when it
    fails, so a blip never leaves other processes waiting on a judgment that has landed."""
    from .. import shared_state

    try:
        shared_state.forget(_claim_key(key))
        return
    except Exception:  # noqa: BLE001
        _log.warning("staffing claim not released; retrying", exc_info=True)

    def _retry() -> None:
        import time as _time

        until = _time.monotonic() + CLAIM_TTL_SECONDS
        while _time.monotonic() < until:
            _time.sleep(UNCLAIM_RETRY_SECONDS)
            try:
                shared_state.forget(_claim_key(key))
                return
            except Exception:  # noqa: BLE001
                continue

    threading.Thread(target=_retry, name="boss-staffing-unclaim", daemon=True).start()


def _judged_elsewhere(key: tuple[str, str, str, str]) -> Optional[str]:
    from .. import shared_state
    from .api_processes import current_id

    try:
        got = shared_state.get(_claim_key(key))
    except Exception:  # noqa: BLE001
        return None
    by = got.get("by") if isinstance(got, dict) else None
    return by if by and by != current_id() and _alive(by) else None


def judgments_in_flight() -> int:
    """How many start-door judgments are running in this process now."""
    with _STARTING_LOCK:
        return len(_STARTING)


@contextmanager
def _inflight(key: tuple[str, str, str]) -> Iterator[None]:
    done = threading.Event()
    with _INFLIGHT_LOCK:
        _INFLIGHT[key] = done
    try:
        yield
    finally:
        done.set()
        with _INFLIGHT_LOCK:
            if _INFLIGHT.get(key) is done:
                _INFLIGHT.pop(key, None)


def _wait_inflight(key: tuple[str, str, str]) -> None:
    with _INFLIGHT_LOCK:
        running = _INFLIGHT.get(key)
    if running is not None:
        running.wait(INFLIGHT_WAIT_SECONDS)


def _start_version(connection: Connection, project_id: str, *, workflow_key: str,
                   work_class: str) -> Optional[str]:
    """The version a start door will run, read the way it reads it (or None: let it say why)."""
    from . import workflows

    if workflow_key:
        running = workflows.running_version(connection, project_id, workflow_key)
        return str(running["version_id"]) if running and running.get("version_id") else None
    if work_class:
        found = workflows.resolve_mapping(connection, project_id=project_id,
                                          selector_kind="work_class", selector_value=work_class)
        if found.get("status") == "selected":
            return str(found["selected"]["workflow_version_id"])
    return None


def _committing_before_model_calls(connection: Connection):
    """While the one decision runs, every governed model call commits this connection first
    (chat_turns.committing_before_model_calls: the one seam)."""
    from . import chat_turns

    return chat_turns.committing_before_model_calls(connection)


def _outside(decide: Decide) -> Decide:
    """`decide`, made with nothing of this connection's held: everything read is committed
    first, and every governed model call checkpoints (commits) before it runs."""
    def outside(c: Connection, s: Any, p: str, b: str,
                close: list[dict[str, Any]]) -> dict[str, Any]:
        if c.in_transaction():
            c.commit()
        with _committing_before_model_calls(c):
            return decide(c, s, p, b, close)

    return outside


def settle_for_start(engine: Any, settings: Any, project_id: str, *, run_input: dict[str, Any],
                     workflow_key: str = "", work_class: str = "",
                     decide: Optional[Decide] = None,
                     wait_s: float = JUDGE_SECONDS,
                     only_if_free: bool = False) -> Optional[dict[str, Any]]:
    """A person's start: the proposal, judged by the ONE model call BEFORE the start's
    transaction — never while a transaction, a row lock or the `workflow_reach` lock is held —
    and passed to `start_run(staffing=...)`. Reused from the durable store when this version,
    prompt and the project's agents and stack were judged already.

    BOUNDED: the person waits at most `wait_s` (JUDGE_SECONDS). Past it, None: the run starts
    plain and the judgment, still running on its own connection, is kept and applied to the
    steps not yet started by the after-commit re-staff. Refuses to ask a model when the caller
    holds a transaction (db.open_transactions): the plain proposal then. None when off, with no
    prompt, or when the version is unknown. Never raises.

    ONE JUDGMENT PER START IN FLIGHT (N-4, 2026-12-08): a second caller for the same project,
    workflow and prompt while the first is still being judged (the start card's re-read, a
    Start pressed while the card's read runs, a request the browser aborted that the server kept
    running) JOINS that judgment, never makes a second model call: each one held a pooled
    connection for the whole model call, and a person typing piled them up until the identity
    check could not get a connection and answered 503. `only_if_free` (the card's read): when
    MAX_JUDGMENTS are already running, start none and return None (the caller answers by rule,
    pending)."""
    from .. import db as _db

    brief = brief_of(run_input)
    if not enabled(settings) or not brief:
        return None
    if _db.open_transactions():
        return _settle(engine, settings, project_id, brief, workflow_key=workflow_key,
                       work_class=work_class, decide=None)
    key = (project_id, workflow_key, work_class, _brief_hash(brief))
    with _STARTING_LOCK:
        running = _STARTING.get(key)
        if running is None:
            if only_if_free and len(_STARTING) >= MAX_JUDGMENTS:
                # Every judgment slot is taken: this caller (a start card's read) is answered by
                # rule now and reads again later; it never queues a model call behind the rest.
                return None
            try:
                elsewhere = _claim(key)
            except Exception:  # noqa: BLE001 — no shared answer: judge here, as one process did
                _log.debug("staffing claim not taken", exc_info=True)
                elsewhere = None
            if elsewhere is not None:
                running = ("elsewhere", elsewhere)
        if running is None:
            box: dict[str, Any] = {}

            def work() -> None:
                try:
                    box["proposal"] = _settle(engine, settings, project_id, brief,
                                              workflow_key=workflow_key, work_class=work_class,
                                              decide=decide or ask_model)
                finally:
                    _unclaim(key)
                    with _STARTING_LOCK:
                        if (_STARTING.get(key) or (None, None))[1] is box:
                            _STARTING.pop(key, None)

            thread = _db.spawn_thread(work, name=f"step-staffing-{project_id}", daemon=True,
                                      as_background=True, start=False)
            running = _STARTING[key] = (thread, box)
            try:
                thread.start()
            except Exception:  # noqa: BLE001 — no thread: nothing in flight, the rule decides
                _STARTING.pop(key, None)
                _unclaim(key)
                _log.warning("step staffing: the judgment for %s could not start", project_id,
                             exc_info=True)
                return None
    if running[0] == "elsewhere":
        # ANOTHER API PROCESS IS JUDGING THIS START: wait for its judgment to be kept, then read
        # it (the store keeps it per version and prompt); never a second model call.
        import time as _time

        until = _time.monotonic() + max(0.0, float(wait_s))
        while _judged_elsewhere(key) is not None:
            if _time.monotonic() >= until:
                _log.info("step staffing: the judgment for %s runs in another process past "
                          "%.0fs; the run starts plain", project_id, wait_s)
                return None
            _time.sleep(CLAIM_POLL_SECONDS)
        return _settle(engine, settings, project_id, brief, workflow_key=workflow_key,
                       work_class=work_class, decide=None)
    thread, box = running
    thread.join(max(0.0, float(wait_s)))
    if thread.is_alive():
        _log.info("step staffing: the judgment for %s took over %.0fs; the run starts plain "
                  "and is re-staffed when it lands", project_id, wait_s)
        return None
    return box.get("proposal")


#: How long a person's start waits for the judgment before it checks consent on the proposal
#: in hand (workflows.consent_before_judgment) and only then waits out the rest.
CONSENT_GRACE_SECONDS = 1.0


def judging(project_id: str, *, run_input: dict[str, Any], workflow_key: str = "",
            work_class: str = "") -> bool:
    """Is this start's judgment (project, workflow, prompt) still being made, in any process?"""
    key = (project_id, workflow_key, work_class, _brief_hash(brief_of(run_input)))
    with _STARTING_LOCK:
        if key in _STARTING:
            return True
    return _judged_elsewhere(key) is not None


def proposal_in_hand(engine: Any, settings: Any, project_id: str, *, run_input: dict[str, Any],
                     workflow_key: str = "", work_class: str = "") -> Optional[dict[str, Any]]:
    """The proposal available NOW, with no model asked: the judgment kept for this version and
    prompt, else the rule's. None when off or with no prompt. Never raises."""
    brief = brief_of(run_input)
    if not enabled(settings) or not brief:
        return None
    return _settle(engine, settings, project_id, brief, workflow_key=workflow_key,
                   work_class=work_class, decide=None)


def _settle(engine: Any, settings: Any, project_id: str, brief: str, *, workflow_key: str,
            work_class: str, decide: Optional[Decide]) -> Optional[dict[str, Any]]:
    try:
        with engine.connect() as connection:
            if decide is None:
                # A READ BY RULE IS BOUNDED (N-4): no lock it could meet holds the card past its
                # cap; one that would is "not kept" (the rule's proposal), never a wait.
                connection.execute(text(f"SET LOCAL lock_timeout = '{READ_LOCK_TIMEOUT_MS}ms'"))
            version_id = _start_version(connection, project_id, workflow_key=workflow_key,
                                        work_class=work_class)
            if not version_id:
                return None
            brief_hash = _brief_hash(brief)
            print_ = current_fingerprint(connection, settings, project_id)
            kept = stored_proposal(connection, project_id, version_id, brief_hash, print_)
            if kept is not None:
                return {**kept, "settled": "stored"}
            from . import workflows

            version = workflows._version_row(connection, project_id, version_id)  # noqa: SLF001
            spec = workflows._published_spec(  # noqa: SLF001
                version["spec"], workflows.project_roster(connection, project_id))
            with _inflight((project_id, version_id, brief_hash)):
                proposal = propose(connection, settings, project_id, spec, brief,
                                   decide=_outside(decide) if decide else None)
                if connection.in_transaction():
                    connection.commit()  # a governed call's reservation and receipt are kept
                proposal.update({"workflow_version_id": version_id, "brief_hash": brief_hash,
                                 "settled": "start_door"})
                if _judged(proposal):
                    store_proposal(connection, project_id, version_id, brief_hash, print_,
                                   proposal)
                    connection.commit()
            return proposal
    except Exception:  # noqa: BLE001 — staffing is advice: start_run decides by rule instead
        _log.warning("step staffing could not settle the start for %s", project_id,
                     exc_info=True)
        return None
