"""THE PROJECT'S RUNS (BOSSAPP-1575, T12): run history and the last good run, by project.

GET /v1/projects/{id}/runs?status=&wf=&q=&limit=

The Runs tab and the Overview's "Last good run" card read this one view. Each row is the very
Work row the Work tab draws for a workflow run (work._run_items: same title, state, steps, PR,
cost and faces), plus the bucket the Runs filters use:

    running   planned or running (moving now)
    stalled   started, but nothing has moved for a long while (the Work tab's and the Overview's
              own `stalled` state: one status for one run everywhere, UI walk 2026-12-07 P-6)
    waiting   a gate, a merge or a question waits on a person
    done      completed or merged (a GOOD run)
    failed    failed, timed out, halted
    stopped   cancelled by a person

Each row carries `actions`: its Rerun and Retry step as the run itself offers them (enabled or
not, and why), so the row's buttons and the server's refusal are one decision.

`last_good` is the newest run whose status is completed or merged, even when it is older than
the page listed; None when no run has succeeded (the card says so, never an empty filter).
Test runs are never listed. A run on a work item the viewer may not read is left out (`hidden`).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

from . import work as work_service
from .common import agents

BUCKETS = work_service.STATUS_KEYS
GOOD = ("completed", "merged")
MAX_LIMIT = 200

Hidden = Callable[[Iterable[str]], set]


def bucket_of(item: dict[str, Any]) -> str:
    """A run row's filter bucket: the one status every surface shows (work.status_key)."""
    return work_service.status_key(item)


def _took_s(item: dict[str, Any]) -> Optional[int]:
    def at(v: Any) -> Optional[datetime]:
        try:
            d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    start, end = at(item.get("created_at")), at(item.get("completed_at"))
    if start is None or end is None or end < start:
        return None
    return int((end - start).total_seconds())


