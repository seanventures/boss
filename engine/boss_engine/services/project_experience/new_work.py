"""New work on the Work tab (screen 05, contract §3 "Helm's plan"): what Start will run, drawn
before anyone presses it.

ONE BOX, THREE KINDS. Feature · Bug · Ticket go through THE start door (POST …/work →
start_delivery_workflow). Which workflow that is:

  feature, ticket  the project's mapped small-feature workflow, else Minor Feature
                   (start_project.how_to_start — exactly what the old "What should we add?" ran);
  bug              the project's `bugfix` mapping when it has one, else its Fast Fix (the
                   small path: one build, no PRD panel), else the feature path;
  picked           any active product workflow of this project, when the person used "change".

HELM'S PLAN is that workflow's REAL steps as a strip, in the order its version lists them:
Plan (the agent who plans it) → You approve (only where a person is really asked: a gate,
or the panel's PRD while BOSS_MEETING_PRD_AUTO_APPROVE is off) → Build → Review → PR →
Staging (the deploy; amber when a person approves it). A workflow with no such step has no
such node.

THE ESTIMATES ARE THIS PROJECT'S HISTORY. Time: the median agent time to the pull request
over the workflow's completed runs here (each step's started → completed, gates and the steps
after the PR left out: a person's wait is not how long the work takes). Cost: the median of
what each completed run spent (workflow_costs — builds, panel and research). With no run yet,
the time is the steps' typical minutes (`basis: typical`) and there is no cost figure — never
an invented one.

AN ISSUE LINK IS KEPT. Work started from a GitHub or Plane issue (a Ticket pasted as a link,
an onboarding candidate `issue:12`, a roadmap item carrying the issue) records `source_ref`
and `source_url` on the run, so the Work row shows the issue chip (#12) linking to it.
"""
from __future__ import annotations

from ..production import is_production_environment

import json
import re
from statistics import median
from typing import Any, Mapping, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

from .common import agents, as_json, face, href

KINDS = ("feature", "bug", "ticket")
BUG_CLASS = "bugfix"
#: A Bug's workflow when the project maps none to `bugfix`: one build, no PRD panel.
SMALL_BUG_WORKFLOW = "fast_fix"
#: How many completed runs the time estimate reads (the newest).
HISTORY_RUNS = 20
#: Steps from the deploy on wait on a person's release: not "how long it takes".
_AFTER_THE_PR = ("deploy", "redeploy", "notify", "monitor", "monitoring_pack", "smoke_test",
                 "verify_recovery", "teardown_preview")

_GITHUB_ISSUE = re.compile(r"https?://github\.com/([\w.-]+/[\w.-]+)/(issues|pull)/(\d+)", re.I)
_PLANE_ISSUE = re.compile(r"https?://[^\s]*plane[^\s]*/[^\s]*?(?:issues|work-items|browse)/"
                          r"([A-Za-z0-9_-]+)", re.I)
#: A Jira issue link (Cloud or Server): …/browse/KEY-12.
_JIRA_ISSUE = re.compile(r"https?://[^\s/]+(?:/[^\s]*?)?/browse/([A-Z][A-Z0-9_]+-\d+)\b")
_URL = re.compile(r"https?://\S+")


# ── the issue a piece of work came from ─────────────────────────────────────────────────────

def issue_of(source_ref: Any = None, source_url: Any = None,
             repo: Optional[str] = None) -> Optional[dict[str, Any]]:
    """{provider, number, label, external_url} for an issue link, or None.

    From a URL (GitHub issue or pull request, a Plane work item) or a ref the onboarding agent
    writes (`issue:12`, `pr:7`), resolved against the project's repository."""
    url = str(source_url or "").strip()
    ref = str(source_ref or "").strip()
    for candidate in (url, ref):
        m = _GITHUB_ISSUE.search(candidate)
        if m:
            number = int(m.group(3))
            return {"provider": "github", "number": number, "label": f"#{number}",
                    "kind": "pr" if m.group(2).lower() == "pull" else "issue",
                    "external_url": m.group(0)}
        m = _PLANE_ISSUE.search(candidate)
        if m:
            key = m.group(1)
            return {"provider": "plane", "number": None, "label": key, "kind": "issue",
                    "external_url": _URL.search(candidate).group(0)}
        m = _JIRA_ISSUE.search(candidate)
        if m:
            return {"provider": "jira", "number": None, "label": m.group(1), "kind": "issue",
                    "external_url": _URL.search(candidate).group(0).rstrip(").,;")}
    m = re.fullmatch(r"(issue|pr):(\d+)", ref)
    if m and repo and str(repo).startswith("local_"):
        # A repository BOSS keeps on this machine (BOSSAPP-918) has change sets, not GitHub
        # issues: a PR reference opens its change set in BOSS; an issue has nowhere to go.
        number = int(m.group(2))
        if m.group(1) != "pr":
            return None
        pid = str(repo).split("/", 1)[0][len("local_"):]
        return {"provider": "local", "number": number, "label": f"#{number}", "kind": "pr",
                "external_url": url or f"/changes/{pid}/{number}"}
    if m and repo:
        number = int(m.group(2))
        path = "issues" if m.group(1) == "issue" else "pull"
        return {"provider": "github", "number": number, "label": f"#{number}",
                "kind": "issue" if m.group(1) == "issue" else "pr",
                "external_url": url or f"https://github.com/{repo}/{path}/{number}"}
    if url.startswith(("http://", "https://")):
        return {"provider": "link", "number": None, "label": "Issue", "kind": "issue",
                "external_url": url}
    return None


def ticket_link(said: str) -> Optional[str]:
    """The first issue link in what a person pasted as a Ticket."""
    for pattern in (_GITHUB_ISSUE, _PLANE_ISSUE, _JIRA_ISSUE):
        m = pattern.search(said or "")
        if m:
            return _URL.search(said[m.start():]).group(0).rstrip(").,;")
    return None


def ticket_refs(said: str, connections: Any) -> list[Any]:
    """Every ticket the words name across the project's connected ticket systems — their links,
    and bare keys (``LEND-12``) of projects a connection knows (``UTF-8`` never is one) —
    through the connectors' own parser (connectors.tickets.parse_refs)."""
    from ...connectors.tickets import parse_refs

    return parse_refs(said or "", connections or [])


