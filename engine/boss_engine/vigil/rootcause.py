"""Root cause for validated problems (DESIGN §7 step 11, BUILD decisions 7 and 8).

WHICH PROBLEMS. In a run: validated problems (confirmed or inconclusive) at or above
``root_cause.auto_severity``, most severe first, at most ``root_cause.max_per_run``, while the
spend stays within ``root_cause.budget_usd``. Every other problem can be investigated on demand
(``POST /v1/vigil/runs/{run_id}/problems/{problem_id}/investigate``), one at a time.

ON WHICH ENGINE. The root-cause engine and model from Vigil settings (``root_cause.engine``,
``root_cause.model``), separately from the validator and from BOSS's routing: an org that runs
Codex sets ``{engine: codex, model: <a model Codex lists>}``. The agent runs through BOSS's agent
step (``vigil.agents``), so the engine contract, budget, ledger and audit apply.

WHAT IT IS GIVEN (facts, never raw dumps):
- the problem: its regions, services, signals and window, and its member findings;
- its logs: templates and at most 20 redacted samples from the health skill's log sources
  (``vigil.logs``, through ``telemetry_mining``);
- the deploys, releases and merged PRs around the window (``vigil.changes``);
- BOSS's statistical hypotheses (``services.investigation.InvestigationEngine``: prior confirmed
  causes from the knowledge graph, the change feed, the service's subgraph) — the agent also
  holds the knowledge-graph tools (``kg_blast_radius``, ``kg_callers``, ``kg_precedent``);
- the health skill's investigation context: repositories and paths, runbooks, owners, and hosts
  BY REFERENCE ONLY (an MCP server name or a host-registry id; a credential never appears);
- the customer tickets matched to the problem (keys and titles).

WHAT IT WRITES. ``rca/<problem>.json``, the root-cause card:
``cause -> first failure -> impact``, evidence links, a confidence and a suggested fix, plus the
engine, model, tokens and cost of the run. The report is then re-rendered as the period's next
report version (v2 after v1) carrying the root-cause section. A card is a PROPOSAL until a person
confirms it (feedback), and only a confirmed cause is written to the knowledge graph.

REUSE, NOT A SECOND ENGINE. The hypotheses come from BOSS's investigation engine and knowledge
graph; the agent is BOSS's agent step on the chosen engine. "Create fix" opens an ordinary BOSS
code task on the owning repository with the card as its brief.
"""
from __future__ import annotations

from . import runlog

import time
from typing import Any, Mapping, Optional, Sequence

SCHEMA = "vigil_root_cause.v1"


def kg_scope_of(scope: Mapping[str, Any]) -> list[str]:
    from .agents import kg_scope_of as _of

    return _of(scope)
#: What a card says when the task has no change feed (no deploys, releases, PRs or maintenance
#: to read): the cause it names can only explain the symptom.
NO_FEED_CAVEAT = ("No change feed is configured for this task, so this cause is a symptom-level "
                  "explanation: the deploy or change behind it could not be checked.")
#: A change this long before a problem starts is offered as context.
CHANGE_LEAD_S = 24 * 3600
#: What one investigation is assumed to cost before it runs (for the budget check) when the
#: engine reports no cost of its own; refined by what earlier cards in the run really cost.
ESTIMATE_USD = 0.5
FIELDS = ("cause", "first_failure", "impact", "evidence", "confidence", "suggested_fix")
#: Tool calls a root-cause agent gets (then a final-answer turn, vigil.jobs).
MAX_STEPS = 12


class RootCauseError(ValueError):
    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


# ── selecting ─────────────────────────────────────────────────────────────────────────────────

