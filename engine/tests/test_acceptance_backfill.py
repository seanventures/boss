"""THE BACKFILL (AA-M, BOSSAPP-1228; boss-acceptance-agent-lld.md §11): old runs' reports
rebuilt to v2 from the acceptance record their builds already kept, behind a flag, filing
nothing.

Pinned here against a realistic old run: a build whose quality gate holds an in-build
acceptance record (not met: one item missing) and whose finalize_ctx holds open and addressed
review comments, a workflow run over that build with a v1 report, and a second run with no build.

  * a dry run (the default) reports exactly what it would do and writes NOTHING;
  * `--apply` without BOSS_ACCEPTANCE_BACKFILL=on is refused;
  * applied: the check and ledger rows exist, the first report is v2 IN PLACE (same artifact),
    the run with nothing to say stays v1, and a second run finds nothing to do;
  * no ticket is ever filed: a ticket adapter asked for during a backfill refuses;
  * the script prints the plan and exits 0.
"""
from __future__ import annotations

import json
import os
import uuid

import pytest
from sqlalchemy import create_engine, text

from boss_engine.services.acceptance import backfill
from boss_engine.services.acceptance import report as acc_report

from .test_workflow_capability_runner import _publish, _start

TEST_DB = os.environ.get(
    "BOSS_TEST_DATABASE_URL",
    os.environ.get("DATABASE_URL", "postgresql+psycopg://boss:boss@localhost:5432/boss_test"),
)
ON = {"BOSS_ACCEPTANCE_BACKFILL": "on"}

RECORD = {
    "verdict": "not_met", "why": "one must-have missing",
    "counts": {"met": 1, "partial": 0, "missing": 1, "human": 0, "unjudged": 0},
    "items": [
        {"n": 1, "id": "AC-1", "text": "GET /health returns 200", "status": "met",
         "evidence": "tests/test_health.py:4 asserts 200"},
        {"n": 2, "id": "AC-2", "text": "Approved swaps export as CSV", "status": "missing",
         "evidence": "no export route in app/routes.py"},
    ],
}
COMMENTS = [
    {"severity": "major", "body": "The approvals list 500s when a swap has no claimant",
     "path": "app/routes.py", "line": 41, "stage": "review_code", "status": "open"},
    {"severity": "minor", "body": "Old typo in the footer", "path": "app/footer.html", "line": 3,
     "stage": "review_code", "status": "addressed"},
]


class _Settings:
    boss_edition = "community"

    def __init__(self, artifact_root):
        self.artifact_root = artifact_root


@pytest.fixture(scope="module")
def eng():
    engine = create_engine(TEST_DB, future=True)
    try:
        with engine.begin() as c:
            c.execute(text("SELECT status FROM acceptance_checks LIMIT 1"))
            c.execute(text("SELECT 1 FROM findings LIMIT 1"))
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"test database unavailable or not migrated: {type(exc).__name__}")
    return engine