def issue_of_ticket(ticket: Optional[Mapping[str, Any]]) -> Optional[dict[str, Any]]:
    """The issue chip for a resolved ``input.ticket`` (ticket_intake.ticket_input)."""
    if not ticket or not ticket.get("key"):
        return None
    return {"provider": str(ticket.get("provider") or "link"), "number": None,
            "label": str(ticket["key"]), "kind": "issue",
            "external_url": ticket.get("url") or None}


def ticket_title(said: str, link: Optional[str],
                 ticket: Optional[Mapping[str, Any]] = None) -> Optional[str]:
    """A Ticket's name: the words around the link, else the resolved ticket's own title, else
    "Issue #12" / the Plane or Jira key."""
    from ...connectors.tickets.refs import KEY_PATTERN

    rest = " ".join(_URL.sub(" ", said or "").split())
    if ticket and ticket.get("title") and (not rest or KEY_PATTERN.fullmatch(rest)):
        return " ".join(str(ticket["title"]).split())[:80]
    if rest:
        return None  # the start door names it from the words (titles.shorten)
    found = issue_of(source_url=link)
    if not found:
        return None
    return f"Issue {found['label']}" if found["provider"] == "github" else found["label"]


# ── which workflow Start runs ───────────────────────────────────────────────────────────────

def _definition(connection: Connection, project_id: str, workflow_key: str
                ) -> Optional[dict[str, Any]]:
    row = connection.execute(text(
        "SELECT d.workflow_key, d.name, d.description, v.spec FROM workflow_definitions d "
        "JOIN workflow_versions v ON v.id = d.active_version_id WHERE d.project_id = :p "
        "AND d.workflow_key = :k AND d.status = 'active' AND d.namespace = 'product' LIMIT 1"),
        {"p": project_id, "k": workflow_key}).mappings().first()
    return dict(row) if row else None


def _mapped(connection: Connection, project_id: str, work_class: str) -> Optional[dict[str, Any]]:
    from ..start_project import _mapped as mapped  # noqa: SLF001 — the one mapping reader

    return mapped(connection, project_id, work_class)


def _has_repo(connection: Connection, project_id: str) -> bool:
    return bool(connection.execute(text(
        "SELECT 1 FROM github_repository_bindings WHERE project_id = :p AND status = 'active' "
        "LIMIT 1"), {"p": project_id}).first())


def choose(connection: Connection, project_id: str, kind: str,
           workflow_key: Optional[str] = None) -> dict[str, Any]:
    """What the start door is sent: exactly one of `work_class` / `workflow_key`, plus the
    resolved workflow {key, name, spec} (None when the project has nothing to run — the start
    door then answers its own honest 409). Raises LookupError for a picked workflow that is
    not an active product workflow of this project."""
    from ..start_project import how_to_start

    if workflow_key:
        found = _definition(connection, project_id, workflow_key)
        if found is None:
            raise LookupError(f"This project has no active workflow {workflow_key!r}.")
        return {"workflow_key": workflow_key, "work_class": None, "chosen": "picked",
                "resolved": found}
    if kind == "bug":
        mapped = _mapped(connection, project_id, BUG_CLASS)
        if mapped:
            return {"workflow_key": None, "work_class": BUG_CLASS, "chosen": "mapped",
                    "resolved": mapped}
        # THE SMALL PATH FOR A BUG (the light lane, 2026-11-18): with no bugfix mapping, a Bug
        # runs the project's Fast Fix — one build, no research, no PRD panel — never the
        # feature path. Recipe box's one-test Bug ran Minor Feature: a panel, a PRD to
        # approve, two deploy approvals, four builds and ~1h45m.
        small = _definition(connection, project_id, SMALL_BUG_WORKFLOW)
        if small is not None:
            return {"workflow_key": SMALL_BUG_WORKFLOW, "work_class": None, "chosen": "small",
                    "resolved": small}
    start = how_to_start(connection, project_id, has_repo=_has_repo(connection, project_id))
    resolved = None
    if start.get("resolved_key"):
        resolved = _definition(connection, project_id, str(start["resolved_key"])) or {
            "workflow_key": start["resolved_key"], "name": start.get("workflow_name"),
            "spec": {}}
    return {"workflow_key": start.get("workflow_key"), "work_class": start.get("work_class"),
            "chosen": "mapped" if start.get("work_class") and resolved else "default",
            "resolved": resolved}


# ── Helm's plan: the strip ──────────────────────────────────────────────────────────────────

def _cap(step: Mapping[str, Any]) -> str:
    binding = step.get("binding") if isinstance(step.get("binding"), dict) else {}
    return str(binding.get("capability") or step.get("capability") or "")


def _gated(step: Mapping[str, Any], prd_auto: bool) -> bool:
    """Whether a person is asked at this step (workflow_capabilities.stops_for_a_person, the one
    rule the catalogue card, the plan and the start preflight read)."""
    from ..deploy_policy import follows_policy
    from ..workflow_capabilities import CAPABILITY_KEYS, stops_for_a_person

    if str(step.get("kind") or "") == "decision":
        return True
    cap = _cap(step)
    approval = step.get("approval") if isinstance(step.get("approval"), dict) else {}
    if follows_policy(step):
        return False
    if cap not in CAPABILITY_KEYS:
        return approval.get("mode") == "manual"
    if approval.get("mode") == "manual" or cap in ("spec_review", "architecture", "ux_review"):
        return stops_for_a_person(cap, approval.get("mode"), prd_auto_approve=prd_auto)
    return False


def _who(step: Mapping[str, Any]) -> Optional[str]:
    from ..command_center import step_agent

    who = step_agent(step, {}, {})
    return who.get("role_key")


def _env_word(connection: Connection, project_id: str) -> str:
    from .health import env_label

    env = connection.execute(text(
        "SELECT environment FROM deployment_targets WHERE project_id = :p AND status = 'active' "
        "ORDER BY (lower(environment) IN ('production', 'prod')), created_at LIMIT 1"),
        {"p": project_id}).scalar()
    return env_label(env) if env else "Deploy"


