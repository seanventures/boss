"""Projects list (contract §1) and the project Overview (contract §2).

Stage: where the project is on its journey (onboarding → ready → backlog → working → staging →
production). A stage is REACHED when BOSS has the record of it (an onboarding run finished, a
proposed backlog, a piece of work, a healthy non-production deploy, a healthy production
deploy); the CURRENT stage is `working` while work is moving and otherwise the furthest reached.
Needs you is decision_actions.waiting_on_operator — the one reader every surface uses — plus the
onboarding agent's "only you can do this" items.
"""
from __future__ import annotations

from ..production import is_production_environment

from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

from .. import build_failure
from . import captain as captain_service
from . import demo_logins as demo
from . import onboarding as onboarding_service
from . import work as work_service
from .common import (LIVE_RUN, web_url, STAGE_LABELS, STAGES, STATUS_LABELS, agents, avatar_of, face, href,
                     change_ref,
                     initials, iso, pr_number, project_href, repos, require_project, short_day,
                     words)
from .health import environments as health_environments
from .health import worst



# ── the journey ─────────────────────────────────────────────────────────────────────────────

def reached(*, onboarded: bool, backlog: bool, worked: bool, staging: bool, production: bool,
            onboarding_running: bool) -> dict[str, bool]:
    # ONE SOURCE OF TRUTH for "Onboarded" (PX-15): done only when onboarding finished or the
    # project has had work; while a run moves it is the current stage; otherwise not started.
    return {"onboarding": onboarded and not onboarding_running,
            "_onboarding_running": onboarding_running,
            "ready": onboarded and not onboarding_running,
            "backlog": backlog, "working": worked, "staging": staging, "production": production}


def stage_of(got: Mapping[str, bool], *, active: bool) -> str:
    if active:
        return "working"
    furthest = "onboarding"
    for key in STAGES:
        if got.get(key):
            furthest = key
    return furthest


def status_label_of(stage: str, items: Iterable[Mapping[str, Any]]) -> str:
    """THE HEADER'S STATUS (UI walk 2026-12-08, N-7): the stage's label, except that "Working"
    is said only while a run or build really moves — by the one status every row shows
    (`shown`, work.settle). A project whose work only waits on a person says "Waiting on you";
    only stalled runs, "Stalled"; nothing moving (failed, done), "Idle". Planned and ticket
    rows (no `shown`) never make it Working."""
    label = STATUS_LABELS[stage]
    if stage != "working":
        return label
    keys = {str((w.get("shown") or {}).get("key") or "") for w in items
            if isinstance(w, Mapping) and w.get("source") != "onboarding"}
    if "running" in keys:
        return label
    if "waiting" in keys:
        return "Waiting on you"
    if "stalled" in keys:
        return "Stalled"
    return "Idle"


def journey(project_id: str, got: Mapping[str, bool], stage: str, *, needs_you: int = 0,
            subs: Optional[Mapping[str, str]] = None, details: Optional[Mapping[str, str]] = None,
            prod_waits: bool = False, active: bool = True,
            ats: Optional[Mapping[str, str]] = None) -> list[dict[str, Any]]:
    """The six stages. The current one is `now` (teal, pulsing) — work waiting on a person is
    said in its sub and the Needs-you card, not by locking the Working node; Production is
    `waiting` (amber, "needs you") whenever it waits on a person (staging is live, no prod
    host yet). `detail` is the node's tooltip in words."""
    out = []
    for key in STAGES:
        if key == stage == "onboarding" and not got.get("_onboarding_running", True) \
                and not got.get("onboarding"):
            state = "todo"
        elif key == stage and (active or not got.get(key)):
            # `now` pulses: only while something moves (work running or waiting on a person, an
            # onboarding pass). A quiet project's furthest stage is done, not live.
            state = "now"
        elif got.get(key):
            state = "done"
        elif key == "production" and prod_waits:
            state = "waiting"
        elif key == "ready" and got.get("onboarding"):
            # Onboarded, but a Ready row is still open (one only a person can do): amber, never
            # a tick and never "not started".
            state = "waiting"
        else:
            state = "todo"
        not_started = key == "onboarding" and state == "todo"
        # `at`: the moment a done node happened, for the console to say in the viewer's zone
        # (its sub is that day; "{day}" in its detail is replaced by it).
        at = (ats or {}).get(key) if state == "done" else None
        out.append({"key": key, "label": STAGE_LABELS[key], "state": state, "at": at or None,
                    "sub": "Not started" if not_started else (subs or {}).get(key) or "",
                    "detail": ("Onboarding hasn't run yet: start it and Helm reads the repo"
                               if not_started else ((details or {}).get(key) or "").replace(
                                   "{day}" if at else " {day}", "{day}" if at else "")),
                    "href": project_href(project_id, tab=_TAB_OF.get(key, "overview"),
                                         drawer=f"stage:{key}")})
    return out


_TAB_OF = {"onboarding": "overview", "ready": "overview", "backlog": "roadmap",
           "working": "work", "staging": "deployments", "production": "deployments"}