def _stopped_at(item: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Where a run that did not finish green stopped: its failed (else waiting, else current)
    step, by name, with that step's own sentence."""
    steps = [s for s in item.get("steps") or [] if isinstance(s, dict)]
    for want in ("failed", "waiting", "now"):
        hit = next((s for s in steps if s.get("state") == want), None)
        if hit is not None:
            done = sum(1 for s in steps if s.get("state") == "done")
            return {"step_id": hit.get("id"), "name": hit.get("name"), "state": want,
                    "sub": hit.get("sub"), "index": done + 1, "of": len(steps)}
    return None


def _row(item: dict[str, Any]) -> dict[str, Any]:
    bucket = bucket_of(item)
    return {**item, "bucket": bucket, "took_s": _took_s(item),
            "stopped_at": None if bucket == "done" else _stopped_at(item)}


def _visible(rows: list[dict[str, Any]], hidden: Optional[Hidden]) -> list[dict[str, Any]]:
    if hidden is None:
        return rows
    linked = [str(r["work_item_id"]) for r in rows if r.get("work_item_id")]
    gone = hidden(linked) if linked else set()
    return [r for r in rows if not (r.get("work_item_id") and str(r["work_item_id"]) in gone)]


def _items(connection: Connection, project_id: str, limit: int,
           only: Optional[list[str]] = None) -> list[dict[str, Any]]:
    now = datetime.now(timezone.utc)
    roster = agents(connection, project_id)
    standalone = work_service._standalone_groups(connection, project_id, limit)
    horizon = work_service._horizon()
    found = work_service._run_items(connection, project_id, limit, roster, now, standalone,
                                    horizon, only=only)
    # THE SAME PASS the Overview and the Work tab read (work.settle): one status per run.
    work_service.settle(connection, found, now, horizon)
    work_service._in_plain_words(found)
    return found


#: The quiet row actions the Runs tab offers (W2a): Rerun a finished run, Retry its stopped step.
ROW_ACTIONS = ("rerun", "retry_step")


def _with_actions(connection: Connection, project_id: str, rows: list[dict[str, Any]]) -> None:
    """Each row's Rerun and Retry step, as the run's own actions say them (workflow_run_actions:
    the one decision every operation on a run enforces; batched, a few queries per page). A
    Retry is the enabled one on its stopped step, else the first offered."""
    if not rows:
        return
    from ..workflow_run_actions import actions_for

    offered = actions_for(connection, project_id, [str(r["id"]) for r in rows])
    for r in rows:
        mine = [a for a in offered.get(str(r["id"]), []) if a.get("key") in ROW_ACTIONS]
        rerun = next((a for a in mine if a["key"] == "rerun"), None)
        retries = [a for a in mine if a["key"] == "retry_step"]
        retry = next((a for a in retries if a.get("enabled")), retries[0] if retries else None)
        r["actions"] = [a for a in (rerun, retry) if a is not None]


def _json(value: Any) -> Any:
    if isinstance(value, str):
        import json

        try:
            return json.loads(value)
        except ValueError:
            return {}
    return value


def step_agents_of(connection: Connection, project_id: str, run_id: str,
                   roster: Optional[dict[str, Any]] = None) -> dict[str, dict[str, Any]]:
    """{step id: {agent, how, you}} — WHO DID EACH STEP of one run, the same answer the run's own
    step map gives (command_center.step_agent: picked / named / default / person), newest
    iteration of each step."""
    from ..command_center import step_agent
    from .common import face

    found = connection.execute(text(
        "SELECT v.spec FROM workflow_runs r JOIN workflow_versions v ON v.id = r.workflow_version_id "
        "WHERE r.id = :r AND r.project_id = :p"), {"r": run_id, "p": project_id}).scalar()
    spec = _json(found) or {}
    by_id = {str(x.get("id")): x for x in spec.get("steps") or [] if isinstance(x, dict)}
    roster = roster if roster is not None else agents(connection, project_id)
    names = {k: str(v.get("name") or "") for k, v in roster.items()}
    out: dict[str, dict[str, Any]] = {}
    for r in connection.execute(text(
            "SELECT DISTINCT ON (step_id) step_id, step_kind, status, output FROM workflow_step_runs "
            "WHERE workflow_run_id = :r ORDER BY step_id, iteration DESC, created_at DESC"),
            {"r": run_id}).mappings():
        sid = str(r["step_id"])
        who = step_agent(by_id.get(sid, {}), {"status": r["status"], "step_kind": r["step_kind"],
                                               "output": _json(r["output"]) or {}}, names)
        if who.get("how") == "person":
            out[sid] = {"agent": None, "how": "person", "you": True}
        elif who.get("role_key"):
            out[sid] = {"agent": face(roster, who["role_key"]), "how": who.get("how"), "you": False}
    return out


def good_facts(connection: Connection, project_id: str, row: dict[str, Any],
               roster: Optional[dict[str, Any]] = None) -> None:
    """THE LAST GOOD RUN'S PROOF (W1 ②, UI walk 2026-12-07 P-5): each step's agent, its tests
    (the build's own verify run, needs.tests_of) and the code it left ("Code at 011527a": the
    sha BOSS merged, pr_merge). Facts on record only; a missing one is left out, never guessed."""
    from .needs import tests_of
    from .. import pr_merge

    rid = str(row.get("id") or "")
    if not rid:
        return
    try:
        with connection.begin_nested():
            who = step_agents_of(connection, project_id, rid, roster)
    except Exception:  # noqa: BLE001 — the lane still draws without its faces
        who = {}
    for step in row.get("steps") or []:
        if isinstance(step, dict) and str(step.get("id")) in who:
            step.update(who[str(step["id"])])
    row["tests"], row["code_sha"], row["code_at"] = None, None, None
    links = row.get("links") if isinstance(row.get("links"), dict) else {}
    try:
        with connection.begin_nested():
            cols = ("SELECT id, pull_request_url, decision_id, "
                    "finalize_ctx->>'final_head_sha' AS head_sha FROM code_task_runs ")
            build = connection.execute(text(
                cols + "WHERE project_id = :p AND finalize_ctx->>'workflow_run_id' = :r "
                "AND pull_request_url IS NOT NULL ORDER BY created_at DESC LIMIT 1"),
                {"p": project_id, "r": rid}).mappings().first()
            if build is None and row.get("build_id"):
                # THE ROW'S OWN BUILD (walk 2026-12-08 P-5): a build linked to its run another
                # way than finalize_ctx still left the code this run produced.
                build = connection.execute(text(cols + "WHERE project_id = :p AND id = :b"),
                                           {"p": project_id, "b": str(row["build_id"])}
                                           ).mappings().first()
            build = dict(build) if build else None
            pr_url = (build or {}).get("pull_request_url")
            if not pr_url:
                pr = links.get("pr") if isinstance(links.get("pr"), dict) else {}
                pr_url = pr.get("external_url")
            tests = tests_of(connection, project_id, pr_url) if pr_url else None
            merged = {}
            if build and build.get("decision_id"):
                merged = pr_merge.merged_shas(connection, project_id, [str(build["decision_id"])])
            if build and not build.get("head_sha"):
                # The commits the build judged (quality_bar.build_commits: its merge commit,
                # its recorded head, the head its merge card recorded) — the one rule.
                from ..quality_bar import build_commits

                judged = build_commits(connection, str(build["id"]))
                build["head_sha"] = judged[0] if judged else None
    except Exception:  # noqa: BLE001 — the card still draws; a fact it cannot read is left out
        return
    row["tests"] = tests
    row["code_sha"], row["code_at"] = code_of(build, merged, links.get("merged_pr"))


def code_of(build: Optional[dict[str, Any]], merged: dict[str, str],
            merged_pr: Any) -> tuple[Optional[str], Optional[str]]:
    """THE CODE A GOOD RUN LEFT, as (sha, "merged" | "built"), else (None, None): the sha BOSS
    merged (its merge decision, else the merged PR's own record), else — merged outside BOSS or
    not merged yet — the commit the build left on its branch. Facts on record only."""
    sha = ""
    if build and build.get("decision_id"):
        sha = str(merged.get(str(build["decision_id"])) or "")
    if not sha and isinstance(merged_pr, dict):
        sha = str(merged_pr.get("sha") or "")
    if sha:
        return sha[:40], "merged"
    if build and build.get("head_sha"):
        return str(build["head_sha"])[:40], "built"
    return None, None


def _newest_good_id(connection: Connection, project_id: str) -> Optional[str]:
    row = connection.execute(text(
        "SELECT r.id FROM workflow_runs r JOIN workflow_definitions d "
        "ON d.id = r.workflow_definition_id WHERE r.project_id = :p AND d.namespace = 'product' "
        "AND COALESCE(r.mode, 'normal') <> 'test' AND r.status = ANY(:good) "
        "ORDER BY r.created_at DESC LIMIT 1"), {"p": project_id, "good": list(GOOD)}).first()
    return str(row[0]) if row else None


def _total(connection: Connection, project_id: str) -> int:
    return int(connection.execute(text(
        "SELECT count(*) FROM workflow_runs r JOIN workflow_definitions d "
        "ON d.id = r.workflow_definition_id WHERE r.project_id = :p AND d.namespace = 'product' "
        "AND COALESCE(r.mode, 'normal') <> 'test'"), {"p": project_id}).scalar() or 0)


def matching(rows: list[dict[str, Any]], *, status: Optional[str] = None,
             wf: Optional[str] = None, q: Optional[str] = None) -> list[dict[str, Any]]:
    out = rows
    if status and status != "all":
        out = [r for r in out if r["bucket"] == status]
    if wf:
        out = [r for r in out if str(r.get("workflow_key") or "") == wf]
    if q:
        needle = q.strip().lower()
        out = [r for r in out if needle in " ".join(str(r.get(k) or "") for k in (
            "label", "title", "workflow", "detail", "id")).lower()
            or needle == f"#{r.get('run_number')}"]
    return out


def view(connection: Connection, project_id: str, *, status: Optional[str] = None,
         wf: Optional[str] = None, q: Optional[str] = None, limit: int = 60,
         hidden: Optional[Hidden] = None, enabled: bool = True) -> dict[str, Any]:
    """The project's run history (newest first, filtered) with counts per bucket, the
    workflows it ran, and the last good run."""
    if status and status not in ("all",) + BUCKETS:
        raise ValueError(f"status must be one of all, {', '.join(BUCKETS)}.")
    limit = max(0, min(int(limit), MAX_LIMIT))
    base = {"enabled": enabled, "project_id": project_id, "status": status or "all",
            "wf": wf or None, "q": q or None}
    if limit == 0:
        return {**base, "items": [], "counts": {}, "workflows": [], "last_good": None,
                "latest": None, "total": None, "listed": 0}
    rows = _visible([_row(i) for i in _items(connection, project_id, limit)], hidden)
    counts = {"all": len(rows), **{b: 0 for b in BUCKETS}}
    flows: dict[str, dict[str, Any]] = {}
    for r in rows:
        counts[r["bucket"]] += 1
        key = str(r.get("workflow_key") or "")
        if key:
            f = flows.setdefault(key, {"key": key, "name": r.get("workflow") or key, "count": 0})
            f["count"] += 1
    _with_actions(connection, project_id, rows)
    good = next((r for r in rows if r["bucket"] == "done"), None)
    if good is None:
        gid = _newest_good_id(connection, project_id)
        if gid:
            older = _visible([_row(i) for i in _items(connection, project_id, 1, only=[gid])],
                             hidden)
            _with_actions(connection, project_id, older)
            good = older[0] if older else None
    if good is not None:
        good = dict(good)
        good["steps"] = [dict(x) if isinstance(x, dict) else x for x in good.get("steps") or []]
        good_facts(connection, project_id, good)
    listed = matching(rows, status=status, wf=wf, q=q)
    return {**base, "items": listed, "counts": counts,
            "workflows": sorted(flows.values(), key=lambda f: -f["count"]),
            "last_good": good, "latest": rows[0] if rows else None,
            "total": _total(connection, project_id), "listed": len(rows),
            # ONE COST RULE (N-3): money billed, and the list price of runs on a subscription,
            # summed from the very rows listed (the footer says what the rows say).
            "cost_usd": round(sum(float(r.get("cost_usd") or 0) for r in listed), 2),
            "list_usd": round(sum(float(r.get("list_usd") or 0) for r in listed), 2)}


__all__ = ["BUCKETS", "bucket_of", "code_of", "good_facts", "matching", "step_agents_of", "view"]