def strip(connection: Connection, project_id: str, spec: Mapping[str, Any]
          ) -> list[dict[str, Any]]:
    """The workflow's steps as the plan strip's nodes, in its own order:
    {key, label, type: agent|you|todo, agent?, steps[]}."""
    from ..workflow_capabilities import prd_auto_approved
    from .work import _station_of  # noqa: SLF001 — THE station rule every row uses

    prd_auto = prd_auto_approved()
    roster = agents(connection, project_id)
    nodes: list[dict[str, Any]] = []

    def add(key: str, label: str, kind: str, step_id: str, agent: Optional[dict] = None) -> None:
        if nodes and nodes[-1]["key"] == key:
            nodes[-1]["steps"].append(step_id)
            if agent and not nodes[-1].get("agent"):
                nodes[-1]["agent"] = agent
            return
        node: dict[str, Any] = {"key": key, "label": label, "type": kind, "steps": [step_id]}
        if agent:
            node["agent"] = agent
        nodes.append(node)

    built = False
    for step in spec.get("steps") or []:
        if not isinstance(step, dict):
            continue
        sid, cap = str(step.get("id") or ""), _cap(step)
        station = _station_of(cap, str(step.get("kind") or ""))
        gated = _gated(step, prd_auto)
        if station == "ship":
            if cap in ("deploy", "redeploy"):
                if built:
                    _review_and_pr(nodes)
                add("ship", _env_word(connection, project_id), "you" if gated else "todo", sid)
            continue
        if station == "plan":
            add("plan", "Plan", "agent", sid, face(roster, _who(step)))
            if cap == "meeting" and not prd_auto:
                add("approve", "You approve", "you", sid)
            continue
        if gated:
            add("approve", "You approve", "you", sid)
            continue
        if station == "design":
            add("design", "Design", "agent", sid, face(roster, _who(step)))
        elif station == "build":
            built = True
            add("build", "Build", "todo", sid, face(roster, _who(step)))
        elif station == "review":
            add("review", "Review", "todo", sid, face(roster, _who(step)))
        elif station == "pr":
            add("pr", "PR", "todo", sid)
    if built:
        _review_and_pr(nodes)
    return nodes


def _review_and_pr(nodes: list[dict[str, Any]]) -> None:
    """A build reviews and opens a pull request itself (its review gates; its PR): a workflow
    with no review step still shows Review and PR after its Build, never "skipped"."""
    keys = [n["key"] for n in nodes]
    if "build" not in keys:
        return
    at = max(i for i, k in enumerate(keys) if k == "build") + 1
    while at < len(nodes) and nodes[at]["key"] == "review":
        at += 1
    if "review" not in keys:
        nodes.insert(at, {"key": "review", "label": "Review", "type": "todo", "steps": []})
        at += 1
    if "pr" not in keys:
        at = max(i for i, n in enumerate(nodes) if n["key"] in ("build", "review")) + 1
        nodes.insert(at, {"key": "pr", "label": "PR", "type": "todo", "steps": []})


# ── the estimates, from this project's history ──────────────────────────────────────────────

def history_minutes(connection: Connection, project_id: Optional[str], workflow_key: str
                    ) -> tuple[Optional[int], int]:
    """(median agent minutes to the PR, runs read) over the workflow's newest completed runs.
    `project_id` None reads the whole install's runs of the workflow."""
    values = _history_values(connection, project_id, workflow_key)
    if not values:
        return None, 0
    return max(1, int(round(median(values)))), len(values)


def _history_values(connection: Connection, project_id: Optional[str], workflow_key: str
                    ) -> list[float]:
    """Agent minutes to the PR of each of the workflow's newest completed runs (this project's,
    or the install's when `project_id` is None)."""
    runs = connection.execute(text(
        "SELECT r.id, r.workflow_version_id FROM workflow_runs r JOIN workflow_definitions d "
        "ON d.id = r.workflow_definition_id WHERE (CAST(:p AS TEXT) IS NULL OR r.project_id = :p) "
        "AND d.workflow_key = :k "
        "AND r.status = 'completed' AND COALESCE(r.mode, 'normal') <> 'test' "
        "ORDER BY r.completed_at DESC NULLS LAST, r.created_at DESC LIMIT :n"),
        {"p": project_id, "k": workflow_key, "n": HISTORY_RUNS}).mappings().all()
    if not runs:
        return []
    specs = {str(r["id"]): as_json(r["spec"], {}) or {} for r in connection.execute(text(
        "SELECT id, spec FROM workflow_versions WHERE id = ANY(:ids)"),
        {"ids": list({str(r["workflow_version_id"]) for r in runs})}).mappings()}
    steps = connection.execute(text(
        "SELECT DISTINCT ON (workflow_run_id, step_id) workflow_run_id, step_id, step_kind, "
        "decision_id, started_at, completed_at FROM workflow_step_runs "
        "WHERE workflow_run_id = ANY(:ids) AND status = 'succeeded' "
        "ORDER BY workflow_run_id, step_id, iteration DESC, created_at DESC"),
        {"ids": [str(r["id"]) for r in runs]}).mappings().all()
    caps_of = {}
    for r in runs:
        spec = specs.get(str(r["workflow_version_id"]), {})
        caps_of[str(r["id"])] = {str(s.get("id")): _cap(s) for s in spec.get("steps") or []
                                 if isinstance(s, dict)}
    per_run: dict[str, float] = {}
    for s in steps:
        rid = str(s["workflow_run_id"])
        cap = caps_of.get(rid, {}).get(str(s["step_id"]), "")
        if (s["step_kind"] == "decision" or s["decision_id"] or cap in _AFTER_THE_PR
                or not s["started_at"] or not s["completed_at"]):
            continue
        seconds = (s["completed_at"] - s["started_at"]).total_seconds()
        if seconds > 0:
            per_run[rid] = per_run.get(rid, 0.0) + seconds
    return [v / 60.0 for v in per_run.values() if v > 0]


def history_cost(connection: Connection, project_id: str, workflow_key: str
                 ) -> Optional[dict[str, Any]]:
    """{median_usd, runs, metered} from workflow_costs (what each completed run spent)."""
    try:
        from ..workflow_costs import workflow_costs

        with connection.begin_nested():
            found = workflow_costs(connection, project_id).get("costs", {}).get(workflow_key)
    except Exception:  # noqa: BLE001 — an estimate is a help, never a failed plan
        return None
    if not found or not found.get("runs"):
        return None
    return {"median_usd": found.get("median_usd"), "runs": found["runs"],
            "metered": found.get("metered"), "low_usd": found.get("low_usd"),
            "high_usd": found.get("high_usd")}


def round_minutes(minutes: Optional[int]) -> Optional[int]:
    """"≈ 25 min": to the nearest 5 from ten minutes on."""
    if not minutes:
        return None
    return minutes if minutes < 10 else int(round(minutes / 5.0)) * 5