def journey_subs(connection: Connection, project: Mapping[str, Any], items: list[dict[str, Any]],
                 envs: list[dict[str, Any]], onboarding: Mapping[str, Any],
                 waiting: list[dict[str, Any]]) -> tuple[dict[str, str], dict[str, str], bool]:
    """Each node's few words (screen 04: "Nov 2", "6/6", "7 of 12", "3 merged", "2h ago",
    "needs you") and its tooltip, all from the record; and whether production waits on a person."""
    from .common import age

    project_id = str(project["id"])
    # ONE TRUTH with the Onboarding page (tester 04-02/03): "Ready" counts the Ready card's rows
    # (6 of 6 there, 6/6 here — never the whole 7-item checklist), and "Onboarded" is the day
    # the onboarding run finished, not the day the project was made.
    checklist = onboarding.get("ready") or onboarding.get("checklist") or []
    done = sum(1 for c in checklist if c.get("state") in ("done", "skipped"))
    # ONE COUNT (onboarding.backlog_counts): the Roadmap's open + accepted recommendations; a
    # candidate onboarding proposed IS one of them, so it is never counted twice.
    counts = onboarding_service.backlog_counts(connection, project_id)
    proposed, accepted = counts["total"], counts["accepted"]
    merged = int(connection.execute(text(
        "SELECT count(DISTINCT finalize_ctx->'merge'->>'sha') FROM code_task_runs "
        "WHERE project_id = :p AND COALESCE(finalize_ctx->'merge'->>'sha', '') <> ''"),
        {"p": project_id}).scalar() or 0)
    running = sum(1 for w in items if w["state"] == "running" and w["source"] != "onboarding")
    # WORK waiting on a person (04-05): a decision on a piece of work (its card names the work);
    # a setup card ("Pick a prod host") and onboarding's "only you" rows are not work.
    people = [n for n in waiting if n.get("work_id") and not str(n.get("id", "")).startswith("onb:")]

    def newest(prod: bool) -> Optional[datetime]:
        at = [e.get("deployed_at") for e in envs if (is_production_environment(e["key"])) == prod
              and e.get("deployed_at")]
        if not at:
            return None
        return max(datetime.fromisoformat(str(a)) if isinstance(a, str) else a for a in at)

    staged, shipped = newest(False), newest(True)
    prod_waits = staged is not None and shipped is None
    def _when(v: Any) -> Any:
        if isinstance(v, str):
            try:
                return datetime.fromisoformat(v.replace("Z", "+00:00"))
            except ValueError:
                return None
        return v

    # THE VIEWER'S DAY (04-02): the moment is sent (`at`) and the console writes it in the
    # viewer's zone; the server never writes a day ("Nov 7" in UTC read a day late in Sydney).
    onboarded_at = iso(_when(onboarding.get("finished_at") or onboarding.get("started_at"))
                       or project["created_at"]) or ""
    subs = {"onboarding": "",
            "ready": f"{done}/{len(checklist)}" if checklist else "",
            "backlog": onboarding_service.backlog_words(counts),
            "working": (f"{merged} merged" if merged else f"{running} running" if running
                        else f"{len(people)} need you" if people else ""),
            "staging": f"{age(staged)} ago" if staged else "",
            "production": f"{age(shipped)} ago" if shipped else
            ("needs you" if prod_waits else "Set up")}
    stack = ((onboarding.get("discover") or {}).get("nodes") or [])
    found = ", ".join(str(n.get("sub")) for n in stack if n.get("sub"))[:80]
    working = ", ".join(x for x in (f"{merged} merged" if merged else "",
                                    f"{running} building" if running else "",
                                    f"{len(people)} waiting on you" if people else "") if x)
    details = {
        "onboarding": ("Onboarded {day}" if onboarded_at else "Onboarded")
                      + (f" — {found}" if found else ""),
        "ready": (f"Ready for work: {done} of {len(checklist)} checks" if checklist
                  else "Ready for work"),
        "backlog": (f"Backlog: {proposed} items proposed, you accepted {accepted}" if proposed
                    else "No backlog ranked yet"),
        "working": f"Working: {working}" if working else "No work yet",
        "staging": (f"Staging last deployed {age(staged)} ago" if staged
                    else "Staging deploys after the first merge"),
        "production": ("Production needs a person: pick a host, then approve" if prod_waits
                       else f"Production last deployed {age(shipped)} ago" if shipped
                       else "Production is set up once staging is live"),
    }
    return subs, details, prod_waits, {"onboarding": onboarded_at}


# ── needs you ───────────────────────────────────────────────────────────────────────────────

def _decision_kind(decision: Mapping[str, Any]) -> str:
    from .needs import decision_kind

    return decision_kind(decision)


def needs_you(connection: Connection, project_id: str, work_items: list[dict[str, Any]],
              onboarding: Optional[Mapping[str, Any]] = None) -> list[dict[str, Any]]:
    """Needs you in words (needs.cards): labels and mini flows from each decision's data."""
    from .needs import cards

    return cards(connection, project_id, work_items, onboarding)


def still_answerable(connection: Connection, project_id: str, *, now: Any = None
                     ) -> Optional[dict[str, Any]]:
    """Needs you's "N older · waiting since …" line (needs.still_answerable)."""
    from .needs import still_answerable as line

    return line(connection, project_id, now=now)


# ── tiles ───────────────────────────────────────────────────────────────────────────────────

