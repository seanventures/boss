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

A SPECIALIST MUST FIT THE PROMPT AND THE PROJECT, NOT ONE WORD. Given the whole Agency catalogue,
the words alone gave a web shopping-list fix to the Blender Add-on Engineer: "adding an item"
shared the one word "add" with "Add-on". Heuristics now only EXCLUDE on certain evidence and only
TIE-BREAK otherwise; they never make a specialist strong on their own (`fit`):

* DOMAIN (excludes) — the catalogue's divisions, each the centroid of its templates' words. The
  candidates' HOME division is where the catalogue's templates for their roles mostly are
  (Engineering for the builders): its templates do the step's ordinary work, whatever the
  product is about (a "Sales dashboard" is still engineering). A template from ANOTHER division
  is a specialist of that domain, and a MISMATCH unless the prompt is about it: the prompt fits
  that division at least DOMAIN_SHARE of the division it fits best.
* STACK (a hint, never a ban) — the languages the project is built in (its dossier, else the code
  graph's files) and the languages a template's name and description name (stacks' registry).
  That read is partial ("Swift/SwiftUI, Kotlin" names nothing the registry knows), so a conflict
  is only said, in the signals; an overlap is said too.
* SURFACE (a tie-breaker) — a Frontend (Backend) Engineer, or a template written for one, fits a
  web UI (server code with no web UI). Its bonus is scaled by the brief fit, so it orders agents
  the prompt already fits and never lifts one it does not.

STRONG needs a real brief fit (STRONG_FIT). A specialist takes a step from the default only when
strong; with nothing strong, the plain role agent (the default) keeps the step and the entry
says `weak`, with the best fitting template as `suggested` (the start card, T5, offers it).
Keeping the plain agent wrongly costs far less than a wrong specialist. (A model judgment over
the shortlist, T5's G4, is not made here: close calls already go to the one batched decision.)

* One candidate, no brief, or a clear lead: the rule decides (`default`, `ranked`, `only_holder`).
* Two or more within CLOSE_MARGIN of each other: those steps are put to the decision model in
  ONE batched call for the whole workflow (never one per step), bounded to MAX_MODEL_STEPS
  steps and MODEL_CHOICES agents each. With no model, the catalogue default is kept (`default`),
  else the rule's best. NOTE: with a model connected, a CLEAR lead moves an agent by rule alone,
  with no model call (a UI prompt's build goes to the Frontend Engineer).

THE MODEL IS NEVER ASKED INSIDE A TRANSACTION. `start_run` holds the workflow_reach advisory
lock, so inside it only the rule decides (`staff_run`); a close step keeps the rule's choice.
A person's start door settles close calls BEFORE its transaction (`settle_for_start`: committed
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
exactly as before.
"""
from __future__ import annotations

import logging
import math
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
#: The one batched decision: at most this many steps, and this many agents for each.
MAX_MODEL_STEPS = 12
MODEL_CHOICES = 4
#: How many alternatives a proposal lists for a start card's swap.
ALTERNATIVES = 4
#: A division is a domain of the prompt when the prompt fits it at least this share of the
#: division it fits best, and at least DOMAIN_FLOOR: a prompt that names no domain clearly makes
#: no other division's specialist fit.
DOMAIN_SHARE = 0.6
DOMAIN_FLOOR = 0.04
#: No single shared word may carry more than this share of a STRONG brief fit: one rare word in
#: common ("add" and "Add-on") is a coincidence, not a fit.
ONE_WORD_SHARE = 0.75
#: An agent written for the project's surface (a web UI, or server code with none): at most this
#: head start, scaled by its brief fit (full at STRONG_FIT), so the surface only orders agents the
#: prompt already fits.
SURFACE_BONUS = DEFAULT_PRIOR + 2 * CLOSE_MARGIN
#: The least brief fit that moves a step to a specialist without a structural fit.
STRONG_FIT = 0.08
#: The surface an agent (or the role its template was written for) works on.
ROLE_SURFACES = {"frontend_engineer": "ui", "backend_engineer": "backend"}
#: A project that runs as a web page or app (start_project.detect) is a web UI; one with no web UI
#: whose code is in a server language BOSS builds (stacks.LANGUAGES) is backend work. A mobile
#: app, infrastructure code or anything else has no surface: nothing is preferred.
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
    """THE RANKER, pure: `candidates` best first, as [{role_key, score, brief_fit, step_fit,
    fit, mismatch, signals}]. Deterministic: a MISMATCH (`fit`) is always after every other
    candidate; equal scores keep the default first, then role_key order.

    `fit` is "mismatch" (another division's specialist the prompt is not about: `mismatch` says
    why), "strong" (a brief fit of STRONG_FIT that no one shared word carries) or "weak". `stack` is the project's
    {languages, surfaces} (`project_stack`, `stack_of_paths`); None or empty checks no stack.
    The catalogue (for domains and templates' stacks) is `settings`', else get_settings()'s.
    `experience` is {role_key: (finished, failed)} for this step on this project."""
    idf, unseen = weights if weights is not None else _idf(settings)
    want = _unit(_words(brief), idf, unseen) if brief.strip() else {}
    need = _unit(step_words(step), idf, unseen)
    book = _book(settings)
    candidates = list(candidates)
    domains = _domains(want, book, _home_division(candidates, book))
    verdicts = [fit(agent, stack=stack, domains=domains, book=book) for agent in candidates]
    out: list[dict[str, Any]] = []
    for agent, verdict in zip(candidates, verdicts):
        key = str(agent["role_key"])
        mine = _unit(agent_words(agent), idf, unseen)
        brief_fit = _cos(want, mine) if want else 0.0
        carried = max((v * mine.get(w, 0.0) for w, v in want.items()), default=0.0)
        step_fit = _cos(need, mine)
        score = brief_fit + STEP_WEIGHT * step_fit
        signals = [f"fits the brief {brief_fit:.2f}", f"fits the step {step_fit:.2f}"]
        if verdict["surface"]:
            score += SURFACE_BONUS * min(1.0, brief_fit / STRONG_FIT)
            signals.append(f"works on {SURFACE_LABELS[verdict['surface']]}, as this project is")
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
        signals += verdict["mismatch"] + verdict["hints"]
        strength = ("mismatch" if verdict["mismatch"] else
                    "strong" if brief_fit >= STRONG_FIT and carried <= ONE_WORD_SHARE * brief_fit
                    else "weak")
        out.append({"role_key": key, "score": round(score, 4), "brief_fit": round(brief_fit, 4),
                    "step_fit": round(step_fit, 4), "fit": strength,
                    "mismatch": verdict["mismatch"], "template": template.get("name") or None,
                    "signals": signals})
    out.sort(key=lambda c: (c["fit"] == "mismatch", -c["score"], c["role_key"] != default,
                            c["role_key"]))
    return out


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
    """{mismatch: [why, ...], hints: [...], surface: "ui" | "backend" | ""} for one candidate.
    Only a TEMPLATE's division can make a candidate a mismatch: a plain role agent is a
    generalist. A language conflict is a hint, never a mismatch (the read is partial)."""
    entry = _template_of(agent, book)
    role = str(entry.get("role_key") or "") if entry else str(agent.get("role_key") or "")
    surface = ROLE_SURFACES.get(role, "")
    surface = surface if surface in set((stack or {}).get("surfaces") or ()) else ""
    if entry is None:
        return {"mismatch": [], "hints": [], "surface": surface}
    why: list[str] = []
    hints: list[str] = []
    theirs = set(entry.get("languages") or ())
    ours = set((stack or {}).get("languages") or ())
    if theirs and ours:
        hints.append(f"names {', '.join(sorted(theirs))}; this project is "
                     f"{', '.join(sorted(ours))}")
    if domains:
        fits, best = domains["fits"], domains["best"]
        division = entry.get("division") or ""
        if division != domains.get("home") and division in fits \
                and fits[division] < max(DOMAIN_FLOOR, DOMAIN_SHARE * fits[best]):
            labels = book.get("labels") or {}
            why.append(f"a {labels.get(division, division)} specialist; this prompt is about "
                       + (labels.get(best, best) if fits[best] >= DOMAIN_FLOOR
                          else "no one domain"))
    return {"mismatch": why, "hints": hints, "surface": surface}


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


def eligible(ranked: list[dict[str, Any]], default: str = "") -> list[dict[str, Any]]:
    """The candidates that may take a step, best first: never a mismatch, and a specialist other
    than the default only on a STRONG fit."""
    return [r for r in ranked if r["fit"] == "strong"
            or (r["role_key"] == default and r["fit"] != "mismatch")]


def choose(ranked: list[dict[str, Any]], default: str = "") -> dict[str, Any]:
    """Who takes a step from `ranked` (best first): {agent, weak, suggested}. The best
    `eligible` candidate; with none, the plain role agent (`default`, or None: the step's own
    role). `weak` is True when no candidate fits strongly, and `suggested` is then the best
    candidate that is not a mismatch (the template a start card may offer), or None."""
    ok = eligible(ranked, default)
    agent = ok[0]["role_key"] if ok else (default or None)
    weak = not any(r["fit"] == "strong" for r in ranked)
    suggested = next((r["role_key"] for r in ranked if r["fit"] != "mismatch"
                      and r["role_key"] != agent), None) if weak else None
    return {"agent": agent, "weak": weak, "suggested": suggested}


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
    # A seat is for a specialist who fits the prompt, never one of another stack or domain.
    ranked = [r for r in ranked if r["brief_fit"] > 0 and r["fit"] != "mismatch"]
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
        # Nothing on this project fits the prompt strongly: the plain role agent runs the step,
        # and a start card (T5) may offer the best fitting template instead.
        out.update(weak)
    return out


def _weak(ranked: list[dict[str, Any]], agent: Optional[str]) -> Optional[dict[str, Any]]:
    """{weak, suggested, suggested_template} when no candidate fits strongly, else None."""
    picked = choose(ranked, agent or "")
    if not picked["weak"]:
        return None
    best = next((r for r in ranked if r["role_key"] == picked["suggested"]), None)
    return {"weak": True, "suggested": picked["suggested"],
            "suggested_template": (best or {}).get("template")}


def _weak_why(ranked: list[dict[str, Any]]) -> str:
    mismatched = [r for r in ranked if r["fit"] == "mismatch"]
    out = "no agent here fits this prompt's stack and domain clearly"
    if mismatched:
        out += f" ({mismatched[0]['role_key']}: {mismatched[0]['mismatch'][0]})"
    return out


def _alternatives(ranked: list[dict[str, Any]], picked: str) -> list[dict[str, Any]]:
    return [{"role_key": r["role_key"], "score": r["score"], "fit": r["fit"],
             "why": "; ".join(r["mismatch"][:1] or r["signals"][:2])}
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
        ranked = rank(brief, step, pool, experience=exp, weights=weights, settings=settings,
                      stack=stack)
        ok = eligible(ranked)
        if brief.strip() and ok and not is_close(ok):
            top = ok[0]
            return _entry(top["role_key"], "ranked", _ranked_why(top, ranked, ""),
                          alternatives=_alternatives(ranked, top["role_key"]),
                          score=top["score"]), None
        if brief.strip() and not ok:
            return _entry(None, "at_run_time", f"{_weak_why(ranked)}; one is picked when it "
                          "runs", alternatives=_alternatives(ranked, ""),
                          weak=_weak(ranked, None)), None
        return _entry(None, "at_run_time",
                      "several agents hold what this step needs and none stands out; one is "
                      "picked when it runs", alternatives=_alternatives(ranked, "")), \
            ok if brief.strip() else None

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
            if _permitted(passport(a["role_key"]), tuple(needs))
            and a["role_key"] not in exclude]
    if default in exclude:
        # The default itself is on the other side of this run (it builds and would check):
        # the best of the rest takes the step, or nobody — Auto, as resolve sends it.
        if not pool:
            return _entry(None, "default", f"{default}, this step's default, is on the other "
                          "side of this run (whoever builds never checks); it runs on Auto",
                          default=default), None
        ranked = rank(brief, step, pool, experience=exp, weights=weights, settings=settings,
                      stack=stack)
        ok = eligible(ranked)
        if not ok:
            return _entry(None, "default", f"{default}, this step's default, is on the other "
                          f"side of this run (whoever builds never checks), and "
                          f"{_weak_why(ranked)}; it runs on Auto", default=default,
                          alternatives=_alternatives(ranked, ""),
                          weak=_weak(ranked, None)), None
        top = ok[0]
        return _entry(top["role_key"], "ranked",
                      f"{default}, the default, is on the other side of this run (whoever builds "
                      f"never checks); {_ranked_why(top, ranked, '')}", default=default,
                      alternatives=_alternatives(ranked, top["role_key"]),
                      score=top["score"]), None
    if not brief.strip():
        return _entry(default, "default", "the workflow's default; the run has no prompt to "
                      "staff from", default=default), None
    if not pool or [a["role_key"] for a in pool] == [default]:
        return _entry(default, "default", "the workflow's default; no other agent on this "
                      "project does this kind of work", default=default), None
    ranked = rank(brief, step, pool, default=default, experience=exp, weights=weights,
                  settings=settings, stack=stack)
    # A mismatch never takes the step, and a specialist moves it from the default only on a
    # strong fit: with nothing fitting, the plain role agent keeps it and says `weak`.
    ok = eligible(ranked, default)
    weak = _weak(ranked, default)
    if not ok or weak:  # weak: nothing is strong, so `ok` is at most the default itself
        return _entry(default, "default", f"the workflow's default; {_weak_why(ranked)}",
                      default=default, alternatives=_alternatives(ranked, default),
                      weak=weak), None
    if not is_close(ok):
        top = ok[0]
        how = "default" if top["role_key"] == default else "ranked"
        return _entry(top["role_key"], how, _ranked_why(top, ok, default), default=default,
                      alternatives=_alternatives(ranked, top["role_key"]),
                      score=top["score"], weak=weak), None
    near = {r["role_key"] for r in ok if ok[0]["score"] - r["score"] < CLOSE_MARGIN}
    pick = default if default in near else ok[0]["role_key"]
    return _entry(pick, "default" if pick == default else "ranked",
                  "the workflow's default; the closest agents are too near to call by rule"
                  if pick == default else
                  f"the closest fit by rule, too near {', '.join(sorted(near - {pick}))} to call",
                  default=default, alternatives=_alternatives(ranked, pick)), ok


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
    if decide is not None:
        def one_call(close: list[dict[str, Any]]) -> dict[str, Any]:
            return decide(connection, settings, project_id, brief, close)

    return plan(spec, brief, _profiles(connection, settings, project_id), settings=settings,
                passport=_Passports(connection, project_id),
                stack=project_stack(connection, project_id) if brief.strip() else {},
                experience=_experience(connection, project_id) if brief.strip() else {},
                model_ready=bool(model_ready), decide=one_call)


def plan(spec: dict[str, Any], brief: str, agents: list[dict[str, Any]], *, settings: Any,
         passport: Optional[Callable[[str], Any]] = None,
         experience: Optional[dict[str, dict[str, tuple[int, int]]]] = None,
         model_ready: bool = True,
         decide: Optional[Callable[[list[dict[str, Any]]], dict[str, Any]]] = None,
         enabled_: bool = True, stack: Optional[dict[str, Any]] = None) -> dict[str, Any]:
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
            top = ranked[0]["score"]
            near = [r for r in ranked if top - r["score"] < CLOSE_MARGIN][:MODEL_CHOICES]
            close.append({"step_id": sid, "label": _label(step), "side": _side(cap_key),
                          "candidates": [
                {"role_key": r["role_key"], "name": by_key[r["role_key"]]["name"],
                 "mission": by_key[r["role_key"]]["mission"],
                 "template": (by_key[r["role_key"]].get("template") or {}).get("name") or ""}
                for r in near]})
    if close:
        _decide_close(close, out, decide, sides)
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
                  decide: Optional[Callable[[list[dict[str, Any]]], dict[str, Any]]],
                  sides: Optional[dict[str, set[str]]] = None) -> None:
    out["model"].update({"asked": decide is not None, "status": "asked",
                         "steps": [c["step_id"] for c in close]})
    if decide is None:
        # NO MODEL IS ASKED HERE (a start inside a transaction, a schedule, a child run): the
        # rule's choice stands, and says so.
        out["model"]["status"] = "not_asked"
        for item in close:
            out["steps"][item["step_id"]]["why"] += " (settled by rule; no model is asked here)"
        return
    try:
        answer = decide(close)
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
        side = item.get("side") or ""
        if side and sides and picked in sides["check" if side == "build" else "build"]:
            continue  # it is on the other side of this run: whoever builds never checks
        entry = out["steps"][sid]
        previous = entry.get("agent")
        alternatives = [a for a in entry.get("alternatives") or [] if a["role_key"] != picked]
        if previous and previous != picked:
            alternatives.insert(0, {"role_key": previous, "score": None,
                                    "why": "the rule's choice"})
        if side and sides:
            sides[side].discard(previous or "")
            sides[side].add(picked)
        entry.update({"agent": picked, "how": "model",
                      "why": str(reasons.get(sid) or "picked by the decision model for this "
                                 "prompt")[:300],
                      "alternatives": alternatives[:ALTERNATIVES]})


# ── At start ─────────────────────────────────────────────────────────────────────────────────


def staff_run(connection: Connection, settings: Any, project_id: str, spec: dict[str, Any],
              run_input: dict[str, Any], *, given: Any = None,
              version_id: Optional[str] = None) -> dict[str, Any]:
    """The run input with this run's proposal recorded under RUN_STAFFING (workflows.start_run).

    INSIDE THE START'S TRANSACTION NO MODEL IS EVER ASKED: `given` is a proposal the start door
    settled before its transaction (`settle_for_start`), used when it was made for this very
    version and prompt; otherwise the deterministic rule decides, and a close step keeps the
    rule's choice. `given=False` (a webhook, an event trigger: words from outside) records
    nothing — the run starts with the workflow's own agents.

    Off, or a run without a prompt: the input unchanged, so the run starts exactly as before.
    Never raises: staffing that fails leaves the workflow's own agents."""
    if not enabled(settings) or given is False:
        return run_input
    brief = brief_of(run_input)
    if not brief:
        return run_input
    if isinstance(given, dict) and given.get("steps") is not None \
            and given.get("workflow_version_id") == version_id \
            and given.get("brief_hash") == _brief_hash(brief):
        return {**run_input, RUN_STAFFING: given}
    try:
        with connection.begin_nested():
            proposal = propose(connection, settings, project_id, spec, brief)
    except Exception:  # noqa: BLE001 — staffing is advice; the run starts as published
        _log.warning("step staffing failed for %s; the workflow's own agents stand", project_id,
                     exc_info=True)
        return run_input
    proposal.update({"workflow_version_id": version_id, "brief_hash": _brief_hash(brief),
                     "settled": "rule"})
    return {**run_input, RUN_STAFFING: proposal}


def _brief_hash(brief: str) -> str:
    import hashlib

    return hashlib.sha256(brief.encode("utf-8")).hexdigest()[:24]


# ── At a person's start door: the one model call, OUTSIDE any transaction ────────────────────

#: A settled proposal is reused for this long: a consent or readiness 409, answered and pressed
#: again, is the same start and never pays for the model twice.
CACHE_SECONDS = 600
_CACHE: dict[tuple[str, str, str], tuple[float, dict[str, Any]]] = {}


def _cached(key: tuple[str, str, str]) -> Optional[dict[str, Any]]:
    import time

    hit = _CACHE.get(key)
    if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1]
    _CACHE.pop(key, None)
    return None


def _remember(key: tuple[str, str, str], proposal: dict[str, Any]) -> None:
    import time

    now = time.monotonic()
    for stale in [k for k, (at, _) in _CACHE.items() if now - at >= CACHE_SECONDS]:
        _CACHE.pop(stale, None)
    _CACHE[key] = (now, proposal)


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


@contextmanager
def _committing_before_model_calls(connection: Connection) -> Iterator[None]:
    """While the one decision runs, every governed model call commits this connection first
    (chat_turns.checkpoint, the hook a durable chat turn uses), so a budget reservation or a
    routing read is never held open while the model thinks."""
    from . import chat_turns

    def hook() -> None:
        if connection.in_transaction() and not connection.in_nested_transaction():
            connection.commit()

    armed = chat_turns._CHECKPOINT.set(hook)  # noqa: SLF001 — the one checkpoint seam
    try:
        yield
    finally:
        chat_turns._CHECKPOINT.reset(armed)  # noqa: SLF001


def settle_for_start(engine: Any, settings: Any, project_id: str, *, run_input: dict[str, Any],
                     workflow_key: str = "", work_class: str = "",
                     decide: Optional[Decide] = None) -> Optional[dict[str, Any]]:
    """A person's start: the proposal, with its close steps settled by the ONE batched model
    call, made BEFORE the start's transaction — never while a transaction, a row lock or the
    `workflow_reach` advisory lock is held. Passed to `start_run(staffing=...)` as a server
    argument. Cached per (project, version, prompt) for CACHE_SECONDS.

    Refuses to ask a model when the caller holds a transaction (db.open_transactions): it then
    returns the rule's proposal. None when off, with no prompt, or when the version is unknown
    (start_run decides by rule, as for every other door). Never raises."""
    from .. import db as _db

    brief = brief_of(run_input)
    if not enabled(settings) or not brief:
        return None
    try:
        with engine.connect() as connection:
            version_id = _start_version(connection, project_id, workflow_key=workflow_key,
                                        work_class=work_class)
            if not version_id:
                return None
            key = (project_id, version_id, _brief_hash(brief))
            hit = _cached(key)
            if hit is not None:
                return hit
            from . import workflows

            version = workflows._version_row(connection, project_id, version_id)  # noqa: SLF001
            spec = workflows._published_spec(  # noqa: SLF001
                version["spec"], workflows.project_roster(connection, project_id))
            free = not _db.open_transactions()

            def outside(c: Connection, s: Any, p: str, b: str,
                        close: list[dict[str, Any]]) -> dict[str, Any]:
                # Everything this proposal read is committed first: the model is asked with no
                # transaction open on this connection, and `chat_turns.checkpoint` (before every
                # governed model call) finds nothing to hold.
                if c.in_transaction():
                    c.commit()
                with _committing_before_model_calls(c):
                    return (decide or ask_model)(c, s, p, b, close)

            proposal = propose(connection, settings, project_id, spec, brief,
                               decide=outside if free else None)
            if connection.in_transaction():
                connection.commit()  # a governed call's reservation and receipt are kept
    except Exception:  # noqa: BLE001 — staffing is advice: start_run decides by rule instead
        _log.warning("step staffing could not settle the start for %s", project_id,
                     exc_info=True)
        return None
    proposal.update({"workflow_version_id": version_id, "brief_hash": _brief_hash(brief),
                     "settled": "start_door"})
    _remember(key, proposal)
    return proposal