#: Fewer finished runs than this and a median is one run's luck: the figure is shown as a range.
STEADY_RUNS = 3


def minutes_estimate(connection: Connection, project_id: str, workflow_key: str,
                     spec: Mapping[str, Any], *, for_a_new_project: bool = False
                     ) -> dict[str, Any]:
    """HOW LONG TO THE PR, CALIBRATED (first-run walk 2027-01-01: "≈ 140 min to PR" for a small
    three-part app, the steps' typical minutes summed, on an install whose runs take far less).

    The figure comes from what runs of this workflow really took, in this order:
      1. this project's finished runs (never for a new project: the project open now is not the
         one the work runs in, and its size says nothing about a new app),
      2. the install's finished runs of the same workflow (#670's "the install's when thin"),
      3. the steps' typical minutes, as an honest RANGE (start_project.minutes_range), never one
         confident number nobody measured.
    With fewer than STEADY_RUNS runs the history is a range too (low–high of what they took)."""
    from ..start_project import minutes_range, minutes_to_pr

    scopes: list[tuple[Optional[str], str]] = [] if for_a_new_project else [(project_id, "history")]
    for scope, basis in [*scopes, (None, "install_history")]:
        values = _history_values(connection, scope, workflow_key)
        if not values:
            continue
        mid = max(1, int(round(median(values))))
        if len(values) >= STEADY_RUNS:
            low, high = None, None
        else:
            low = round_minutes(max(1, int(min(values)))) or 1
            high = round_minutes(max(low + 1, int(round(max(values))))) or low + 1
            if low == high:
                low, high = minutes_range(mid)
        return {"minutes": round_minutes(mid), "minutes_basis": basis, "minutes_runs": len(values),
                "minutes_low": low, "minutes_high": high}
    typical = minutes_to_pr(dict(spec)) or None
    low, high = minutes_range(typical) if typical else (None, None)
    return {"minutes": round_minutes(typical), "minutes_basis": "typical" if typical else None,
            "minutes_runs": 0, "minutes_low": low, "minutes_high": high}


def estimate(connection: Connection, project_id: str, workflow_key: str,
             spec: Mapping[str, Any], *, for_a_new_project: bool = False) -> dict[str, Any]:
    timed = minutes_estimate(connection, project_id, workflow_key, spec,
                             for_a_new_project=for_a_new_project)
    cost = history_cost(connection, project_id, workflow_key)
    usd = cost.get("median_usd") if cost else None
    # THE START CARD'S RANGE (G10): low–high from the same history the median comes from; with
    # no history yet, the static pricing-table fallback (cost_estimates) still gives a range.
    low = cost.get("low_usd") if cost else None
    high = cost.get("high_usd") if cost else None
    range_basis = "history" if low is not None and high is not None else None
    if range_basis is None:
        try:
            from ..cost_estimates import pricing_fallback

            fb = pricing_fallback(model="")
            low = fb["low_usd_micros"] / 1_000_000
            high = fb["high_usd_micros"] / 1_000_000
            range_basis = "pricing_table"
        except Exception:  # noqa: BLE001 — an estimate is a help, never a failed plan
            low = high = None
    return {**timed,
            "usd": round(float(usd), 2) if usd is not None else None,
            "usd_basis": "history" if usd is not None else None,
            "usd_runs": cost["runs"] if cost else 0,
            "usd_low": round(float(low), 2) if low is not None else None,
            "usd_high": round(float(high), 2) if high is not None else None,
            "usd_range_basis": range_basis,
            "metered": bool(cost and cost.get("metered"))}


# ── the read: GET /v1/projects/{id}/work/plan ───────────────────────────────────────────────

#: What the old New build called each size (Quick · Small · Spec first · Major), kept on the
#: workflow it maps to so a person who knew the sizes finds them in the Workflow chip.
WAS_SIZE = {"fast_fix": "Quick", "minor_feature": "Small", "major_feature": "Spec first · Major"}


def steps(connection: Connection, project_id: str, spec: Mapping[str, Any],
          roster: Optional[Mapping[str, Any]] = None) -> list[dict[str, Any]]:
    """The workflow's REAL steps, in its own order, for the Workflow chip's numbered strip and
    its Steps list: {id, label, you (a person approves here), agent?}. Fan-out and join markers
    are not steps anyone does."""
    from ..command_center import is_marker_step
    from ..workflow_capabilities import CAPABILITIES, prd_auto_approved

    prd_auto = prd_auto_approved()
    roster = roster if roster is not None else agents(connection, project_id)
    out = []
    for step in spec.get("steps") or []:
        if not isinstance(step, dict) or is_marker_step(step):
            continue
        cap = _cap(step)
        found = CAPABILITIES.get(cap)
        label = (step.get("label") or step.get("name") or (found.label if found else "")
                 or str(step.get("id") or "").replace("_", " ").capitalize())
        who = _who(step)
        # The panel's PRD waits on a person while auto-approval is off (the strip's own rule).
        you = _gated(step, prd_auto) or (cap == "meeting" and not prd_auto)
        out.append({"id": str(step.get("id") or ""), "capability": cap, "label": str(label),
                    "you": you, **({"approve": _APPROVES.get(cap) or f"Approve {str(label).lower()}"}
                                   if you else {}),
                    **({"agent": face(roster, who)} if who else {})})
    return out


#: What a person approves at a step that waits on them, in their words.
_APPROVES = {"meeting": "the PRD", "spec_review": "the spec", "ux_review": "how it looks",
             "deploy": "the deploy", "redeploy": "the deploy", "release_approval": "the release",
             "merge": "merge PR"}


def starts_from_file(spec: Mapping[str, Any]) -> bool:
    """The workflow's start form asks for a file (input type "Start from a file")."""
    schema = (spec or {}).get("input_schema") or {}
    props = schema.get("properties") if isinstance(schema, dict) else None
    return isinstance(props, dict) and "start_from" in props


