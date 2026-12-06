"""Every agent knows its template: links from agents to the Agency templates, and the mapper.

WHY THIS EXISTS (BOSSAPP-1564)
------------------------------
The 283 Agency templates (packages/specpack/agents/agency/<division>/*.yaml, MIT, see NOTICE.md
there) each name a `version.role_key`, but nothing recorded which template an agent relates to.
`roles` has no template column, and Studio profiles are written only when somebody installs a
template. So "which template is Strata?" had no answer, and nothing could build on one: creating
an agent from a template (T2) and staffing a step from the agents' templates (T4) both need it.

A LINK IS A RELATION, NEVER A GRANT. Writing a link changes nothing the agent may do: no skill,
no MCP server, no Studio profile, no model policy. It records what the agent is.

THE TABLE: `agent_template_links` (db/schema.sql), one row per (project, agent, template):

* `status` — `linked`, or `suggested` while nobody has decided between several candidates.
* `how` — `seed` (the template was installed onto this agent: agent_studio.seed_template),
  `auto` (this mapper) or `operator` (a person confirmed or changed it).
* `decided_by` — `rule`, `model`, `person` or `install`; `confidence` 0..1 and `why` in words.
* `receipt_id` — the `agent.template_linked` event written with the link.

The PRIMARY link (what `template` means in the API) is the first linked row by how
(operator, then seed, then auto), then confidence, then recency; else the best suggestion.

THE MAPPER (`map_agents`, `decide_suggested`)
---------------------------------------------
Pass 1 is deterministic and spends nothing. An agent's candidates are the templates written for
its role_key (else, for an agent born from a shipped role, that role's templates). They are
ranked by TF-IDF similarity between the agent's name, mission, outcomes and team and each
template's name, description, division and vibe, plus a small bonus when the template's owner is
the agent's manager. The weights come from the catalogue itself (inverse document frequency),
so no word list decides anything.

* One candidate, or one clearly ahead of the rest (nothing else within PLAUSIBLE_RATIO of it):
  linked by rule, with the reason and a confidence.
* Two or more plausible: written as `suggested` (the best by rule), for pass 2.
* An agent a person made, with no role templates at all: the closest templates across the
  catalogue are suggested, never linked by rule; a person confirms one.
* A shipped role no template was written for: nothing ("No template").

Pass 2 (`decide_suggested`) asks the decision model (AgentService.decide, the one agent
pipeline) to pick among the plausible candidates: ONE bounded decision per suggested agent,
remembered in `model_asked_at` so it is never asked again on its own. With no model connected
nothing is written and the suggestion stays; the first "no model" ends the pass.

WHEN IT RUNS: the install seed (bootstrap) and every boot (pass 1 inline, pass 2 in the
background: apps/api main), and when an agent is created (pass 1 for that agent). Idempotent:
an agent that has any link is left alone. An operator's unlink is a seed_exclusions
`template_link` row, so no later run links that agent again; choosing a template by hand lifts it.

Behind `BOSS_AGENT_TEMPLATE_LINKS` (Settings.agent_template_links_enabled, on by default).
"""
from __future__ import annotations

import logging
import math
import re
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from . import seed_exclusions
from .core import emit_event

_log = logging.getLogger(__name__)

TABLE = "agent_template_links"
STATUSES = ("linked", "suggested")
HOWS = ("seed", "auto", "operator")
#: Which link is the agent's template when it has several: a person's choice, then an install.
_HOW_RANK = {"operator": 0, "seed": 1, "auto": 2}

#: A candidate scoring at least this share of the best one is still a plausible pick.
PLAUSIBLE_RATIO = 0.8
#: The confidence of a link when only one template was written for the agent's role.
SOLE_CONFIDENCE = 0.9
#: The most candidates one decision is asked to choose between.
MODEL_CHOICES = 6
#: An agent a person made: how many templates from across the catalogue are suggested, and the
#: least similarity one needs to be suggested at all.
CROSS_ROLE_SUGGESTIONS = 5
SUGGEST_FLOOR = 0.12
#: The small weight of "the template's owner is this agent's manager".
OWNER_BONUS = 0.05


class TemplateLinkError(ValueError):
    """A request about a link that cannot be honoured; `status` is the HTTP answer."""

    def __init__(self, message: str, *, status: int = 422):
        super().__init__(message)
        self.status = status