@pytest.fixture()
def old_runs(eng, tmp_path):
    """A project as an install before the Acceptance Agent left it."""
    pid = f"p_aam_{uuid.uuid4().hex[:8]}"
    build = f"crun_aam_{uuid.uuid4().hex[:8]}"
    cfg = _Settings(tmp_path)
    with eng.begin() as c:
        wid = c.execute(text("SELECT id FROM workspaces LIMIT 1")).scalar()
        if not wid:
            pytest.skip("no workspace in test DB")
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) VALUES (:i, :w, :i, :i)"),
                  {"i": pid, "w": wid})
        c.execute(text(
            "INSERT INTO code_task_runs (id, project_id, title, status, finalize_ctx, state, "
            "pull_request_url) VALUES (:id, :p, 'Shift swap board', 'completed', "
            "CAST(:fc AS JSONB), CAST(:st AS JSONB), 'https://github.com/o/r/pull/7')"),
            {"id": build, "p": pid,
             "fc": json.dumps({"root_run_id": build, "review_comments": COMMENTS}),
             "st": json.dumps({"head_sha": "92f7785abc"})})
        c.execute(text(
            "INSERT INTO quality_gates (id, project_id, code_task_run_id, evidence) "
            "VALUES (:i, :p, :r, CAST(:e AS JSONB))"),
            {"i": f"qg_{uuid.uuid4().hex[:8]}", "p": pid, "r": build,
             "e": json.dumps({"acceptance": RECORD})})
        _, ver = _publish(c, pid, f"aam_{uuid.uuid4().hex[:6]}",
                          [{"id": "rep", "kind": "capability",
                            "binding": {"capability": "report", "inputs": {}}, "next": []}], "rep")
        with_build = _start(c, pid, ver["id"], {"directive": "Build a shift swap board"})
        c.execute(text("UPDATE workflow_step_runs SET status = 'succeeded', "
                       "output = CAST(:o AS JSONB) WHERE workflow_run_id = :w"),
                  {"w": with_build["id"],
                   "o": json.dumps({"await": {"kind": "code_task", "id": build}})})
        without = _start(c, pid, ver["id"], {"directive": "A run that built nothing"})
        reports = {}
        for run in (with_build, without):
            made = acc_report.refresh_run_report(c, pid, run["id"], settings=cfg)
            assert made["report_version"] == 1
            reports[run["id"]] = made["artifact_id"]
    yield {"project": pid, "build": build, "with_build": with_build["id"],
           "without": without["id"], "reports": reports, "settings": cfg}
    with eng.begin() as c:
        for tbl in ("events", "receipts", "decisions", "artifacts", "jobs", "work_tracker_bindings",
                    "work_items", "workflow_step_runs", "workflow_runs", "workflow_versions",
                    "workflow_definitions", "quality_gates", "code_task_runs"):
            with c.begin_nested():
                c.execute(text(f"DELETE FROM {tbl} WHERE project_id = :p"), {"p": pid})
        c.execute(text("DELETE FROM projects WHERE id = :p"), {"p": pid})


def _counts(eng, pid):
    with eng.begin() as c:
        return {
            "checks": c.execute(text("SELECT count(*) FROM acceptance_checks WHERE project_id=:p"),
                                {"p": pid}).scalar(),
            "findings": c.execute(text("SELECT count(*) FROM findings WHERE project_id=:p"),
                                  {"p": pid}).scalar(),
            "v2": c.execute(text("SELECT count(*) FROM artifacts WHERE project_id=:p AND "
                                 "artifact_type='workflow_report' AND "
                                 "content->>'report_version' = '2'"), {"p": pid}).scalar(),
            "receipts": c.execute(text("SELECT count(*) FROM receipts WHERE project_id=:p"),
                                  {"p": pid}).scalar(),
        }


def test_a_dry_run_reports_what_it_would_rebuild_and_writes_nothing(eng, old_runs):
    pid = old_runs["project"]
    before = _counts(eng, pid)
    res = backfill.run(eng, project_id=old_runs["project"], settings=old_runs["settings"])
    s = res.summary()
    assert s["mode"] == "dry_run"
    assert s["checks_recorded"] == 1 and res.checks_recorded[0]["verdict"] == "not_met"
    assert res.checks_recorded[0]["ledger_rows"] >= 1           # AC-2 becomes a gap row
    assert s["review_findings_recorded"] == 1                    # the open comment, not the addressed
    assert [r["workflow_run_id"] for r in res.reports_rebuilt] == [old_runs["with_build"]]
    assert res.reports_rebuilt[0]["same_artifact"] is True
    assert [r["workflow_run_id"] for r in res.reports_unchanged] == [old_runs["without"]]
    assert s["tickets_filed"] == 0 and s["tracker_events"] == 0 and s["errors"] == 0
    assert _counts(eng, pid) == before == {"checks": 0, "findings": 0, "v2": 0, "receipts": 0}


def test_apply_is_refused_unless_the_flag_is_on(eng, old_runs):
    with pytest.raises(backfill.BackfillRefused, match="BOSS_ACCEPTANCE_BACKFILL=on"):
        backfill.run(eng, project_id=old_runs["project"], apply=True, environ={})
    assert not backfill.enabled({}) and backfill.enabled(ON)
    assert _counts(eng, old_runs["project"])["checks"] == 0