def options(connection: Connection, project_id: str, kind: str,
            with_steps: bool = False) -> list[dict[str, Any]]:
    """Every active product workflow this project can start, the kind's own first. With
    `with_steps`, each carries its step count, the steps a person approves, its estimate from
    this project's history and the old size it replaces (the Workflow chip's popover)."""
    from ..workflow_catalogue import CATALOGUE

    classes = {e["key"]: e.get("work_class") for e in CATALOGUE}
    fits = {"feature": ("feature.minor", "feature.major"), "ticket": ("feature.minor",
                                                                      "feature.major"),
            "bug": ("bugfix",)}[kind]
    rows = connection.execute(text(
        "SELECT d.workflow_key, d.name, d.description, v.spec FROM workflow_definitions d "
        "JOIN workflow_versions v ON v.id = d.active_version_id WHERE d.project_id = :p "
        "AND d.status = 'active' AND d.namespace = 'product' ORDER BY d.name"),
        {"p": project_id}).mappings().all()
    roster = agents(connection, project_id) if with_steps else None
    out = []
    for r in rows:
        work_class = classes.get(str(r["workflow_key"]))
        if work_class == "project.new":
            continue  # a new app is not work on this one
        spec = as_json(r["spec"], {}) or {}
        one = {"key": r["workflow_key"], "name": r["name"],
               "detail": r["description"] or "", "work_class": work_class,
               "fits": work_class in fits,
               # STARTS FROM A FILE ("Onboard a config file"): a brief cannot start it; New work
               # opens its own Start form (Original file · Target path · Title) instead.
               "starts_from_file": starts_from_file(spec)}
        if with_steps:
            listed = steps(connection, project_id, spec, roster)
            est = estimate(connection, project_id, str(r["workflow_key"]), spec)
            one.update({"steps": len(listed),
                        "approvals": [s.get("approve") or s["label"] for s in listed if s["you"]],
                        "minutes": est.get("minutes"), "usd": est.get("usd"),
                        "was": WAS_SIZE.get(str(r["workflow_key"]))})
        out.append(one)
    out.sort(key=lambda o: (not o["fits"], o["work_class"] == "any", o["name"]))
    return out


# ── the chips' defaults: the tracker, the targets, who is told ─────────────────────────────

def tracker(connection: Connection, project_id: str) -> Optional[dict[str, Any]]:
    """Where "create an issue" files it: the project's connected work tracker, else GitHub Issues
    on its repository through its GitHub connection. None when neither exists."""
    from ..work_orchestration import connected_tracker
    from .common import repos

    try:
        with connection.begin_nested():
            row = connected_tracker(connection, project_id)
    except Exception:  # noqa: BLE001 — no tracker table on an old engine: the repo's issues
        row = None
    if row is not None:
        config = row.get("configuration") or {}
        where = (f"{config.get('owner')}/{config.get('repo')}"
                 if config.get("owner") and config.get("repo") else
                 str(config.get("project_identifier") or config.get("project_key")
                     or config.get("project_id") or ""))
        return {"provider": str(row["provider_key"]), "name": str(row.get("display_name")
                                                                  or row["provider_key"]),
                "where": where, "connected": True}
    repo = next(iter(repos(connection, project_id)), None)
    if repo and str(repo["full_name"]).startswith("local_"):
        return None    # no GitHub Issues for a repository on this machine (BOSSAPP-918)
    if repo:
        return {"provider": "github_issues", "name": "GitHub", "where": repo["full_name"],
                "connected": False}
    return None


def create_issue(connection: Connection, project_id: str, *, title: str,
                 body: str) -> dict[str, Any]:
    """File the work as an issue (the Issue chip's "create"): {issue} or {error}."""
    from ..work_orchestration import connected_tracker, with_credential
    from ..work_tracker_adapters import get_adapter
    from .common import repos

    row = None
    try:
        with connection.begin_nested():
            row = connected_tracker(connection, project_id)
    except Exception:  # noqa: BLE001
        row = None
    if row is None:
        repo = next(iter(repos(connection, project_id)), None)
        if not repo or "/" not in repo["full_name"]:
            return {"error": "This project has no tracker and no repository to file it in."}
        owner, name = repo["full_name"].split("/", 1)
        row = {"provider_key": "github_issues", "configuration": {
            "owner": owner, "repo": name, "credential": "github_connection",
            "provider_key": "github_issues"}}
    try:
        config = with_credential(connection, project_id, dict(row["configuration"] or {}))
        made = get_adapter(str(row["provider_key"])).create_issue(
            config, title=title[:200], description_html=body.replace("\n", "<br>"),
            description_text=body)
    except Exception as exc:  # noqa: BLE001 — the work still starts; the issue is a mirror
        return {"error": f"The issue was not created ({type(exc).__name__})."}
    if made is None or not made.external_url:
        return {"error": "The tracker did not create the issue."}
    found = issue_of(source_url=made.external_url) or {
        "provider": str(row["provider_key"]), "label": made.external_key or "Issue",
        "external_url": made.external_url, "kind": "issue", "number": None}
    return {"issue": found}


def targets(connection: Connection, project_id: str) -> list[dict[str, Any]]:
    """Where the work deploys after merge: the project's active targets, staging first;
    production only with a person (the deploy step's gate)."""
    from .common import web_url
    from .health import env_label

    rows = connection.execute(text(
        "SELECT id, app_name, environment, domains, public_url FROM deployment_targets "
        "WHERE project_id = :p AND status = 'active' ORDER BY "
        "(lower(environment) IN ('production', 'prod')), environment, app_name"),
        {"p": project_id}).mappings().all()
    out = []
    for r in rows:
        domains = r["domains"] if isinstance(r["domains"], list) else []
        url = web_url(r["public_url"] or (domains[0] if domains else None)) or ""
        port = re.search(r":(\d{2,5})(?:/|$)", url)
        out.append({"id": r["id"], "label": env_label(r["environment"]),
                    "environment": r["environment"], "app": r["app_name"], "url": url,
                    "port": int(port.group(1)) if port else None,
                    "prod": is_production_environment(r["environment"])})
    return out


def tell(connection: Connection, project_id: str) -> dict[str, Any]:
    """Who hears when the work needs someone or its PR is ready: the project's own routes
    (Settings › Notifications), as names."""
    try:
        from .notify_routes import view as routes_view

        with connection.begin_nested():
            got = routes_view(connection, project_id)
    except Exception:  # noqa: BLE001 — no routes table: the console is told
        return {"routes": [{"event": "needs_you", "label": "Needs you", "words": "Console"},
                           {"event": "pr_ready", "label": "PR ready", "words": "Console"}]}
    out = []
    for row in got.get("routes") or []:
        if not isinstance(row, Mapping) or row.get("event") == "incidents":
            continue
        out.append({"event": row.get("event"), "label": row.get("label"),
                    "words": row.get("words") or "Console"})
    return {"routes": out}