def enabled(settings: Any) -> bool:
    return bool(getattr(settings, "agent_template_links_enabled", True))


def _table_ready(connection: Connection) -> bool:
    try:
        return connection.execute(text("SELECT to_regclass(:t)"), {"t": TABLE}).scalar() is not None
    except Exception:  # noqa: BLE001 — a non-Postgres test double
        return False


# ── The catalogue ────────────────────────────────────────────────────────────────────────────

@lru_cache(maxsize=4)
def _catalogue(root: str) -> tuple[dict[str, Any], ...]:
    import yaml

    base = Path(root) / "agents" / "agency"
    if not base.is_dir():
        return ()
    out: list[dict[str, Any]] = []
    for path in sorted(base.rglob("*.yaml")):
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except Exception:  # noqa: BLE001 — one unreadable file never hides the rest
            _log.warning("agent template %s unreadable", path, exc_info=True)
            continue
        version = doc.get("version") if isinstance(doc.get("version"), dict) else {}
        meta = doc.get("template") if isinstance(doc.get("template"), dict) else {}
        template_id = str(doc.get("id") or "").strip()
        role_key = str(version.get("role_key") or "").strip().lower()
        if not template_id or not role_key:
            continue
        out.append({
            "id": template_id,
            "name": str(doc.get("name") or template_id),
            "description": str(doc.get("description") or ""),
            "role_key": role_key,
            "division": str(meta.get("division") or path.parent.name),
            "division_label": str(meta.get("division_label")
                                  or path.parent.name.replace("-", " ").title()),
            "owner": str(doc.get("owner") or ""),
            "vibe": str(meta.get("vibe") or ""),
            "emoji": str(meta.get("emoji") or ""),
            "color": str(meta.get("color") or ""),
            "playbook_skill": str(meta.get("playbook_skill") or ""),
            "license": str(meta.get("license") or "MIT"),
            "source": "agency-agents",
        })
    return tuple(out)


def _root(settings: Any) -> str:
    return str(Path(settings.specpack_root).resolve())


def catalogue(settings: Any) -> list[dict[str, Any]]:
    """Every Agency template, as the mapper and the API describe it."""
    return [dict(t) for t in _catalogue(_root(settings))]


def get_template(settings: Any, template_id: str) -> Optional[dict[str, Any]]:
    wanted = str(template_id or "").strip()
    return next((dict(t) for t in _catalogue(_root(settings)) if t["id"] == wanted), None)


def for_role(settings: Any, role_key: str) -> list[dict[str, Any]]:
    """The templates written for one role_key."""
    key = str(role_key or "").strip().lower()
    return [dict(t) for t in _catalogue(_root(settings)) if t["role_key"] == key]


# ── Similarity (deterministic; the catalogue sets the weights) ───────────────────────────────

_WORD = re.compile(r"[a-z][a-z0-9]+")


def _words(*parts: Any) -> list[str]:
    joined = " ".join(str(p or "") for p in parts).lower().replace("_", " ").replace("-", " ")
    return [w for w in _WORD.findall(joined) if len(w) > 2]


def _template_words(t: dict[str, Any]) -> list[str]:
    # The name counts twice: it is what the template IS; the description is how it works.
    return _words(t["name"], t["name"], t["description"], t["division_label"], t["vibe"])


@lru_cache(maxsize=4)
def _index(root: str) -> tuple[dict[str, float], float, dict[str, dict[str, float]]]:
    """(idf by word, idf of an unseen word, each template's unit TF-IDF vector)."""
    templates = _catalogue(root)
    bags = {t["id"]: Counter(_template_words(t)) for t in templates}
    df: Counter = Counter()
    for bag in bags.values():
        df.update(bag.keys())
    n = max(len(bags), 1)
    idf = {w: math.log((1 + n) / (1 + c)) + 1.0 for w, c in df.items()}
    unseen = math.log(1 + n) + 1.0
    return idf, unseen, {tid: _unit(bag, idf, unseen) for tid, bag in bags.items()}


def _unit(bag: Counter, idf: dict[str, float], unseen: float) -> dict[str, float]:
    vec = {w: (1.0 + math.log(c)) * idf.get(w, unseen) for w, c in bag.items()}
    norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
    return {w: v / norm for w, v in vec.items()}