def cards_of(doc: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [c for k in ("new", "ongoing", "recurring")
            for c in (doc.get("problems") or {}).get(k) or []]


def _threshold_backed(card: Mapping[str, Any]) -> bool:
    """A problem a Sev line backs: one of its findings is a threshold breach (or carries a Sev)."""
    return any(f.get("kind") == "threshold" or f.get("sev") for f in card.get("findings") or []
               if isinstance(f, Mapping))


def _candidates(doc: Mapping[str, Any], settings: Any) -> list[dict[str, Any]]:
    """The problems eligible for an automatic root cause, BEST FIRST: threshold-backed before
    the rest, then the most severe; then DISTINCT ones first — a problem on the same signals in
    the same regions as one already picked goes after every problem that is not (so the cap is
    not spent three times on one incident's echoes)."""
    def marker(c: Mapping[str, Any]) -> bool:
        rc = c.get("root_cause")
        return isinstance(rc, Mapping) and rc.get("status") == NOT_INVESTIGATED

    cards = [c for c in cards_of(doc) if c.get("verdict") in ("confirmed", "inconclusive")
             and (not c.get("root_cause") or marker(c))
             and c["severity"] >= settings.root_cause.auto_severity]
    cards.sort(key=lambda c: (0 if _threshold_backed(c) else 1, -int(c["severity"]),
                              c.get("region_tier", 3), c["id"]))
    seen: list[tuple[frozenset, frozenset]] = []
    first, echoes = [], []
    for c in cards:
        sig = (frozenset(c.get("signals") or ()), frozenset(c.get("regions") or ()))
        echo = any(sig[0] and sig[0] <= s and sig[1] & r for s, r in seen)
        (echoes if echo else first).append(c)
        seen.append(sig)
    return first + echoes


def select(doc: Mapping[str, Any], settings: Any) -> list[str]:
    """The problems a run investigates automatically (``_candidates``), at most
    ``root_cause.max_per_run``."""
    return [c["id"] for c in _candidates(doc, settings)][:int(settings.root_cause.max_per_run)]


def left_out(doc: Mapping[str, Any], settings: Any) -> list[str]:
    """The eligible problems the cap leaves out (listed as "not investigated (cap N)")."""
    return [c["id"] for c in _candidates(doc, settings)][int(settings.root_cause.max_per_run):]


#: A problem eligible for an automatic root cause that the run did not investigate (the cap, or
#: the budget): its card says so, and Investigate runs it on demand.
NOT_INVESTIGATED = "not_investigated"


def mark_not_investigated(folder: Any, pid: str, why: str) -> bool:
    """Write the "not investigated" card for ``pid`` unless it has a card already. True when
    written (the report is rendered again so it shows)."""
    from . import pipeline as pl

    path = f"rca/{pl.fs_name(pid)}.json"
    if isinstance(pl.read_json(folder, path), dict):
        return False
    folder.put(path, pl.dumps({"schema": SCHEMA, "problem_id": pid, "status": NOT_INVESTIGATED,
                               "summary": f"Not investigated ({why}).", "agent_reason": why,
                               "cause": "", "first_failure": "", "impact": "", "evidence": [],
                               "confidence": None, "suggested_fix": "", "cost": None,
                               "generated_at": int(time.time())}))
    return True


# ── context ───────────────────────────────────────────────────────────────────────────────────

def _skill_context(skills: Sequence[Mapping[str, Any]], services: Sequence[str]
                   ) -> dict[str, Any]:
    """The health skills' investigation context for these services: repos, logs, hosts (by
    reference), runbooks and owners. Never a credential (the skill refuses one)."""
    out: dict[str, Any] = {"repos": [], "hosts": [], "runbooks": [], "owners": [],
                           "skills": []}
    for sk in skills or ():
        inv = sk.get("investigate") or {}
        named = sk.get("services") or "*"
        if named != "*" and not set(named) & set(services):
            continue
        out["skills"].append({"name": sk.get("name"), "version": sk.get("version"),
                              "skill_key": sk.get("skill_key")})

        def mine(entry: Any) -> bool:
            svc = entry.get("service") if isinstance(entry, Mapping) else None
            return not svc or svc == "*" or svc in services

        out["repos"] += [dict(r) for r in inv.get("repos") or [] if isinstance(r, Mapping)
                         and mine(r)]
        out["hosts"] += [{k: h.get(k) for k in ("name", "service", "kind", "mcp_server",
                                                "host_id", "kubectl_context", "secret_ref")
                          if h.get(k)}
                         for h in inv.get("hosts") or [] if isinstance(h, Mapping) and mine(h)]
        out["runbooks"] += [dict(r) if isinstance(r, Mapping) else {"url": str(r)}
                            for r in inv.get("runbooks") or []
                            if not isinstance(r, Mapping) or mine(r)]
        out["owners"] += [dict(o) for o in inv.get("owners") or [] if isinstance(o, Mapping)
                          and mine(o)]
    return out


def _hypotheses(connection: Any, project_id: str, service: str,
                problem: Mapping[str, Any], changes: Sequence[Mapping[str, Any]]
                ) -> list[dict[str, Any]]:
    """BOSS's statistical hypotheses (services.investigation) for the problem's first service."""
    from ..services.investigation import InvestigationEngine
    from ..services.knowledge_graph import KnowledgeGraphService

    kg = KnowledgeGraphService()
    known: list = []
    sub: dict = {}
    try:
        with connection.begin_nested():
            known = kg.known_causes(connection, project_id, service, limit=5)
            sub = kg.subgraph(connection, project_id, "service", service, depth=2) or {}
    except Exception:  # noqa: BLE001 — an empty graph is no hypotheses, not a failure
        known, sub = [], {}
    feed = [{"name": c.get("title"), "kind": c.get("kind"), "key": c.get("ref") or c.get("title"),
             "rationale": f"{c.get('kind')} at {c.get('at')}", "evidence": {"at": c.get("at")}}
            for c in changes if c.get("kind") != "maintenance"]
    signals = [{"key": s, "text": s} for s in (problem.get("signals") or [])]
    got = InvestigationEngine().investigate(service=service, signals=signals, known_causes=known,
                                           subgraph=sub, changes=feed)
    return [{k: h.get(k) for k in ("root_cause", "cause_kind", "cause_key", "basis",
                                   "statistical_guess", "rationale", "corroborated")}
            for h in got.get("hypotheses") or []]


def context_for(connection: Any, folder: Any, scope: Mapping[str, Any],
                problem: Mapping[str, Any], card: Mapping[str, Any],
                hashes: Sequence[str] = ()) -> dict[str, Any]:
    """Everything the root-cause agent is given for one problem (facts, no raw dumps)."""
    from . import logs as lg
    from . import pipeline as pl

    skills = list((scope.get("health_model") or {}).get("skills") or [])
    services = list(problem.get("services") or [])
    start, end = int(problem["start"]), int(problem["end"])
    feed_doc = pl.read_json(folder, "changes.json") or {}
    feed = feed_doc.get("changes") or []
    # Older runs did not record it: a feed with events was one.
    has_feed = bool(feed_doc.get("configured", bool(feed)))
    # The changes around the window, those naming the problem's services or regions FIRST
    # (acceptance D-11: a leak's release must reach the agent).
    regions = set(problem.get("regions") or [])

    def _names(c: Mapping[str, Any], key: str) -> set[str]:
        v = c.get(key)
        return set(v) if isinstance(v, (list, tuple)) else ({str(v)} if v else set())

    changes = []
    for c in feed:
        if not start - CHANGE_LEAD_S <= int(c.get("at") or 0) <= end:
            continue
        svc, reg = _names(c, "service"), _names(c, "region")
        match = bool((svc & set(services)) or (reg & regions))
        if (svc and not svc & set(services) and "*" not in svc) and not match:
            continue                                   # another service's change
        if not svc and not match and str(c.get("source") or "") == "boss:deployment_runs":
            continue                   # a deploy of an app that is not this task's: not its scope
        changes.append({**dict(c), "matches_problem": match})
    changes.sort(key=lambda c: (not c["matches_problem"], int(c.get("at") or 0)))
    logs = pl.read_json(folder, f"logs/{pl.fs_name(problem['id'])}.json")
    impact = pl.read_json(folder, "impact.json") or {}
    if logs is None and connection is not None:
        try:
            logs = lg.for_problem(connection, str(scope.get("project_id") or ""), skills, problem,
                                  name_hashes=hashes)
        except Exception as error:  # noqa: BLE001
            logs = {"errors": [str(error)[:200]], "templates": [], "samples": []}
        if logs is not None:
            folder.put(f"logs/{pl.fs_name(problem['id'])}.json", pl.dumps(logs))
    tickets = [{k: t[k] for k in ("key", "title", "url", "reasons", "reported_cause",
                                      "reported_impact", "mitigation") if k in t}
               for t in (impact.get("by_problem") or {}).get(problem["id"]) or []][:10]
    hyps = []
    if connection is not None and services:
        try:
            hyps = _hypotheses(connection, str(scope.get("project_id") or ""), services[0],
                               problem, changes)
        except Exception:  # noqa: BLE001
            hyps = []
    findings = [{k: f.get(k) for k in ("id", "signal", "region", "service", "kind", "direction",
                                       "start", "end", "observed", "expected", "severity",
                                       "verdict")} for f in card.get("findings") or []]
    return {
        "problem": {"id": problem["id"], "title": card.get("title"),
                    "severity": card.get("severity"), "regions": card.get("regions"),
                    "services": services, "signals": problem.get("signals"),
                    "start": card.get("start"), "end": card.get("end"),
                    "verdict": card.get("verdict"),
                    "origin": next((f for f in findings
                                    if f["id"] == (card.get("origin") or {}).get("finding_id")),
                                   findings[0] if findings else {})},
        "findings": findings[:20],
        "logs": ({k: logs.get(k) for k in ("templates", "samples", "events", "sources")}
                 if logs else {"note": "no log source is named in the health skill"}),
        "changes": changes[:30],
        "change_feed": ({"configured": True, "events_in_window": len(changes)} if has_feed else
                        {"configured": False, "note": NO_FEED_CAVEAT}),
        "hypotheses": hyps,
        "investigate": _skill_context(skills, services),
        "tickets": tickets,
        "report": {"vigil_run_id": scope.get("vigil_run_id"), "anchor": f"#p-{problem['id']}"},
    }


# ── the card ──────────────────────────────────────────────────────────────────────────────────

def _clean_evidence(raw: Any) -> list[dict[str, str]]:
    out = []
    for e in raw if isinstance(raw, list) else []:
        if isinstance(e, Mapping):
            out.append({"kind": str(e.get("kind") or "link")[:40],
                        "ref": str(e.get("ref") or e.get("url") or "")[:500],
                        "title": str(e.get("title") or "")[:200]})
        elif isinstance(e, str):
            out.append({"kind": "link", "ref": e[:500], "title": ""})
    return out[:20]


def _run_ids(answer: Any) -> list[str]:
    from .jobs import run_ids

    try:
        return run_ids(answer)
    except Exception:  # noqa: BLE001 — an answer without the fields (a test double)
        rid = getattr(answer, "agent_run_id", "")
        return [rid] if rid else []


def _has_run(attempt: Mapping[str, Any], run_id: str) -> bool:
    return bool(run_id) and (attempt.get("agent_run_id") == run_id
                             or run_id in (attempt.get("run_ids") or []))


def card_from(answer: Any, problem: Mapping[str, Any], facts: Mapping[str, Any],
              hashes: Sequence[str] = ()) -> dict[str, Any]:
    """The card from the agent's answer. Every piece of prose is passed through
    ``vigil.redact.line`` (credentials, personal data, IPs, session ids, long ids, and the names
    of the run's ticket requesters and the skill's owners) before it is written."""
    from .redact import line, skill_names

    names = skill_names([{"investigate": {"owners": (facts.get("investigate") or {}).get(
        "owners") or []}}])

    def clean(x: Any) -> str:
        return line(str(x or ""), hashes=hashes, names=names)

    f = {k: (clean(v) if isinstance(v, str) else v) for k, v in answer.fields.items()}
    f["evidence"] = [{**e, **{k: clean(e.get(k)) for k in ("title",)}}
                     if isinstance(e, Mapping) else e for e in answer.fields.get("evidence") or []]
    try:
        confidence = max(0.0, min(1.0, float(f.get("confidence"))))
    except (TypeError, ValueError):
        confidence = None
    cause = str(f.get("cause") or "").strip()[:500]
    first = str(f.get("first_failure") or "").strip()[:500]
    impact = str(f.get("impact") or "").strip()[:500]
    complete = bool(cause and first and impact)
    return {
        "schema": SCHEMA, "problem_id": problem["id"], "title": facts["problem"].get("title"),
        "status": "proposed" if complete else "incomplete",
        # Why there is no card, in the agent's own terms (its run's status, its reason), and
        # the agent run itself, so a person can open what it did.
        "agent_reason": "" if complete else str(getattr(answer, "reason", "") or ""),
        "agent_run_status": str(getattr(answer, "status", "") or ""),
        "cause": cause, "first_failure": first, "impact": impact,
        # HONEST ABOUT WHAT IT COULD SEE: with no change feed, the cause is the symptom's.
        **({"caveat": NO_FEED_CAVEAT}
           if not (facts.get("change_feed") or {"configured": True}).get("configured") else {}),
        "summary": " → ".join(x for x in (cause, first, impact) if x)
                   or f"no root cause: {getattr(answer, 'reason', '') or 'the agent gave none'}",
        "evidence": _clean_evidence(f.get("evidence")),
        "confidence": confidence,
        "suggested_fix": str(f.get("suggested_fix") or "").strip()[:800],
        "engine": answer.engine, "model": answer.model, "agent_run_id": answer.agent_run_id,
        # Every run behind this card (#549 final acceptance M3): the link above is the run that
        # PRODUCED it; a poll that knows only the first run it was given still finds it.
        "run_ids": _run_ids(answer),
        "cost": answer.cost(),
        "context": {"changes": len(facts.get("changes") or []),
                    "log_templates": len((facts.get("logs") or {}).get("templates") or []),
                    "hypotheses": len(facts.get("hypotheses") or []),
                    "tickets": len(facts.get("tickets") or []),
                    "health_skills": (facts.get("investigate") or {}).get("skills") or []},
        "generated_at": int(time.time()),
    }


def _failed_card(problem_id: str, why: str, rc: Any) -> dict[str, Any]:
    return {"schema": SCHEMA, "problem_id": problem_id, "status": "failed",
            "summary": f"root cause could not run: {why[:200]}", "cause": "", "first_failure": "",
            "impact": "", "evidence": [], "confidence": None, "suggested_fix": "",
            "engine": rc.engine, "model": rc.model, "agent_reason": why[:300],
            "cost": None, "generated_at": int(time.time())}


ASK = ("ROOT CAUSE. Find the root cause of this validated Operation Vigil problem "
       "(vigil_problem, vigil_findings). Work from the facts: the log templates and samples "
       "(vigil_logs), the changes around the window (vigil_changes), BOSS's hypotheses "
       "(vigil_hypotheses), the health skill's investigation context (vigil_investigate: repos, "
       "runbooks, owners, hosts by reference), and the matched tickets (vigil_tickets). Use the "
       "knowledge graph (kg_blast_radius, kg_callers, kg_precedent) and the read-only metric "
       "tools (vigil_series, vigil_requery) when they help. Name the CHANGE behind it (a deploy, "
       "release, merged PR or config change from vigil_changes) when the evidence shows one, not "
       "only the failing component; when vigil_change_feed says no change feed is configured, say "
       "the cause is symptom-level. Work only from this task's scope: its services, signals, "
       "regions and health skills. The knowledge graph also holds other tasks' history: use a "
       "node only if it is one of this task's services or signals. Reach a host only through the MCP "
       "server or host-registry entry it names. Answer: cause, first_failure, impact (one "
       "sentence each, cause -> first failure -> impact), evidence (a list of {kind, ref, "
       "title}: report anchors, change links, log templates, tickets), confidence (0-1) and "
       "suggested_fix. Do not include metric values or customer names in the cause.")


def _write_attempt(folder: Any, pid: str, card: Mapping[str, Any]) -> None:
    """Record one attempt: every attempt goes to the problem's history (newest first); the card
    the report shows (``rca/<problem>.json``) is replaced only by a root cause, or when there is
    none yet (N-3: the latest attempt and its reason are always readable, a failed attempt never
    hides a root cause)."""
    from . import pipeline as pl

    hist_path = f"rca/history/{pl.fs_name(pid)}.json"
    history = (pl.read_json(folder, hist_path) or {}).get("attempts") or []
    entry = {k: card.get(k) for k in ("status", "summary", "agent_reason", "engine", "model",
                                      "agent_run_id", "agent_run_status", "generated_at",
                                      "cost", "run_ids")}
    mine = set(entry.get("run_ids") or []) | ({entry["agent_run_id"]} if entry["agent_run_id"]
                                               else set())
    history = [entry] + [h for h in history if not mine or not (
        h.get("agent_run_id") in mine or mine & set(h.get("run_ids") or []))]
    folder.put(hist_path, pl.dumps({"problem_id": pid, "attempts": history[:50]}))
    path = f"rca/{pl.fs_name(pid)}.json"
    earlier = pl.read_json(folder, path)
    if (card.get("status") != "proposed" and isinstance(earlier, dict)
            and earlier.get("status") in ("proposed", "confirmed")):
        return
    folder.put(path, pl.dumps(dict(card)))


def attempts(folder: Any, pid: str) -> dict[str, Any]:
    """The card the report shows and every attempt, newest first (read-only)."""
    from . import pipeline as pl

    return {"card": pl.read_json(folder, f"rca/{pl.fs_name(pid)}.json"),
            "attempts": (pl.read_json(folder, f"rca/history/{pl.fs_name(pid)}.json") or {}
                         ).get("attempts") or []}


def _key(scope: Mapping[str, Any], pid: str) -> str:
    return f"{scope.get('vigil_run_id')}:rc:{pid}"


#: How many automatic root causes of one run are in flight at once. One: an engine's account is
#: shared, and parallel sessions hit its rate limit (a transient refusal is also retried, jobs.py).
AUTO_CONCURRENCY = 1


def investigate(connection: Any, app_settings: Any, folder: Any, scope: Mapping[str, Any],
                problem_ids: Sequence[str], *, actor: str = "vigil") -> dict[str, Any]:
    """ONE PASS of the automatic root causes (``vigil.root_cause``), never waiting on a model:
    a problem with a card from this run is done; one whose agent run ended gets its card now;
    one with no run is ADMITTED on the worker (idempotent by key), within the budget — which
    counts every dollar this run's root causes have spent, cumulatively, across attempts and
    retries. Returns {pending, investigated, cards, skipped, spent_usd, tokens}."""
    from . import jobs
    from . import pipeline as pl
    from .settings import VigilSettings
    from .validator import health_skill_keys

    settings = VigilSettings.from_dict(scope.get("settings") or {})
    rc = settings.root_cause
    from .engines import refuse_real_in_tests

    refuse_real_in_tests(rc.engine, "root_cause")
    project_id = str(scope.get("project_id") or "")
    version = int(scope.get("report_version") or 1)
    doc = pl.read_json(folder, f"report/v{_latest_version(folder, version)}.json") or {}
    cards = {c["id"]: c for c in cards_of(doc)}
    problems = {p["id"]: p for p in (pl.read_json(folder, "problems.json") or {}).get(
        "problems") or []}
    from .redact import run_name_hashes

    hashes = run_name_hashes(connection, app_settings, scope) if connection is not None else []
    spent = jobs.spent_on(connection, project_id, f"{scope.get('vigil_run_id')}:rc:")
    weekly = jobs.spent_on(connection, project_id, f"{scope.get('vigil_run_id')}:weekly:")
    spent = {**spent, "usd": float(spent["usd"]) + float(weekly["usd"])}  # one root-cause budget
    pending, done, skipped, reused, out_cards = [], [], [], [], {}
    marked: list[str] = []
    for pid in problem_ids:
        if pid not in problems or pid not in cards:
            skipped.append({"problem_id": pid, "why": "no such problem in this report"})
            continue
        existing = pl.read_json(folder, f"rca/{pl.fs_name(pid)}.json")
        if isinstance(existing, dict) and existing.get("problem_id") == pid \
                and existing.get("status") != NOT_INVESTIGATED:
            out_cards[pid] = existing
            reused.append(pid)
            continue
        key = _key(scope, pid)
        if jobs.find(connection, project_id, key) is None:
            in_flight = len(pending)
            if in_flight >= AUTO_CONCURRENCY:
                # ONE AT A TIME (#549 re-test 1a): three Codex sessions at once were refused
                # "429 Too Many Requests" and every card came back incomplete. The next one is
                # admitted on a later tick, once this one has ended.
                pending.append(pid)
                continue
            if float(rc.budget_usd) >= 0 and (
                    spent["usd"] + ESTIMATE_USD * (in_flight + 1) > float(rc.budget_usd)):
                skipped.append({"problem_id": pid,
                                "why": f"the root-cause budget (${rc.budget_usd:.2f}) would be "
                                       f"exceeded (${spent['usd']:.2f} spent); investigate it "
                                       "on demand"})
                if mark_not_investigated(folder, pid,
                                         f"root-cause budget ${rc.budget_usd:.2f} used"):
                    marked.append(pid)
                continue
        facts = context_for(connection, folder, scope, problems[pid], cards[pid], hashes)
        runlog.say(f"root cause {pid} · investigating on {rc.engine}{' (' + rc.model + ')' if rc.model else ''}"
                   f" · {len(done) + 1} of {len(problem_ids)}", problem=pid)
        try:
            st = jobs.step(connection, app_settings, project_id, key=key, role="root_cause",
                           engine=rc.engine, model=rc.model, ask=ASK, facts=facts,
                           produces=list(FIELDS), skills=health_skill_keys(scope),
                           max_steps=MAX_STEPS, actor=actor, kg_scope=kg_scope_of(scope))
        except Exception as error:  # noqa: BLE001 — the card says why; the run goes on
            runlog.say(f"root cause {pid} · could not run · {runlog.error_words(error)}",
                       level="error", problem=pid)
            card = _failed_card(pid, str(error), rc)
            _write_attempt(folder, pid, card)
            out_cards[pid] = card
            done.append(pid)
            continue
        if st["status"] != "ended":
            pending.append(pid)
            continue
        card = card_from(st["answer"], problems[pid], facts, hashes)
        ans = st["answer"]
        runlog.say(f"root cause {pid} · {card.get('status')} · {int(getattr(ans, 'tokens', 0) or 0)} tok · "
                   f"${float(getattr(ans, 'cost_usd', 0) or 0):.3f}"
                   + (f" · {runlog.clip(card.get('agent_reason'), 160)}" if card.get("agent_reason") else ""),
                   problem=pid, agent_run=getattr(ans, "agent_run_id", None),
                   level="info" if card.get("status") == "proposed" else "warn")
        _write_attempt(folder, pid, card)
        out_cards[pid] = card
        done.append(pid)
    spent = jobs.spent_on(connection, project_id, f"{scope.get('vigil_run_id')}:rc:")
    return {"pending": pending, "investigated": done, "reused": reused, "cards": out_cards,
            "skipped": skipped, "marked": marked, "spent_usd": spent["usd"], "tokens": spent["tokens"],
            "engine": rc.engine, "model": rc.model}


def spent_in_run(folder: Any) -> float:
    """Dollars this run already spent on root cause: every card and failed attempt it holds."""
    import json as _json

    total = 0.0
    base = f"{folder.prefix}/rca/"
    for item in folder.store.list(folder.prefix):
        if not (item.key.startswith(base) and item.key.endswith(".json")):
            continue
        try:
            card = _json.loads(folder.store.read(item.key))
        except Exception:  # noqa: BLE001 — an unreadable card counts as nothing
            continue
        total += float(((card or {}).get("cost") or {}).get("usd") or 0)
    return total


def _latest_version(folder: Any, version: int) -> int:
    """The newest report/v<N>.json in the folder (a re-render after root cause is N+1)."""
    best = version
    base = f"{folder.prefix}/report/v"
    for item in folder.store.list(folder.prefix):
        k = item.key
        if k.startswith(base) and k.endswith(".json"):
            try:
                best = max(best, int(k[len(base):-len(".json")]))
            except ValueError:
                continue
    return best


def rerender(connection: Any, folder: Any, scope: Mapping[str, Any], run: Mapping[str, Any]
             ) -> dict[str, Any]:
    """The report as the period's NEXT version, with the root-cause section."""
    from . import pipeline as pl
    from . import runs

    version = runs.bump_version(connection, folder.manifest.run_id)
    got = pl.render(folder, {**scope, "report_version": version}, version=version,
                    expires_at=folder.manifest.expires_at, run=run,
                    spend=lambda: runs.refresh_spend(connection, str(scope.get("project_id") or ""),
                                                     folder.manifest.run_id).get("step_costs"))
    try:
        runs.add_counts(connection, folder.manifest.run_id, {**got["counts"],
                                                             "report_version": version})
    except runs.RunError:
        pass  # a complete run's counts are sealed with it
    return {"report_version": version, "report": got["report"], "html": got["html"]}


def run_step(connection: Any, app_settings: Any, folder: Any, scope: Mapping[str, Any],
             auto: Sequence[str], *, run: Optional[Mapping[str, Any]] = None,
             render_anyway: bool = False) -> dict[str, Any]:
    """ROOT_CAUSE (``vigil.root_cause``): one pass (``investigate``). While any agent run is
    still going the step WAITS (``CapabilityWaitError``: it holds no lease and runs no agent);
    when all have ended the report is re-rendered once, as the next version, if any root cause
    was found. Cost and tokens are the run's cumulative root-cause spend."""
    from ..services.workflow_capability_runner import CapabilityWaitError
    from . import jobs

    got = investigate(connection, app_settings, folder, scope, auto)
    if got["pending"]:
        raise CapabilityWaitError(
            f"waiting for {len(got['pending'])} root-cause agent run(s) on the worker "
            f"({got['engine']}{' · ' + got['model'] if got['model'] else ''})",
            wait_seconds=jobs.WAIT_SECONDS, kind="agent_run")
    out: dict[str, Any] = {"candidates": list(auto), "investigated": got["investigated"],
                           "reused": got["reused"], "skipped": got["skipped"],
                           "engine": got["engine"], "model": got["model"],
                           "root_cause_usd": got["spent_usd"],
                           "root_cause_tokens": got["tokens"], "status": "succeeded"}
    # ONLY A NEW ROOT CAUSE MAKES A NEW REPORT VERSION (acceptance D-10); a retried step that
    # found its cards already written does not render again.
    if render_anyway or got.get("marked") or any(
            (got["cards"].get(pid) or {}).get("status") == "proposed"
            for pid in got["investigated"]):
        out.update(rerender(connection, folder, scope,
                            run or {"vigil_run_id": folder.manifest.run_id,
                                    "workflow_run_id": scope.get("workflow_run_id") or ""}))
    return out


# ── on demand ─────────────────────────────────────────────────────────────────────────────────

def on_demand(connection: Any, app_settings: Any, org_id: str, run_id: str, problem_id: str, *,
              actor: str) -> dict[str, Any]:
    """"Investigate": STARTS one problem's root cause on the worker (any severity, outside the
    per-run cap and budget: a person asked) with the root-cause engine and model set NOW, and
    returns at once (N-2: never inside the request). When the run ends, ``finish_investigation``
    writes the card (and the next report version when it found a cause) and audits it; poll
    ``investigation`` for where it stands."""
    import time as _time

    from . import jobs
    from . import pipeline as pl
    from . import runs, settings_store
    from .validator import health_skill_keys

    row = runs.row(connection, run_id, org_id=org_id)
    if row is None:
        raise RootCauseError("no such Vigil run", 404)
    store, prefix = runs.folder_of(app_settings, row)
    from .store import RunFolder

    folder = RunFolder(store, prefix, run_id=row["run_id"], org_id=row["org_id"],
                       task_id=row["task_id"], period=prefix.split("/")[2],
                       created_at=row["created_at"], expires_at=row["expires_at"])
    scope = pl.read_json(folder, "scope.json") or {}
    if scope.get("dry_run"):
        raise RootCauseError("a dry run's problems are not investigated", 409)
    problems = {p["id"]: p for p in (pl.read_json(folder, "problems.json") or {}).get(
        "problems") or []}
    doc = pl.read_json(folder, f"report/v{int(row.get('version') or 1)}.json") or {}
    cards = {c["id"]: c for c in cards_of(doc)}
    if problem_id not in problems or problem_id not in cards:
        raise RootCauseError("no such problem in this report", 404)
    rc = settings_store.resolved(connection, org_id).root_cause
    from .redact import run_name_hashes

    facts = context_for(connection, folder, scope, problems[problem_id], cards[problem_id],
                        run_name_hashes(connection, app_settings, scope))
    key = f"{run_id}:investigate:{problem_id}:{int(_time.time() * 1000)}"
    mine = f"{run_id}:investigate:{problem_id}:"
    written = {r for a in attempts(folder, problem_id)["attempts"]
               for r in [a.get("agent_run_id"), *(a.get("run_ids") or [])] if r}

    def in_flight(own: Any) -> Optional[str]:
        """One Investigate per problem at a time: a second click (or a second tab) gets the
        run already going — or ended but not yet written up — never a second paid run."""
        got = jobs.newest_base(own, str(row["project_id"]), mine)
        if got is None:
            return None
        if str(got["status"] or "") not in jobs.ENDED or str(got["id"]) not in written:
            return str(got["id"])
        return None
    job = {"kind": "investigate", "org_id": org_id, "run_id": run_id, "problem_id": problem_id,
           "engine": rc.engine, "model": rc.model, "actor": actor,
           "skills": health_skill_keys(scope), "kg_scope": kg_scope_of(scope)}
    try:
        rid = jobs.admit(connection, app_settings, str(row["project_id"]), key=key,
                         role="root_cause", engine=rc.engine, model=rc.model, ask=ASK,
                         facts=facts, produces=list(FIELDS), skills=health_skill_keys(scope),
                         max_steps=MAX_STEPS, actor=actor, job=job,
                         lock_name=mine, reuse=in_flight)
    except jobs.EngineBusy as busy:
        raise RootCauseError(f"not started: {busy}; try again in a minute", 409) from None
    except Exception as error:  # noqa: BLE001 — said, never a silent failure
        raise RootCauseError(f"the root-cause agent could not start: {str(error)[:200]}",
                             422) from None
    return {"problem_id": problem_id, "status": "running", "agent_run_id": rid,
            "engine": rc.engine, "model": rc.model,
            "report_version": int(row.get("version") or 1)}


def finish_investigation(engine_db: Any, app_settings: Any, job: Mapping[str, Any], *,
                         key: str) -> None:
    """An on-demand root cause's run (or its final-answer follow-up) ended: write the attempt,
    render the next report version when it found a cause, re-seal a complete run, audit."""
    from ..services.core import emit_event
    from . import jobs
    from . import pipeline as pl
    from . import runs

    base_key = key[:-len(":final")] if key.endswith(":final") else key
    with engine_db.begin() as c:
        row = runs.row(c, str(job["run_id"]), org_id=str(job["org_id"]))
        if row is None:
            return
        project_id = str(row["project_id"])
        # The hook and a poll (a lost hook, N-3 review) may both finish it: one at a time, and
        # the second finds the attempt written.
        jobs.lock(c, project_id, f"finish:{base_key}")
        st = jobs.step(c, app_settings, project_id, key=base_key, role="root_cause",
                       engine=str(job.get("engine") or ""), model=str(job.get("model") or ""),
                       ask=ASK, facts={}, produces=list(FIELDS),
                       skills=list(job.get("skills") or []), max_steps=MAX_STEPS,
                       actor=str(job.get("actor") or "vigil"), job=job,
                       kg_scope=list(job.get("kg_scope") or []))
        if st["status"] != "ended":
            return
        folder = runs.amend_open(c, app_settings, str(job["run_id"]))
        pid = str(job["problem_id"])
        already = [a for a in attempts(folder, pid)["attempts"] if _has_run(a, st["run_id"])]
        if already:
            return                                  # a re-delivered hook
        scope = pl.read_json(folder, "scope.json") or {}
        problem = next((p for p in (pl.read_json(folder, "problems.json") or {}).get(
            "problems") or [] if p["id"] == pid), {"id": pid})
        from .redact import run_name_hashes

        card = card_from(st["answer"], problem,
                         {"problem": {"title": problem.get("title")}},
                         run_name_hashes(c, app_settings, scope))
        _write_attempt(folder, pid, card)
        version = int(row.get("version") or 1)
        if card.get("status") == "proposed":
            version = rerender(c, folder, scope, {"vigil_run_id": job["run_id"],
                                                  "workflow_run_id": scope.get(
                                                      "workflow_run_id") or ""}
                               )["report_version"]
        runs.amend_close(c, folder)
        cost = card.get("cost") or {}
        runs.refresh_spend(c, project_id, str(job["run_id"]))
        emit_event(c, project_id, "vigil.root_cause_investigated", str(job.get("actor") or ""),
                   "vigil_run", str(job["run_id"]),
                   {"problem_id": pid, "agent_run_id": st["run_id"],
                    "engine": card.get("engine"), "model": card.get("model"),
                    "usd": cost.get("usd"), "tokens": cost.get("tokens"),
                    "status": card.get("status"), "report_version": version})


#: An Investigate whose finish keeps raising (the store, the database) is tried this many times,
#: then written as a failed attempt with the reason — never "running" for ever.
MAX_FINISH_TRIES = 3


def finish_failed(engine_db: Any, job: Mapping[str, Any], *, key: str,
                  error: BaseException) -> None:
    """Count a failed finish of an Investigate; after MAX_FINISH_TRIES write a failed attempt."""
    from datetime import datetime, timezone

    from sqlalchemy import text

    from ..services.core import emit_event
    from . import jobs, runs

    base_key = key[:-len(":final")] if key.endswith(":final") else key
    with engine_db.begin() as c:
        row = runs.row(c, str(job["run_id"]), org_id=str(job["org_id"]))
        if row is None:
            return
        project_id = str(row["project_id"])
        jobs.lock(c, project_id, f"finish:{base_key}")
        first = jobs.find(c, project_id, base_key) or {}
        rid = str(first.get("id") or "")
        store, prefix = runs.folder_of(app_settings_of(), row)
        from .store import RunFolder

        folder = RunFolder(store, prefix, run_id=row["run_id"], org_id=row["org_id"],
                           task_id=row["task_id"], period=prefix.split("/")[2],
                           created_at=row["created_at"], expires_at=row["expires_at"])
        pid = str(job["problem_id"])
        if not rid or any(_has_run(a, rid) for a in attempts(folder, pid)["attempts"]):
            return
        reason = f"{type(error).__name__}: {str(error)[:200]}"
        emit_event(c, project_id, "vigil.root_cause_finish_error", str(job.get("actor") or ""),
                   "agent_run", rid, {"error": reason, "problem_id": pid})
        tries = c.execute(text(
            "SELECT count(*) FROM events WHERE project_id = :p AND event_type = "
            "'vigil.root_cause_finish_error' AND entity_type = 'agent_run' AND entity_id = :i"),
            {"p": project_id, "i": rid}).scalar() or 0
        if int(tries) < MAX_FINISH_TRIES:
            return
        msg = f"BOSS could not write this attempt after {int(tries)} tries: {reason}"
        _write_attempt(folder, pid, {
            "id": pid, "status": "failed", "summary": msg, "agent_reason": msg,
            "engine": job.get("engine"), "model": job.get("model"), "agent_run_id": rid,
            "agent_run_status": str(first.get("status") or ""),
            "generated_at": datetime.now(timezone.utc).isoformat()})


def app_settings_of() -> Any:
    from ..config import get_settings

    return get_settings()


def investigation(connection: Any, app_settings: Any, org_id: str, run_id: str,
                  problem_id: str, agent_run_id: str = "") -> dict[str, Any]:
    """Where an Investigate stands (read-only): running, or its attempt (with the card the
    report shows and every attempt, newest first)."""
    from . import runs

    row = runs.row(connection, run_id, org_id=org_id)
    if row is None:
        raise RootCauseError("no such Vigil run", 404)
    store, prefix = runs.folder_of(app_settings, row)
    from .store import RunFolder

    folder = RunFolder(store, prefix, run_id=row["run_id"], org_id=row["org_id"],
                       task_id=row["task_id"], period=prefix.split("/")[2],
                       created_at=row["created_at"], expires_at=row["expires_at"])
    if agent_run_id:
        from sqlalchemy import text

        from . import jobs

        found = connection.execute(text(
            "SELECT status, finalize_ctx->'agent_step'->>'vigil_key' AS vigil_key "
            "FROM agent_runs WHERE id = :i AND project_id = :p"),
            {"i": agent_run_id, "p": row["project_id"]}).mappings().first()
        key = str((found or {}).get("vigil_key") or "")
        # Only this problem's own runs: its Investigates and its scheduled root cause.
        if found is None or not (key.startswith(f"{run_id}:investigate:{problem_id}:")
                                 or key in (f"{run_id}:rc:{problem_id}",
                                            f"{run_id}:rc:{problem_id}:final")):
            raise RootCauseError("no such investigation", 404)
        got = attempts(folder, problem_id)
        mine = next((a for a in got["attempts"] if _has_run(a, agent_run_id)), None)
        if (mine is None and ":investigate:" in key and not key.endswith(":final")
                and str(found["status"] or "") in jobs.ENDED):
            # Ended with no attempt written: the worker's after-commit hook was lost (it died
            # between the settlement and the hook). Finishing is idempotent; do it here.
            engine_db = getattr(connection, "engine", None)
            if engine_db is not None:
                jobs.on_agent_run_settled(engine_db, agent_run_id)
                row = runs.row(connection, run_id, org_id=org_id) or row   # its new version
                got = attempts(folder, problem_id)
                mine = next((a for a in got["attempts"] if _has_run(a, agent_run_id)), None)
    else:
        got = attempts(folder, problem_id)
    out = {"problem_id": problem_id, **got, "report_version": int(row.get("version") or 1)}
    if agent_run_id:
        if mine is None:
            out.update(status="running", agent_run_status=found["status"])
        else:
            out.update(status="done", attempt=mine)
    return out


def create_fix(connection: Any, app_settings: Any, org_id: str, run_id: str, problem_id: str, *,
               actor: str, repo: str = "", project: str = "") -> dict[str, Any]:
    """"Create fix": a BOSS code task on the owning repository with the root-cause card as its
    brief, through BOSS's own ``create_code_task`` (the same governed path as any build: a
    sandbox, tests, review and a pull request a person merges)."""
    from ..services.core import emit_event
    from . import pipeline as pl
    from . import runs

    row = runs.row(connection, run_id, org_id=org_id)
    if row is None:
        raise RootCauseError("no such Vigil run", 404)
    store, prefix = runs.folder_of(app_settings, row)
    from .store import RunFolder

    folder = RunFolder(store, prefix, run_id=row["run_id"], org_id=row["org_id"],
                       task_id=row["task_id"], period=prefix.split("/")[2],
                       created_at=row["created_at"], expires_at=row["expires_at"])
    card = pl.read_json(folder, f"rca/{pl.fs_name(problem_id)}.json")
    if not isinstance(card, dict) or card.get("status") in (None, "failed", "incomplete",
                                                            "rejected"):
        raise RootCauseError("this problem has no usable root cause yet; investigate it first",
                             409)
    scope = pl.read_json(folder, "scope.json") or {}
    problem = next((p for p in (pl.read_json(folder, "problems.json") or {}).get("problems")
                    or [] if p["id"] == problem_id), {})
    ctx = _skill_context(list((scope.get("health_model") or {}).get("skills") or []),
                         list(problem.get("services") or []))
    repos = ctx["repos"]
    chosen = next((r for r in repos if not repo or r.get("repo") == repo), None)
    if chosen is None and not repo:
        raise RootCauseError("the health skill names no repository for this problem's "
                             "services; pass repo and project")
    target_repo = repo or chosen["repo"]
    target_project = project or (chosen or {}).get("project") or ""
    if not target_project:
        raise RootCauseError(f"name the BOSS project that builds {target_repo} (the health "
                             "skill's investigate.repos[].project, or project)")
    paths = ", ".join((chosen or {}).get("paths") or [])
    brief = (f"Fix the root cause Operation Vigil found for '{card.get('title')}'.\n\n"
             f"Cause: {card.get('cause')}\nFirst failure: {card.get('first_failure')}\n"
             f"Impact: {card.get('impact')}\nSuggested fix: {card.get('suggested_fix')}\n"
             + (f"Where to look: {paths}\n" if paths else "")
             + "Evidence:\n" + "\n".join(f"- {e.get('kind')}: {e.get('title')} {e.get('ref')}"
                                          for e in card.get("evidence") or [])
             + f"\n\nConfidence: {card.get('confidence')}. Verify the cause before changing "
               "code; if the evidence does not hold, say so instead of guessing.")
    from ..context import EngineContext
    from ..tools.builtin import build_default_registry

    ctx_e = EngineContext(settings=app_settings, engine=connection.engine)
    got = build_default_registry().invoke(
        "create_code_task", ctx_e, project_id=target_project, actor=actor,
        args={"title": f"Fix: {str(card.get('title') or problem_id)[:40]}",
              "instructions": brief, "repository": target_repo,
              "acceptance_criteria": [f"The cause is fixed: {card.get('cause')}"[:300]]})
    if isinstance(got, dict) and got.get("ok") is False:
        # NO CODE TASK STARTED (final acceptance M1: this answered 200 with code_task not_found,
        # and the sheet said nothing). Refused, in words, so the person can pick another project.
        why = str(got.get("error") or "")
        if why in ("project_not_found", "not_found"):
            raise RootCauseError(f"BOSS has no project {target_project!r} that you can build in: "
                                 "pick one of your projects (the one that builds "
                                 f"{target_repo})", 404)
        raise RootCauseError("the fix could not be started: "
                             + str(got.get("message") or why or "the code task was refused")[:300], 422)
    emit_event(connection, str(row["project_id"]), "vigil.fix_requested", actor, "vigil_run",
               run_id, {"problem_id": problem_id, "repo": target_repo,
                        "project": target_project, "ok": True,
                        "code_task": got.get("task_id") or got.get("run_id")})
    return {"problem_id": problem_id, "repo": target_repo, "project": target_project,
            "code_task": got}
