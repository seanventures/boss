"""Work tab (contract §3): every piece of work in a project as a row with a station strip.

A piece of work is a product workflow run (the one start door), a build started on its own (a
code task with no workflow run) or a roadmap item someone accepted that has not started yet.
Its stations — Plan · Decide · Build · Review · PR · Ship — are read from the run's steps in the
order its workflow version lists them; who did each step is command_center.step_agent, the
answer every other surface gives.

ONE ROW PER PIECE OF WORK. A follow-up ("Follow-up: checks failing — …") and a retry ("· retry 1")
are attempts of the build they came from, linked by finalize_ctx `root_run_id` (and, for a build
a workflow run started, its `workflow_run_id`). They are listed inside their root's row as
`attempts`, never as rows of their own: the Work tab once showed nineteen identical "Follow-up:
checks failing — Follow-up: checks…" rows, every one "Running" (2026-11-06).

RUNNING MEANS ACTIVE. A build left `repairing` at phase 'done' handed its work on; one silent past
the stall horizon is not working. Both read `stalled` (run_liveness.stalled_since), with the
time it stopped, and are counted apart from Running.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

from .. import checks_failing, merge_failures
from ..run_payload import run_columns
from . import work_outcome, work_stages
from .new_work import issue_of
from .titles import prd_title, short_title
from ...identity.cascade import halt_words
from .common import (ENDED_RUN, LIVE_RUN, halted_run, age, agents, as_json, aware, face, href,
                     is_local_project, iso, pr_number,
                     project_href, words)

#: The station strip (contract §3 `stages`), with the capabilities that belong to each.
STATIONS: tuple[tuple[str, str, frozenset], ...] = (
    ("plan", "P", frozenset({"research", "meeting"})),
    ("design", "D", frozenset({"spec_review", "architecture", "ux_review"})),
    ("build", "B", frozenset({"build", "test", "more_tests", "retry_build", "preview", "report",
                              "document", "security_fix", "dq_remediation_fix"})),
    ("review", "R", frozenset({"review", "security_review", "security_scan", "security_panel",
                               "security_decide", "security_rereview", "security_report", "plrr",
                               "cost_check"})),
    ("pr", "PR", frozenset({"wait_for_ci", "release_approval"})),
    ("ship", "S", frozenset({"deploy", "redeploy", "smoke_test", "monitoring_pack", "monitor",
                             "notify", "verify_recovery", "teardown_preview"})),
)
STATION_LABELS = {"plan": "Plan", "design": "Decide", "build": "Build", "review": "Review",
                  "pr": "PR", "ship": "Ship"}

_DONE_STEP = ("succeeded", "skipped")
_LIVE_STEP = ("running", "leased", "ready")
_FAILED_STEP = ("failed", "deadlettered")
_INTERNAL = "internal"


def _station_of(capability: str, step_kind: str) -> Optional[str]:
    for key, _letter, caps in STATIONS:
        if capability in caps:
            return key
    if step_kind == "decision":
        return "design"
    return None


def kind_of(workflow_key: Optional[str], given: Any = None) -> str:
    if str(given or "") in ("feature", "bug", "fix", "ticket", "chore", "incident"):
        return str(given)
    key = str(workflow_key or "").lower()
    if "incident" in key or "investigat" in key:
        return "incident"
    if "fix" in key or "bug" in key:
        return "bug"
    if any(w in key for w in ("chore", "upgrade", "dependency", "cleanup")):
        return "chore"
    return "feature"


def run_state(status: str, gate_open: bool) -> str:
    """A workflow run's status → the shared `work_state`."""
    if gate_open:
        return "needs_you"
    if status in ("queued", "validating"):
        return "planned"
    if status in LIVE_RUN:
        return "running"
    if status in ("completed", "merged"):
        return "done"
    if status == "cancelled":
        return "done"
    return "failed"


def stages(spec: Mapping[str, Any], steps: Mapping[str, Mapping[str, Any]], *,
           has_pr: bool, finished: bool) -> list[dict[str, str]]:
    """The six stations, each done | now | waiting | todo | failed | skipped."""
    grouped: dict[str, list[str]] = {}
    for spec_step in spec.get("steps") or []:
        if not isinstance(spec_step, dict):
            continue
        binding = spec_step.get("binding") if isinstance(spec_step.get("binding"), dict) else {}
        cap = str(binding.get("capability") or spec_step.get("capability") or "")
        station = _station_of(cap, str(spec_step.get("kind") or ""))
        if station:
            grouped.setdefault(station, []).append(str(spec_step.get("id") or ""))
    out = []
    for key, letter, _caps in STATIONS:
        ids = grouped.get(key) or []
        got = [steps.get(i) or {} for i in ids]
        statuses = [str(s.get("status") or "pending") for s in got]
        if key == "pr" and has_pr and not ids:
            state = "done"
        elif not ids:
            state = "skipped"
        elif any(s in _FAILED_STEP for s in statuses):
            state = "failed"
        elif any(s.get("gate_open") or s.get("waiting_on_person") for s in got):
            state = "waiting"
        elif all(s in _DONE_STEP for s in statuses):
            state = "skipped" if all(s == "skipped" for s in statuses) else "done"
        elif any(s in _LIVE_STEP or s == "waiting" for s in statuses) or any(
                s in _DONE_STEP for s in statuses):
            state = "now"
        else:
            state = "todo"
        if key == "pr" and has_pr and state in ("todo", "skipped"):
            state = "done"
        if finished and state in ("now", "todo") and not any(s in _FAILED_STEP for s in statuses):
            state = "skipped" if state == "todo" else state
        out.append({"key": key, "label": letter, "name": STATION_LABELS[key], "state": state})
    return out


def _decided(strip: list[dict[str, str]], steps: Mapping[str, Mapping[str, Any]]
             ) -> list[dict[str, str]]:
    """THE D STATION IS THE PERSON'S DECISION ON THE PLAN (05-12/25, 05b-09). A workflow with no
    spec-review step still holds for its PRD when the panel's spec needs a person (the meeting
    step records `spec_decision_id` while it waits, `spec_approved_by` once approved): then D is
    that decision — waiting while it is open, done once a person approved it — and Plan is done
    (the panel finished). Where BOSS never waited on a person (an auto-approved PRD) D stays
    skipped: "You approve" only where BOSS really waits."""
    design = next((st for st in strip if st["key"] == "design"), None)
    if design is None or design["state"] != "skipped":
        return strip
    held = next((st for st in steps.values()
                 if isinstance(st.get("output"), dict) and st["output"].get("spec_decision_id")),
                None)
    if held is None:
        return strip
    status = str(held.get("status") or "")
    if held.get("gate_open") or status == "waiting":
        state, plan = "waiting", "done"
    elif status in _DONE_STEP or held["output"].get("spec_approved_by"):
        state, plan = "done", None
    elif status in _FAILED_STEP:
        state, plan = "failed", None
    else:
        return strip
    return [{**st, "state": state} if st["key"] == "design" else
            {**st, "state": plan} if st["key"] == "plan" and plan and st["state"] in ("waiting", "now")
            else st for st in strip]


def _checks_failing_review(strip: list[dict[str, Any]], merge_pr: Optional[Mapping[str, Any]]
                           ) -> list[dict[str, Any]]:
    """A CHANGE OPENED WITH ITS CHECKS FAILING DID NOT PASS REVIEW & TESTS: that station is
    failed (red) while its merge waits, never a green tick beside "checks failing". A later
    attempt still fixing it (merge_pr.fixing) is BOSS at work there, so it is left alone."""
    if not merge_pr or not merge_pr.get("checks_failing") or merge_pr.get("fixing"):
        return strip
    return [{**s, "state": "failed"} if s["key"] == "review" else s for s in strip]


def _with_merge(strip: list[dict[str, str]], merge_open: bool) -> list[dict[str, str]]:
    """A pull request waiting on a person's merge: the PR station waits on them."""
    if not merge_open:
        return strip
    return [{**s, "state": "waiting"} if s["key"] == "pr" else s for s in strip]


def _waits_on_merge(gate: Optional[Mapping[str, Any]], merge: Optional[Mapping[str, Any]]
                    ) -> bool:
    """A GATE THAT ONLY WAITS FOR THE MERGE is the merge, not a question of its own: a deploy
    step that holds until its change merges ("Waiting for the merge: approve Change #3 to merge
    it. Nothing is deployed until it is merged.") parks on the build's merge decision, so its
    gate reads open. Its one action is that merge — never "Approve deploy" when the deploy runs
    by itself after it (park-bench-map 2026-11-19: the row said Approve deploy, the drawer said
    Merge change #3)."""
    if gate is None:
        return False
    out = gate.get("output") if isinstance(gate.get("output"), Mapping) else {}
    awaited = out.get("await") if isinstance(out.get("await"), Mapping) else {}
    if str(awaited.get("kind") or "") == "merge":
        return True
    return bool(merge is not None and gate.get("decision_id")
                and str(gate.get("decision_id")) == str(merge.get("decision_id") or ""))


#: The build station's own steps: the build itself. Passes after it (more tests, a preview, a
#: report) sit in the same station but never un-finish the build that produced the change.
_PRIMARY_BUILD = frozenset({"build", "retry_build", "security_fix", "dq_remediation_fix"})


def _built(strip: list[dict[str, str]], spec: Mapping[str, Any],
           steps: Mapping[str, Mapping[str, Any]], builds: list[Mapping[str, Any]]
           ) -> list[dict[str, str]]:
    """THE BUILD STATION IS THE ATTEMPTS' (park-bench-map 2026-11-19: "Build: in progress" under
    a finished build whose change waited on a merge, because a later More tests pass in the same
    station was still moving). Once the run's build step finished and an attempt completed its
    build (a pull request, or completed), Build is done; a later pass is that pass's, said by
    the row's live line, never the build's."""
    st = next((x for x in strip if x["key"] == "build"), None)
    if st is None or st["state"] not in ("now", "todo", "waiting"):
        return strip
    primary = []
    for spec_step in spec.get("steps") or []:
        if not isinstance(spec_step, dict):
            continue
        binding = spec_step.get("binding") if isinstance(spec_step.get("binding"), dict) else {}
        cap = str(binding.get("capability") or spec_step.get("capability") or "")
        if cap in _PRIMARY_BUILD:
            primary.append(steps.get(str(spec_step.get("id") or "")) or {})
    if not primary or not all(str(p.get("status") or "") in _DONE_STEP for p in primary):
        return strip
    if not any(b.get("pull_request_url") or str(b.get("status") or "") == "completed"
               for b in builds):
        return strip
    return [{**x, "state": "done"} if x["key"] == "build" else x for x in strip]


def _merge_held_ship(strip: list[dict[str, str]], held: bool) -> list[dict[str, str]]:
    """A deploy that only waits for the merge is not waiting on a person: Ship is to do."""
    if not held:
        return strip
    return [{**x, "state": "todo"} if x["key"] == "ship" and x["state"] == "waiting" else x
            for x in strip]


def _gate_word(spec: Mapping[str, Any], step_id: Optional[str]) -> str:
    for step in spec.get("steps") or []:
        if isinstance(step, dict) and str(step.get("id")) == str(step_id):
            binding = step.get("binding") if isinstance(step.get("binding"), dict) else {}
            cap = str(binding.get("capability") or step.get("capability") or "")
            if cap in ("deploy", "redeploy") or "deploy" in str(step_id):
                return "Approve deploy"
            if cap in ("release_approval",):
                return "Approve release"
            if cap in ("spec_review", "architecture", "ux_review") or step.get("kind") == "decision":
                return "Approve plan"
    return "Decide"