def test_applied_it_rebuilds_the_report_to_v2_in_place_and_files_nothing(eng, old_runs):
    pid = old_runs["project"]
    res = backfill.run(eng, project_id=pid, apply=True, environ=ON,
                       settings=old_runs["settings"])
    assert res.summary()["mode"] == "applied" and res.tickets_filed == 0
    after = _counts(eng, pid)
    assert after["checks"] == 1 and after["findings"] >= 2 and after["v2"] == 1
    assert after["receipts"] == 0                                # nothing went to a tracker
    with eng.begin() as c:
        art = c.execute(text("SELECT content FROM artifacts WHERE id = :a"),
                        {"a": old_runs["reports"][old_runs["with_build"]]}).scalar()
        assert int(art["report_version"]) == 2
        assert art["report"]["acceptance"]["verdict"] == "not_met"
        assert "VERDICT" in art["markdown"]
        other = c.execute(text("SELECT content FROM artifacts WHERE id = :a"),
                          {"a": old_runs["reports"][old_runs["without"]]}).scalar()
        assert int(other.get("report_version") or 1) == 1
        layer = c.execute(text("SELECT layer, mode FROM acceptance_checks WHERE project_id=:p"),
                          {"p": pid}).one()
        assert tuple(layer) == ("build_gate", "static")
    again = backfill.run(eng, project_id=pid, apply=True, environ=ON,
                         settings=old_runs["settings"]).summary()
    assert (again["checks_recorded"], again["review_findings_recorded"],
            again["reports_rebuilt_to_v2"]) == (0, 0, 0)


def test_rows_it_skips_never_stall_a_rerun(eng, old_runs):
    """Paging: more skipped rows than one page (here a page of 1, the old v1 report of a run
    with no acceptance record comes FIRST) must not hide the rows after them on every run."""
    pid = old_runs["project"]
    with eng.begin() as c:
        c.execute(text("UPDATE artifacts SET created_at = now() - interval '2 days' WHERE id = :a"),
                  {"a": old_runs["reports"][old_runs["without"]]})
        c.execute(text("UPDATE artifacts SET created_at = now() - interval '1 day' WHERE id = :a"),
                  {"a": old_runs["reports"][old_runs["with_build"]]})
        # Two more builds with only addressed comments: nothing to record, read first.
        for n in range(2):
            c.execute(text(
                "INSERT INTO code_task_runs (id, project_id, title, status, finalize_ctx, state, "
                "created_at) VALUES (:id, :p, 'old', 'completed', CAST(:fc AS JSONB), '{}'::jsonb, "
                "now() - interval '9 days')"),
                {"id": f"crun_skip{n}_{uuid.uuid4().hex[:6]}", "p": pid,
                 "fc": json.dumps({"review_comments": [{**COMMENTS[1]}]})})
    first = backfill.run(eng, project_id=pid, apply=True, environ=ON, limit=1,
                         settings=old_runs["settings"]).summary()
    assert first["reports_rebuilt_to_v2"] == 1 and first["review_findings_recorded"] == 1
    assert first["checks_recorded"] == 1
    second = backfill.run(eng, project_id=pid, apply=True, environ=ON, limit=1,
                          settings=old_runs["settings"]).summary()
    assert (second["checks_recorded"], second["review_findings_recorded"],
            second["reports_rebuilt_to_v2"]) == (0, 0, 0)
    assert second["reports_left_v1"] == 1          # the one with nothing to say, still read


def test_a_ticket_adapter_asked_for_during_a_backfill_refuses():
    from boss_engine.connectors import tickets

    with backfill._no_ticket_writes() as asked:  # noqa: SLF001
        with pytest.raises(backfill.BackfillRefused):
            tickets.get_ticket_adapter("plane")
    assert asked == ["plane"]
    assert tickets.get_ticket_adapter is not None and callable(tickets.get_ticket_adapter)


def test_the_script_prints_the_dry_run_and_exits_zero(eng, old_runs, capsys, monkeypatch):
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "scripts" / "backfill_acceptance_reports.py"
    spec = importlib.util.spec_from_file_location("backfill_acceptance_reports", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("DATABASE_URL", TEST_DB)
    monkeypatch.delenv("BOSS_ACCEPTANCE_BACKFILL", raising=False)
    assert module.main(["--project", old_runs["project"]]) == 0
    out = capsys.readouterr().out
    assert "DRY RUN (nothing written)" in out
    assert "Would rebuild 1 run report(s) to v2" in out and "Tickets filed: 0" in out
    assert "postgresql" not in out                               # never the database URL
    assert module.main(["--project", old_runs["project"], "--apply"]) == 2
    assert _counts(eng, old_runs["project"])["checks"] == 0