def defaults(connection: Connection, project_id: str,
             workflow_spec: Any = None) -> dict[str, Any]:
    """The New work modal's other chips, from this project's own record."""
    found = targets(connection, project_id)
    staging = next((t for t in found if not t["prod"]), None)
    return {"tracker": tracker(connection, project_id), "targets": found,
            "target": staging["id"] if staging else None, "tell": tell(connection, project_id),
            "priority": "normal",
            "quality_bar": quality_bar(connection, project_id, workflow_spec)}


def quality_bar(connection: Connection, project_id: str, workflow_spec: Any = None
                ) -> dict[str, Any]:
    """New work's Quality chip (BOSSAPP-1362): the bar this work runs at before anyone picks
    one — the chosen WORKFLOW's effective bar over the project's (quality_bar.run_base, the same
    base start_run measures a run against) — and the presets in plain words. Below it needs
    settings:update."""
    from ...config import get_settings
    from .. import project_settings, quality_bar as qb

    try:
        with connection.begin_nested():
            bar = project_settings.effective(connection, project_id, get_settings(), qb.SETTING)
    except Exception:  # noqa: BLE001 — the chip still opens, on the default
        bar = None
    base = qb.run_base(workflow_spec if isinstance(workflow_spec, Mapping) else None, bar)
    view = qb.describe(base)
    return {"bar": view["bar"], "project_bar": qb.normalize(bar) or qb.DEFAULT,
            "always": view["always"],
            "presets": [{k: p[k] for k in ("key", "label", "line")} for p in view["presets"]]}


def plan(connection: Connection, project_id: str, kind: str = "feature",
         workflow_key: Optional[str] = None, detail: bool = False) -> dict[str, Any]:
    """Helm's plan for new work of `kind`: the workflow, its strip, the estimates and the
    workflows "change" offers. With `detail` (the New work modal), the workflow's real steps,
    each option's steps and estimate, and the other chips' defaults. Raises LookupError for an
    unknown picked workflow."""
    from ..workflow_catalogue import work_class_label

    kind = kind if kind in KINDS else "feature"
    chosen = choose(connection, project_id, kind, workflow_key)
    resolved = chosen["resolved"]
    roster = agents(connection, project_id)
    captain = face(roster, "engineering_captain")
    out: dict[str, Any] = {"kind": kind, "planner": captain, "workflow": None, "nodes": [],
                           "steps": [], "estimate": None,
                           "options": options(connection, project_id, kind, with_steps=detail)}
    spec = as_json((resolved or {}).get("spec"), {}) or {}
    if detail:
        out["defaults"] = defaults(connection, project_id, spec)
    if resolved is None:
        return out
    key = str(resolved["workflow_key"])
    out["workflow"] = {"key": key, "name": resolved.get("name") or key,
                       "chosen": chosen["chosen"],
                       "work_class": chosen.get("work_class"),
                       "why": ("you picked it" if chosen["chosen"] == "picked" else
                               "the small path for a bug: one build, no PRD panel"
                               if chosen["chosen"] == "small" else
                               f"this project's workflow for {work_class_label(chosen['work_class'])}"
                               if chosen.get("work_class") else "the default for a change"),
                       "href": href(project_id, area="delivery_workflows", tab="library", wf=key)}
    out["nodes"] = strip(connection, project_id, spec)
    out["steps"] = steps(connection, project_id, spec, roster)
    out["estimate"] = estimate(connection, project_id, key, spec)
    return out


#: The profiles a person picks when starting work (New work, Add project, Change it).
CHOOSABLE_PROFILES = ("lean", "balanced", "strict")


def chosen_profile(profile: Optional[str]) -> str:
    """The profile a person picked when starting work (BOSSAPP-1334): "" for none (the project's
    default applies), else one of CHOOSABLE_PROFILES; anything else is refused (ValueError)."""
    value = str(profile or "").strip().lower()
    if not value:
        return ""
    if value not in CHOOSABLE_PROFILES:
        raise ValueError(f"profile is one of {', '.join(CHOOSABLE_PROFILES)}")
    return value


class AnchorClosed(LookupError):
    """The app's change was closed without merging: New work does not reopen or build on it."""


def _lineage_newest_built(connection: Connection, project_id: str, root: str
                          ) -> Optional[str]:
    """The newest COMPLETED build of a lineage (the run a change continues: its spec, its title,
    its parent) — the same build the app-name path picks (templates.apply.resolve_app)."""
    return connection.execute(text(
        "SELECT id FROM code_task_runs WHERE project_id = :p "
        "AND (id = :root OR finalize_ctx->>'root_run_id' = :root) "
        "AND status IN ('completed', 'succeeded') ORDER BY created_at DESC LIMIT 1"),
        {"p": project_id, "root": root}).scalar()


def _change_state(connection: Connection, run: Mapping[str, Any]) -> Optional[str]:
    """open | merged | closed for the lineage's change (pr_merge.state: merged only from a merge
    on record); an approved-but-unmerged change is still open."""
    from .. import pr_merge

    decision: dict[str, Any] = {}
    if run.get("decision_id"):
        row = connection.execute(text("SELECT id, status FROM decisions WHERE id = :d"),
                                 {"d": run["decision_id"]}).mappings().first()
        if row:
            decision = dict(row)
            sha = pr_merge.merged_shas(connection, str(run["project_id"]), [str(row["id"])])
            if sha.get(str(row["id"])):
                decision["merged_sha"] = sha[str(row["id"])]
    state = pr_merge.state(run, decision)
    if state is None:
        return None
    return state if state in (pr_merge.MERGED, pr_merge.CLOSED) else "open"


def _declares_an_app(run: Mapping[str, Any]) -> bool:
    """A build that SAYS it makes an app: a person's new-app door (app_scope.NEW_APP_KEY) or a
    benchmark app (its own recorded identity)."""
    from ..app_scope import declared_new_app

    fctx = _as_mapping(run.get("finalize_ctx"))
    bench = fctx.get("qa_benchmark")
    return declared_new_app(fctx) or bool(isinstance(bench, Mapping) and bench.get("id"))


def _as_mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, Mapping) else {}


def _repo_of(run: Mapping[str, Any]) -> str:
    spec = _as_mapping(run.get("spec"))
    return f"{str(spec.get('owner') or '').lower()}/{str(spec.get('repo') or '').lower()}"