def _reviewed_in_build(strip: list[dict[str, str]], builds: list[Mapping[str, Any]]
                       ) -> list[dict[str, str]]:
    """A workflow with no review STEP still reviews: its build runs the review gates. The Review
    station is then the build's: done once a build passed them (it reached a pull request or
    completed), failed while the latest build is in a repair round — never "skipped"."""
    review = next((st for st in strip if st["key"] == "review"), None)
    if review is None or review["state"] != "skipped" or not builds:
        return strip
    latest = builds[-1]
    passed = any(b.get("pull_request_url") or str(b.get("status") or "") == "completed"
                 for b in builds)
    state = ("failed" if str(latest.get("status") or "") == "repairing" and not passed
             else "done" if passed else "now" if str(latest.get("phase") or "") == "validating"
             else "todo")
    return [{**st, "state": state} if st["key"] == "review" else st for st in strip]


def _with_station_facts(strip: list[dict[str, Any]], spec: Mapping[str, Any],
                        steps: Mapping[str, Mapping[str, Any]],
                        roster: Mapping[str, Mapping[str, Any]], now: datetime,
                        builds: list[Mapping[str, Any]] = ()) -> list[dict[str, Any]]:
    """WHO DID EACH STATION, AND HOW LONG IT TOOK (the Work panel's "Who did what" flow): every
    station gets `agent` (the face of command_center.step_agent for its first step that names
    an agent — the same answer as the build page), `started_at` and `duration_s` (the sum of its
    steps' own durations; a step still moving counts up to now). A station no step of the run
    carries (Review inside the build) reads its times from the build attempts. Facts on record,
    never a model call; None where the record has none."""
    from ..command_center import step_agent

    by_station: dict[str, list[tuple[Mapping[str, Any], Mapping[str, Any]]]] = {}
    for spec_step in spec.get("steps") or []:
        if not isinstance(spec_step, dict):
            continue
        binding = spec_step.get("binding") if isinstance(spec_step.get("binding"), dict) else {}
        cap = str(binding.get("capability") or spec_step.get("capability") or "")
        key = _station_of(cap, str(spec_step.get("kind") or ""))
        got = steps.get(str(spec_step.get("id") or ""))
        if key and got:
            by_station.setdefault(key, []).append((spec_step, got))
    out = []
    for st in strip:
        pairs = by_station.get(st["key"]) or []
        agent = None
        if st["key"] != "pr":
            for spec_step, got in pairs:
                who = step_agent(spec_step, {**got, "output": got.get("output") or {}}, {})
                agent = face(roster, who.get("role_key"))
                if agent:
                    break
        starts = [aware(g.get("started_at")) for _s, g in pairs if aware(g.get("started_at"))]
        total = 0.0
        for _s, g in pairs:
            began, ended = aware(g.get("started_at")), aware(g.get("completed_at"))
            if began is None:
                continue
            if ended is None and str(g.get("status") or "") in _LIVE_STEP + ("waiting",):
                ended = now
            if ended is not None and ended > began:
                total += (ended - began).total_seconds()
        if not pairs and st["key"] in ("build", "review") and builds and st["state"] != "skipped":
            starts = [aware(b.get("created_at")) for b in builds if aware(b.get("created_at"))]
            for b in builds:
                began, ended = aware(b.get("created_at")), aware(b.get("updated_at"))
                if began and ended and ended > began:
                    total += (ended - began).total_seconds()
            if st["key"] == "review":
                total = 0.0       # the build's time is the build's; review has no time of its own
        out.append({**st, "agent": agent, "started_at": iso(min(starts)) if starts else None,
                    "duration_s": int(total) if total else None})
    return out


def _decisions(connection: Connection, ids: Iterable[Any]) -> dict[str, dict[str, Any]]:
    """A person's decisions on workflow steps: who decided (in words) and when."""
    from ..people_names import who

    wanted = sorted({str(i) for i in ids if i})
    if not wanted:
        return {}
    rows = connection.execute(text(
        "SELECT id, status, approved_by, approved_at FROM decisions WHERE id = ANY(:ids)"),
        {"ids": wanted}).mappings().all()
    names: dict[str, str] = {}
    out = {}
    for r in rows:
        actor = str(r["approved_by"] or "")
        if actor and actor not in names:
            names[actor] = who(actor, connection)
        out[str(r["id"])] = {"status": r["status"], "who": names.get(actor) if actor else None,
                             "at": iso(r["approved_at"])}
    return out


def _versions(connection: Connection, ids: Iterable[str]) -> dict[str, dict[str, Any]]:
    wanted = sorted({str(i) for i in ids if i})
    if not wanted:
        return {}
    rows = connection.execute(text(
        "SELECT id, spec FROM workflow_versions WHERE id = ANY(:ids)"), {"ids": wanted}).mappings()
    return {str(r["id"]): (as_json(r["spec"], {}) or {}) for r in rows}


def _steps(connection: Connection, run_ids: list[str]) -> dict[str, dict[str, dict[str, Any]]]:
    """run → step_id → its newest iteration (status, output bits, whether its gate is open)."""
    from ..decision_actions import OPEN_STATUSES

    if not run_ids:
        return {}
    rows = connection.execute(text(
        "SELECT DISTINCT ON (s.workflow_run_id, s.step_id) s.workflow_run_id, s.step_id, "
        "s.step_kind, s.status, s.decision_id, s.output, s.started_at, s.completed_at, "
        "s.lease_expires_at, "
        "dd.status AS decision_status FROM workflow_step_runs s "
        "LEFT JOIN decisions dd ON dd.id = s.decision_id WHERE s.workflow_run_id = ANY(:ids) "
        "ORDER BY s.workflow_run_id, s.step_id, s.iteration DESC, s.created_at DESC"),
        {"ids": run_ids}).mappings().all()
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for r in rows:
        output = as_json(r["output"], {}) or {}
        out.setdefault(str(r["workflow_run_id"]), {})[str(r["step_id"])] = {
            "status": r["status"], "step_kind": r["step_kind"], "output": output,
            "decision_id": r["decision_id"],
            "gate_open": bool(r["decision_id"] and r["status"] == "waiting"
                              and r["decision_status"] in OPEN_STATUSES),
            "waiting_on_person": bool(r["status"] == "waiting"
                                      and output.get("waiting_on_person")),
            "started_at": r["started_at"], "completed_at": r["completed_at"],
            "lease_expires_at": r["lease_expires_at"]}
    return out


#: One build attempt's facts (alias `c`), shared by the workflow-run and the standalone read so
#: both call a build Running, Stalled or Done by the same rule (run_liveness.stalled_since).
def _attempt_sql() -> str:
    from ..run_liveness import LAST_ACTIVITY_SQL, live_job_sql, waiting_for_worker_sql

    return (
        "SELECT c.id, c.status, c.phase, c.title, c.pull_request_url, c.pull_request_number, "
        "c.decision_id, dd.status AS decision_status, c.error, c.created_at, c.updated_at, "
        "c.work_item_id, "
        "c.finalize_ctx->>'workflow_run_id' AS wfr, c.finalize_ctx->>'root_run_id' AS root, "
        "c.finalize_ctx->>'parent_run_id' AS parent, "
        "c.finalize_ctx->>'deferred_from_run' AS deferred, "
        "c.finalize_ctx->>'attempt' AS attempt, "
        "c.finalize_ctx->>'app_id' AS app_id, "
        "md5(COALESCE(c.spec->>'instructions', '')) AS brief, "
        "(c.finalize_ctx ? 'change_request') AS asks_change, "
        "c.finalize_ctx->'merge'->>'at' AS merged_at, "
        "c.finalize_ctx->'merge'->>'sha' AS merged_sha, "
        "COALESCE(jsonb_typeof(c.finalize_ctx->'completed_stages') = 'array' AND "
        " jsonb_array_length(c.finalize_ctx->'completed_stages') > 0, false) AS built, "
        "c.finalize_ctx->>'auto_infra_retry' AS auto_retry, "
        "dd.recommendation->'merge_failed'->>'reason' AS merge_failed, "
        "dd.recommendation->'followups' AS followups, "
        "c.state->'deferred_findings' AS deferred_list, "
        # What the merge card leads with (checks_failing.for_work), else the run's own record.
        "COALESCE(dd.recommendation->'checks_failing', c.finalize_ctx->'checks_failing') "
        "AS checks_failing, "
        f"{waiting_for_worker_sql('c')} AS waiting_for_worker, "
        f"{LAST_ACTIVITY_SQL} AS last_activity, {live_job_sql('c')} AS live_job "
        "FROM code_task_runs c LEFT JOIN decisions dd ON dd.id = c.decision_id ")