def cost_weeks(connection: Connection, project_ids: Iterable[str], now: datetime
               ) -> dict[str, dict[str, Any]]:
    """Each project's week of spend (the Overview's cost tile, every Projects card): the last 7
    days' money one day at a time, the 7 days before as one window (the delta), the week cap
    and the plan's list price, in FIVE statements for any number of projects. The money is
    ledger_spend's, window by window (included_spend.ledger_money_windows); nothing is kept in
    the process (a per-process day cache was here: stateless API rule)."""
    from ..included_spend import ledger_money_windows

    ids = list(dict.fromkeys(str(p) for p in project_ids if p))
    if not ids:
        return {}
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    days = [day0 - timedelta(days=i) for i in range(6, -1, -1)]
    before_start = days[0] - timedelta(days=7)
    money = ledger_money_windows(connection, ids, [before_start, *days])
    policies = {str(r["scope_id"]): r for r in connection.execute(text(
        "SELECT DISTINCT ON (scope_id) scope_id, daily_cap_usd_micros, monthly_cap_usd_micros "
        "FROM budget_policies WHERE scope_type = 'project' AND scope_id = ANY(:ids) "
        "ORDER BY scope_id, created_at DESC"), {"ids": ids}).mappings()}
    # ON A SUBSCRIPTION the week costs no money, but the work still has a list price: say so
    # ("On subscription · ≈ $57.55 at list price"), never a bare $0.00 (PX-10). Last week's
    # list price (the subscription delta, 04-15) is the same read's window before.
    included: dict[str, list[float]] = {pid: [0.0] * 7 for pid in ids}
    list_before: dict[str, float] = {}
    for r in connection.execute(text(
            "SELECT project_id AS p, date_trunc('day', created_at) AS d, "
            "sum(cost_usd_micros) AS m FROM llm_calls "
            "WHERE project_id = ANY(:ids) AND included_in_subscription AND created_at >= :a "
            "GROUP BY 1, 2"), {"ids": ids, "a": before_start}).mappings():
        at = r["d"] if r["d"].tzinfo else r["d"].replace(tzinfo=timezone.utc)
        m = float(r["m"] or 0) / 1_000_000
        i = (at.date() - days[0].date()).days
        if 0 <= i < 7:
            included[str(r["p"])][i] += round(m, 2)
        elif at < days[0]:
            list_before[str(r["p"])] = list_before.get(str(r["p"]), 0.0) + m
    out: dict[str, dict[str, Any]] = {}
    for pid in ids:
        windows = [w / 1_000_000 for w in money.get(pid) or [0] * 8]
        series = [round(v, 2) for v in windows[1:]]
        week = round(sum(series), 2)
        before = windows[0]
        delta = round((week - before) * 100.0 / before) if before > 0 else None
        policy = policies.get(pid)
        cap = None
        if policy:
            daily = int(policy["daily_cap_usd_micros"] or 0)
            monthly = int(policy["monthly_cap_usd_micros"] or 0)
            micros = daily * 7 if daily else (monthly * 7 // 30 if monthly else 0)
            cap = round(micros / 1_000_000, 2) if micros else None
        inc = included[pid]
        on_plan = week == 0 and sum(inc) > 0
        list_delta = None
        if on_plan:
            prior = list_before.get(pid, 0.0)
            list_delta = round((sum(inc) - prior) * 100.0 / prior) if prior > 0 else None
        out[pid] = {
            "usd": week, "delta_pct": delta, "cap_usd": cap, "series": series,
            # "first week": nothing was spent last week, so there is no % to compare with.
            "first_week": (before <= 0 and week > 0) if not on_plan else list_delta is None,
            "list_delta_pct": list_delta,
            "cap_pct": (round(week * 100.0 / cap) if cap else None),
            "on_subscription": on_plan,
            "list_usd": round(sum(inc), 2) if sum(inc) else None,
            "list_series": [round(v, 2) for v in inc],
            "href": href(pid, area="budget", tab="limits")}
    return out


def _cost_week(connection: Connection, project_id: str, now: datetime) -> dict[str, Any]:
    """One project's week of spend (cost_weeks for one id)."""
    return cost_weeks(connection, [project_id], now)[str(project_id)]


POLISHING_WORDS = "BOSS is polishing (follow-up)"


def polishing(item: dict[str, Any]) -> bool:
    """The work's running attempt is BOSS's automatic follow-up (its own attempts list, newest
    first: a "Follow-up N · …" label, project_experience.work.label_attempts)."""
    attempts = item.get("attempts") or []
    newest = attempts[0] if attempts and isinstance(attempts[0], dict) else None
    return bool(newest) and (newest.get("kind") == "followup"
                             or str(newest.get("label") or "").startswith("Follow-up"))


def tiles(project_id: str, items: list[dict[str, Any]], envs: list[dict[str, Any]],
          cost: dict[str, Any]) -> dict[str, Any]:
    by_state = work_service.counts(items)
    open_count = sum(by_state[k] for k in ("running", "stalled", "needs_you", "planned"))
    running = [w for w in items if w["state"] == "running"]
    # The tile's "now" is the build moving, before the onboarding agent's own pass.
    running.sort(key=lambda w: w["source"] == "onboarding")
    current = None
    if running:
        w = running[0]
        live = [s for s in w["stages"] if s["state"] != "skipped"]
        done = sum(1 for s in live if s["state"] == "done")
        now_stage = next((st for st in live if st["state"] == "now"), None)
        doing = {"plan": "Planning", "design": "Designing", "build": "Building",
                 "review": "Reviewing", "pr": "Opening PR", "ship": "Shipping"}.get(
            str((now_stage or {}).get("key")), "Working")
        if polishing(w):
            # ONLY BOSS'S OWN FOLLOW-UP IS RUNNING (e2e recipe-box): the change is in; BOSS is
            # tidying what review left — never "Building" as if the work were not done.
            doing = POLISHING_WORDS
        current = {"id": w["id"], "label": w["label"], "progress": [done, len(live)],
                   "sub": f"{doing} · {w['age']}" if w.get("age") else doing,
                   "polishing": polishing(w),
                   "agent": (w.get("agents") or [None])[0], "href": w["href"]}
    staging = next((e for e in envs if str(e["key"]).lower() in ("staging", "stage")), None) or \
        next((e for e in envs if not is_production_environment(e["key"])), None)
    return {
        "open_work": {"count": open_count, "by_state": by_state,
                      "href": project_href(project_id, tab="work")},
        "running": {"count": len(running), "current": current,
                    "href": project_href(project_id, tab="work") + "&state=running"},
        "staging": ({"health": staging["health"], "health_reason": staging.get("health_reason"),
                     "uptime_pct": staging["uptime_pct"], "window": staging.get("window"),
                     "p95_ms": staging["p95_ms"], "p95_source": staging.get("p95_source"),
                     "series": staging["series"]["latency"],
                     "label": staging["label"], "url": staging.get("url"),
                     "deploy": staging.get("deploy"),
                     "href": project_href(project_id, tab="health")}
                    if staging else {"health": "unknown", "uptime_pct": None, "p95_ms": None,
                                     "series": [], "label": "Staging", "url": None,
                                     "href": project_href(project_id, tab="deployments")}),
        "cost_week": cost,
    }


# ── what's next and the week ────────────────────────────────────────────────────────────────

def next_items(connection: Connection, project_id: str, onboarding: Mapping[str, Any],
               limit: int = 3) -> list[dict[str, Any]]:
    """WHAT'S NEXT: the top `limit` of the ranked backlog — open roadmap recommendations by
    score, then the onboarding agent's ranked candidates — each with its Accept (the roadmap's
    accept route, or THE start door with its body)."""
    from .onboarding import readable
    from .titles import short_title

    # Accepted first (the Roadmap's Next lane, "Feature · accepted" with a Next tag), then the
    # open ones by score, each with its Accept.
    out: list[dict[str, Any]] = []
    # THE PLAN'S NEXT LANE, ONE SOURCE (04-36/07-03): what a person accepted and nothing has
    # started yet, in Marshal's rank (plan._planned — the Roadmap's Next and the Work tab's
    # Planned read the same rows). An accepted item never shows here again with an Accept.
    from .plan import _planned

    for p in [p for p in _planned(connection, project_id) if p["lane"] == "next"][:limit]:
        out.append({"id": p["id"], "label": p["label"], "detail": p["why"] or p["title"],
                    "why": p["why"], "kind": p["rec_kind"], "source": "roadmap", "state": "next",
                    "accepted": True, "href": p["href"], "accept": None,
                    "external_url": p.get("external_url")})
    recs = connection.execute(text(
        "SELECT work_item_id, title, why, kind, detector, facts->>'why_short' AS short, "
        "facts->>'external_url' AS url FROM ambient_recommendations "
        "WHERE project_id = :p AND status = 'open' ORDER BY score DESC LIMIT :n"),
        {"p": project_id, "n": limit}).mappings().all()

    recs = [{**r, "title": readable(r["title"], r["why"])[0],
             "why": readable(r["title"], r["why"])[1]} for r in recs]
    out += [{"id": r["work_item_id"], "label": short_title(r["title"], limit=5),
            "detail": r["why"] or r["title"], "why": r["short"] or r["why"], "kind": r["kind"],
            "source": "onboarding" if r["detector"] == "onboarding" else "roadmap",
            "state": "proposed" if r["detector"] == "onboarding" else "next",
            "external_url": r["url"],
            "href": project_href(project_id, tab="roadmap", drawer=f"rec:{r['work_item_id']}"),
            "accept": {"href": f"/v1/ambient/roadmap/{r['work_item_id']}/accept", "method": "POST",
                       "body": {"as": "ticket", "project_id": project_id}}} for r in recs]
    out = out[:limit]
    # ONE SOURCE: onboarding's proposals ARE open recommendations (onboarding._propose_on_roadmap)
    # and came in above. A candidate of an older run that never became one is accepted the same
    # way — onto Roadmap › Next — never started from here.
    have = {o_["id"] for o_ in out}
    for c in (onboarding.get("backlog") or []):
        if len(out) >= limit:
            break
        if c.get("rec_id") or c.get("state") in ("accepted", "rejected", "gone") or \
                c["id"] in have:
            continue
        source = c.get("source") if c.get("source") in ("roadmap", "ticket", "bug", "ci") \
            else "roadmap"
        out.append({"id": c["id"], "label": short_title(c["label"], c.get("text"), limit=5),
                    "detail": c.get("detail"), "why": c.get("why"), "kind": c.get("kind"),
                    "source": source, "state": "proposed", "external_url": c.get("external_url"),
                    "href": c.get("href") or project_href(project_id, tab="roadmap"),
                    "accept": {"href": f"/v1/projects/{project_id}/onboarding/backlog/accept",
                               "method": "POST", "body": {"ids": [c["id"]]}}})
    return out[:limit]


def week(connection: Connection, project_id: str, now: datetime, limit: int = 6
         ) -> list[dict[str, Any]]:
    """THIS WEEK as a timeline: at most `limit` points, oldest first, ONE per thing that
    happened. A pull request is one event (merged beats opened, at its first build: every retry
    and follow-up carries the same PR and once drew "PR #3 opened" four times); a deploy is one
    per environment and commit; labels are ≤ 3 words. A deploy whose commit is present also
    carries sha7, that commit's first seven characters, and nothing when it is not."""
    from .titles import shorten

    since = now - timedelta(days=7)
    out: list[dict[str, Any]] = []
    seen_deploys: set[tuple[str, str]] = set()
    for r in connection.execute(text(
            "SELECT s.id, s.finished_at, s.commit_sha, t.environment FROM stack_deployments s "
            "JOIN deployment_targets t ON t.id = s.target_id WHERE s.project_id = :p "
            "AND s.status = 'healthy' AND s.finished_at >= :s ORDER BY s.finished_at DESC LIMIT 12"),
            {"p": project_id, "s": since}).mappings():
        key = (str(r["environment"] or ""), str(r["commit_sha"] or ""))
        if key in seen_deploys:
            continue
        seen_deploys.add(key)
        from .health import env_label

        point = {"at": iso(r["finished_at"]), "kind": "deploy",
                 "label": f"{env_label(r['environment'])} deploy",
                 "href": href(project_id, area="infra", view="deploys", deploy=f"stack:{r['id']}")}
        if r["commit_sha"]:
            point["sha7"] = str(r["commit_sha"])[:7]
        out.append(point)
    prs: dict[int, dict[str, Any]] = {}
    for r in connection.execute(text(
            "SELECT DISTINCT ON (n) n, id, url, opened FROM (SELECT COALESCE(pull_request_number, "
            "CAST(substring(pull_request_url from '/pull/([0-9]+)') AS INT)) AS n, id, "
            "pull_request_url AS url, created_at AS opened FROM code_task_runs WHERE project_id = :p "
            "AND COALESCE(pull_request_url, '') <> '') x WHERE n IS NOT NULL "
            "ORDER BY n, opened"), {"p": project_id}).mappings():
        if r["opened"] is not None and r["opened"] >= since:
            prs[int(r["n"])] = {"at": iso(r["opened"]), "kind": "pr",
                                "label": f"{change_ref(r['url'], r['n'])} opened",
                                "external_url": r["url"],
                                "href": href(project_id, area="code_tasks", view="apps",
                                             build=r["id"])}
    for r in connection.execute(text(
            "SELECT id, approved_at, recommendation->>'pull_request_url' AS url FROM decisions "
            "WHERE project_id = :p AND status IN ('approved', 'executed') AND approved_at >= :s "
            "AND recommendation->>'action' = 'review_pull_request' ORDER BY approved_at"),
            {"p": project_id, "s": since}).mappings():
        n = pr_number(r["url"])
        if n is None:
            continue
        prs[n] = {"at": iso(r["approved_at"]), "kind": "merge",
                  "label": f"{change_ref(r['url'], n)} merged",
                  "external_url": r["url"],
                  "href": href(project_id, area="decisions", decision=r["id"])}
    out.extend(prs.values())
    for r in connection.execute(text(
            "SELECT id, title, first_seen FROM incidents WHERE project_id = :p AND first_seen >= :s "
            "ORDER BY first_seen DESC LIMIT 4"), {"p": project_id, "s": since}).mappings():
        out.append({"at": iso(r["first_seen"]), "kind": "incident",
                    "label": shorten(r["title"], 3) or "Incident",
                    "href": project_href(project_id, tab="health")})
    for r in connection.execute(text(
            "SELECT id, COALESCE(title, directive) AS title, updated_at FROM meeting_runs "
            "WHERE project_id = :p AND status = 'completed' AND updated_at >= :s "
            "ORDER BY updated_at DESC LIMIT 4"), {"p": project_id, "s": since}).mappings():
        # A panel's plan reads "Plan agreed" on the dot (≤ 4 words, never a cut sentence);
        # its short title is the tooltip.
        out.append({"at": iso(r["updated_at"]), "kind": "idea", "label": "Plan agreed",
                    "detail": shorten(r["title"], 6),
                    "href": href(project_id, area="meetings", meeting=r["id"])})
    # Identical words on the same day are one point.
    seen: set[tuple[str, str]] = set()
    unique = []
    for e in sorted(out, key=lambda e: e["at"] or "", reverse=True):
        key = (e["label"], (e["at"] or "")[:10])
        if key in seen:
            continue
        seen.add(key)
        unique.append(e)
    return sorted(unique[:limit], key=lambda e: e["at"] or "")


# ── the overview ────────────────────────────────────────────────────────────────────────────

def _facts(connection: Connection, project_id: str, items: list[dict[str, Any]],
           envs: list[dict[str, Any]], onboarding: Mapping[str, Any]) -> dict[str, Any]:
    healthy_non_prod = any(not is_production_environment(e["key"]) and e.get("deployed_at")
                           for e in envs)
    healthy_prod = any(is_production_environment(e["key"]) and e.get("deployed_at") for e in envs)
    has_recs = bool(connection.execute(text(
        "SELECT 1 FROM ambient_recommendations WHERE project_id = :p LIMIT 1"),
        {"p": project_id}).first())
    # The Work tab's Onboarding row is setup, not work: the journey's onboarding stage speaks for it.
    work = [w for w in items if w["source"] != "onboarding"]
    got = reached(onboarded=onboarding.get("state") in ("ready", "needs_you") or bool(work),
                  backlog=bool(onboarding.get("backlog")) or has_recs or bool(work),
                  worked=any(w["source"] != "roadmap" for w in work),
                  staging=healthy_non_prod, production=healthy_prod,
                  onboarding_running=onboarding.get("state") == "running")
    # READY IS THE READY CARD'S OWN VERDICT (04-03): once onboarding ran, the node is done only
    # when its stage is (onboarding.linear_stages: every Ready row done) — never ✓ at 5/6.
    ready = next((st for st in onboarding.get("stages") or [] if st.get("key") == "ready"), None)
    if ready is not None and onboarding.get("state") not in (None, "not_started"):
        got = {**got, "ready": got["ready"] and ready.get("state") == "done"}
    active = any(w["state"] in ("running", "needs_you") for w in work)
    return {"got": got, "active": active}


#: The Overview's cards, each of which loads or fails on its own (04 "Couldn't load · Retry").
CARDS = ("journey", "tile_work", "tile_running", "tile_staging", "tile_cost", "needs_you",
         "recent_work", "week", "captain", "next", "try_it", "app", "about")


def _chip(told: Optional[Mapping[str, Any]]) -> Optional[dict[str, Any]]:
    """The header's deploy chip from deploy_truth.project_deploy: words, state and where."""
    if not told:
        return None
    prog = told.get("progress") or {}
    return {"state": told["state"], "word": told["word"], "target_id": told["target_id"],
            "app": told.get("app"), "environment": told.get("environment"),
            "reason": told.get("reason"), "index": prog.get("index"), "total": prog.get("total"),
            "deployment_id": (told.get("attempt") or {}).get("id")}


def page_v2() -> bool:
    """BOSS_PROJECT_PAGE_V2 (on by default): the project page with the preview hero, Runs and
    Repo tabs, and one-click Change/Build."""
    from ...config import get_settings

    return bool(getattr(get_settings(), "project_page_v2_enabled", True))


def view(connection: Connection, project_id: str, *, now: Optional[datetime] = None
         ) -> dict[str, Any]:
    """The Overview's one read — but EACH CARD LOADS OR FAILS ON ITS OWN (screen 04 states): a
    store that fails takes only the cards it feeds, which come back named in `errors`
    ({card: words}) with their empty default; every other card still answers."""
    import logging

    from .deployments import live_url

    log = logging.getLogger(__name__)
    now = now or datetime.now(timezone.utc)
    project = require_project(connection, project_id)
    errors: dict[str, str] = {}

    def part(cards: tuple[str, ...], fn: Any, default: Any) -> Any:
        try:
            with connection.begin_nested():
                return fn()
        except Exception as exc:  # noqa: BLE001 — one card's store never blanks the page
            log.exception("overview: %s failed", "/".join(cards))
            for card in cards:
                errors.setdefault(card, f"Couldn't load ({type(exc).__name__})")
            return default

    roster = part(("captain",), lambda: agents(connection, project_id), {})
    onboarding = part(("journey",), lambda: onboarding_service.view(connection, project_id),
                      {"state": "not_started", "stages": [], "backlog": []})
    items = part(("tile_work", "tile_running", "recent_work", "journey"),
                 lambda: work_service.everything(connection, project_id, now=now,
                                                 onboarding=onboarding), [])
    envs = part(("tile_staging", "journey"),
                lambda: health_environments(connection, project_id, now=now), [])
    facts = part(("journey",), lambda: _facts(connection, project_id, items, envs, onboarding),
                 {"got": {}, "active": False})
    stage = stage_of(facts["got"], active=facts["active"])
    awaiting_consent: Optional[dict[str, Any]] = None
    if not facts["got"].get("worked"):
        from .. import factory_launch

        kept_launch = part(("journey",), lambda: factory_launch.kept_for_project(connection, project_id), None)
        if kept_launch is not None:
            stage = "ready"
            awaiting_consent = {"href": f"/v1/projects/{project_id}/factory/resume", "method": "POST", "body": {}}
    waiting = part(("needs_you",), lambda: needs_you(connection, project_id, items, onboarding),
                   [])
    the_repos = part(("journey",), lambda: repos(connection, project_id), [])
    url = live_url(envs) if envs else None
    # THE DEPLOY IN MOTION (or the one that failed), for the header's chip: "Deploying · 2/7"
    # (deploy_truth.project_deploy, the same truth as the Deployments card).
    from ..deploy_truth import project_deploy

    moving = part(("journey",), lambda: project_deploy(connection, project_id, now=now), None)
    logins = part(("try_it",), lambda: demo.listing(connection, project_id),
                  {"environments": [], "source": "none"})
    try_env = next((e for e in logins["environments"] if str(e["key"]).lower() in
                    ("staging", "stage")), None) or next(iter(logins["environments"]), None)
    subs, details, prod_waits, ats = part(
        ("journey",), lambda: journey_subs(connection, project, items, envs, onboarding, waiting),
        ({}, {}, False, {}))
    # Production waits on a person exactly when Needs you holds "Pick a prod host" (one rule,
    # needs.prod_waits), so the journey node and the card never disagree.
    prod_waits = any(n.get("id") == "prod:host" for n in waiting)
    cost = part(("tile_cost",), lambda: _cost_week(connection, project_id, now), None)
    the_tiles = tiles(project_id, items, envs, cost)   # cost None → the tile's "Couldn't load"
    # THE LATEST BUILD FAILED (build_failure.latest_failure, the one rule the projects list
    # and the Command Center read too): the header says so, the Working node is red, the
    # Running tile names it, and Needs you leads with it — its fix, Retry only when it helps.
    # ON A LIVE PROJECT (deployed to staging or production) the failure sits BESIDE the stage.
    failed = part(("needs_you",), lambda: build_failure.latest_failure(connection, project_id,
                                                                      now=now), None)
    if failed is not None and not build_failure.is_failure(failed):
        # NOT A FAILURE: a refused build waiting on a person's merge (build_failure.waits_on) is
        # that merge — "Merge change #1 first", linked to the merge card — never red. When the
        # merge's own card is already listed, that card is the one answer.
        w = failed["waits_on"]
        if not any((n.get("action") or {}).get("decision_id") == w.get("decision_id")
                   and w.get("decision_id") for n in waiting):
            waiting = [{"id": f"waits:{failed['id']}", "kind": "merge", "label": w["label"],
                        "detail": w["detail"], "mini": [], "work_id": failed["id"],
                        "action": {"label": w["label"], "href": w["href"],
                                   "decision_id": w.get("decision_id")}}] + waiting
        failed = None
    if failed is not None:
        failed = {**failed, "beside": bool(facts["got"].get("staging")
                                            or facts["got"].get("production"))}
        # Its owner's action item, when it is already listed, is the one card (failure_owner).
        card_id = (failed.get("owner") or {}).get("decision_id")
        if not (card_id and any((n.get("action") or {}).get("decision_id") == card_id
                                or n.get("decision_id") == card_id or n.get("id") == card_id
                                for n in waiting)):
            waiting = [build_failure.needs_card(failed)] + waiting
        subs = {**subs, "working": failed["word"]}
        details = {**details, "working": f"{failed['word']}: {failed['reason']}"}
        # Beside whatever else moves (an onboarding pass): the tile shows it when nothing does.
        the_tiles["running"]["failed"] = {"id": failed["id"], "label": failed["label"],
                                          "reason": failed["reason"], "word": failed["word"],
                                          "href": failed.get("work_href")}
    the_journey = journey(project_id, facts["got"], stage,
                          needs_you=len(waiting), subs=subs, details=details,
                          prod_waits=prod_waits, ats=ats,
                          active=facts["active"] or bool(facts["got"].get("_onboarding_running")))
    if failed is not None and not failed["beside"]:
        the_journey = [{**j, "state": "failed"} if j["key"] == "working" else j
                       for j in the_journey]
    return {
        "project": {"id": project["id"], "name": project["name"], "initials":
                    initials(project["name"]), "description": project["description"],
                    "stage": stage, "repos": the_repos, "live_url": url,
                    "deploy": _chip(moving),
                    "health": worst(envs)[0], "health_reason": worst(envs)[1],
                    "status_label": (failed["word"] if failed is not None and not failed["beside"]
                                     else "Waiting for your consent" if awaiting_consent is not None
                                     else status_label_of(stage, items)),
                    "awaiting_consent": awaiting_consent,
                    "build_failed": failed,
                    "archived": project["archived_at"] is not None},
        "journey": the_journey,
        "needs_you": waiting,
        # Questions that expired off the compliance boundary and can still be answered: one
        # line under Needs you (never counted as waiting, never hidden) — needs.still_answerable.
        "still_answerable": part(("needs_you",), lambda: still_answerable(connection, project_id,
                                                                         now=now), None),
        # BOSSAPP-922: work waiting for GitHub is an FYI under Needs you (BOSS pushes it on its
        # own), never a card a person must act on and never counted as one.
        "github_waits": [{"id": w["id"], "label": w["label"], "href": w.get("href"),
                          "words": (w.get("github_wait") or {}).get("words"),
                          "next_at": (w.get("github_wait") or {}).get("next_at")}
                         for w in items if w.get("github_wait")],
        # The Roadmap tab's count: what is proposed or accepted and not done yet.
        "roadmap_count": part(("next",), lambda: onboarding_service.backlog_counts(
            connection, project_id)["total"], None),
        # The Backlog stage's list: the very items that count is made of (04-04).
        "backlog": part(("journey",), lambda: onboarding_service.backlog_items(
            connection, project_id), []),
        "tiles": the_tiles,
        # THE PAGE'S SHAPE (BOSS_PROJECT_PAGE_V2): the console draws the preview hero, Runs and
        # Repo tabs and one-click Change/Build only when on.
        "page": {"v2": page_v2()},
        "captain": part(("captain",), lambda: captain_service.view(
            connection, project_id, roster=roster, with_last_said=False), None),
        # Recent WORK (screen 04): what moved — running, waiting on you, done — before roadmap
        # items that are only planned; at most five, newest first within that order.
        "recent_work": ([w for w in items if w["state"] != "planned"]
                        + [w for w in items if w["state"] == "planned"])[:5],
        "next": part(("next",), lambda: next_items(connection, project_id, onboarding), []),
        # YOUR APP (your_app.py): the app, always one press away — which version it shows and
        # whether its preview runs; asleep wakes on Open app. Beside Try it, never instead of it.
        "app": part(("app",), lambda: _your_app(connection, project_id, url), None),
        # ABOUT THIS APP (explained.about): what the project is — the founding PRD's summary,
        # its acceptance criteria with the latest check's verdicts, who approved it, the spec.
        "about": part(("about",), lambda: _about(connection, project_id), None),
        "try_it": {"url": url, "env": try_env["key"] if try_env else None,
                   "demo_logins": try_env["logins"] if try_env else [],
                   "users_from": logins["source"]},
        "onboarding": {"state": onboarding["state"], "stages": onboarding["stages"],
                       "href": onboarding.get("href") or project_href(project_id,
                                                                      tab="onboarding")},
        "week": part(("week",), lambda: week(connection, project_id, now), []),
        # Cards that could not load this time, in words: each shows "Couldn't load · Retry".
        "errors": errors,
    }


def _about(connection: Connection, project_id: str) -> dict[str, Any]:
    from . import explained

    return explained.about(connection, project_id)


def _your_app(connection: Connection, project_id: str, live_url: Optional[str]
              ) -> Optional[dict[str, Any]]:
    from . import your_app

    found = your_app.card(connection, project_id)
    return {**found, "live_url": live_url or None} if found else None


# ── the projects list (§1), batched across projects ─────────────────────────────────────────

def _card_costs(connection: Connection, project_ids: list[str], now: datetime
                ) -> dict[str, dict[str, Any]]:
    """Every card's week of spend (the Overview's cost tile, the same numbers): `cost_week`
    dollars and its 7-day `series`, one batched read for all cards. A card never fails on money:
    the ledger unreadable, every card shows no cost rather than an error."""
    try:
        with connection.begin_nested():
            costs = cost_weeks(connection, project_ids, now)
    except Exception:  # noqa: BLE001 — the ledger unreadable: the cards show no cost, not an error
        return {pid: {"cost_week": None, "series": []} for pid in project_ids}
    # One presentation everywhere (cost_words): on a subscription the card says so, with the
    # list price, never a bare $0.00.
    return {pid: {"cost_week": c["usd"], "series": c["series"],
                  "on_subscription": c.get("on_subscription", False),
                  "list_week": c.get("list_usd"), "list_series": c.get("list_series") or []}
            for pid, c in costs.items()}


def is_placeholder(project_id: str, *, repo: Any, worked: bool, targets: bool,
                   onboarded: bool) -> bool:
    """True for the project an install makes for itself at bootstrap (settings
    `default_project_id`, "Default project") while nobody has used it: no repo bound, no run or
    build, no deploy target, no onboarding. Once any of those exists it is a real project."""
    from ...config import get_settings

    default = str(getattr(get_settings(), "default_project_id", "") or "")
    return bool(default) and project_id == default and not (repo or worked or targets
                                                            or onboarded)


def _as_list(value: Any) -> list[Any]:
    """A JSONB array as the driver hands it back (a list, or its text)."""
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value:
        import json

        try:
            parsed = json.loads(value)
        except ValueError:
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def summary(connection: Connection, project_ids: Iterable[str], *,
            now: Optional[datetime] = None,
            live: Optional[Mapping[str, Mapping[str, Any]]] = None) -> list[dict[str, Any]]:
    """Every card of the Projects list, in a FIXED number of statements however many projects
    there are (apps/api/tests/test_the_projects_summary_is_a_fixed_cost.py): one read per fact
    for all cards. `live` is cards.live_work for these ids when the caller already read it
    (the route reads it once for this and cards.extras)."""
    ids = list(dict.fromkeys(str(p) for p in project_ids))
    if not ids:
        return []
    now = now or datetime.now(timezone.utc)
    # Every card's org in one read (a GET keeps it: boss_engine/read_memo.py), not one per card.
    from ..org_models import prime_orgs_of

    prime_orgs_of(connection, ids)
    projects = {str(r["id"]): dict(r) for r in connection.execute(text(
        "SELECT id, name, created_at, archived_at FROM projects WHERE id = ANY(:ids)"),
        {"ids": ids}).mappings()}
    primary = {}
    for r in connection.execute(text(
            "SELECT DISTINCT ON (project_id) project_id, full_name FROM github_repository_bindings "
            "WHERE project_id = ANY(:ids) AND status = 'active' "
            "ORDER BY project_id, (role = 'primary') DESC, created_at"), {"ids": ids}).mappings():
        primary[str(r["project_id"])] = r["full_name"]
    runs = {str(r["project_id"]): dict(r) for r in connection.execute(text(
        "SELECT r.project_id, count(*) FILTER (WHERE r.status = ANY(:live)) AS live, "
        "count(*) AS total, max(r.updated_at) AS updated FROM workflow_runs r "
        "JOIN workflow_definitions d ON d.id = r.workflow_definition_id "
        "WHERE r.project_id = ANY(:ids) AND d.namespace = 'product' "
        "AND COALESCE(r.mode, 'normal') <> 'test' GROUP BY r.project_id"),
        {"ids": ids, "live": list(LIVE_RUN)}).mappings()}
    builds = {str(r["project_id"]): dict(r) for r in connection.execute(text(
        "SELECT project_id, count(*) FILTER (WHERE status IN ('running', 'queued')) AS live, "
        "count(*) AS total, max(updated_at) AS updated FROM code_task_runs "
        "WHERE project_id = ANY(:ids) GROUP BY project_id"), {"ids": ids}).mappings()}
    targets: dict[str, list[dict[str, Any]]] = {}
    for r in connection.execute(text(
            "SELECT t.project_id, t.id, t.environment, t.domains, t.public_url, "
            "(SELECT h.name FROM deployment_hosts h WHERE h.id = t.host_id) AS host_name, "
            "(SELECT h.address FROM deployment_hosts h WHERE h.id = t.host_id) AS host_address, "
            "(SELECT ok FROM counted_health_samples s WHERE s.deployment_target_id = t.id "
            " ORDER BY checked_at DESC LIMIT 1) AS ok, "
            "(SELECT open_url FROM stack_deployments s WHERE s.target_id = t.id "
            " AND s.status = 'healthy' ORDER BY created_at DESC LIMIT 1) AS open_url, "
            "EXISTS (SELECT 1 FROM stack_deployments s WHERE s.target_id = t.id "
            " AND s.status = 'healthy') AS deployed "
            "FROM deployment_targets t WHERE t.project_id = ANY(:ids) AND t.status = 'active'"),
            {"ids": ids}).mappings():
        targets.setdefault(str(r["project_id"]), []).append(dict(r))
    from .health import target_states

    states = target_states(connection, [str(t["id"]) for tl in targets.values() for t in tl
                                        if t["deployed"]], now=now)
    # The latest onboarding run of every card, whole: its state and backlog for the stage, and
    # the row itself for its "only you" items (onboarding.only_you(row=...)), never re-read.
    onboarding_rows = {str(r["project_id"]): dict(r) for r in connection.execute(text(
        "SELECT DISTINCT ON (project_id) * FROM project_onboarding_runs "
        "WHERE project_id = ANY(:ids) ORDER BY project_id, started_at DESC"),
        {"ids": ids}).mappings()}
    onboarding = {pid: {"state": row["state"],
                        "backlog": len(_as_list(row.get("backlog")))}
                  for pid, row in onboarding_rows.items()}
    recs = {str(r[0]) for r in connection.execute(text(
        "SELECT DISTINCT project_id FROM ambient_recommendations WHERE project_id = ANY(:ids)"),
        {"ids": ids}).all()}
    captains = {str(r["project_id"]): str(r["role_key"]) for r in connection.execute(text(
        "SELECT project_id, role_key FROM project_captains WHERE project_id = ANY(:ids)"),
        {"ids": ids}).mappings()}
    roles: dict[str, dict[str, dict[str, Any]]] = {}
    for r in connection.execute(text(
            "SELECT project_id, role_key, display_name, spec, agent_id, lifecycle FROM roles "
            "WHERE project_id = ANY(:ids) AND (role_key = ANY(:keys) OR role_key LIKE '%captain%')"),
            {"ids": ids, "keys": sorted(set(captains.values()) | {captain_service.DEFAULT_ROLE})}
    ).mappings():
        spec = r["spec"] if isinstance(r["spec"], dict) else {}
        persona = spec.get("persona") if isinstance(spec.get("persona"), dict) else {}
        roles.setdefault(str(r["project_id"]), {})[str(r["role_key"])] = {
            "agent_id": r["agent_id"] or r["role_key"], "role_key": r["role_key"],
            "name": persona.get("callsign") or r["display_name"], "role": r["display_name"],
            "avatar": avatar_of(spec, str(r["role_key"])), "lifecycle": r["lifecycle"] or "active"}
    from .cards import live_work

    moving_now = live if live is not None else live_work(connection, ids)
    failed_now = build_failure.latest_failures(connection, ids, now=now)
    from . import your_app
    from .. import factory_launch

    apps = your_app.cards(connection, ids)   # never raises: a card shows no app, not an error
    try:
        with connection.begin_nested():
            kept_launches = factory_launch.kept_for_projects(connection, ids)
    except Exception:  # noqa: BLE001 — missing receipts table or read error never breaks summary
        kept_launches = {}
    # ONE READ PER FACT FOR EVERY CARD, not one per card (console navigation perf, 2026-12-08):
    # the waiting decisions, whether production waits on a person and which projects are
    # samples were read once per project here — the rail, the breadcrumbs and the Command
    # Center ask this on every console load, and 28 projects made it the API's slowest read.
    # The same readers the project page uses, batched; a project that ran onboarding reads only
    # its "only you" items (onboarding.only_you), never the whole onboarding page per card.
    from ..decision_actions import waiting_on_operator_by_project
    from . import onboarding as onboarding_service
    from .needs import prod_waits_by_project, samples_of, setup_cards

    waiting_by = waiting_on_operator_by_project(connection, ids, now=now)
    money = _card_costs(connection, ids, now)
    waits_by = prod_waits_by_project(connection, ids)
    samples = samples_of(connection, ids)
    out = []
    for pid in ids:
        p = projects.get(pid)
        if p is None:
            continue
        run, build = runs.get(pid, {}), builds.get(pid, {})
        tgs = targets.get(pid, [])
        onb = onboarding.get(pid, {})
        # The same count as the project's Needs-you bar and the bell: decisions waiting on a
        # person plus what only a person can set up (needs.setup_cards).
        # A project that never ran onboarding has no "only you" items: its line is the facts
        # read above, no statement (and no savepoint) of its own.
        if not onb:
            setup_n = len(setup_cards(connection, pid, onboarding={},
                                      production_waits=waits_by.get(pid, False),
                                      sample=pid in samples))
        else:
            try:
                with connection.begin_nested():
                    setup_n = len(setup_cards(
                        connection, pid,
                        onboarding={"only_you": onboarding_service.only_you(
                            connection, pid, row=onboarding_rows[pid],
                            target=onboarding_service.target_of(tgs))},
                        production_waits=waits_by.get(pid, False), sample=pid in samples))
            except Exception:  # noqa: BLE001 — a card never fails over its setup line
                setup_n = 0
        decided = len(waiting_by.get(pid, []))
        failed = failed_now.get(pid) if build_failure.is_failure(failed_now.get(pid)) else None
        # The project page's Needs you leads with a failed latest build (build_failure.needs_card): the
        # card counts it too, so the two numbers agree.
        # A failure BOSS is fixing does not wait on anyone; one whose action item is a decision
        # is already counted in `decided` (failure_owner).
        waiting = decided + setup_n + (1 if failed and not failed.get("owner") else 0)
        # THE ONE COUNT of what moves now (cards.live_work): the Running tile, this card's
        # Working pill and its "N building" line read the same pieces of work.
        live = int((moving_now.get(pid) or {}).get("count") or 0)
        worked = int(run.get("total") or 0) + int(build.get("total") or 0) > 0
        non_prod = any(t["deployed"] and not is_production_environment(t["environment"])
                       for t in tgs)
        prod = any(t["deployed"] and is_production_environment(t["environment"]) for t in tgs)
        got = reached(onboarded=onb.get("state") in ("ready", "needs_you") or worked,
                      backlog=bool(onb.get("backlog")) or pid in recs or worked, worked=worked,
                      staging=non_prod, production=prod,
                      onboarding_running=onb.get("state") == "running")
        # WORKING ONLY WHILE WORK MOVES: a running build or run, or work waiting on a person's
        # decision. A setup card ("Pick a prod host") is Needs you, not work in progress.
        moving = bool(live or decided) and worked
        stage = stage_of(got, active=moving)
        # THE SAME HEALTH as the project's header, tiles and Health tab (health.state_of): the
        # probe, the 24 h SLO and what fires — never "healthy" beside a breached SLO.
        health, health_reason = worst([{**states[str(t["id"])], "key": t["environment"]}
                                       for t in tgs if t["deployed"] and str(t["id"]) in states])
        ordered = sorted(tgs, key=lambda t: (str(t["environment"]).lower() not in ("staging",
                                                                                  "stage"),
                                             is_production_environment(t["environment"])))
        url = web_url(next((t["open_url"] or t["public_url"] or ((t["domains"] or [None])[0]
                                                                 if isinstance(t["domains"], list)
                                                                 else None)
                            for t in ordered if t["deployed"]), None))
        roster = roles.get(pid, {})
        key = captains.get(pid) if captains.get(pid) in roster else captain_service.default_role(roster)
        f = face(roster, key) if key else None
        updated = max([v for v in (run.get("updated"), build.get("updated"), p["created_at"])
                       if v is not None])
        # "Onboarding · Helm is reading it" only while an onboarding job is MOVING; a project
        # that never ran one (or whose run ended) is "Not onboarded", with Start onboarding.
        awaiting_consent = (
            {"href": f"/v1/projects/{pid}/factory/resume", "method": "POST", "body": {}}
            if (not worked and pid in kept_launches)
            else None
        )
        onboarding_active = (onb.get("state") == "running") and awaiting_consent is None
        if awaiting_consent is not None:
            stage = "ready"
        status = STATUS_LABELS[stage]
        if stage == "working" and not moving:
            status = "Idle"
        if awaiting_consent is not None:
            status = "Waiting for your consent"
        if stage == "onboarding" and not onboarding_active:
            status = "Not onboarded" if onb.get("state") in (None, "not_started", "failed") \
                else "Ready for work"
        if failed:
            # Beside the stage on a live project (deployed anywhere), in its place otherwise.
            failed = {**failed, "beside": bool(non_prod or prod)}
            if not failed["beside"]:
                status = failed["word"]
        out.append({"id": pid, "name": p["name"], "initials": initials(p["name"]),
                    "repo": primary.get(pid), "stage": stage,
                    "status_label": status, "onboarding_active": onboarding_active,
                    "awaiting_consent": awaiting_consent,
                    "start_onboarding": (None if (onboarding_active or awaiting_consent is not None) else
                                         {"href": f"/v1/projects/{pid}/onboarding/start",
                                          "method": "POST"}),
                    "journey": [{"key": j["key"], "label": j["label"], "state": j["state"]}
                                for j in journey(pid, got, stage, needs_you=waiting,
                                                 active=moving or onboarding_active)],
                    "build_failed": failed,
                    # YOUR APP's small "Open app" (your_app.py), on the card and Command Center.
                    "app": ({**apps[pid], "live_url": url or None} if pid in apps else None),
                    "needs_you": waiting, "running": live, "health": health,
                    "health_reason": health_reason, "live_url": url,
                    "captain": ({"name": f["name"], "role_key": f["role_key"],
                                 "avatar": f["avatar"], "agent_id": f.get("agent_id")}
                                if f else None),
                    "onboarding": onb.get("state"), "archived": p["archived_at"] is not None,
                    # THE BOOTSTRAP PLACEHOLDER (00a-02/13/34): the install's own "Default
                    # project" with no repo, no work, no target and no onboarding is not a
                    # project anyone added — first run, the rail and Command Center skip it.
                    "placeholder": is_placeholder(pid, repo=primary.get(pid), worked=worked,
                                                  targets=bool(tgs), onboarded=bool(onb)),
                    **money.get(pid, {"cost_week": None, "series": []}),
                    # The rail keeps the person's newest project in view (apps/web projects/nav.tsx).
                    "created_at": iso(p["created_at"]),
                    "updated_at": iso(updated), "href": project_href(pid)})
    return out


__all__ = ["is_placeholder", "journey", "needs_you", "next_items", "reached", "stage_of", "summary", "tiles",
           "view", "week"]