def _project_title(connection: Connection, project_id: str) -> str:
    if not hasattr(connection, "execute"):
        return ""          # a duck-typed run reader (engine tests) has no projects table
    return str(connection.execute(text("SELECT name FROM projects WHERE id = :p"),
                                  {"p": project_id}).scalar() or "").strip()


def _root_of(run: Mapping[str, Any]) -> str:
    return str(_as_mapping(run.get("finalize_ctx")).get("root_run_id") or run.get("id") or "")


def first_lineages(connection: Connection, project_id: str) -> dict[str, str]:
    """{owner/repo: the root run of the FIRST lineage built in that repository} over ALL the
    project's non-internal builds, whatever their status — never only the newest window, where a
    busy project's oldest visible run is a dependency bump, not its app (review of #480)."""
    from ..code_task_service import _internal_run_prefixes, is_internal_run

    if hasattr(connection, "list_runs"):        # a duck-typed run reader (engine tests)
        runs = [r for r in connection.list_runs(project_id, 1_000_000) if not is_internal_run(r)]
        out: dict[str, str] = {}
        for run in reversed(runs):              # newest first: the last one seen is the oldest
            out.setdefault(_repo_of(run), _root_of(run))
        return out
    params: dict[str, Any] = {"p": project_id}
    clauses = []
    for i, prefix in enumerate(_internal_run_prefixes()):
        clauses.append(f"lower(coalesce(title, '')) NOT LIKE :pre{i}")
        params[f"pre{i}"] = f"{prefix}%"
    rows = connection.execute(text(
        "SELECT DISTINCT ON (repo_key) repo_key, root FROM ("
        " SELECT lower(coalesce(spec->>'owner', '')) || '/' || lower(coalesce(spec->>'repo', ''))"
        "   AS repo_key, COALESCE(finalize_ctx->>'root_run_id', id) AS root, created_at, id"
        " FROM code_task_runs WHERE project_id = :p"
        + "".join(f" AND {c}" for c in clauses) +
        ") firsts ORDER BY repo_key, created_at ASC, id ASC"), params).mappings().all()
    return {str(r["repo_key"]): str(r["root"]) for r in rows}


def _lineage_head(connection: Connection, project_id: str, root: str) -> Optional[dict[str, Any]]:
    """The run New work builds onto for a lineage: its newest finished build, else its newest."""
    if hasattr(connection, "list_runs"):
        mine = [r for r in connection.list_runs(project_id, 1_000_000) if _root_of(r) == root]
        done = [r for r in mine if str(r.get("status") or "") in ("completed", "succeeded")]
        return dict((done or mine)[0]) if (done or mine) else None
    from ..run_payload import lean_finalize_ctx

    row = connection.execute(text(
        "SELECT id, project_id, title, status, spec, " + lean_finalize_ctx() + ", created_at "
        "FROM code_task_runs WHERE project_id = :p AND (id = :r OR finalize_ctx->>'root_run_id' = :r) "
        "ORDER BY (status IN ('completed', 'succeeded')) DESC, created_at DESC LIMIT 1"),
        {"p": project_id, "r": root}).mappings().first()
    return dict(row) if row else None


def app_choices(connection: Connection, project_id: str) -> list[dict[str, str]]:
    """THE PROJECT'S REAL APPS, newest first: {run_id, app}, run_id being the run New work builds
    onto (the lineage's newest finished build, else its newest).

    A LINEAGE IS NOT AN APP BY BEING A LINEAGE (UI walk 2026-12-07, P-1: HelpDesk's New work
    listed "Open draft PR bumping esbuild" and "Start the dependencycve workflow to…" as five
    apps and held Start). An app is
      * the FIRST lineage built in each repository of the project (`first_lineages`, over every
        build ever, not the window), even while its builds have all failed; or
      * a lineage a person declared a NEW app (New work › Create a new app, a template's New
        app, a launch into an existing project: app_scope.NEW_APP_KEY) with a finished build,
        or a benchmark app.
    Every other lineage is a CHANGE to its repository's app (a dependency bump, a fast fix, an
    agent's task) and is never offered. Every new-app door declares itself (since 2026-11-27);
    an OLDER undeclared second app in the same repository is not offered either — its own page
    still names its build (`app=`), which app_anchor takes.

    When the project has exactly one app it is called by the PROJECT'S name ("Change HelpDesk
    onto main"), never a run's sentence. Groups are read the way every app view reads them
    (factory_view.group_into_apps over the non-internal window)."""
    from ..code_task_service import is_internal_run, list_code_task_runs
    from ..factory_view import FLOOR_RUNS, app_name, group_into_apps

    runs = [r for r in list_code_task_runs(connection, project_id, FLOOR_RUNS,
                                           exclude_internal=True) if not is_internal_run(r)]
    firsts = set(first_lineages(connection, project_id).values())
    found: set[str] = set()
    kept: list[tuple[bool, Mapping[str, Any]]] = []
    for group in group_into_apps(runs):
        roots = {_root_of(r) for r in group}
        first = bool(roots & firsts)
        built = [r for r in group if str(r.get("status") or "") in ("completed", "succeeded")]
        if first:
            found |= roots & firsts
            kept.append((True, built[0] if built else group[0]))
        elif built and any(_declares_an_app(r) for r in group):
            kept.append((False, built[0]))
    for root in sorted(firsts - found):        # a first app older than the window
        head = _lineage_head(connection, project_id, root)
        if head is not None:
            kept.append((True, head))
    title = _project_title(connection, project_id) if len(kept) == 1 else ""
    return [{"run_id": str(run["id"]), "app": title if title and first else app_name(run)}
            for first, run in kept]


def work_anchor(connection: Connection, project_id: str, app: Optional[str],
                *, new_app: bool = False, infer: bool = True) -> Optional[dict[str, Any]]:
    """The app New work builds onto: the named app (app_anchor), none for an explicit new app,
    and with nothing named, when `infer` (the New work modal, its plan): the project's only
    app, else a ValueError asking which — never a silent fresh build beside the app it was
    meant to change. Without `infer` nothing named stays a fresh build, as every other caller
    of POST …/work (chat cards, roadmap, onboarding, agents) has always had it."""
    if new_app:
        if (app or "").strip():
            raise ValueError("Choose an existing app or create a new app, not both.")
        return None
    handle = (app or "").strip()
    if not handle and not infer:
        return None
    if not handle:
        choices = app_choices(connection, project_id)
        if len(choices) > 1:
            raise AppChoiceNeeded(choices, "Pick one under Application in New work, or pick "
                                           "Create a new app.")
        if not choices:
            return None
        try:
            return app_anchor(connection, project_id, choices[0]["run_id"])
        except AnchorClosed:
            # THE ONLY APP'S CHANGE WAS CLOSED: nobody named it, so there is no change to refuse
            # building onto — the work is a change to the project's branch (Start stays open).
            return None
    return app_anchor(connection, project_id, handle)