def _role_words(role: dict[str, Any]) -> list[str]:
    spec = role.get("spec") if isinstance(role.get("spec"), dict) else {}
    outcomes = spec.get("primary_outcomes") if isinstance(spec.get("primary_outcomes"), list) else []
    return _words(role.get("display_name"), role.get("display_name"), spec.get("mission"),
                  " ".join(str(o) for o in outcomes), spec.get("team"), role.get("role_key"))


def rank(settings: Any, role: dict[str, Any], pool: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """`pool` ordered best first: [{template, score, signals}]. Ties keep catalogue order."""
    idf, unseen, vectors = _index(_root(settings))
    mine = _unit(Counter(_role_words(role)), idf, unseen)
    manager = str(role.get("reports_to") or "").strip().lower()
    out = []
    for t in pool:
        vec = vectors.get(t["id"]) or {}
        sim = sum(v * vec.get(w, 0.0) for w, v in mine.items())
        signals = [f"name and mission similarity {sim:.2f}"]
        score = sim
        if manager and t.get("owner") and t["owner"].lower() == manager:
            score += OWNER_BONUS
            signals.append(f"owned by its manager ({manager})")
        out.append({"template": t, "score": round(score, 4), "signals": signals})
    out.sort(key=lambda c: -c["score"])
    return out


def _role_name(role: dict[str, Any]) -> str:
    return str(role.get("display_name") or role["role_key"].replace("_", " ").title())


def _born_from_role(role: dict[str, Any]) -> str:
    born = role.get("born_from") if isinstance(role.get("born_from"), dict) else {}
    if str(born.get("kind") or "") in ("template", "archetype", "shipped"):
        return str(born.get("template_key") or born.get("archetype") or born.get("key")
                   or "").strip().lower()
    return ""


def _operator_made(role: dict[str, Any]) -> bool:
    spec = role.get("spec") if isinstance(role.get("spec"), dict) else {}
    return str(spec.get("source") or "") == "operator"


def plan_role(settings: Any, role: dict[str, Any]) -> dict[str, Any]:
    """What pass 1 would write for one agent, and the candidates a decision would get.

    {status: linked|suggested|none, template_id, confidence, why, scope: role|born_from|similar,
     candidates: [{template, score, signals}] (the plausible ones, best first)}.
    """
    name = _role_name(role)
    scope = "role"
    pool = for_role(settings, role["role_key"])
    if not pool and _born_from_role(role):
        scope, pool = "born_from", for_role(settings, _born_from_role(role))
    if not pool:
        if not _operator_made(role):
            return {"status": "none", "scope": "role", "candidates": [],
                    "why": f"No Agency template was written for the {name} role."}
        near = [c for c in rank(settings, role, catalogue(settings)) if c["score"] >= SUGGEST_FLOOR]
        near = near[:CROSS_ROLE_SUGGESTIONS]
        if not near:
            return {"status": "none", "scope": "similar", "candidates": [],
                    "why": f"No Agency template is close to what {name} is for."}
        best = near[0]
        return {"status": "suggested", "scope": "similar", "candidates": near,
                "template_id": best["template"]["id"],
                "confidence": round(min(best["score"], 0.6), 3),
                "why": (f"{name} was made by a person, so no template was written for it. "
                        f"{best['template']['name']} is the closest by name and mission "
                        f"({best['score']:.2f}); confirm it or pick another.")}

    ranked = rank(settings, role, pool)
    whose = (f"the {name} role" if scope == "role"
             else f"the {_born_from_role(role).replace('_', ' ')} role {name} was born from")
    best = ranked[0]
    if len(ranked) == 1:
        return {"status": "linked", "scope": scope, "candidates": ranked,
                "template_id": best["template"]["id"], "confidence": SOLE_CONFIDENCE,
                "why": f"{best['template']['name']} is the only Agency template written for {whose}."}
    top = best["score"]
    plausible = ([c for c in ranked if c["score"] >= top * PLAUSIBLE_RATIO] if top > 0
                 else list(ranked))
    if len(plausible) == 1:
        second = ranked[1]["score"]
        confidence = round(min(0.85, 0.5 + 0.35 * (1 - (second / top if top else 1))), 3)
        return {"status": "linked", "scope": scope, "candidates": plausible,
                "template_id": best["template"]["id"], "confidence": confidence,
                "why": (f"{best['template']['name']} is the closest of {len(ranked)} templates for "
                        f"{whose} by name and mission ({top:.2f}; next "
                        f"{ranked[1]['template']['name']}, {second:.2f}).")}
    shown = plausible[:MODEL_CHOICES]
    total = sum(c["score"] for c in shown) or float(len(shown))
    names = ", ".join(c["template"]["name"] for c in shown[:3])
    return {"status": "suggested", "scope": scope, "candidates": shown,
            "template_id": best["template"]["id"],
            "confidence": round((top / total) if top else 1.0 / len(shown), 3),
            "why": (f"{len(plausible)} templates fit {whose} about equally ({names}"
                    f"{', …' if len(plausible) > 3 else ''}); {best['template']['name']} is the "
                    "closest by name and mission. The decision model or you can settle it.")}


# ── Rows ─────────────────────────────────────────────────────────────────────────────────────

_COLUMNS = ("role_key, template_id, status, how, confidence, why, decided_by, receipt_id, "
            "model_asked_at, created_by, created_at, updated_at")


def _roles(connection: Connection, project_id: str,
           role_keys: Optional[Iterable[str]] = None) -> list[dict[str, Any]]:
    rows = connection.execute(
        text("SELECT role_key, display_name, spec, reports_to, born_from FROM roles "
             "WHERE project_id = :p ORDER BY role_key"), {"p": project_id}).mappings().all()
    wanted = {str(k) for k in role_keys} if role_keys is not None else None
    return [dict(r) for r in rows if wanted is None or r["role_key"] in wanted]


def _role(connection: Connection, project_id: str, role_key: str) -> dict[str, Any]:
    found = _roles(connection, project_id, [role_key])
    if not found:
        raise TemplateLinkError(f"no agent {role_key!r} on this project.", status=404)
    return found[0]


def _rows(connection: Connection, project_id: str,
          role_key: Optional[str] = None) -> list[dict[str, Any]]:
    sql = f"SELECT {_COLUMNS} FROM {TABLE} WHERE project_id = :p"
    params: dict[str, Any] = {"p": project_id}
    if role_key is not None:
        sql += " AND role_key = :k"
        params["k"] = role_key
    return [dict(r) for r in connection.execute(text(sql + " ORDER BY role_key, template_id"),
                                                params).mappings().all()]


def _write_link(connection: Connection, project_id: str, role_key: str, template_id: str, *,
                status: str, how: str, confidence: float, why: str, decided_by: str,
                actor: str, model_asked: bool = False) -> str:
    """The one INSERT into agent_template_links, receipted by an `agent.template_linked` event.
    Callers are reviewed in tests/test_the_seed_never_undoes_an_operator.py."""
    if status not in STATUSES or how not in HOWS:
        raise ValueError(f"bad link status/how: {status}/{how}")
    confidence = max(0.0, min(1.0, float(confidence or 0.0)))
    receipt = emit_event(connection, project_id, "agent.template_linked", actor, "role", role_key,
                         {"template_id": template_id, "status": status, "how": how,
                          "confidence": round(confidence, 3), "decided_by": decided_by,
                          "why": str(why or "")[:600]})
    connection.execute(
        text(f"INSERT INTO {TABLE} (project_id, role_key, template_id, status, how, confidence, "
             "why, decided_by, receipt_id, model_asked_at, created_by) "
             "VALUES (:p, :k, :t, :s, :h, :c, :why, :by, :r, "
             "CASE WHEN :asked THEN now() ELSE NULL END, :actor) "
             "ON CONFLICT (project_id, role_key, template_id) DO UPDATE SET "
             "status = EXCLUDED.status, how = EXCLUDED.how, confidence = EXCLUDED.confidence, "
             "why = EXCLUDED.why, decided_by = EXCLUDED.decided_by, "
             "receipt_id = EXCLUDED.receipt_id, "
             f"model_asked_at = COALESCE(EXCLUDED.model_asked_at, {TABLE}.model_asked_at), "
             "created_by = EXCLUDED.created_by, updated_at = now()"),
        {"p": project_id, "k": role_key, "t": template_id, "s": status, "h": how,
         "c": confidence, "why": str(why or "")[:1000], "by": decided_by, "r": receipt,
         "asked": bool(model_asked), "actor": str(actor or "system")})
    return str(receipt or "")


def _drop(connection: Connection, project_id: str, role_key: str, *,
          hows: Optional[tuple[str, ...]] = None, template_id: Optional[str] = None) -> int:
    sql = f"DELETE FROM {TABLE} WHERE project_id = :p AND role_key = :k"
    params: dict[str, Any] = {"p": project_id, "k": role_key}
    if hows:
        sql += " AND how = ANY(:hows)"
        params["hows"] = list(hows)
    if template_id:
        sql += " AND template_id = :t"
        params["t"] = template_id
    return int(connection.execute(text(sql), params).rowcount or 0)


# ── Pass 1: the rule ─────────────────────────────────────────────────────────────────────────

def map_agents(connection: Connection, settings: Any, project_id: str, *, actor: str = "boss",
               role_keys: Optional[Iterable[str]] = None) -> dict[str, Any]:
    """Link every agent that has no link yet to its best Agency template. No spend.

    Returns {enabled, linked, suggested, none, kept, unlinked} (role_keys). Idempotent: an agent
    with any link is kept as it is, and one an operator unlinked (seed_exclusions
    'template_link') is never linked again. A link the mapper wrote to a template that has left
    the catalogue is dropped and the agent mapped again."""
    summary: dict[str, Any] = {"enabled": enabled(settings), "linked": [], "suggested": [],
                               "none": [], "kept": [], "unlinked": []}
    if not summary["enabled"] or not _table_ready(connection):
        summary["enabled"] = False
        return summary
    known = {t["id"] for t in _catalogue(_root(settings))}
    excluded = seed_exclusions.excluded(connection, project_id, "template_link")
    existing: dict[str, list[dict[str, Any]]] = {}
    for row in _rows(connection, project_id):
        existing.setdefault(row["role_key"], []).append(row)
    for role in _roles(connection, project_id, role_keys):
        key = role["role_key"]
        if key in excluded:
            summary["unlinked"].append(key)
            continue
        rows = existing.get(key, [])
        for gone in [r for r in rows if r["how"] == "auto" and r["template_id"] not in known]:
            _drop(connection, project_id, key, template_id=gone["template_id"])
            rows = [r for r in rows if r is not gone]
        if rows:
            summary["kept"].append(key)
            continue
        plan = plan_role(settings, role)
        if plan["status"] == "none":
            summary["none"].append(key)
            continue
        _write_link(connection, project_id, key, plan["template_id"], status=plan["status"],
                    how="auto", confidence=plan["confidence"], why=plan["why"],
                    decided_by="rule", actor=actor)
        summary[plan["status"]].append(key)
    return summary


# ── Pass 2: one bounded decision per suggested agent ─────────────────────────────────────────

#: decide(connection, settings, project_id, role, candidates) -> {status: decided|no_model|
#: undecided, template_id?, confidence?, reason?}. The default asks the one agent pipeline.
Decider = Callable[[Connection, Any, str, dict[str, Any], list[dict[str, Any]]], dict[str, Any]]


def ask_model(connection: Connection, settings: Any, project_id: str, role: dict[str, Any],
              candidates: list[dict[str, Any]]) -> dict[str, Any]:
    """ONE decision through AgentService.decide: which of these templates is this agent."""
    from .agent_service import NO_MODEL, AgentService, Choice

    spec = role.get("spec") if isinstance(role.get("spec"), dict) else {}
    choices = [Choice(c["template"]["id"],
                      f"{c['template']['name']} ({c['template']['division_label']}): "
                      f"{c['template']['description'][:400]}",
                      label=c["template"]["name"])
               for c in candidates]
    decision = AgentService(settings).decide(
        connection, project_id=project_id, actor="boss",
        external_ref=f"agent_template:{role['role_key']}", ref=f"agent_template:{project_id}",
        agent="BOSS's template mapper",
        situation=("An agent in this project relates to one of several Agency templates (MIT "
                   "agent definitions). Pick the ONE template that best describes what this "
                   "agent is for. Linking grants nothing: it records what the agent is."),
        message=(f"Agent: {_role_name(role)} ({role['role_key']}). "
                 f"Mission: {spec.get('mission') or 'not stated'}."),
        choices=choices, min_confidence=0.0)
    if decision.decided:
        return {"status": "decided", "template_id": str(decision.action),
                "confidence": float(decision.confidence or 0.0),
                "reason": decision.reason or "picked by the decision model"}
    if decision.status == NO_MODEL:
        return {"status": "no_model", "reason": decision.error or "no model answered"}
    return {"status": "undecided", "reason": decision.reason or decision.question or ""}


def suggested_roles(connection: Connection, project_id: str, *, retry: bool = False) -> list[str]:
    """The agents whose suggestion the decision model has not been asked about (or all, retry)."""
    if not _table_ready(connection):
        return []
    return [str(k) for k in connection.execute(
        text(f"SELECT DISTINCT role_key FROM {TABLE} WHERE project_id = :p AND how = 'auto' "
             "AND status = 'suggested' AND (model_asked_at IS NULL OR :retry) ORDER BY role_key"),
        {"p": project_id, "retry": bool(retry)}).scalars()]


def decide_suggested(connection: Connection, settings: Any, project_id: str, *,
                     actor: str = "boss", role_keys: Optional[Iterable[str]] = None,
                     retry: bool = False, decide: Optional[Decider] = None) -> dict[str, Any]:
    """Settle `suggested` links with one decision each. Returns {decided, undecided, no_model}.

    A role whose suggestion was already put to the model is skipped unless `retry` (a person
    pressed Match again). No model: nothing is written and the pass stops at once."""
    out: dict[str, Any] = {"decided": [], "undecided": [], "no_model": False}
    if not enabled(settings) or not _table_ready(connection):
        return out
    decide = decide or ask_model
    wanted = list(role_keys) if role_keys is not None else suggested_roles(
        connection, project_id, retry=retry)
    excluded = seed_exclusions.excluded(connection, project_id, "template_link")
    for key in wanted:
        if key in excluded:
            continue
        # One decision per agent, even with two replicas booting: the row is held while asked.
        held = connection.execute(
            text(f"SELECT template_id FROM {TABLE} WHERE project_id = :p AND role_key = :k "
                 "AND how = 'auto' AND status = 'suggested' "
                 "AND (model_asked_at IS NULL OR :retry) FOR UPDATE SKIP LOCKED"),
            {"p": project_id, "k": key, "retry": bool(retry)}).scalars().all()
        if not held:
            continue
        try:
            role = _role(connection, project_id, key)
        except TemplateLinkError:
            continue
        plan = plan_role(settings, role)
        candidates = plan.get("candidates") or []
        if len(candidates) < 2:
            continue
        got = decide(connection, settings, project_id, role, candidates)
        if got.get("status") == "no_model":
            out["no_model"] = True
            break
        ids = {c["template"]["id"] for c in candidates}
        picked = str(got.get("template_id") or "")
        if got.get("status") == "decided" and picked in ids:
            _drop(connection, project_id, key, hows=("auto",))
            # Across roles (a person's own agent) the model only improves the suggestion.
            status = "suggested" if plan["scope"] == "similar" else "linked"
            _write_link(connection, project_id, key, picked, status=status, how="auto",
                        confidence=float(got.get("confidence") or 0.0),
                        why=str(got.get("reason") or "picked by the decision model"),
                        decided_by="model", actor=actor, model_asked=True)
            out["decided"].append(key)
        else:
            connection.execute(
                text(f"UPDATE {TABLE} SET model_asked_at = now(), updated_at = now() "
                     "WHERE project_id = :p AND role_key = :k AND how = 'auto'"),
                {"p": project_id, "k": key})
            out["undecided"].append(key)
    return out


# ── The whole install ────────────────────────────────────────────────────────────────────────

def _project_ids(engine: Engine) -> list[str]:
    with engine.connect() as connection:
        return [str(p) for p in connection.execute(text("SELECT id FROM projects ORDER BY id"))
                .scalars()]


def map_all(engine: Engine, settings: Any, *, actor: str = "boss") -> dict[str, Any]:
    """Pass 1 for every project, one transaction each; one bad project never stops the rest."""
    results: dict[str, Any] = {}
    if not enabled(settings):
        return results
    for project_id in _project_ids(engine):
        try:
            with engine.begin() as connection:
                if not connection.execute(text("SELECT pg_try_advisory_xact_lock(hashtext(:k))"),
                                          {"k": f"boss.agent_templates:{project_id}"}).scalar():
                    continue
                results[project_id] = map_agents(connection, settings, project_id, actor=actor)
        except Exception:  # noqa: BLE001
            _log.warning("agent template mapping failed for %s", project_id, exc_info=True)
    return results


def decide_all(engine: Engine, settings: Any, *, actor: str = "boss") -> dict[str, Any]:
    """Pass 2 for every project, one transaction per agent (a model call never holds a
    project's other links). Run in the background at boot."""
    results: dict[str, Any] = {}
    if not enabled(settings):
        return results
    for project_id in _project_ids(engine):
        done: dict[str, Any] = {"decided": [], "undecided": [], "no_model": False}
        try:
            with engine.connect() as connection:
                keys = suggested_roles(connection, project_id)
            for key in keys:
                with engine.begin() as connection:
                    got = decide_suggested(connection, settings, project_id, actor=actor,
                                           role_keys=[key])
                done["decided"] += got["decided"]
                done["undecided"] += got["undecided"]
                if got["no_model"]:
                    done["no_model"] = True
                    break
        except Exception:  # noqa: BLE001
            _log.warning("agent template decisions failed for %s", project_id, exc_info=True)
        results[project_id] = done
    return results


# ── What a person does, and what the API says ───────────────────────────────────────────────

def _card(settings: Any, row: dict[str, Any]) -> dict[str, Any]:
    t = get_template(settings, row["template_id"]) or {}
    when = row.get("updated_at")
    return {
        "template_id": row["template_id"],
        "name": t.get("name") or row["template_id"],
        "description": t.get("description") or "",
        "division": t.get("division") or "",
        "division_label": t.get("division_label") or "",
        "emoji": t.get("emoji") or "",
        "color": t.get("color") or "",
        "template_role_key": t.get("role_key") or "",
        "license": t.get("license") or "",
        "in_catalogue": bool(t),
        "status": row["status"],
        "how": row["how"],
        "confidence": round(float(row.get("confidence") or 0.0), 3),
        "why": row.get("why") or "",
        "decided_by": row.get("decided_by") or "",
        "receipt_id": row.get("receipt_id"),
        "created_by": row.get("created_by") or "",
        "updated_at": when.isoformat() if hasattr(when, "isoformat") else when,
    }


def _primary(rows: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    if not rows:
        return None

    def order(r: dict[str, Any]) -> tuple:
        when = r.get("updated_at")
        stamp = when.timestamp() if hasattr(when, "timestamp") else 0.0
        return (0 if r["status"] == "linked" else 1, _HOW_RANK.get(r["how"], 9),
                -float(r.get("confidence") or 0.0), -stamp)

    return sorted(rows, key=order)[0]


def _view(connection: Connection, settings: Any, project_id: str, role: dict[str, Any],
          rows: list[dict[str, Any]], unlinked: Optional[dict[str, Any]]) -> dict[str, Any]:
    primary = _primary(rows)
    state = ("unlinked" if unlinked and not rows
             else primary["status"] if primary else "none")
    plan = plan_role(settings, role)
    return {
        "project_id": project_id,
        "role_key": role["role_key"],
        "enabled": enabled(settings),
        "state": state,
        "template": _card(settings, primary) if primary else None,
        "links": [_card(settings, r) for r in rows],
        "candidates": [{"template_id": c["template"]["id"], "name": c["template"]["name"],
                        "division_label": c["template"]["division_label"],
                        "score": c["score"]} for c in plan.get("candidates") or []],
        "unlinked": ({"by": unlinked.get("excluded_by"), "reason": unlinked.get("reason"),
                      "at": (unlinked["created_at"].isoformat()
                             if hasattr(unlinked.get("created_at"), "isoformat") else None)}
                     if unlinked else None),
        "none_reason": plan["why"] if state == "none" else None,
    }


def get_links(connection: Connection, settings: Any, project_id: str,
              role_key: str) -> dict[str, Any]:
    """GET /v1/agents/{role_key}/template: the agent's template, its links and its candidates."""
    role = _role(connection, project_id, role_key)
    if not _table_ready(connection):
        return _view(connection, settings, project_id, role, [], None)
    unlinked = seed_exclusions.reason_for(connection, project_id, "template_link", role_key)
    return _view(connection, settings, project_id, role, _rows(connection, project_id, role_key),
                 unlinked)


def list_links(connection: Connection, settings: Any, project_id: str) -> list[dict[str, Any]]:
    """Every agent's primary template, for the roster and for step staffing (T4)."""
    rows: dict[str, list[dict[str, Any]]] = {}
    if _table_ready(connection):
        for row in _rows(connection, project_id):
            rows.setdefault(row["role_key"], []).append(row)
    off = (seed_exclusions.excluded(connection, project_id, "template_link")
           if _table_ready(connection) else set())
    out = []
    for role in _roles(connection, project_id):
        mine = rows.get(role["role_key"], [])
        primary = _primary(mine)
        out.append({"role_key": role["role_key"],
                    "state": ("unlinked" if role["role_key"] in off and not mine
                              else primary["status"] if primary else "none"),
                    "template": _card(settings, primary) if primary else None})
    return out


def set_link(connection: Connection, settings: Any, project_id: str, role_key: str,
             template_id: str, *, actor: str) -> dict[str, Any]:
    """A person confirms a suggestion or picks a template (PUT). Their choice replaces the
    mapper's rows, lifts an earlier unlink, and is never changed by a later run."""
    if not _table_ready(connection):
        raise TemplateLinkError("agent template links are not applied on this database.",
                                status=409)
    _role(connection, project_id, role_key)
    template = get_template(settings, template_id)
    if template is None:
        raise TemplateLinkError(f"no Agency template {template_id!r}.", status=404)
    _drop(connection, project_id, role_key, hows=("auto", "operator"))
    seed_exclusions.lift(connection, project_id, "template_link", role_key)
    _write_link(connection, project_id, role_key, template["id"], status="linked", how="operator",
                confidence=1.0, why=f"Chosen by {actor}.", decided_by="person", actor=actor)
    return get_links(connection, settings, project_id, role_key)


def unlink(connection: Connection, settings: Any, project_id: str, role_key: str, *,
           actor: str, template_id: Optional[str] = None) -> dict[str, Any]:
    """A person removes the agent's template (DELETE), or one link of several. Once none is
    left the removal is remembered (seed_exclusions 'template_link'): no mapper run, boot or
    upgrade links this agent again until a person picks a template."""
    if not _table_ready(connection):
        raise TemplateLinkError("agent template links are not applied on this database.",
                                status=409)
    _role(connection, project_id, role_key)
    removed = _drop(connection, project_id, role_key, template_id=template_id or None)
    if template_id and not removed:
        raise TemplateLinkError(f"{role_key} is not linked to {template_id!r}.", status=404)
    if not _rows(connection, project_id, role_key):
        seed_exclusions.exclude(connection, project_id, "template_link", role_key, actor=actor,
                                reason="unlinked in the console")
    emit_event(connection, project_id, "agent.template_unlinked", actor, "role", role_key,
               {"template_id": template_id, "removed": removed})
    return get_links(connection, settings, project_id, role_key)


def record_install(connection: Connection, settings: Any, project_id: str, role_key: str,
                   template_id: str, *, actor: str) -> Optional[str]:
    """A template was installed onto this agent (agent_studio.seed_template): that is a link,
    `how = seed`. A person's act, so it lifts an earlier unlink and replaces the mapper's guess.
    Not an Agency template (a core BOSS one), or the feature off: nothing."""
    if not enabled(settings) or not _table_ready(connection):
        return None
    template = get_template(settings, template_id)
    if template is None:
        return None
    _drop(connection, project_id, role_key, hows=("auto",))
    seed_exclusions.lift(connection, project_id, "template_link", role_key)
    return _write_link(connection, project_id, role_key, template["id"], status="linked",
                       how="seed", confidence=1.0,
                       why=f"{template['name']} was installed onto this agent.",
                       decided_by="install", actor=actor)


def forget_role(connection: Connection, project_id: str, role_key: str) -> None:
    """The agent was deleted: its links go, and a new agent under the key starts fresh."""
    if not _table_ready(connection):
        return
    _drop(connection, project_id, role_key)
    seed_exclusions.lift(connection, project_id, "template_link", role_key)


def map_new_agent(connection: Connection, project_id: str, role_key: str, *,
                  actor: str) -> None:
    """Pass 1 for one agent just created. Never blocks the create."""
    try:
        from ..config import get_settings

        with connection.begin_nested():
            map_agents(connection, get_settings(), project_id, actor=actor, role_keys=[role_key])
    except Exception:  # noqa: BLE001 — a link is a nicety; the agent exists either way
        _log.warning("template link for new agent %s not written", role_key, exc_info=True)


__all__ = ["TemplateLinkError", "catalogue", "decide_all", "decide_suggested", "enabled",
           "for_role", "forget_role", "get_links", "get_template", "list_links", "map_agents",
           "map_all", "map_new_agent", "plan_role", "rank", "record_install", "set_link",
           "suggested_roles", "unlink"]