def _attempt_rows(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    from ..decision_actions import OPEN_STATUSES

    out = []
    for r in rows:
        row = dict(r)
        # The pull request waiting on a person's merge (the build's own decision).
        row["merge_open"] = bool(r["decision_id"] and r["decision_status"] in OPEN_STATUSES)
        out.append(row)
    return out


def _builds(connection: Connection, project_id: str, run_ids: list[str]
            ) -> dict[str, list[dict[str, Any]]]:
    if not run_ids:
        return {}
    rows = _attempt_rows(connection.execute(text(
        _attempt_sql() + "WHERE c.project_id = :p AND c.finalize_ctx->>'workflow_run_id' = ANY(:ids) "
        "ORDER BY c.created_at"), {"p": project_id, "ids": run_ids}).mappings().all())
    out: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        out.setdefault(str(row["wfr"]), []).append(row)
    return out


# ── attempts: a follow-up or a retry belongs to its root build ─────────────────────────────

#: "Follow-up: checks failing — " as a title lead (an em or en dash; a hyphen is ordinary text).
_FOLLOWUP_LEAD = re.compile(r"^\s*Follow-up:\s*([^—–]+?)\s*[—–]\s*", re.I)
_RETRY_TAIL = re.compile(r"\s*·\s*retry\s*\d+\s*$", re.I)


def clean_title(title: Any) -> str:
    """The work's own name: every stacked "Follow-up: … —" lead and "· retry N" tail off."""
    raw = str(title or "").strip()
    t = raw
    for _ in range(20):
        m = _FOLLOWUP_LEAD.match(t)
        if not m:
            break
        t = t[m.end():]
    for _ in range(5):
        t2 = _RETRY_TAIL.sub("", t)
        if t2 == t:
            break
        t = t2
    return t.strip() or raw


def _leads(title: Any) -> int:
    t, n = str(title or ""), 0
    while n < 20:
        m = _FOLLOWUP_LEAD.match(t)
        if not m:
            break
        t, n = t[m.end():], n + 1
    return n


def _reason(title: Any) -> str:
    m = _FOLLOWUP_LEAD.match(str(title or ""))
    said = (m.group(1).strip().lower() if m else "")
    if "review" in said:
        return "review findings"
    return said or "checks failing"


def _attempt_no(value: Any) -> int:
    try:
        return int(str(value or "1"))
    except ValueError:
        return 1


def label_attempts(members: list[dict[str, Any]], root_id: str) -> None:
    """Name each attempt of one piece of work, oldest first: "Build", "Retry 1",
    "Follow-up 2 · checks failing", "Follow-up 2 · retry 1". Sets `attempt_kind` and
    `attempt_label` on every member.

    The links are structural (finalize_ctx): a follow-up carries `deferred_from_run` (the run it
    fixes) and no `attempt`; a retry carries `parent_run_id` and `attempt` ≥ 2. Older follow-ups
    whose retries lost the follow-up mark are recognised by one more "Follow-up:" lead than the
    run they came from."""
    by_id = {str(m["id"]): m for m in members}
    base_of: dict[str, int] = {}
    retries: dict[int, int] = {}
    followups = 0
    for m in sorted(members, key=lambda x: str(iso(x.get("created_at")) or "")):
        mid = str(m["id"])
        parent = str(m.get("parent") or "")
        tried = _attempt_no(m.get("attempt")) >= 2
        up = by_id.get(parent)
        followup = not tried and (bool(m.get("deferred")) or (
            up is not None and _leads(m.get("title")) > _leads(up.get("title"))) or (
            up is None and mid != root_id and _leads(m.get("title")) > 0))
        if followup:
            followups += 1
            base = followups
            m["attempt_kind"] = "followup"
            m["attempt_label"] = f"Follow-up {base} · {_reason(m.get('title'))}"
        elif mid == root_id or not parent:
            base = 0
            m["attempt_kind"] = "build"
            m["attempt_label"] = "Build"
        else:
            base = base_of.get(parent, 0)
            retries[base] = retries.get(base, 0) + 1
            m["attempt_kind"] = "retry"
            m["attempt_label"] = (f"Retry {retries[base]}" if base == 0
                                  else f"Follow-up {base} · retry {retries[base]}")
        base_of[mid] = base


def attempt_state(r: Mapping[str, Any], now: datetime, horizon: float
                  ) -> tuple[str, Optional[datetime]]:
    """A build attempt's work_state, and since when it stalled (run_liveness.stalled_since)."""
    from ..run_liveness import stalled_since

    status = str(r.get("status") or "")
    if status in ("failed", "blocked"):
        state = "failed"
    elif status in ("completed", "cancelled"):
        state = "done"
    elif status == "queued" or r.get("waiting_for_worker"):
        # OBS-02: no worker holds its job yet (run_liveness.waiting_for_worker_sql) — queued,
        # never Running, on every surface.
        state = "planned"
    elif status in ("waiting_for_github", "waiting_on_environment"):
        # BOSSAPP-922: built and committed on this machine, the push waits for GitHub. Never
        # failed, never stalled: BOSS pushes it on its own (the row says when it tries next).
        # BOSSAPP-1561: parked on the environment (no internet, a login, a limit, the disk):
        # never failed, never stalled; its why line says what it waits on and the fix.
        return "running", None
    else:
        state = "running"
    if r.get("merge_open") and state != "failed":
        return "needs_you", None
    if state != "running":
        return state, None
    since = stalled_since(status=status, phase=r.get("phase"),
                          last_activity=aware(r.get("last_activity")) or aware(r.get("updated_at")),
                          live_job=bool(r.get("live_job")), now=now, horizon_seconds=horizon)
    return ("stalled", since) if since else ("running", None)


def _horizon() -> float:
    from ...config import get_settings
    from ..run_liveness import stall_horizon_seconds

    try:
        return float(stall_horizon_seconds(get_settings()))
    except Exception:  # noqa: BLE001 — the default horizon, never a failed tab
        return float(stall_horizon_seconds(None))


def _build_strip(r: Mapping[str, Any], state: str) -> list[dict[str, str]]:
    """The six stations of a build on its own (no workflow run): Plan and Decide skipped."""
    phases = ("queued", "provisioning", "coding", "validating", "opening_pr", "done")
    phase = str(r.get("phase") or "queued")
    at = phases.index(phase) if phase in phases else 0
    pr_url = r.get("pull_request_url")
    merge_open = bool(r.get("merge_open"))
    # A repair round: its checks failed at review and the work moved to the next attempt.
    repairing = str(r.get("status") or "") == "repairing" and phase == "done" and not pr_url

    def st(first: int, last: int) -> str:
        if state == "failed" and first <= at <= last:
            return "failed"
        if at > last or state == "done":
            return "done"
        if first <= at <= last:
            return "now"
        return "todo"

    if (state == "failed" and at == len(phases) - 1 and not pr_url and not merge_open
            and r.get("built") is False):
        # IT NEVER BUILT (stranger test r6: a model refusal before any stage ran read
        # "Build done, Review & test done"): the failure is the build's, nothing after it ran.
        return [{"key": "plan", "label": "P", "name": "Plan", "state": "skipped"},
                {"key": "design", "label": "D", "name": "Decide", "state": "skipped"},
                {"key": "build", "label": "B", "name": "Build", "state": "failed"},
                {"key": "review", "label": "R", "name": "Review", "state": "todo"},
                {"key": "pr", "label": "PR", "name": "PR", "state": "todo"},
                {"key": "ship", "label": "S", "name": "Ship", "state": "skipped"}]
    review = "failed" if repairing else st(3, 3)
    pr = "waiting" if merge_open else "done" if pr_url else "todo" if repairing else st(4, 4)
    if state == "failed" and at == len(phases) - 1 and not pr_url and not merge_open:
        # FAILED AFTER ITS LAST PHASE (phase 'done', no PR): it stopped saving or opening its
        # change — the PR station failed, never a strip of ticks over a build that failed
        # (recipe-box 2026-11-18: "git add failed" read B ✓ R ✓ PR ✓). A merge still pending
        # on an earlier attempt keeps PR waiting (amber), never a red ✗ over it.
        pr = "failed"
    return [{"key": "plan", "label": "P", "name": "Plan", "state": "skipped"},
            {"key": "design", "label": "D", "name": "Decide", "state": "skipped"},
            {"key": "build", "label": "B", "name": "Build", "state": st(0, 2)},
            {"key": "review", "label": "R", "name": "Review", "state": review},
            {"key": "pr", "label": "PR", "name": "PR", "state": pr},
            {"key": "ship", "label": "S", "name": "Ship", "state": "skipped"}]


def _attempt_item(project_id: str, r: Mapping[str, Any], costs: Mapping[str, int],
                  latest_id: str) -> dict[str, Any]:
    pr_url = r.get("pull_request_url")
    state = str(r["_state"])
    # An older attempt left `repairing` handed its work to the next one: history, not stuck.
    if state == "stalled" and str(r["id"]) != latest_id:
        state = "handed_on"
    # A FINISHED BUILD IS DONE (dry run 4: a completed follow-up read "Waiting"): the merge its
    # change waits on is the work's next step, said on the work's own row.
    if state == "needs_you" and str(r.get("status") or "") == "completed":
        state = "done"
    return {
        "id": str(r["id"]), "label": r.get("attempt_label") or "Build",
        "kind": r.get("attempt_kind") or "build", "title": r.get("title") or "",
        "state": state, "status": str(r.get("status") or ""),
        "created_at": iso(r.get("created_at")), "updated_at": iso(r.get("updated_at")),
        "stalled_since": iso(r.get("_since")) if state == "stalled" else None,
        "cost_usd": round(costs.get(str(r["id"]), 0) / 1_000_000, 2),
        "list_usd": list_usd(costs, [str(r["id"])]),
        "pr": ({"number": r.get("pull_request_number") or pr_number(pr_url),
                "external_url": pr_url} if pr_url else None),
        "build": href(project_id, area="code_tasks", view="apps", build=r["id"]),
        "href": project_href(project_id, tab="work", drawer=f"build:{r['id']}"),
    }


def _group_fields(project_id: str, members: list[dict[str, Any]], root_id: str,
                  costs: Mapping[str, int]) -> dict[str, Any]:
    """`attempts` (newest first), the counts and the latest attempt, for one piece of work."""
    label_attempts(members, root_id)
    ordered = sorted(members, key=lambda x: str(iso(x.get("created_at")) or ""), reverse=True)
    latest = ordered[0] if ordered else None
    attempts = _collapse_auto_retries(
        [(_attempt_item(project_id, m, costs, str(latest["id"]) if latest else ""), m)
         for m in ordered])
    return {"attempts": attempts if len(attempts) > 1 else [],
            "attempt_count": len(attempts),
            "followups": sum(1 for a in attempts if a["kind"] == "followup"),
            "retries": sum(1 for a in attempts if a["kind"] == "retry"),
            "latest": latest}


def _collapse_auto_retries(pairs: list[tuple[dict[str, Any], Mapping[str, Any]]]
                           ) -> list[dict[str, Any]]:
    """BOSS's automatic platform retries of one attempt are ONE line, "BOSS tried 3 times" —
    never "Retry 14 … Retry 1" (stranger test r6). Newest first; the line is the newest automatic
    attempt, counting the attempt it retried."""
    out: list[dict[str, Any]] = []
    run: list[dict[str, Any]] = []
    for item, row in pairs:
        if str(row.get("auto_retry") or "").strip() not in ("", "0", "false"):
            run.append(item)
            continue
        if run:
            out.append({**run[0], "kind": "auto_retry", "auto_retries": len(run),
                        "label": f"BOSS tried {len(run) + 1} times"})
            run = []
        out.append(item)
    if run:
        out.append({**run[0], "kind": "auto_retry", "auto_retries": len(run),
                    "label": f"BOSS tried {len(run) + 1} times"})
    return out


class Costs(dict):
    """Money (micros) per build, and `included`: what a subscription's calls would have cost at
    list price, per build — never money, but never a bare $0.00 either (cost_words)."""

    def __init__(self, money: dict[str, int], included: dict[str, int]):
        super().__init__(money)
        self.included = included


def _cost(connection: Connection, build_ids: list[str]) -> Costs:
    """Money (micros) per build from llm_calls (a subscription's calls are $0), with the list
    price of the included calls beside it."""
    from ..included_spend import LLM_INCLUDED_SQL, LLM_MONEY_SQL

    if not build_ids:
        return Costs({}, {})
    rows = connection.execute(text(
        f"SELECT code_task_run_id AS b, sum({LLM_MONEY_SQL}) AS m, sum({LLM_INCLUDED_SQL}) AS i "
        "FROM llm_calls WHERE code_task_run_id = ANY(:ids) GROUP BY code_task_run_id"),
        {"ids": build_ids}).mappings().all()
    return Costs({str(r["b"]): int(r["m"] or 0) for r in rows},
                 {str(r["b"]): int(r["i"] or 0) for r in rows})


def list_usd(costs: Mapping[str, int], ids: Iterable[str]) -> Optional[float]:
    """The list price of the subscription calls of these builds, in dollars (None when none)."""
    included = getattr(costs, "included", {}) or {}
    micros = sum(int(included.get(str(i), 0)) for i in ids)
    return round(micros / 1_000_000, 2) if micros else None


def _deploys(connection: Connection, project_id: str, run_ids: list[str]) -> dict[str, dict]:
    if not run_ids:
        return {}
    rows = connection.execute(text(
        "SELECT DISTINCT ON (workflow_run_id) id, workflow_run_id, status, open_url "
        "FROM stack_deployments WHERE project_id = :p AND workflow_run_id = ANY(:ids) "
        "ORDER BY workflow_run_id, created_at DESC"), {"p": project_id, "ids": run_ids}).mappings()
    return {str(r["workflow_run_id"]): dict(r) for r in rows}


def _previews(connection: Connection, build_ids: list[str]) -> dict[str, str]:
    if not build_ids:
        return {}
    rows = connection.execute(text(
        "SELECT DISTINCT ON (run_id) id, run_id FROM app_previews WHERE run_id = ANY(:ids) "
        "AND status IN ('running', 'starting') ORDER BY run_id, created_at DESC"),
        {"ids": build_ids}).mappings().all()
    out = {}
    for r in rows:
        url = _preview_url(str(r["id"]))
        if url:
            out[str(r["run_id"])] = url
    return out


def _preview_rows(connection: Connection, build_ids: list[str]) -> dict[str, dict[str, Any]]:
    """build → its newest preview, whatever its state (the Your app card's read)."""
    if not build_ids:
        return {}
    return {str(r["run_id"]): dict(r) for r in connection.execute(text(
        "SELECT DISTINCT ON (run_id) id, run_id, status, error FROM app_previews "
        "WHERE run_id = ANY(:ids) AND COALESCE(mode, '') <> 'fixture' "
        "ORDER BY run_id, created_at DESC"), {"ids": build_ids}).mappings()}


def _preview_app(rows: Mapping[str, Mapping[str, Any]], members: list[Mapping[str, Any]],
                 merge: Optional[Mapping[str, Any]]) -> Optional[dict[str, Any]]:
    """THE CHANGE'S OWN PREVIEW (operator, 2026-11-19: "can't find a change's preview to verify
    it before merging"): the build whose merge is open, else the newest one with a preview,
    shaped like the Your app card (your_app.cards) so the console opens or recreates it with the
    same buttons. None when no attempt has a change to show."""
    from .your_app import STATE_WORDS, preview_href, sleep_state

    ordered = sorted(members, key=lambda m: str(iso(m.get("created_at")) or ""), reverse=True)
    build = merge or next((m for m in ordered if str(m["id"]) in rows), None) or next(
        (m for m in ordered if m.get("pull_request_url")
         and str(m.get("status") or "") == "completed"), None)
    if build is None:
        return None
    prev = rows.get(str(build["id"]))
    state = sleep_state(prev["status"], prev["error"]) if prev else "none"
    return {"run_id": str(build["id"]), "preview_id": prev["id"] if prev else None,
            "state": state, "words": STATE_WORDS[state],
            "recreate": state in ("asleep", "stopped", "failed"),
            "href": preview_href(prev["id"]) if prev and state in ("running", "starting", "asleep")
            else None}


def _preview_url(preview_id: str) -> str:
    try:
        from ...config import get_settings
        from ..preview_service import public_preview_url

        return public_preview_url(preview_id, settings=get_settings())
    except Exception:  # noqa: BLE001 — a link is a help, never a failed tab
        return ""


def _standalone_groups(connection: Connection, project_id: str, limit: int
                       ) -> dict[str, dict[str, Any]]:
    """Builds started on their own (no workflow run of their own), grouped by their root build:
    root id → {"root": the root's row, "members": every attempt in the window, root included}.

    A follow-up or a retry carries its lineage's `root_run_id`, so the follow-up of a follow-up
    of a retry still names the build that started it all."""
    from ..code_task_service import _internal_run_prefixes  # noqa: SLF001 — the one definition

    params: dict[str, Any] = {"p": project_id, "n": max(limit * 5, 200)}
    clauses = []
    for i, prefix in enumerate(_internal_run_prefixes()):
        clauses.append(f"lower(coalesce(c.title, '')) NOT LIKE :pre{i}")
        params[f"pre{i}"] = f"{prefix}%"
    rows = _attempt_rows(connection.execute(text(
        _attempt_sql() + "WHERE c.project_id = :p "
        "AND COALESCE(c.finalize_ctx->>'workflow_run_id', '') = '' "
        + ("AND " + " AND ".join(clauses) + " " if clauses else "")
        + "ORDER BY c.created_at DESC LIMIT :n"), params).mappings().all())
    groups: dict[str, dict[str, Any]] = {}
    for r in rows:
        groups.setdefault(str(r["root"] or r["id"]), {"root": None, "members": []})["members"].append(r)
    seen = {str(r["id"]) for r in rows}
    missing = [k for k in groups if k not in seen]
    found = {str(r["id"]): r for r in _attempt_rows(connection.execute(text(
        _attempt_sql() + "WHERE c.project_id = :p AND c.id = ANY(:ids)"),
        {"p": project_id, "ids": missing}).mappings().all())} if missing else {}
    for key, g in groups.items():
        root = next((m for m in g["members"] if str(m["id"]) == key), None) or found.get(key)
        g["root"] = root
        # A root outside the window is still the work's first attempt (unless a workflow run
        # owns it: then the run's own read lists it).
        if root is not None and str(root["id"]) not in {str(m["id"]) for m in g["members"]} \
                and not root.get("wfr"):
            g["members"].append(root)
    return groups


def _settle_merged(members: list[dict[str, Any]]) -> None:
    """A PULL REQUEST MERGED ON RECORD ASKS NOBODY TO MERGE IT (pr_merge, pr_follow_up): every
    attempt carrying a merged pull request is not waiting on a merge, whatever its own question
    still says. Hello World (2026-11-08): #236 was merged by BOSS, and the run still read
    "Ready to merge · Merge PR #236" from a later attempt's question."""
    merged = {str(m["pull_request_url"]) for m in members
              if m.get("merged_sha") and m.get("pull_request_url")}
    for m in members:
        if m.get("merge_open") and (m.get("merged_sha")
                                    or str(m.get("pull_request_url") or "") in merged):
            m["merge_open"] = False


def _followups_of(raw: Any) -> Optional[dict[str, Any]]:
    """{count, queued, words} of a merge card's follow-ups record, else None."""
    from ..quality_bar import followup_words

    rec = as_json(raw, None) if not isinstance(raw, Mapping) else raw
    if not isinstance(rec, Mapping) or not int(rec.get("count") or 0):
        return None
    return {"count": int(rec["count"]), "queued": bool(rec.get("queued")),
            "words": str(rec.get("words") or followup_words(rec))}


def _merge_links(members: list[dict[str, Any]], merge: Optional[Mapping[str, Any]],
                 acceptance: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """`merge_pr`: the pull request the open merge question is about (a follow-up after a merged
    one says which), and `merged_pr`: the newest pull request merged on record."""
    ordered = sorted(members, key=lambda m: str(iso(m.get("created_at")) or ""))
    done = next((m for m in reversed(ordered) if m.get("merged_sha")
                 and m.get("pull_request_url")), None)
    out: dict[str, Any] = {"merge_pr": None, "merged_pr": None}
    if done is not None:
        out["merged_pr"] = {"number": done.get("pull_request_number")
                            or pr_number(done["pull_request_url"]),
                            "external_url": done["pull_request_url"],
                            # The commit BOSS merged it as: the Last good run's "Code at" (P-5).
                            "sha": str(done.get("merged_sha") or "") or None}
    if merge is not None and merge.get("pull_request_url"):
        url = merge["pull_request_url"]
        after = (out["merged_pr"] or {}).get("number") \
            if done is not None and str(done["pull_request_url"]) != str(url) else None
        out["merge_pr"] = {"number": merge.get("pull_request_number") or pr_number(url),
                           "external_url": url, "follow_up_of": after,
                           # Its last merge failed (merge_failures): said, never "Ready".
                           "failed": merge_failures.local_words(merge.get("merge_failed"), url) or None,
                           # Opened with its checks failing (checks_failing.py): said, never
                           # "Ready" — the same record its merge card shows.
                           "checks_failing": checks_failing.for_work(merge.get("checks_failing"))}
        # Ready WITH follow-ups (quality_bar.merge_followups): still "Ready to merge", with how
        # many BOSS is fixing after it. Only when there are some.
        _f = _followups_of(merge.get("followups"))
        if _f:
            out["merge_pr"]["followups"] = _f
        # The build that opened this change (the Work panel's "What was built" reads it).
        out["merge_pr"]["build_id"] = str(merge["id"])
        out["merge_pr"]["fixing"] = _fixing(members, merge)
        out["merge_pr"]["acceptance"] = (acceptance or {}).get(str(merge["id"]))
    return out


def _fixing(members: list[dict[str, Any]], merge: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """A LATER ATTEMPT STILL FIXING THE CHANGE THAT WAITS ON A MERGE (park-bench-map 2026-11-19:
    "Ready to merge · Merge change #3" while Follow-up 1 was in review round 2 fixing 4 findings
    on #3). A follow-up or retry made after the merge's build, still moving, and on the same
    change (its own change number is that one, or it has none yet): {attempt, label, state,
    since, findings}. None when nothing is fixing it."""
    from .explained import review_comments

    number = merge.get("pull_request_number") or pr_number(merge.get("pull_request_url"))
    at = str(iso(merge.get("created_at")) or "")
    live = [m for m in members if str(iso(m.get("created_at")) or "") > at
            and m.get("_state") in ("running", "stalled", "planned")
            and (not m.get("pull_request_url") or (m.get("pull_request_number")
                 or pr_number(m.get("pull_request_url"))) == number)]
    if not live:
        return None
    newest = max(live, key=lambda m: str(iso(m.get("created_at")) or ""))
    found = review_comments(as_json(merge.get("deferred_list"), []) or [])
    return {"attempt": str(newest["id"]), "label": newest.get("attempt_label") or "Follow-up",
            "state": newest.get("_state"), "since": iso(newest.get("created_at")),
            "findings": len(found["items"]) or None}


def _acceptance(connection: Connection, build_ids: Iterable[str]) -> dict[str, dict[str, int]]:
    """build → its newest acceptance check's counts {met, partial, missing, total}."""
    wanted = sorted({str(i) for i in build_ids if i})
    if not wanted:
        return {}
    rows = connection.execute(text(
        "SELECT DISTINCT ON (code_task_run_id) code_task_run_id AS b, counts FROM acceptance_checks "
        "WHERE code_task_run_id = ANY(:ids) ORDER BY code_task_run_id, created_at DESC"),
        {"ids": wanted}).mappings().all()
    out = {}
    for r in rows:
        c = as_json(r["counts"], {}) or {}
        got = {k: int(c.get(k) or 0) for k in ("met", "partial", "missing", "unjudged")}
        total = sum(got.values())
        if total:
            out[str(r["b"])] = {"met": got["met"], "partial": got["partial"],
                                "missing": got["missing"], "total": total}
    return out


def _states(members: list[dict[str, Any]], now: datetime, horizon: float) -> None:
    for m in members:
        m["_state"], m["_since"] = attempt_state(m, now, horizon)


def _input_file(run_input: Mapping[str, Any]) -> Optional[str]:
    """The name of the file a run started from (`start_from`), never its content."""
    name = run_input.get("start_from")
    if not isinstance(name, str) or not name.strip():
        return None
    return name.strip().rsplit("/", 1)[-1][:120] or None


def step_is_live(step: Mapping[str, Any], now: datetime) -> bool:
    """A step a worker holds NOW: running or leased with its lease still current. An expired
    lease is a worker that stopped answering (stuck_work's "lost"), never live work."""
    if str(step.get("status") or "") not in ("running", "leased"):
        return False
    lease = aware(step.get("lease_expires_at"))
    return lease is None or lease > now


def _moved_at(run: Mapping[str, Any], run_steps: Mapping[str, Mapping[str, Any]],
              latest: Optional[Mapping[str, Any]]) -> Optional[datetime]:
    """The newest sign of life of a workflow run: its own row, a step starting or ending, or
    its latest build's last activity."""
    seen = [aware(run.get("updated_at"))]
    for st in run_steps.values():
        seen += [aware(st.get("completed_at")), aware(st.get("started_at"))]
    if latest is not None:
        seen += [aware(latest.get("last_activity")), aware(latest.get("updated_at"))]
    got = [t for t in seen if t is not None]
    return max(got) if got else None


def _run_items(connection: Connection, project_id: str, limit: int,
               roster: Mapping[str, Mapping[str, Any]], now: datetime,
               standalone: dict[str, dict[str, Any]], horizon: float,
               only: Optional[list[str]] = None) -> list[dict[str, Any]]:
    """The project's workflow runs as Work rows, newest first (`only`: just these run ids —
    the Runs tab's last good run when it is older than the page it lists)."""
    from ..command_center import step_agent
    from ..run_liveness import HANDED_OFF_GRACE_SECONDS

    runs = [dict(r) for r in connection.execute(text(
        "SELECT r.id, r.status, r.created_at, r.updated_at, r.completed_at, r.workflow_version_id, "
        "r.work_item_id, "
        "r.input->>'title' AS title, r.input->>'directive' AS directive, "
        "r.input->>'short_title' AS short_title, "
        "r.input->>'work_kind' AS work_kind, r.input->>'source_ref' AS source_ref, "
        "r.input->>'source_url' AS source_url, r.input->>'repository' AS repository, "
        "r.error, r.blocked_reason, d.name AS workflow, r.input AS run_input, r.rerun_of, "
        "d.workflow_key, (SELECT count(*) FROM workflow_runs n WHERE n.project_id = r.project_id "
        "AND n.created_at <= r.created_at) AS run_number "
        "FROM workflow_runs r JOIN workflow_definitions d ON "
        "d.id = r.workflow_definition_id WHERE r.project_id = :p AND d.namespace = 'product' "
        "AND COALESCE(r.mode, 'normal') <> 'test' "
        + ("AND r.id = ANY(:only) " if only is not None else "")
        + "ORDER BY r.created_at DESC LIMIT :n"),
        {"p": project_id, "n": limit, **({"only": list(only)} if only is not None else {})}
    ).mappings().all()]
    if not runs:
        return []
    ids = [str(r["id"]) for r in runs]
    specs = _versions(connection, (r["workflow_version_id"] for r in runs))
    steps = _steps(connection, ids)
    builds = _builds(connection, project_id, ids)
    # A follow-up started before follow-ups carried their workflow run: its ROOT build names the
    # run, so the follow-up joins that run's row instead of standing alone.
    attached: dict[str, list[dict[str, Any]]] = {}
    for key in [k for k, g in standalone.items() if (g["root"] or {}).get("wfr") in set(ids)]:
        g = standalone.pop(key)
        attached.setdefault(str(g["root"]["wfr"]), []).extend(
            m for m in g["members"] if str(m["id"]) != key)
    all_builds = [str(b["id"]) for bs in builds.values() for b in bs] + [
        str(m["id"]) for ms in attached.values() for m in ms]
    costs = _cost(connection, all_builds)
    deploys = _deploys(connection, project_id, ids)
    previews = _previews(connection, all_builds)
    preview_rows = _preview_rows(connection, all_builds)
    decided = _decisions(connection, [st.get("decision_id") for rs in steps.values()
                                      for st in rs.values() if st.get("step_kind") == "decision"])
    out = []
    for r in runs:
        rid = str(r["id"])
        spec = specs.get(str(r["workflow_version_id"]), {})
        run_steps = steps.get(rid, {})
        own = builds.get(rid, [])
        members = own + [m for m in attached.get(rid, []) if str(m["id"]) not in
                         {str(b["id"]) for b in own}]
        members.sort(key=lambda m: str(iso(m.get("created_at")) or ""))
        _settle_merged(members)
        _states(members, now, horizon)
        group = _group_fields(project_id, members, str(members[0]["id"]) if members else "", costs)
        latest = group.pop("latest")
        gate_id = next((sid for sid, st in run_steps.items() if st["gate_open"]), None)
        gate = run_steps.get(gate_id) if gate_id else None
        waiting_step = next((st for st in run_steps.values() if st.get("waiting_on_person")), None)
        merge = next((b for b in reversed(members) if b.get("merge_open")), None)
        if str(r["status"]) in ENDED_RUN:
            # AN ENDED RUN ASKS NOTHING (the rejected onboarding run read "Your move: Merge change
            # #26"): its open change, gate or wait belonged to the run, which said no.
            gate_id = gate = waiting_step = merge = None
        elif halted_run(r["status"], r["blocked_reason"]):
            # A HALTED RUN'S MERGE IS NOT ACTIONABLE NOW (video 2: three Nov 22 runs paused on an
            # expired permission read "Your move: Merge change #25"): merging would move nothing
            # until the run is started again — its halt line says that, and is the one move.
            merge = None
        # A gate that only waits for the merge IS the merge (one next step, one action).
        merge_held = _waits_on_merge(gate, merge) and merge is not None
        if merge_held:
            gate_id, gate = None, None
        merge_links = _merge_links(members, merge,
                                   _acceptance(connection, [merge["id"]]) if merge else None)
        # THE PULL REQUEST SHOWN IS THE ONE IN QUESTION: the one waiting on a merge, else the
        # one merged, else the run's own — never the run's first PR beside a later one's merge.
        pr_url = ((merge_links["merge_pr"] or merge_links["merged_pr"] or {})
                  .get("external_url")) or next(
            (s["output"].get("pull_request_url") for s in run_steps.values()
             if s["output"].get("pull_request_url")), None) or next(
            (b["pull_request_url"] for b in reversed(members) if b["pull_request_url"]), None)
        status = str(r["status"])
        # A MERGED CHANGE IS DONE (dry run 4: change #18 merged, its wrapper run was cancelled
        # and the row read "Cancelled"): the work's status is the change's.
        if status == "cancelled" and merge_links["merged_pr"] and merge is None:
            status = "merged"
        state = run_state(status, gate is not None or merge is not None or waiting_step is not None)
        since = None
        if latest is not None and latest["_state"] == "stalled" and state == "running":
            # The run waits on a build that stopped moving, and nothing else in the run moved.
            moved = [t for t in [aware(r["updated_at"])] + [
                aware(st.get("completed_at")) or aware(st.get("started_at"))
                for st in run_steps.values()] if t]
            last = max(moved) if moved else None
            if last is None or (now - last).total_seconds() >= HANDED_OFF_GRACE_SECONDS:
                state, since = "stalled", latest["_since"]
        elif latest is not None and state in ("done", "failed") and latest not in own \
                and latest["_state"] in ("running", "stalled", "planned"):
            # A follow-up after the run ended is where this work is now.
            state, since = latest["_state"], latest["_since"]
        finished = state in ("done", "failed")
        faces: list[dict[str, Any]] = []
        seen: set[str] = set()
        spec_steps = {str(s.get("id")): s for s in spec.get("steps") or [] if isinstance(s, dict)}
        for sid, st in run_steps.items():
            who = step_agent(spec_steps.get(sid, {}), {**st, "output": st["output"]}, {})
            f = face(roster, who.get("role_key"))
            if f and f["role_key"] not in seen:
                seen.add(f["role_key"])
                faces.append(f)
        build = latest
        deploy = deploys.get(rid)
        cost = sum(costs.get(str(b["id"]), 0) for b in members)
        number = pr_number(pr_url) if pr_url else None
        title = r["title"] or r["workflow"]
        # THE WORK'S NAME, MADE ONCE: a stored short title, else its PRD's heading (the panel
        # named it), else the brief's lead clause — never the person's first words.
        prd = next((st["output"].get("prd_markdown") for st in run_steps.values()
                    if st["output"].get("prd_markdown")), None)
        named = r.get("short_title") or prd_title(prd)
        kind = kind_of(r["workflow_key"], r["work_kind"])
        # WHAT THE WORK IS (work_outcome): code-delivery work keeps its stations; any other run
        # is drawn as its workflow's own steps and told by what it found or produced.
        shape, flow, told = "code", [], None
        if not work_outcome.delivers_code(spec, has_builds=bool(members), has_pr=bool(pr_url)):
            flow = work_outcome.step_flow(spec, run_steps, roster=roster, now=now,
                                          finished=finished, decisions=decided)
            told = work_outcome.outcome(
                spec, run_steps, kind=kind, title=title, directive=r["directive"],
                run_input=as_json(r["run_input"], {}) or {}, state=state, decisions=decided,
                run_href=href(project_id, area="delivery_workflows", wfr=rid))
            shape = told["shape"]
            if shape == "job" and not r["work_kind"]:
                kind = "job"
        out.append({
            "id": rid, "source": "workflow_run", "source_label": "Workflow",
            # "Run #43": the run's number in its project (the drawer's story counts the same way).
            "run_number": int(r["run_number"] or 0) or None,
            # A short NAME (titles.short_title), never the brief's first words.
            "label": short_title(title, r["directive"], stored=named), "title": title,
            "kind": kind, "state": state, "status": status,
            # code | investigation | job, its workflow's own steps (code work: none — its
            # stations), and what it found or produced (work_outcome.outcome).
            "shape": shape, "flow": flow, "outcome": told,
            # THE WORKFLOW'S OWN STEPS, EACH WITH ITS STAGE (Plan · Build · Ship · Live): the Work
            # panel groups these, so a stage the workflow lacks reads "Not in this workflow".
            "steps": work_stages.step_list(spec, run_steps, project_id=project_id),
            # The file the run started from (an onboarded config): Plan's "taken in".
            "input_file": _input_file(as_json(r["run_input"], {}) or {}),
            # The run this one re-ran (a retry from a step): the same task, an earlier attempt.
            "rerun_of": str(r["rerun_of"]) if r.get("rerun_of") else None,
            "age": age(r["created_at"], now), "created_at": iso(r["created_at"]),
            "updated_at": iso(r["updated_at"]),
            "last_attempt_at": iso((latest or {}).get("created_at")) or iso(r["created_at"]),
            "stalled_since": iso(since),
            # WHEN IT LAST MOVED (P-6): the run, any of its steps, or its latest build's own last
            # activity (agent turns included) — the clock `settle` reads, so a run that claims to
            # be live but has not moved past the stall horizon is Stalled on every surface.
            "moved_at": iso(_moved_at(r, run_steps, latest)),
            "live_step": any(step_is_live(st, now) for st in run_steps.values()),
            "stages": _checks_failing_review(_with_station_facts(_merge_held_ship(_built(
                _reviewed_in_build(_with_merge(_decided(stages(
                    spec, run_steps, has_pr=bool(pr_url) and merge is None, finished=finished),
                    run_steps), merge is not None), members), spec, run_steps, members),
                merge_held), spec, run_steps, roster, now, members), merge_links["merge_pr"]),
            # The one action a person takes here, named for what it does (never "Merge" on a
            # deploy approval): Merge · Approve deploy · Approve plan · Decide.
            "action_label": ("Merge" if merge is not None and gate is None
                             else _gate_word(spec, gate_id) if gate is not None
                             else ("Fix model" if waiting_step is not None else None)),
            # THE CHANGE'S OWN PREVIEW, beside its merge: verify before merging.
            "preview_app": _preview_app(preview_rows, members, merge),
            "agents": faces[:4], "cost_usd": round(cost / 1_000_000, 2),
            # On a subscription the money is $0; the work still has a list price (cost_words).
            "list_usd": list_usd(costs, [str(b["id"]) for b in members]),
            "links": {
                "workflow_run": href(project_id, area="delivery_workflows", wfr=rid),
                "build": href(project_id, area="code_tasks", view="apps", build=build["id"])
                if build else None,
                # THE BUILD'S OWN LIVE LOG: its page with the Logs drawer open on the build tab,
                # which reads that run's activity only (logs=build; code-tasks-ui readFactoryUrl).
                "log": href(project_id, area="code_tasks", build=build["id"], logs="build")
                if build else None,
                "pr": {"number": number, "external_url": pr_url} if pr_url else None,
                "deploy": href(project_id, area="infra", view="deploys", deploy=deploy["id"])
                if deploy else None,
                "preview": next((previews[str(b["id"])] for b in reversed(members)
                                 if str(b["id"]) in previews), None),
                "decision": href(project_id, area="decisions",
                                 decision=(gate or {}).get("decision_id") or merge["decision_id"])
                if (gate or merge) else None,
                # The issue it was started from (a pasted Ticket link, `issue:12`): the #12 chip.
                "issue": issue_of(r["source_ref"], r["source_url"], r["repository"]),
                **merge_links,
            },
            "decision_ids": [d for d in ((gate or {}).get("decision_id"),
                                         (merge or {}).get("decision_id")) if d],
            "detail": (str((waiting_step["output"] or {}).get("waiting_on_person") or "")
                       if waiting_step is not None and gate is None and merge is None
                       else (r["directive"] or halt_words(r["error"])
                             or halt_words(r["blocked_reason"]) or r["workflow"])),
            "workflow": r["workflow"], "workflow_key": r["workflow_key"],
            "completed_at": iso(r.get("completed_at")),
            "work_item_id": str(r["work_item_id"]) if r.get("work_item_id") else None,
            "build_id": str(build["id"]) if build else None,
            "href": project_href(project_id, tab="work", drawer=f"run:{rid}"),
            **group,
        })
    return out


def _build_items(connection: Connection, project_id: str,
                 groups: dict[str, dict[str, Any]], roster: Mapping[str, Mapping[str, Any]],
                 now: datetime, horizon: float) -> list[dict[str, Any]]:
    """Builds started on their own: ONE row per root build, its follow-ups and retries inside."""
    ids = [str(m["id"]) for g in groups.values() for m in g["members"]]
    costs = _cost(connection, ids)
    previews = _previews(connection, ids)
    preview_rows = _preview_rows(connection, ids)
    builder = face(roster, "engineering_captain")
    out = []
    for key, g in groups.items():
        members = g["members"]
        if not members:
            continue
        _settle_merged(members)
        _states(members, now, horizon)
        newest = max(members, key=lambda m: str(iso(m.get("created_at")) or ""))
        from ..build_failure import _moved_on, waits_on  # noqa: SLF001 — the one rule

        moved_on = newest["_state"] == "failed" and _moved_on(members, newest)
        if moved_on:
            # THE LINEAGE MOVED ON: a change merged after this attempt failed — it is an earlier
            # attempt, never the work's red state (recipe-box: crun_47c3 failed, then change #1
            # of its parent was merged).
            newest["_state"] = "handed_on"
        waits = waits_on(connection, project_id, newest) if newest["_state"] == "failed" else None
        group = _group_fields(project_id, members, key, costs)
        latest = group.pop("latest")
        root = g["root"] or min(members, key=lambda m: str(iso(m.get("created_at")) or ""))
        merge = next((m for m in sorted(members, key=lambda m: str(iso(m["created_at"])),
                                        reverse=True) if m.get("merge_open")), None)
        state = latest["_state"]
        if state == "handed_on":
            state = "done"
        if merge is not None and state != "failed":
            state = "needs_you"
        if waits is not None:
            # A REFUSAL THAT WAITS ON A MERGE (build_failure.waits_on): the merge to do while it
            # is open; once merged, the refusal's cause is gone — done, said faint.
            state = "done" if waits.get("resolved") else "needs_you"
        merge_links = _merge_links(members, merge,
                                   _acceptance(connection, [merge["id"]]) if merge else None)
        shown = merge_links["merge_pr"] or merge_links["merged_pr"]
        with_pr = next((m for m in sorted(members, key=lambda m: str(iso(m["created_at"])),
                                          reverse=True) if m.get("pull_request_url")), None)
        pr_url = (shown or {}).get("external_url") or (
            with_pr["pull_request_url"] if with_pr else None)
        strip = _checks_failing_review(
            _build_strip({**latest, "merge_open": bool(merge)}, latest["_state"]),
            merge_links["merge_pr"])
        if waits is not None:
            # Not a failure: it waits on a merge (PR amber) or its cause is gone (quiet).
            strip = ([{**st, "state": "skipped"} for st in strip] if waits.get("resolved")
                     else [{**st, "state": "waiting"} if st["state"] == "failed" else st
                           for st in strip])
        raw_title = root.get("title") or "Build"
        title = clean_title(raw_title)
        out.append({
            "id": key, "source": "code_task", "source_label": "Build",
            "label": short_title(title), "title": title,
            # A build that is itself a fix of another's failing checks is a Fix, not a Feature.
            "kind": "fix" if _leads(raw_title) else kind_of(None), "state": state,
            "status": str(latest.get("status") or ""),
            "age": age(latest["created_at"], now), "created_at": iso(root["created_at"]),
            "updated_at": iso(latest["updated_at"]),
            "last_attempt_at": iso(latest["created_at"]),
            "stalled_since": iso(latest["_since"]) if state == "stalled" else None,
            "stages": [{**st, "agent": builder if st["key"] == "build" else None,
                        "started_at": iso(root["created_at"]) if st["key"] == "build" else None,
                        "duration_s": None} for st in strip],
            "preview_app": _preview_app(preview_rows, members, merge),
            "agents": [builder] if builder else [],
            "cost_usd": round(sum(costs.get(str(m["id"]), 0) for m in members) / 1_000_000, 2),
            "list_usd": list_usd(costs, [str(m["id"]) for m in members]),
            "links": {"workflow_run": href(project_id, area="delivery_workflows", wfr=root["wfr"])
                      if root.get("wfr") else None,
                      "build": href(project_id, area="code_tasks", view="apps", build=latest["id"]),
                      "log": href(project_id, area="code_tasks", build=latest["id"], logs="build"),
                      "pr": ({"number": shown["number"], "external_url": pr_url} if shown else
                             {"number": with_pr["pull_request_number"] or pr_number(pr_url),
                              "external_url": pr_url} if pr_url else None),
                      **merge_links,
                      "deploy": None, "preview": previews.get(str(latest["id"])),
                      "decision": (href(project_id, area="decisions", decision=merge["decision_id"])
                                   if merge is not None else waits["href"]
                                   if waits and not waits.get("resolved") else None)},
            "decision_ids": [merge["decision_id"]] if merge is not None else [],
            "action_label": ("Merge" if merge is not None else
                             waits["label"] if waits and not waits.get("resolved") else None),
            # In words, never the raw error ("[substrate=local_subprocess]", a secret's id).
            "detail": (waits["detail"] if waits else
                       failure_words(latest.get("error")) if latest.get("error") else title),
            "resolved": ({"words": waits["detail"]} if waits and waits.get("resolved") else None),
            "work_item_id": (str(root.get("work_item_id") or latest.get("work_item_id"))
                             if (root.get("work_item_id") or latest.get("work_item_id")) else None),
            "build_id": str(latest["id"]),
            "href": project_href(project_id, tab="work", drawer=f"build:{key}"),
            "app_id": root.get("app_id") or latest.get("app_id") or None,
            # What was asked (the root's brief, hashed): `_replaced` matches the SAME request.
            "brief": root.get("brief") if root.get("brief") != _NO_BRIEF else None,
            # Some attempt of it is moving or completed: it can take over a failed twin.
            "takes_over": any(str(m.get("status") or "") in _TAKES_OVER for m in members),
            **group,
        })
    _replaced(out)
    return out


#: md5('') — a build with no brief names no request, so it never "replaces" another.
_NO_BRIEF = "d41d8cd98f00b204e9800998ecf8427e"
#: A newer build that can take over: still moving, or completed. A failed or cancelled one can't.
_TAKES_OVER = ("completed", "running", "queued", "provisioning", "repairing",
               "waiting_for_github", "waiting_on_environment")


def _replaced(found: list[dict[str, Any]]) -> None:
    """A FAILED BUILD A LATER ONE REPLACED is history, not a failure: THE SAME REQUEST built
    again from the start (Easy Mode's relaunch is a new root with the same brief, not a retry)
    by a build that is moving or completed. The older row reads "Replaced by a later build" —
    done, faint — never a red Failed beside the build that took over (recipe-box 2026-11-18:
    crun_6883 Failed under its completed relaunch). An app is NOT a request: a failed feature
    on an app with later, different features stays red (review #221: "Login with Google"
    failed, then an unrelated fix ran on the same app)."""
    by_request: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for w in found:
        if w.get("app_id") and w.get("brief"):
            by_request.setdefault((str(w["app_id"]), str(w["brief"])), []).append(w)
    for rows in by_request.values():
        rows.sort(key=lambda w: str(w.get("created_at") or ""))
        for i, older in enumerate(rows):
            newer = next((n for n in rows[i + 1:] if n.get("takes_over")), None)
            if older["state"] == "failed" and newer is not None:
                older["state"] = "done"
                older["replaced_by"] = {"id": newer["id"], "label": newer.get("label"),
                                        "href": newer.get("href")}
                older["stages"] = [{**st, "state": "skipped"} if st["state"] in ("failed", "now")
                                   else st for st in older["stages"]]


#: An accepted item's kind of work, from the roadmap recommendation's kind.
_REC_WORK_KIND = {"hardening": "bug", "design_fix": "bug", "refactor": "chore", "cost": "chore",
                  "process": "chore", "test_gap": "chore"}
#: The tile and tag a planned row shows for where it came from (05-19..05-22).
ORIGIN_TAGS = {"ci": "CI", "bug": "Bug", "ticket": "Ticket", "roadmap": "from Roadmap",
               "ticket_import": "Ticket"}


def _planned_items(connection: Connection, project_id: str, now: datetime,
                   moving: Iterable[Mapping[str, Any]] = ()) -> list[dict[str, Any]]:
    """Roadmap items a person accepted (§6) that no run has picked up yet: planned work, IN
    MARSHAL'S RANK (plan._planned: Next by rank, then Later) — the order the Work tab's Planned
    group, its drag-to-re-rank and the Roadmap's lanes share. The first is `next_up`, with the
    face of the agent who will plan it. An item whose work is already moving shows once, as that
    work (plan.lanes' rule)."""
    from . import plan as plan_service
    from .plan import _norm  # noqa: SLF001 — the one "same piece of work" rule

    taken = {_norm(w.get("title") or w.get("label")) for w in moving
             if w.get("state") in plan_service.NOW_STATES}
    from ..workflow_catalogue import default_agent_for

    # Who plans it once it starts: the panel's convener (Juno), as every stock workflow names.
    planner = face(agents(connection, project_id), default_agent_for("meeting"))
    out = []
    for p in plan_service._planned(connection, project_id):  # noqa: SLF001
        if _norm(p["title"]) in taken or _norm(p["label"]) in taken:
            continue
        work_kind = str(p.get("work_kind") or "")
        kind = ("bug" if work_kind == "bug" or p.get("origin") in ("bug", "ci") else
                _REC_WORK_KIND.get(str(p.get("rec_kind") or ""), work_kind or "feature"))
        if kind not in ("feature", "bug", "ticket", "chore", "fix", "incident"):
            kind = "feature"
        origin = str(p.get("origin") or "roadmap")
        if origin not in ORIGIN_TAGS:
            origin = "roadmap"
        issue = p.get("issue")
        out.append({
            "id": p["id"], "source": "roadmap", "source_label": "Roadmap",
            "origin": origin, "origin_label": ORIGIN_TAGS[origin],
            "label": p["label"], "title": p["title"], "kind": kind, "state": "planned",
            "status": "accepted", "lane": p["lane"], "rank": p.get("rank"),
            "next_up": False, "where": p.get("where"),
            "age": age(p.get("decided_at"), now), "created_at": iso(p.get("decided_at")),
            "updated_at": iso(p.get("decided_at")),
            "stages": [{"key": k, "label": letter, "name": STATION_LABELS[k], "state": "todo"}
                       for k, letter, _ in STATIONS],
            "agents": [], "cost_usd": 0.0,
            "links": {"workflow_run": None, "build": None, "pr": None, "deploy": None,
                      "preview": None, "decision": None,
                      "issue": issue},
            "decision_ids": [], "action_label": None, "attempts": [], "attempt_count": 0,
            "followups": 0, "retries": 0,
            "stalled_since": None, "last_attempt_at": iso(p.get("decided_at")),
            "detail": p.get("why") or p["title"],
            "start": p["start"], "move": p["move"],
            "href": p["href"],
        })
    if out:
        # NEXT UP: the top of Marshal's rank, and who plans it once it starts.
        out[0]["next_up"] = True
        out[0]["agents"] = [planner] if planner else []
    return out


def _ticket_ready_items(connection: Connection, project_id: str, now: datetime,
                        tickets: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    """IMPORTED TICKETS NOT STARTED YET (BOSSAPP-1047 T9): work items an import made (status
    ``todo``, a ticket binding) that no workflow run or build has picked up. Each is a planned
    row with ``origin: "ticket_import"`` and its ``ticket``; an epic's tickets name the epic's
    work item in ``parent_work_item_id`` so the Work tab draws them on the epic's card. The
    import never makes a second item for a ticket (ticket_intake._binding_for), so a re-import
    adds no row here either."""
    if not tickets:
        return []
    rows = connection.execute(text(
        "SELECT w.id, w.title, w.parent_id, w.human_key, w.created_at, w.updated_at "
        "FROM work_items w WHERE w.project_id = :p AND w.status = 'todo' AND w.id = ANY(:ids) "
        "AND NOT EXISTS (SELECT 1 FROM workflow_runs r WHERE r.work_item_id = w.id) "
        "AND NOT EXISTS (SELECT 1 FROM code_task_runs c WHERE c.work_item_id = w.id) "
        "ORDER BY w.created_at, w.id"),
        {"p": project_id, "ids": [k for k in tickets if not k.startswith("run:")]}).mappings().all()
    out = []
    for r in rows:
        t = dict(tickets[str(r["id"])])
        if t.get("origin") not in (None, "import"):
            continue                       # a binding a run made: that work shows as its run
        kind = "bug" if t.get("type") == "bug" else "ticket"
        title = str(r["title"] or t.get("key") or "")
        out.append({
            "id": str(r["id"]), "work_item_id": str(r["id"]),
            "parent_work_item_id": r["parent_id"], "source": "ticket", "source_label": "Ticket",
            "origin": "ticket_import", "origin_label": ORIGIN_TAGS["ticket_import"],
            "label": short_title(title) or title, "title": title, "kind": kind, "state": "planned",
            "status": "todo", "lane": "", "rank": None, "next_up": False, "where": None,
            "age": age(r["created_at"], now), "created_at": iso(r["created_at"]),
            "updated_at": iso(r["updated_at"]),
            "stages": [{"key": k, "label": letter, "name": STATION_LABELS[k], "state": "todo"}
                       for k, letter, _ in STATIONS],
            "agents": [], "cost_usd": 0.0,
            "links": {"workflow_run": None, "build": None, "pr": None, "deploy": None,
                      "preview": None, "decision": None, "issue": None},
            "decision_ids": [], "action_label": None, "attempts": [], "attempt_count": 0,
            "followups": 0, "retries": 0, "stalled_since": None,
            "last_attempt_at": iso(r["created_at"]), "detail": title,
            "start": None, "move": None, "href": None,
            "ticket_type": t.get("type") or "other",
            "ticket": {k: t.get(k) for k in TICKET_FIELDS},
        })
    return out


#: What a row says about the ticket it came from (the Work tab's chip, T9's cards).
TICKET_FIELDS = ("provider", "key", "url", "status", "status_category", "sync_status",
                 "connection_id")


def _with_tickets(found: list[dict[str, Any]], tickets: Mapping[str, Mapping[str, Any]]) -> None:
    """Every row gets ``ticket`` (or None): a run row by the binding that names the run, any
    row that carries a work item by that item's binding."""
    for w in found:
        if w.get("ticket") is not None:
            continue
        hit = tickets.get(f"run:{w.get('id')}") or (
            tickets.get(str(w["work_item_id"])) if w.get("work_item_id") else None)
        w["ticket"] = {k: hit.get(k) for k in TICKET_FIELDS} if hit else None


#: The onboarding agent's run as a piece of work (05-27): its state in the shared enum.
_ONBOARDING_STATE = {"running": "running", "needs_you": "needs_you", "ready": "done",
                     "failed": "failed"}
_ONBOARDING_FLOW = (("discover", "Discover"), ("ready", "Ready"), ("backlog", "Backlog"))


def onboarding_cost(connection: Connection, project_id: str, started: Any,
                    finished: Any) -> float:
    """What the onboarding agent's model calls cost (llm_calls recorded with stage
    `onboarding` while it ran), in dollars."""
    from ..included_spend import LLM_MONEY_SQL

    micros = connection.execute(text(
        f"SELECT COALESCE(sum({LLM_MONEY_SQL}), 0) FROM llm_calls WHERE project_id = :p "
        "AND stage = 'onboarding' AND code_task_run_id IS NULL AND created_at >= :s "
        "AND (CAST(:e AS timestamptz) IS NULL OR created_at <= CAST(:e AS timestamptz) "
        "+ interval '5 minutes')"),
        {"p": project_id, "s": started, "e": finished}).scalar()
    return round(int(micros or 0) / 1_000_000, 2)


def _onboarding_item(connection: Connection, project_id: str,
                     roster: Mapping[str, Mapping[str, Any]], now: datetime,
                     onboarding: Optional[Mapping[str, Any]] = None) -> Optional[dict[str, Any]]:
    """ONBOARDING IS A PIECE OF WORK (screen 05 "Onboarding · Setup"): while it runs, while it
    has items only a person can do, and once it is done — with its own mini flow Discover →
    Ready → Backlog instead of the build stations, Helm (who onboards) and Marshal (who ranks
    the backlog), its cost and a link to its record."""
    from . import onboarding as onboarding_service

    ob = onboarding if onboarding is not None else onboarding_service.view(connection, project_id)
    if not ob or ob.get("state") in (None, "not_started") or not ob.get("run_id"):
        return None
    state = _ONBOARDING_STATE.get(str(ob["state"]), "running")
    waiting = list(ob.get("only_you") or [])
    if state == "needs_you" and not waiting:
        state = "done"
    stages = {s["key"]: s for s in ob.get("stages") or []}
    flow = [{"key": k, "label": label, "state": (stages.get(k) or {}).get("state") or "todo"}
            for k, label in _ONBOARDING_FLOW]
    if state == "done":
        flow = [{**f, "state": "done" if f["state"] in ("done", "now", "skipped") else f["state"]}
                for f in flow]
    started, finished = ob.get("started_at"), ob.get("finished_at")
    faces = [f for f in (face(roster, "engineering_captain"), face(roster, "chief_of_staff")) if f]
    opened = project_href(project_id, tab="onboarding")
    return {
        "id": str(ob["run_id"]), "source": "onboarding", "source_label": "Setup",
        "label": "Onboarding", "title": "Onboarding", "kind": "setup", "state": state,
        "status": str(ob["state"]), "age": age(started, now), "created_at": started,
        "updated_at": finished or started, "last_attempt_at": finished or started,
        "stalled_since": None, "flow": flow,
        "stages": [{"key": k, "label": letter, "name": STATION_LABELS[k], "state": "skipped"}
                   for k, letter, _ in STATIONS],
        "agents": faces, "cost_usd": onboarding_cost(connection, project_id, started, finished),
        "links": {"workflow_run": None, "build": None, "pr": None, "deploy": None,
                  "preview": None, "decision": None, "onboarding": opened},
        "decision_ids": [], "action_label": "Do it" if state == "needs_you" else None,
        "waiting": [{"key": i.get("key"), "label": i.get("label"),
                     "action": i.get("action")} for i in waiting],
        "attempts": [], "attempt_count": 1, "followups": 0, "retries": 0,
        "detail": ob.get("now") or ob.get("error") or "Helm onboarded the project.",
        "href": opened,
    }


def _with_why(connection: Connection, found: list[dict[str, Any]]) -> None:
    """Each unfinished row's `why` (stuck_work.wait_reason: what its build waits for, in words)
    and `diagnosis` (what the Shepherd found). A row whose build waits on a person is Needs you;
    one whose build cannot move without a fix is Stalled -- never "Running" over a build that
    says "Queued" (the laptop's CVE rows, 2026-11-07)."""
    from .. import stuck_work

    for w in found:
        # A workflow run no build carries yet (a gate, a quiet step, a failure with its words).
        if not w.get("build_id") and w.get("source") == "workflow_run" and w.get("state") != "done":
            try:
                with connection.begin_nested():
                    why = stuck_work.workflow_wait_reason(connection, str(w["id"]))
            except Exception:  # noqa: BLE001 — a row with no reason still renders
                why = None
            w["why"] = why
            if why and w.get("state") == "running" and why["who"] == "stuck":
                w["state"] = "stalled"
    open_rows = [w for w in found if w.get("build_id") and w.get("state") not in ("done",)]
    if not open_rows:
        return
    ids = [str(w["build_id"]) for w in open_rows]
    rows = {str(r["id"]): dict(r) for r in connection.execute(text(
        "SELECT " + run_columns() + " FROM code_task_runs WHERE id = ANY(:ids)"), {"ids": ids}).mappings().all()}
    reasons = stuck_work.wait_reasons(connection, list(rows.values()))
    for w in open_rows:
        run = rows.get(str(w["build_id"]))
        if run is None:
            continue
        why = reasons.get(str(w["build_id"]))
        w["why"] = why
        w["diagnosis"] = stuck_work.public_diagnosis(run.get("finalize_ctx"),
                                                     connection=connection, run=run)
        if why and why.get("code") == "github":
            # Waiting for GitHub: running (BOSS pushes it itself), never stalled or failed.
            w["state"], w["stalled_since"] = "running", None
            w["github_wait"] = {"words": why["words"], "next_at": why.get("next_at")}
        elif why and w.get("state") in ("running", "planned"):
            if why["who"] == "you":
                w["state"] = "needs_you"
            elif why["who"] == "stuck":
                w["state"] = "stalled"
                w["stalled_since"] = w.get("stalled_since") or why.get("since")


#: ONE STATUS PER PIECE OF WORK (UI walk 2026-12-07, P-6): the key every surface filters and
#: counts by — Overview's Latest activity, the Work tab and the Runs tab — and the word it says.
STATUS_KEYS = ("running", "stalled", "waiting", "done", "failed", "stopped")
_GOOD = ("completed", "merged")


def status_key(item: Mapping[str, Any]) -> str:
    """A row's one status key, from its settled work_state and its own status."""
    state, status = str(item.get("state") or ""), str(item.get("status") or "")
    if state == "needs_you":
        return "waiting"
    if state == "stalled":
        return "stalled"
    if state in ("planned", "running"):
        return "running"
    if status in _GOOD:
        return "done"
    if status == "cancelled":
        return "stopped"
    if state == "done":
        return "done"
    return "failed"


def quiet_words(seconds: float) -> str:
    """How long a run has been quiet, as a person says it: "40 min", "5 hours", "8 days"."""
    s = max(0, int(seconds))
    if s < 3600:
        return f"{max(1, s // 60)} min"
    if s < 48 * 3600:
        h = s // 3600
        return f"{h} hour{'' if h == 1 else 's'}"
    return f"{s // 86400} days"


def stalled_title(since: Any, why: Mapping[str, Any], now: Optional[datetime] = None) -> str:
    """ONE STALLED TITLE (UI walk 2026-12-08, N-8): "Nothing has moved for 8 days", from the
    moment it went quiet, whichever path found it stalled (stuck_work's "Stuck: … 211h 13m",
    the stall horizon's "a long while"). A lost worker adds why, in the same sentence."""
    at = _parse_iso(since)
    span = quiet_words(((now or datetime.now(timezone.utc)) - at).total_seconds()) if at else ""
    head = f"Nothing has moved for {span}" if span else "Nothing has moved for a long while"
    return f"{head} · its worker stopped answering" if why.get("code") == "lost" else head


def status_of(item: Mapping[str, Any], now: Optional[datetime] = None) -> dict[str, Any]:
    """{key, word, since, title}: what every surface says about this row, made once here."""
    key = status_key(item)
    state = str(item.get("state") or "")
    why = item.get("why") if isinstance(item.get("why"), dict) else {}
    # A live wait says what it is (never a bare "Running" over a build in a queue or a timer).
    live = ("Queued" if state == "planned" or why.get("who") == "queue"
            else "Timer" if why.get("code") == "timer"
            else "Retrying" if why.get("code") == "retrying" else "Running")
    word = {"running": live, "stalled": "Stalled",
            "waiting": "Waiting on you", "done": "Done", "failed": "Failed",
            "stopped": "Stopped"}[key]
    since = None
    if key == "stalled":
        since = item.get("stalled_since") or why.get("since") or item.get("moved_at")
    elif key == "waiting":
        since = why.get("since") or item.get("moved_at") or item.get("updated_at")
    title = {"running": why.get("words") or "Moving now",
             "stalled": stalled_title(since, why, now),
             "waiting": why.get("words") or "It waits on a person",
             }.get(key, word)
    return {"key": key, "word": word, "since": since or None, "title": str(title)}


def _quiet_is_stalled(found: list[dict[str, Any]], now: datetime, horizon: float) -> None:
    """RUNNING MEANS IT MOVED (P-6: four runs quiet for 8 days read "Running 2"): a workflow run
    that claims to be live, has no step working and has not moved past the stall horizon is
    Stalled, since it last moved.

    It flips ONLY when nothing explains the silence: no wait reason at all, or one that says it
    is stuck or its worker was lost. A wait with its own words keeps them — a queue (a slot,
    next in line, a quota, a person's build first, a host), a manager hand-off, a retry backing
    off, a timer step (a 7-day grace period), GitHub, the environment, or a person. A lost
    worker is Stalled even while its step still claims the lease."""
    for w in found:
        if w.get("source") != "workflow_run" or w.get("state") not in ("running", "planned"):
            continue
        why = w.get("why") if isinstance(w.get("why"), dict) else None
        lost = bool(why) and (why.get("code") == "lost" or why.get("who") == "stuck")
        if why and not lost:
            continue
        if w.get("github_wait"):
            continue
        if w.get("live_step") and not lost:
            continue
        moved = _parse_iso(w.get("moved_at"))
        if moved is not None and (now - moved).total_seconds() >= horizon:
            w["state"] = "stalled"
            w["stalled_since"] = w.get("stalled_since") or iso(moved)


def _parse_iso(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return aware(value)
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def settle(connection: Connection, found: list[dict[str, Any]], now: datetime,
           horizon: float) -> None:
    """THE ONE PASS that decides each row's status, shared by the Work view (Overview, Work) and
    the Runs view: what it waits for (`_with_why`), whether a quiet run is Stalled, then the
    status every surface shows (`shown`)."""
    _with_why(connection, found)
    _quiet_is_stalled(found, now, horizon)
    for w in found:
        w["shown"] = status_of(w, now)


def failure_words(error: Any) -> str:
    """A failure in words (build_failure.failure_words: the one wording, redacted for people)."""
    from ..build_failure import failure_words as words_

    return words_(error)


def everything(connection: Connection, project_id: str, *, limit: int = 60,
               now: Optional[datetime] = None,
               onboarding: Optional[Mapping[str, Any]] = None) -> list[dict[str, Any]]:
    """Every WorkItem — one per piece of work, its attempts inside — newest activity first."""
    now = now or datetime.now(timezone.utc)
    roster = agents(connection, project_id)
    horizon = _horizon()
    standalone = _standalone_groups(connection, project_id, limit)
    found = (_run_items(connection, project_id, limit, roster, now, standalone, horizon)
             + _build_items(connection, project_id, standalone, roster, now, horizon))
    settle(connection, found, now, horizon)
    onboarding_row = _onboarding_item(connection, project_id, roster, now, onboarding)
    if onboarding_row is not None:
        found.append(onboarding_row)
    found.sort(key=lambda w: w.get("last_attempt_at") or w.get("created_at") or "", reverse=True)
    # Planned work keeps Marshal's rank (never re-sorted by date): the order a drag saves.
    planned = _planned_items(connection, project_id, now, moving=found)
    from ..ticket_intake import tickets_by_item

    tickets = tickets_by_item(connection, project_id)
    ready = _ticket_ready_items(connection, project_id, now, tickets)
    out = found[:limit] + planned + ready
    _with_tickets(out, tickets)
    _in_plain_words(out)
    if is_local_project(connection, project_id):
        _in_local_words(out)
    return out


def _in_plain_words(found: list[dict[str, Any]]) -> None:
    """THE ONE PLAIN-WORDS PASS (plain_words.py): no "· retry N", raw repair prompt or gate key
    in a row's name, its reason or its attempts (e2e recipe-box walk, 2026-11-18)."""
    from ..plain_words import plain_sentence, plain_title

    def plain(item: dict[str, Any], keys: tuple[str, ...] = ("label", "title")) -> None:
        for key in keys:
            if isinstance(item.get(key), str):
                item[key] = plain_title(item[key])
        if isinstance(item.get("detail"), str):
            item["detail"] = plain_sentence(item["detail"])
        why = item.get("why")
        if isinstance(why, dict) and isinstance(why.get("words"), str):
            item["why"] = {**why, "words": plain_sentence(why["words"])}
        # A step's own sentence (the Runs row's "Deploy: …", the lane's tooltip): P-9.
        for key in ("stages", "steps"):
            for st in item.get(key) or []:
                if isinstance(st, dict) and isinstance(st.get("sub"), str):
                    st["sub"] = plain_sentence(st["sub"])

    for w in found:
        if isinstance(w, dict):
            plain(w)
            for a in w.get("attempts") or []:
                if isinstance(a, dict):
                    # An attempt's `label` ("Follow-up 2 · retry 1") is its place in the list,
                    # said beside its name; its `title` is the work's name.
                    plain(a, ("title",))


#: A LOCAL PROJECT'S PR STATION IS ITS CHANGE SET (BOSSAPP-946): no GitHub word on a project
#: whose code is on this machine.
LOCAL_PR_STATION = {"label": "CS", "name": "Change set"}


def _in_local_words(found: list[dict[str, Any]]) -> None:
    def fix(stages: Any) -> None:
        for s in stages or []:
            if isinstance(s, dict) and s.get("key") == "pr":
                s.update(LOCAL_PR_STATION)

    from ..repo_links import local_words

    def words(item: dict[str, Any]) -> None:
        # A title an agent wrote ("Open a draft PR bumping esbuild") reads in the project's own
        # words; a URL or a name is never rewritten.
        for key in ("label", "title", "detail", "action_label"):
            if isinstance(item.get(key), str):
                item[key] = local_words(item[key])

    for w in found:
        fix(w.get("stages"))
        words(w)
        for a in w.get("attempts") or []:
            if isinstance(a, dict):
                fix(a.get("stages"))
                words(a)


def matching(found: list[dict[str, Any]], *, state: Optional[str] = None,
             q: Optional[str] = None) -> list[dict[str, Any]]:
    """Filtered by `state` (one or more work_states, comma-separated) and `q` (words or a PR
    number)."""
    if state:
        wanted = {s.strip() for s in str(state).split(",") if s.strip()}
        found = [w for w in found if w["state"] in wanted]
    if q and re.fullmatch(r"\s*#\d+\s*", str(q)):
        # "#3" is a number: the pull request's, or the issue's it came from — never "12" in words.
        number = str(q).strip().lstrip("#")
        return [w for w in found
                if number == str((w["links"].get("pr") or {}).get("number") or "")
                or number == str((w["links"].get("issue") or {}).get("number") or "")]
    if q:
        needle = str(q).strip().lower().lstrip("#")
        found = [w for w in found if needle in (w["title"] or "").lower()
                 or any(needle in str(a.get("title") or "").lower() for a in w.get("attempts") or [])
                 or needle in str(w.get("detail") or "").lower()
                 or needle == str((w["links"].get("pr") or {}).get("number") or "")]
    return found


def items(connection: Connection, project_id: str, *, state: Optional[str] = None,
          q: Optional[str] = None, limit: int = 60, now: Optional[datetime] = None
          ) -> list[dict[str, Any]]:
    return matching(everything(connection, project_id, limit=limit, now=now), state=state, q=q)


def counts(found: list[dict[str, Any]]) -> dict[str, int]:
    out = {s: 0 for s in ("running", "stalled", "needs_you", "planned", "done", "failed")}
    for w in found:
        out[w["state"]] = out.get(w["state"], 0) + 1
    return out


def view(connection: Connection, project_id: str, *, state: Optional[str] = None,
         q: Optional[str] = None, now: Optional[datetime] = None) -> dict[str, Any]:
    # A merge GitHub already made is on the record before the drawer says "Ready to merge"
    # (pr_merge.notice_github_merges). The list itself stays a read of the record.
    from ..pr_merge import notice_github_merges

    notice_github_merges(connection, project_id)
    found = everything(connection, project_id, now=now)
    return {"items": matching(found, state=state, q=q), "counts": counts(found), "state": state or None, "q": q or None,
            "new_work": {"href": f"/v1/projects/{project_id}/work",
                         "kinds": ["feature", "bug", "ticket"]}}


__all__ = ["STATIONS", "STATUS_KEYS", "attempt_state", "clean_title", "counts", "everything",
           "items", "kind_of", "label_attempts", "matching", "run_state", "settle", "stages",
           "status_key", "status_of", "view"]