class AppChoiceNeeded(ValueError):
    """Nothing named the app and the project has several: BOSS asks (Choose an application /
    Create a new app) — never a quiet fresh build on the default branch beside them (RCA #9)."""

    def __init__(self, choices: list[dict[str, str]], ask: str) -> None:
        self.choices = choices
        names = ", ".join(choice.get("app") or choice["run_id"] for choice in choices[:3])
        more = f" and {len(choices) - 3} more" if len(choices) > 3 else ""
        super().__init__(f"This project has {len(choices)} apps ({names}{more}). {ask}")


def require_app_choice(connection: Connection, project_id: str, ask: str) -> None:
    """Raise AppChoiceNeeded when a build that names no app would start beside SEVERAL apps.
    The agent's create_code_task (MCP, Ask BOSS) asks this, with its own words for how to name
    the app; New work asks it through work_anchor."""
    choices = app_choices(connection, project_id)
    if len(choices) > 1:
        raise AppChoiceNeeded(choices, ask)


def build_mode(connection: Connection, project_id: str, run_id: str) -> Optional[dict[str, Any]]:
    """WHICH CHANGE a build onto an existing app's build continues — the one answer every door
    that names a build asks (New work's app, Repair from preview's build, the agent's
    extends_run_id / preview_id / task): app_anchor's `mode` — `continue` the lineage's open
    change on its branch, `new_change` from the default branch when that change was merged.
    None (the build continues the lineage's branch, as before) when the change was closed
    without merging — only New work's modal refuses that, offering Create a new app — or the
    run is not this project's. Only the mode and branch are read; the build continues the run
    the door named."""
    try:
        return app_anchor(connection, project_id, run_id)
    except LookupError:      # AnchorClosed included
        return None


def app_anchor(connection: Connection, project_id: str, app: Optional[str]
               ) -> Optional[dict[str, Any]]:
    """THE APP NEW WORK BUILDS ONTO (AR-20): every "+ Add a feature" door names the app (`app=`,
    a build's run id or the app's key), and New work then builds onto THAT app's lineage — its
    branch and its open pull request, as the build page's Change it does — instead of a fresh
    build on the default branch. None when no app is named; LookupError when the name is no app
    of this project (never a silent fall-back to main).

    Either handle lands on the lineage's NEWEST COMPLETED build (a run id of an older or failed
    attempt included), so the change's parent, spec and title are the app's latest.

    WHICH CHANGE (pr_state): `open` (or no change yet) continues the lineage branch and its open
    change (`mode: continue`); `merged` starts a NEW change for the app from the default branch
    (`mode: new_change`, `branch` is that base) — the merged branch is history, not a place to
    push; `closed` without merging is refused (AnchorClosed) rather than built on.

    {run_id, app, branch, pr_number, pr_url, pr_state, mode}."""
    from ..code_task_service import load_code_task_run, work_branch_for
    from ..factory_view import app_name

    handle = (app or "").strip()
    if not handle:
        return None
    run: Optional[dict[str, Any]] = None
    if handle.startswith("crun_"):
        run = load_code_task_run(connection, handle)
        if run is None or str(run.get("project_id")) != project_id:
            raise LookupError("that app is not in this project")
        root = str((run.get("finalize_ctx") or {}).get("root_run_id") or run["id"])
        newest = _lineage_newest_built(connection, project_id, root)
        if newest and newest != run["id"]:
            run = load_code_task_run(connection, newest) or run
    else:
        from ...templates.apply import TemplateError, resolve_app

        try:
            found = resolve_app(connection, project_id, app_key=handle)
        except TemplateError:
            raise LookupError("no app by that name has a finished build in this project") from None
        run = load_code_task_run(connection, found["run_id"])
        if run is None:
            raise LookupError("no app by that name has a finished build in this project")
    fctx = run.get("finalize_ctx") or {}
    root = str(fctx.get("root_run_id") or run["id"])
    pr_id = connection.execute(text(
        "SELECT id FROM code_task_runs "
        "WHERE project_id = :p AND (id = :root OR finalize_ctx->>'root_run_id' = :root) "
        "AND pull_request_url IS NOT NULL ORDER BY created_at DESC LIMIT 1"),
        {"p": project_id, "root": root}).scalar()
    pr = load_code_task_run(connection, pr_id) if pr_id else None
    number = (pr or {}).get("pull_request_number")
    if number is None and pr and pr.get("pull_request_url"):
        tail = re.search(r"/(\d+)/?$", str(pr["pull_request_url"]))
        number = int(tail.group(1)) if tail else None
    state = _change_state(connection, pr) if pr else None
    name = app_name(run)
    if state == "closed":
        raise AnchorClosed(
            f"{name}'s change #{number or ''} was closed without merging, so there is no open "
            "change to build onto. Reopen it, or start the work as a new app.".replace(" # ", " "))
    if state == "merged":
        root_run = load_code_task_run(connection, root) or run
        base = str(((root_run.get("spec") or {}).get("base_branch")) or "").strip()
        if not base or base.startswith("boss/code/"):
            base = "main"
        branch, mode = base, "new_change"
    else:
        branch, mode = work_branch_for(run), "continue"
    return {"run_id": run["id"], "app": name, "branch": branch,
            "pr_number": number, "pr_url": (pr or {}).get("pull_request_url"),
            "pr_state": state, "mode": mode}


__all__ = ["CHOOSABLE_PROFILES", "KINDS", "WAS_SIZE", "AnchorClosed", "AppChoiceNeeded", "app_anchor",
           "build_mode", "require_app_choice", "chosen_profile", "choose", "create_issue", "defaults", "estimate",
           "issue_of", "options", "plan", "round_minutes", "starts_from_file", "steps", "strip", "targets", "tell",
           "ticket_link", "ticket_title", "tracker"]
