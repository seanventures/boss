"""BACKFILL: old runs' reports rebuilt to v2 (AA-M, BOSSAPP-1228; boss-acceptance-agent-lld.md §11).

Runs finished before the Acceptance Agent kept what it now reads in other places: the in-build
acceptance record in `quality_gates.evidence.acceptance`, the reviewers' findings in
`code_task_runs.finalize_ctx.review_comments`. Their run report (`workflow_report`, v1) says
"Acceptance criteria: not verified" although the build checked them. This turns those records
into what a run finishing today leaves behind, and rebuilds the report in place:

  1. CHECKS: each build's newest in-build acceptance record with no `acceptance_checks` row
     becomes one (`layer='build_gate'`, `mode='static'`), and its gaps findings-ledger rows
     (checks.record_check + ledger.observe_check, as governed_code_task_service does live);
  2. REVIEW FINDINGS: a build whose lineage has no ledger rows yet has its OPEN review comments
     recorded (ledger.observe_review);
  3. REPORTS: every v1 `workflow_report` in the window whose run now has an acceptance record is
     rebuilt in place (report.refresh_run_report: same artifact id, links never go stale), to
     v2 with the verdict first. One with no acceptance record anywhere is left as it is.

NOTHING IS FILED. No ticket is created, commented on or moved: the script never calls filing,
and a ticket adapter asked for while it runs refuses (`_no_ticket_writes`). No event a tracker
listens to (ticket_sync.HOOKED_EVENTS) is emitted. Gaps reach a tracker only when a person
files them from the console.

BEHIND FLAGS, DEFAULT OFF: a dry run (the default) does all of it inside one transaction and
rolls it back, and reports what it would rebuild. `--apply` writes, and only when
`BOSS_ACCEPTANCE_BACKFILL=on`. Idempotent: a second run finds nothing to do.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from dataclasses import asdict, dataclass, field
from typing import Any, Iterator, Mapping, Optional

from sqlalchemy import text

FLAG = "BOSS_ACCEPTANCE_BACKFILL"
DEFAULT_DAYS = 30
DEFAULT_LIMIT = 500


class BackfillRefused(RuntimeError):
    """`--apply` without the flag, or something tried to write to a ticket tracker."""


def enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    """Whether `--apply` may write (`BOSS_ACCEPTANCE_BACKFILL=on`; default off)."""
    value = str((environ if environ is not None else os.environ).get(FLAG, "")).strip().lower()
    return value in ("on", "1", "true", "yes")


@dataclass
class Result:
    mode: str = "dry_run"
    window_days: int = DEFAULT_DAYS
    project_id: Optional[str] = None
    checks_recorded: list[dict[str, Any]] = field(default_factory=list)
    review_rows: list[dict[str, Any]] = field(default_factory=list)
    reports_rebuilt: list[dict[str, Any]] = field(default_factory=list)
    reports_unchanged: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    tickets_filed: int = 0
    tracker_events: int = 0

    def summary(self) -> dict[str, Any]:
        return {"mode": self.mode, "window_days": self.window_days, "project_id": self.project_id,
                "checks_recorded": len(self.checks_recorded),
                "review_findings_recorded": sum(int(r.get("rows") or 0) for r in self.review_rows),
                "reports_rebuilt_to_v2": len(self.reports_rebuilt),
                "reports_left_v1": len(self.reports_unchanged),
                "errors": len(self.errors), "tickets_filed": self.tickets_filed,
                "tracker_events": self.tracker_events}

    def to_dict(self) -> dict[str, Any]:
        return {"summary": self.summary(), **asdict(self)}


@contextlib.contextmanager
def _no_ticket_writes() -> Iterator[list[str]]:
    """While the backfill runs, any ticket adapter asked for refuses: nothing reaches a tracker
    even if a code path the backfill calls grows a filing step later."""
    from ...connectors import tickets
    from ...connectors.tickets import registry, service

    asked: list[str] = []

    def refuse(provider_key: str) -> Any:
        asked.append(str(provider_key))
        raise BackfillRefused(f"the backfill never writes to a tracker (asked for '{provider_key}')")

    saved = [(m, m.get_ticket_adapter) for m in (tickets, registry, service)]
    try:
        for module, _ in saved:
            module.get_ticket_adapter = refuse
        yield asked
    finally:
        for module, original in saved:
            module.get_ticket_adapter = original


def _j(value: Any, default: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return default
    return default if value is None else value


def _window(days: int, project_id: Optional[str]) -> dict[str, Any]:
    return {"d": int(days), "p": project_id}


#: The cursor every query pages on: rows strictly after the last one seen, by (created_at, id).
_AFTER = "(CAST(:at AS TIMESTAMPTZ) IS NULL OR ({t}created_at, {t}{k}) > (CAST(:at AS TIMESTAMPTZ), :aid))"


def _paged(conn: Any, sql: str, params: Mapping[str, Any], page: int,
           key: str = "id") -> Iterator[Mapping[str, Any]]:
    """EVERY row of `sql` in the window, `page` at a time, on a (created_at, id) cursor.

    A LIMIT with no cursor read the same first rows on every run: once more rows than the limit
    were ones the backfill skips (no open comment, no acceptance record), a rerun never reached
    the rest. The cursor moves past whatever a page held, skipped or not."""
    after_t, after_id = None, ""
    while True:
        rows = conn.execute(text(sql), {**params, "n": int(page), "at": after_t,
                                        "aid": after_id}).mappings().all()
        yield from rows
        if len(rows) < int(page):
            return
        after_t, after_id = rows[-1]["created_at"], str(rows[-1][key])


def _build_checks(conn: Any, res: Result, *, days: int, project_id: Optional[str],
                  limit: int) -> None:
    from . import checks as _checks
    from . import ledger as _ledger

    sql = (
        "SELECT * FROM (SELECT DISTINCT ON (q.code_task_run_id) q.code_task_run_id AS run_id, "
        "q.project_id, q.evidence->'acceptance' AS rec, q.created_at, "
        "r.state->>'head_sha' AS head_sha "
        "FROM quality_gates q JOIN code_task_runs r ON r.id = q.code_task_run_id "
        "WHERE q.created_at >= now() - make_interval(days => :d) "
        "AND (CAST(:p AS TEXT) IS NULL OR q.project_id = :p) "
        "AND COALESCE(q.evidence->'acceptance'->>'verdict', '') <> '' "
        "ORDER BY q.code_task_run_id, q.created_at DESC) newest "
        "WHERE NOT EXISTS (SELECT 1 FROM acceptance_checks a WHERE a.code_task_run_id = "
        "newest.run_id AND a.layer = 'build_gate') AND " + _AFTER.format(t="", k="run_id")
        + " ORDER BY created_at, run_id LIMIT :n")
    for row in _paged(conn, sql, _window(days, project_id), limit, key="run_id"):
        record = _j(row["rec"], {})
        try:
            with conn.begin_nested():
                lin = _ledger.lineage_of(conn, row["run_id"])
                if not lin:
                    continue
                held = ((record.get("source") or {}).get("contract") or {}).get("id")
                if held and conn.execute(text("SELECT 1 FROM acceptance_contracts WHERE id = :i"),
                                         {"i": held}).first() is None:
                    held = None
                check = _checks.record_check(
                    conn, project_id=row["project_id"], lineage_root_run_id=lin["lineage"],
                    layer="build_gate", mode="static", record=record, contract_id=held,
                    code_task_run_id=row["run_id"], head_sha=row["head_sha"],
                    pr_url=lin["pr_url"])
                delta = _ledger.observe_check(
                    conn, project_id=row["project_id"], lineage=lin["lineage"], check=check,
                    record=record, run_id=row["run_id"], stage="acceptance_check",
                    pr_url=lin["pr_url"])
                res.checks_recorded.append({
                    "project_id": row["project_id"], "code_task_run_id": row["run_id"],
                    "lineage": lin["lineage"], "verdict": check.get("verdict"),
                    "ledger_rows": len(getattr(delta, "opened", []) or [])})
        except BackfillRefused:
            raise
        except Exception as exc:  # noqa: BLE001 — one bad record never stops the rest
            res.errors.append({"stage": "check", "code_task_run_id": row["run_id"],
                               "error": type(exc).__name__})


def _review_findings(conn: Any, res: Result, *, days: int, project_id: Optional[str],
                     limit: int) -> None:
    from . import ledger as _ledger

    # What it would skip is left out in SQL (no open comment; the lineage has rows already), and
    # the cursor pages past the rest.
    sql = (
        "SELECT r.id, r.project_id, r.created_at, r.finalize_ctx->'review_comments' AS comments "
        "FROM code_task_runs r WHERE r.created_at >= now() - make_interval(days => :d) "
        "AND (CAST(:p AS TEXT) IS NULL OR r.project_id = :p) "
        "AND jsonb_typeof(r.finalize_ctx->'review_comments') = 'array' "
        "AND EXISTS (SELECT 1 FROM jsonb_array_elements(r.finalize_ctx->'review_comments') c "
        "  WHERE jsonb_typeof(c) = 'object' AND COALESCE(c->>'status', 'open') = 'open') "
        "AND NOT EXISTS (SELECT 1 FROM findings f WHERE f.project_id = r.project_id "
        "  AND f.kind <> 'acceptance_gap' AND f.lineage_root_run_id = COALESCE("
        "  NULLIF(r.finalize_ctx->>'root_run_id', ''), NULLIF(r.finalize_ctx->>'deferred_from_run', ''), "
        "  r.id)) AND " + _AFTER.format(t="r.", k="id") + " ORDER BY r.created_at, r.id LIMIT :n")
    for row in _paged(conn, sql, _window(days, project_id), limit):
        comments = [c for c in _j(row["comments"], []) if isinstance(c, dict)
                    and str(c.get("status") or "open") == "open"]
        if not comments:
            continue
        try:
            with conn.begin_nested():
                lin = _ledger.lineage_of(conn, row["id"])
                if not lin:
                    continue
                has_rows = conn.execute(text(
                    "SELECT 1 FROM findings WHERE project_id = :p AND lineage_root_run_id = :l "
                    "AND kind <> 'acceptance_gap' LIMIT 1"),
                    {"p": row["project_id"], "l": lin["lineage"]}).first()
                if has_rows is not None:
                    continue
                delta = _ledger.observe_review(
                    conn, project_id=row["project_id"], lineage=lin["lineage"], run_id=row["id"],
                    comments=comments, pr_url=lin["pr_url"])
                res.review_rows.append({"project_id": row["project_id"],
                                        "code_task_run_id": row["id"], "lineage": lin["lineage"],
                                        "rows": len(getattr(delta, "opened", []) or [])})
        except BackfillRefused:
            raise
        except Exception as exc:  # noqa: BLE001
            res.errors.append({"stage": "review", "code_task_run_id": row["id"],
                               "error": type(exc).__name__})


def _reports(conn: Any, res: Result, *, days: int, project_id: Optional[str], limit: int,
             settings: Any) -> None:
    from . import report as _report

    sql = (
        "SELECT a.id, a.project_id, a.created_at, a.content->>'run_id' AS run_id FROM artifacts a "
        "WHERE a.artifact_type = 'workflow_report' "
        "AND a.created_at >= now() - make_interval(days => :d) "
        "AND (CAST(:p AS TEXT) IS NULL OR a.project_id = :p) "
        "AND COALESCE(NULLIF(a.content->>'report_version', ''), '1') = '1' "
        "AND COALESCE(a.content->>'run_id', '') <> '' AND " + _AFTER.format(t="a.", k="id")
        + " ORDER BY a.created_at, a.id LIMIT :n")
    for row in _paged(conn, sql, _window(days, project_id), limit):
        try:
            with conn.begin_nested() as point:
                out = _report.refresh_run_report(conn, row["project_id"], row["run_id"],
                                                 settings=settings)
                entry = {"project_id": row["project_id"], "workflow_run_id": row["run_id"],
                         "artifact_id": row["id"]}
                if out.get("ok") and int(out.get("report_version") or 1) >= 2:
                    res.reports_rebuilt.append({**entry, "same_artifact":
                                                out.get("artifact_id") == row["id"]})
                else:
                    # Nothing to say v2 with: leave the report exactly as it was.
                    point.rollback()
                    res.reports_unchanged.append({**entry, "why": out.get("error")
                                                  or "no acceptance record for this run"})
        except BackfillRefused:
            raise
        except Exception as exc:  # noqa: BLE001
            res.errors.append({"stage": "report", "workflow_run_id": row["run_id"],
                               "error": type(exc).__name__})


def _tracker_events(conn: Any, since: Any) -> int:
    from .. import ticket_sync

    return int(conn.execute(text(
        "SELECT count(*) FROM events WHERE created_at >= :t AND event_type = ANY(:k)"),
        {"t": since, "k": sorted(ticket_sync.HOOKED_EVENTS)}).scalar() or 0)


def run(db_engine: Any, *, days: int = DEFAULT_DAYS, project_id: Optional[str] = None,
        apply: bool = False, limit: int = DEFAULT_LIMIT, settings: Any = None,
        environ: Optional[Mapping[str, str]] = None) -> Result:
    """The backfill. A dry run unless `apply` AND the flag is on; either way it files nothing."""
    if apply and not enabled(environ):
        raise BackfillRefused(f"--apply writes only with {FLAG}=on (it is off by default); "
                              "run without --apply for a dry run first.")
    res = Result(mode="applied" if apply else "dry_run", window_days=int(days),
                 project_id=project_id)
    with _no_ticket_writes() as asked, db_engine.connect() as conn:
        tx = conn.begin()
        try:
            started = conn.execute(text("SELECT clock_timestamp()")).scalar()
            _build_checks(conn, res, days=days, project_id=project_id, limit=limit)
            _review_findings(conn, res, days=days, project_id=project_id, limit=limit)
            _reports(conn, res, days=days, project_id=project_id, limit=limit,
                     settings=settings)
            res.tracker_events = _tracker_events(conn, started)
            res.tickets_filed = len(asked)
            if res.tracker_events or res.tickets_filed:
                raise BackfillRefused("the backfill would have reached a ticket tracker; "
                                      "nothing was written")
        except BaseException:
            tx.rollback()
            raise
        if apply:
            tx.commit()
        else:
            tx.rollback()
    return res


def main(argv: Optional[list[str]] = None) -> int:
    """`python3 -m boss_engine.services.acceptance.backfill` (scripts/backfill_acceptance_reports.py
    is the same). Exit 0 done, 1 some records could not be backfilled, 2 refused."""
    parser = argparse.ArgumentParser(
        description="Rebuild old runs' reports to v2 from their acceptance records (AA-M).")
    parser.add_argument("--days", type=int, default=30, help="how far back to look (default 30)")
    parser.add_argument("--project", default=None, help="one project id (default: every project)")
    parser.add_argument("--limit", type=int, default=500, help="rows read per page (default 500); every row in the window is read")
    parser.add_argument("--apply", action="store_true",
                        help="write (needs BOSS_ACCEPTANCE_BACKFILL=on); default is a dry run")
    parser.add_argument("--json", action="store_true", help="print the full result as JSON")
    parser.add_argument("--database-url", default=None, help="default: DATABASE_URL")
    args = parser.parse_args(argv)

    from sqlalchemy import create_engine

    url = args.database_url or os.environ.get("DATABASE_URL", "")
    if not url:
        print("refused: no database (set DATABASE_URL or pass --database-url)", file=sys.stderr)
        return 2
    try:
        result = run(create_engine(url, future=True), days=args.days, project_id=args.project,
                     apply=args.apply, limit=args.limit)
    except BackfillRefused as refused:
        print(f"refused: {refused}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, default=str))
    else:
        s = result.summary()
        verb = "Recorded" if s["mode"] == "applied" else "Would record"
        print(f"{'APPLIED' if s['mode'] == 'applied' else 'DRY RUN (nothing written)'}: "
              f"last {s['window_days']} days, {s['project_id'] or 'every project'}")
        print(f"  {verb} {s['checks_recorded']} in-build acceptance check(s) and "
              f"{s['review_findings_recorded']} review finding(s) in the findings ledger")
        print(f"  {'Rebuilt' if s['mode'] == 'applied' else 'Would rebuild'} "
              f"{s['reports_rebuilt_to_v2']} run report(s) to v2; "
              f"{s['reports_left_v1']} left as v1 (no acceptance record)")
        for r in result.reports_rebuilt[:20]:
            print(f"    {r['project_id']}  {r['workflow_run_id']}  report {r['artifact_id']}")
        print(f"  Tickets filed: {s['tickets_filed']}; tracker events: {s['tracker_events']}")
        for e in result.errors[:20]:
            print(f"  could not backfill {e}", file=sys.stderr)
    return 1 if result.errors else 0


__all__ = ["BackfillRefused", "DEFAULT_DAYS", "FLAG", "Result", "enabled", "main", "run"]


if __name__ == "__main__":
    raise SystemExit(main())
