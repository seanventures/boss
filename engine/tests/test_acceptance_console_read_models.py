"""The acceptance console's reads and actions (BOSSAPP-1224 AA-I, BOSSAPP-1226 AA-K; LLD §8).

On real Postgres: a lineage with a frozen contract, a step check with commands, ledger rows seen
by two finders, a merged duplicate and a ticket binding. Asserts the run page's verdict, flow and
open gaps; the Findings page's status groups, filters, counts and "unfiled gaps"; a finding's life;
that a waiver needs a person and a reason; filing with no tracker; "Check again" (idempotent, and
the job runs with no step); "Send back" on a parked card; the card's buttons; the card payload.
"""
from __future__ import annotations

import json
import os
import uuid
from typing import Any

import pytest
from sqlalchemy import create_engine, text

from boss_engine.services import decision_actions
from boss_engine.services import workflow_capability_runner as runner
from boss_engine.services.acceptance import checks as acc_checks
from boss_engine.services.acceptance import console
from boss_engine.services.acceptance import contract as acc_contract
from boss_engine.services.acceptance import filing as acc_filing
from boss_engine.services.acceptance import ledger as acc_ledger
from boss_engine.services.acceptance import report as acc_report
from boss_engine.services.acceptance import session as acc_session

from .test_workflow_capability_runner import Ctx, _publish, _start, _steps

TEST_DB = os.environ.get(
    "BOSS_TEST_DATABASE_URL",
    os.environ.get("DATABASE_URL", "postgresql+psycopg://boss:boss@localhost:5432/boss_test"),
)
PERSON = "usr_console_test"
PR = "https://github.com/acme/gateway/pull/7"


class _Settings:
    boss_edition = "community"
    pipeline_profile = "balanced"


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
def proj(eng):
    pid = f"p_acon_{uuid.uuid4().hex[:8]}"
    with eng.begin() as c:
        wid = c.execute(text("SELECT id FROM workspaces LIMIT 1")).scalar()
        if not wid:
            pytest.skip("no workspace in test DB")
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) VALUES (:i, :w, :i, :i)"),
                  {"i": pid, "w": wid})
    yield pid
    with eng.begin() as c:
        for tbl in ("events", "receipts", "workflow_step_runs", "workflow_runs",
                    "workflow_versions", "workflow_definitions", "decisions", "artifacts",
                    "jobs", "work_tracker_bindings", "work_tracker_providers", "work_items"):
            c.execute(text(f"DELETE FROM {tbl} WHERE project_id = :p"), {"p": pid})
        c.execute(text("DELETE FROM projects WHERE id = :p"), {"p": pid})


def _seed_build(c, pid: str, run_id: str, spec: dict[str, Any] | None = None) -> None:
    c.execute(text(
        "INSERT INTO code_task_runs (id, project_id, title, status, pull_request_url, spec, "
        "finalize_ctx, state) VALUES (:id, :p, 'Gateway build', 'completed', :pr, "
        "CAST(:sp AS JSONB), CAST(:fc AS JSONB), CAST(:st AS JSONB))"),
        {"id": run_id, "p": pid, "pr": PR,
         "sp": json.dumps(spec if spec is not None else {"instructions": "Must-haves:\n- Health"}),
         "fc": json.dumps({"root_run_id": run_id, "branch": "feat/gateway"}),
         "st": json.dumps({"head_sha": "92f7785aaaabbbb"})})


def _workflow(c, pid: str, inputs: dict[str, Any]):
    _, ver = _publish(c, pid, f"acon_wf_{uuid.uuid4().hex[:6]}", [
        {"id": "acc", "kind": "capability",
         "binding": {"capability": "acceptance", "inputs": inputs}, "next": ["after"]},
        {"id": "after", "kind": "capability",
         "binding": {"capability": "notify", "inputs": {"message": "done"}}, "next": []},
    ], "acc")
    return _start(c, pid, ver["id"], {})


SOURCES = [
    {"kind": "ticket", "ref": "PROJ-142", "url": "https://tickets.example.test/browse/PROJ-142",
     "items": [{"source": "ticket", "text": "make run-staging boots the gateway"},
               {"source": "ticket", "text": "GET /health returns 200"}]},
    {"kind": "prd", "ref": "prd", "url": None,
     "items": [{"source": "prd", "text": "README reads clearly for a customer video"}]},
]
COMMANDS = [
    {"id": "E1", "cmd": "make run-staging", "kind": "exec", "exit": 2,
     "stdout": "", "stderr": "make: *** No rule to make target 'run-staging'.  Stop.",
     "duration_ms": 300},
    {"id": "E2", "cmd": "GET /health", "kind": "http", "status": 200, "stdout": "ok",
     "method": "GET", "url": "http://127.0.0.1:8080/health", "duration_ms": 12},
]


def _world(c, pid: str) -> dict[str, Any]:
    """A parked-free acceptance step with a finalized check and a ledger with history."""
    build = f"crun_acon_{uuid.uuid4().hex[:8]}"
    _seed_build(c, pid, build)
    frozen = acc_contract.freeze(c, project_id=pid, root_run_id=build, sources=SOURCES)
    wf = _workflow(c, pid, {"run_id": build, "profile": "lean"})
    runner.tick(c, Ctx(c.engine), project_id=pid)
    acc_id = _steps(c, wf["id"])["acc"]["output"]["acceptance_check_id"]
    ids = [it["id"] for it in frozen["items"]]
    acc_checks.finalize_check(
        c, acc_id, contract_id=frozen["id"], commands=COMMANDS, cost_usd_micros=920_000,
        duration_ms=660_000, engine="scripted", model="scripted-v1",
        record={"verdict": "not_met", "why": "1 missing",
                "counts": {"met": 1, "partial": 0, "missing": 1, "human": 1, "unjudged": 0},
                "items": [
                    {"id": ids[0], "n": 1, "text": SOURCES[0]["items"][0]["text"],
                     "status": "missing", "evidence": 'E1 make run-staging -> "No rule" (exit 2)'},
                    {"id": ids[1], "n": 2, "text": SOURCES[0]["items"][1]["text"],
                     "status": "met", "evidence": "E2 GET /health -> 200",
                     "evidence_refs": ["E2", "E99"]},
                    {"id": ids[2], "n": 3, "text": SOURCES[1]["items"][0]["text"],
                     "status": "human", "evidence": "a person judges tone"}]})
    gap, _ = acc_ledger.upsert(
        c, project_id=pid, lineage=build, kind="acceptance_gap", severity="blocker",
        fingerprint=f"ac:{ids[0]}", title="make run-staging fails: no Makefile",
        contract_item_id=ids[0], stage="acceptance_step", check_id=acc_id, pr_url=PR)
    acc_ledger.upsert(
        c, project_id=pid, lineage=build, kind="acceptance_gap", severity="blocker",
        fingerprint=f"ac:{ids[0]}", title="make run-staging fails: no Makefile",
        contract_item_id=ids[0], stage="review_code", run_id=build, pr_url=PR)
    review, _ = acc_ledger.upsert(
        c, project_id=pid, lineage=build, kind="review", severity="major",
        fingerprint=acc_ledger.review_fingerprint("api/ready.go", "readyz ignores JWKS"),
        title="/readyz ignores JWKS reachability", stage="review_code", run_id=build, pr_url=PR)
    minor, _ = acc_ledger.upsert(
        c, project_id=pid, lineage=build, kind="review", severity="minor",
        fingerprint=acc_ledger.review_fingerprint("README.md", "typos"),
        title="README typos", stage="review_code", run_id=build, pr_url=PR)
    dup, _ = acc_ledger.upsert(
        c, project_id=pid, lineage=build, kind="review", severity="blocker",
        fingerprint=acc_ledger.review_fingerprint("-", "no compose file"),
        title="No docker-compose staging file", stage="review_code", run_id=build, pr_url=PR)
    acc_ledger.merge_into(c, dup["id"], gap["id"], stage="acceptance_step")
    # The gap's ticket (a tracker that is not active, so nothing else is filed through it).
    gap = acc_ledger.get(c, gap["id"])
    wid = acc_filing._ensure_work_item(c, gap)  # noqa: SLF001
    prov = f"trk_{uuid.uuid4().hex[:10]}"
    c.execute(text(
        "INSERT INTO work_tracker_providers (id, project_id, provider_key, display_name, status, "
        "is_default, configuration, created_by) VALUES (:i, :p, 'jira', 'Jira', 'paused', true, "
        "'{}'::jsonb, 'test')"), {"i": prov, "p": pid})
    c.execute(text(
        "INSERT INTO work_tracker_bindings (id, project_id, provider_id, work_item_id, "
        "external_issue_id, external_key, external_url, external_state, sync_status) "
        "VALUES (:i, :p, :pr, :w, '31', 'NG-31', 'https://tickets.example.test/browse/NG-31', "
        "'todo', 'synced')"),
        {"i": f"wtb_{uuid.uuid4().hex[:10]}", "p": pid, "pr": prov, "w": wid})
    return {"build": build, "wf": wf, "acc_id": acc_id, "ids": ids, "gap": gap,
            "review": review, "minor": minor, "dup": dup}


def test_run_view_leads_with_the_verdict_and_draws_the_flow(eng, proj):
    with eng.begin() as c:
        w = _world(c, proj)
        view = console.run_view(c, proj, w["wf"]["id"])
    chk = view["check"]
    assert view["ok"] and chk["id"] == w["acc_id"] and chk["verdict"] == "not_met"
    assert chk["banner"]["accepted"] is False and chk["agent"]["name"] == "Assay"
    assert chk["cost_usd"] == 0.92 and chk["duration_ms"] == 660_000
    assert chk["contract"]["items_count"] == 3
    assert {"kind": "ticket", "ref": "PROJ-142",
            "url": "https://tickets.example.test/browse/PROJ-142"} in chk["contract"]["sources"]
    # Missing first, every E-id kept only when the command exists.
    assert [i["status"] for i in chk["items"]] == ["missing", "human", "met"]
    assert chk["items"][0]["evidence_refs"] == ["E1"]
    assert chk["items"][2]["evidence_refs"] == ["E2"]
    # The commands, never what they printed.
    assert [c["id"] for c in chk["commands"]] == ["E1", "E2"]
    assert all("stdout" not in c and "stderr" not in c for c in chk["commands"])
    flow = {n["key"]: n for n in view["flow"]}
    assert list(flow) == ["contract", "ran", "verdict", "tickets", "followup"]
    assert flow["contract"]["detail"] == "3 items · PROJ-142 + PRD"
    assert flow["ran"]["detail"] == "1 command · 1 HTTP"
    assert flow["verdict"] == {"key": "verdict", "label": "Verdict", "detail": "not accepted",
                               "state": "bad"}
    assert flow["tickets"]["detail"] == "1 filed · 1 merged"
    assert flow["followup"]["detail"] == "none" and flow["followup"]["run_id"] is None
    assert view["totals"]["tickets_filed"] == 1 and view["totals"]["merged"] == 1
    rows = {r["id"]: r for r in view["open_rows"]}
    gap = rows[w["gap"]["id"]]
    assert gap["ticket"]["key"] == "NG-31" and gap["seen_count"] >= 2
    assert [f["short"] for f in gap["finders"]] == ["AC", "CO"]
    assert w["dup"]["id"] not in rows                      # merged rows are not open gaps


def test_check_detail_carries_the_output_for_the_exec_drawer(eng, proj):
    with eng.begin() as c:
        w = _world(c, proj)
        whole = console.check_detail(c, w["acc_id"])
        one = console.check_detail(c, w["acc_id"], "E1")
        with pytest.raises(LookupError):
            console.check_detail(c, w["acc_id"], "E9")
        with pytest.raises(LookupError):
            console.check_detail(c, "acc_missing")
    assert whole["check"]["commands"][0]["stderr"].startswith("make: *** No rule")
    assert one["command"]["exit"] == 2 and one["command"]["id"] == "E1"


def test_findings_page_groups_filters_and_counts(eng, proj):
    with eng.begin() as c:
        w = _world(c, proj)
        live = console.list_findings(c, proj)
        merged = console.list_findings(c, proj, status="merged")
        majors = console.list_findings(c, proj, severity="major")
        by_key = console.list_findings(c, proj, q=w["review"]["key"])
        by_text = console.list_findings(c, proj, q="readyz")
        acc_only = console.list_findings(c, proj, finder="acceptance_step")
        other_pr = console.list_findings(c, proj, pr="https://github.com/acme/other/pull/1")
    assert live["counts"] == {"open": 3, "in_followup": 0, "fixed": 0, "waived": 0, "merged": 1,
                              "total": 4}
    # Most severe first, the gap before a review finding of the same severity.
    assert [i["id"] for i in live["items"]] == [w["gap"]["id"], w["review"]["id"], w["minor"]["id"]]
    assert [i["id"] for i in merged["items"]] == [w["dup"]["id"]]
    assert merged["items"][0]["duplicate_of_key"] == w["gap"]["key"]
    assert w["minor"]["id"] not in [i["id"] for i in majors["items"]]
    assert [i["id"] for i in by_key["items"]] == [w["review"]["id"]]
    assert [i["id"] for i in by_text["items"]] == [w["review"]["id"]]
    assert {i["id"] for i in acc_only["items"]} == {w["gap"]["id"]}
    assert other_pr["total"] == 0
    assert live["prs"] == [{"pr_url": PR, "number": 7, "lineage": w["build"], "label": "PR #7"}]
    assert {f["short"] for f in live["finders"]} == {"AC", "CO"}
    assert live["unfiled_gaps"] == 1                       # the major review finding


def test_a_findings_life_reads_found_merged_filed_followup_fixed(eng, proj):
    with eng.begin() as c:
        w = _world(c, proj)
        gap = console.finding_detail(c, w["gap"]["id"])
        dup = console.finding_detail(c, w["dup"]["key"], project_id=proj)
    life = {n["key"]: n for n in gap["life"]}
    assert list(life) == ["found", "merged", "filed", "followup", "fixed"]
    assert life["found"]["detail"] == "Acceptance · round 1"
    assert life["merged"]["detail"].startswith("with ") and life["merged"]["detail"].endswith(
        "by Assay")
    assert life["filed"] == {**life["filed"], "detail": "NG-31", "state": "done"}
    assert life["followup"]["state"] == "todo" and life["fixed"]["detail"] == "next check"
    assert [o["label"] for o in gap["observations"]][:2] == ["Acceptance", "Code review"]
    assert {n["key"]: n for n in dup["life"]}["merged"]["detail"] == f"into {w['gap']['key']}"


def test_a_waiver_needs_a_person_and_a_reason_and_can_be_undone(eng, proj):
    with eng.begin() as c:
        w = _world(c, proj)
        rid = w["review"]["id"]
        with pytest.raises(PermissionError):
            console.waive(c, rid, actor="acceptance_agent", reason="fine")
        with pytest.raises(ValueError):
            console.waive(c, rid, actor=PERSON, reason="  ")
        out = console.waive(c, rid, actor=PERSON, reason="JWKS is checked by the mesh")
        assert out["finding"]["status"] == "waived"
        assert out["finding"]["waived_by"] == PERSON
        assert console.list_findings(c, proj, status="waived")["counts"]["waived"] == 1
        with pytest.raises(ValueError):
            console.waive(c, rid, actor=PERSON, reason="again")
        life = console.finding_detail(c, rid)["life"]
        assert any(n["key"] == "waived" and n["detail"] == "JWKS is checked by the mesh"
                   for n in life)
        back = console.reopen(c, rid, actor=PERSON)
        assert back["finding"]["status"] == "open"
        event = c.execute(text("SELECT data FROM events WHERE project_id = :p AND "
                               "event_type = 'finding.waived' ORDER BY created_at DESC LIMIT 1"),
                          {"p": proj}).scalar()
    assert event and (event if isinstance(event, dict) else json.loads(event))["by"] == PERSON


def test_filing_with_no_tracker_keeps_a_boss_work_item(eng, proj):
    with eng.begin() as c:
        build = f"crun_acon_{uuid.uuid4().hex[:8]}"
        _seed_build(c, proj, build)
        row, _ = acc_ledger.upsert(
            c, project_id=proj, lineage=build, kind="acceptance_gap", severity="major",
            fingerprint="ac:AC-1", title="Health endpoint missing", contract_item_id="AC-1",
            stage="acceptance_step", pr_url=PR)
        one = console.file_one(c, _Settings(), row["key"], actor=PERSON, project_id=proj)
        assert one["mode"] == "boss_work_items_only" and one["work_item_id"]
        assert "No ticket system is connected" in one["said"]
        many = console.file_open(c, _Settings(), proj, actor=PERSON)
        assert many["mode"] == "boss_work_items_only" and many["filed"] == 0
        with pytest.raises(LookupError):
            console.file_one(c, _Settings(), "F-9999", actor=PERSON, project_id=proj)


def test_check_again_is_idempotent_and_its_job_runs_without_a_step(eng, proj):
    with eng.begin() as c:
        build = f"crun_acon_{uuid.uuid4().hex[:8]}"
        _seed_build(c, proj, build, spec={})
        wf = _workflow(c, proj, {"run_id": build, "profile": "lean"})
        runner.tick(c, Ctx(c.engine), project_id=proj)
        first = _steps(c, wf["id"])["acc"]["output"]["acceptance_check_id"]
        acc_checks.finalize_check(c, first, record={"verdict": "no_items", "items": [],
                                                    "counts": {}})
        again = console.recheck(c, _Settings(), wf["id"], actor=PERSON)
        assert again["existing"] is False and again["acceptance_check_id"] != first
        twice = console.recheck(c, _Settings(), wf["id"], actor=PERSON)
        assert twice == {**again, "existing": True}
        job = c.execute(text("SELECT payload FROM jobs WHERE project_id = :p AND "
                             "kind = 'acceptance.check' AND payload->>'acceptance_check_id' = :a"),
                        {"p": proj, "a": again["acceptance_check_id"]}).scalar()
        payload = job if isinstance(job, dict) else json.loads(job)
        assert payload["step_id"] is None and payload["workflow_run_id"] == wf["id"]
    result = acc_session.run_job(eng, _Settings(), payload,
                                 ask=lambda prompt: pytest.fail("no model call for no items"))
    assert result["acceptance_check_id"] == again["acceptance_check_id"]
    with eng.begin() as c:
        row = acc_checks.get(c, again["acceptance_check_id"])
        assert row["status"] == "completed" and row["step_id"] is None
        assert _steps(c, wf["id"])["acc"]["output"]["acceptance_check_id"] == first
        with pytest.raises(LookupError):
            console.recheck(c, _Settings(), "wfr_none", actor=PERSON)


def test_send_back_starts_the_ledger_follow_up_and_answers_the_card(eng, proj):
    with eng.begin() as c:
        build = f"crun_acon_{uuid.uuid4().hex[:8]}"
        _seed_build(c, proj, build)
        wf = _workflow(c, proj, {"run_id": build, "profile": "strict"})
        runner.tick(c, Ctx(c.engine), project_id=proj)
        acc_id = _steps(c, wf["id"])["acc"]["output"]["acceptance_check_id"]
        c.execute(text("UPDATE workflow_step_runs SET output = output || "
                       "'{\"auto_rounds_done\": 1}'::jsonb WHERE workflow_run_id = :r "
                       "AND step_id = 'acc'"), {"r": wf["id"]})
        acc_checks.finalize_check(c, acc_id, record={
            "verdict": "not_met", "why": "missing",
            "counts": {"met": 0, "partial": 0, "missing": 1, "unjudged": 0},
            "items": [{"id": "AC-1", "n": 1, "text": "Auth enforced", "status": "missing",
                       "evidence": "absent"}]})
        acc_ledger.upsert(c, project_id=proj, lineage=build, kind="acceptance_gap",
                          severity="blocker", fingerprint="ac:AC-1", title="Auth not enforced",
                          contract_item_id="AC-1", stage="acceptance_step", check_id=acc_id)
        res = runner.resume_awaited(c, project_id=proj, run_id=wf["id"], worker_id="w1",
                                    ctx=Ctx(eng))
        assert any(r.get("outcome") == "parked_block" for r in res)
        dec_id = c.execute(text("SELECT decision_id FROM workflow_step_runs WHERE "
                                "workflow_run_id = :r AND step_id = 'acc'"),
                           {"r": wf["id"]}).scalar()
        dec = dict(c.execute(text("SELECT * FROM decisions WHERE id = :d"),
                             {"d": dec_id}).mappings().first())
        rec = dec["recommendation"] if isinstance(dec["recommendation"], dict) else json.loads(
            dec["recommendation"])
        assert rec["auto_rounds_done"] == 1 and rec["profile"] == "strict"
        # Strict: no "Accept with tickets"; the card's own route sends it back.
        labels = [a["label"] for a in decision_actions.allowed_actions(dec)]
        assert "Accept with tickets" not in labels and "Stop" in labels

        out = console.send_back(c, dec_id, actor=PERSON, project_id=proj)
        fu = out["followup_run_id"]
        step = _steps(c, wf["id"])["acc"]
        assert step["status"] == "waiting"
        assert step["output"]["await"] == {**step["output"]["await"], "kind": "code_task",
                                           "id": fu, "then": runner._ACCEPTANCE_RECHECK_THEN}
        assert c.execute(text("SELECT decision_id FROM workflow_step_runs WHERE "
                              "workflow_run_id = :r AND step_id = 'acc'"),
                         {"r": wf["id"]}).scalar() is None
        st, by = c.execute(text("SELECT status, revision_requested_by FROM decisions "
                                "WHERE id = :d"), {"d": dec_id}).first()
        assert (st, by) == ("resolved", PERSON)
        assert acc_ledger.by_key(c, proj, "F-1")["status"] == "in_progress"


def test_send_back_reads_the_check_from_the_card_when_the_step_output_lacks_it(eng, proj):
    """A step parked before it recorded its check id: the card names the same check."""
    with eng.begin() as c:
        build = f"crun_acon_{uuid.uuid4().hex[:8]}"
        _seed_build(c, proj, build)
        wf = _workflow(c, proj, {"run_id": build, "profile": "strict"})
        runner.tick(c, Ctx(c.engine), project_id=proj)
        acc_id = _steps(c, wf["id"])["acc"]["output"]["acceptance_check_id"]
        c.execute(text("UPDATE workflow_step_runs SET output = output || "
                       "'{\"auto_rounds_done\": 1}'::jsonb WHERE workflow_run_id = :r "
                       "AND step_id = 'acc'"), {"r": wf["id"]})
        acc_checks.finalize_check(c, acc_id, record={
            "verdict": "not_met", "why": "missing",
            "counts": {"met": 0, "partial": 0, "missing": 1, "unjudged": 0},
            "items": [{"id": "AC-1", "n": 1, "text": "Auth enforced", "status": "missing",
                       "evidence": "absent"}]})
        acc_ledger.upsert(c, project_id=proj, lineage=build, kind="acceptance_gap",
                          severity="blocker", fingerprint="ac:AC-1", title="Auth not enforced",
                          contract_item_id="AC-1", stage="acceptance_step", check_id=acc_id)
        res = runner.resume_awaited(c, project_id=proj, run_id=wf["id"], worker_id="w1",
                                    ctx=Ctx(eng))
        assert any(r.get("outcome") == "parked_block" for r in res)
        dec_id = c.execute(text("SELECT decision_id FROM workflow_step_runs WHERE "
                                "workflow_run_id = :r AND step_id = 'acc'"),
                           {"r": wf["id"]}).scalar()
        dec = dict(c.execute(text("SELECT * FROM decisions WHERE id = :d"),
                             {"d": dec_id}).mappings().first())
        rec = dec["recommendation"] if isinstance(dec["recommendation"], dict) else json.loads(
            dec["recommendation"])
        assert rec["auto_rounds_done"] == 1 and rec["profile"] == "strict"
        # Strict: no "Accept with tickets"; the card's own route sends it back.
        labels = [a["label"] for a in decision_actions.allowed_actions(dec)]
        assert "Accept with tickets" not in labels and "Stop" in labels

        c.execute(text("UPDATE workflow_step_runs SET output = output - 'acceptance_check_id' "
                       "- 'code_task_run_id' - 'lineage_root_run_id' WHERE workflow_run_id = :r "
                       "AND step_id = 'acc'"), {"r": wf["id"]})
        out = console.send_back(c, dec_id, actor=PERSON, project_id=proj)
        fu = out["followup_run_id"]
        step = _steps(c, wf["id"])["acc"]
        assert step["status"] == "waiting"
        assert step["output"]["await"] == {**step["output"]["await"], "kind": "code_task",
                                           "id": fu, "then": runner._ACCEPTANCE_RECHECK_THEN}
        assert c.execute(text("SELECT decision_id FROM workflow_step_runs WHERE "
                              "workflow_run_id = :r AND step_id = 'acc'"),
                         {"r": wf["id"]}).scalar() is None
        st, by = c.execute(text("SELECT status, revision_requested_by FROM decisions "
                                "WHERE id = :d"), {"d": dec_id}).first()
        assert (st, by) == ("resolved", PERSON)
        assert acc_ledger.by_key(c, proj, "F-1")["status"] == "in_progress"
        with pytest.raises(console.SendBackRefused):
            console.send_back(c, dec_id, actor=PERSON, project_id=proj)


def test_balanced_card_offers_accept_with_tickets_and_a_human_confirm_card_says_confirm():
    def acts(opts):
        return [a["label"] for a in decision_actions.allowed_actions(
            {"id": "dec_x", "status": "pending", "kind": "workflow_gate",
             "recommendation": {"capability": "acceptance", "decision_options": opts}})]

    assert acts({"kind": "acceptance_decide", "requires_waiver": False})[:2] == [
        "Accept with tickets", "Stop"]
    assert acts({"kind": "acceptance_human_confirm"})[:2] == ["Confirm", "Stop"]


def test_card_payload_carries_the_cards_one_line_facts():
    check = {"id": "acc_1", "verdict": "not_met", "items": [{"id": "AC-1", "status": "missing",
                                                             "text": "x"}],
             "counts": {"missing": 1}, "duration_ms": 660_000, "cost_usd_micros": 920_000,
             "workflow_run_id": "wfr_1", "pr_url": PR,
             "contract": {"sources": [{"kind": "ticket", "ref": "PROJ-142",
                                       "url": "https://tickets.example.test/browse/PROJ-142"}]}}
    p = acc_report.card_payload(check)
    assert (p["duration_ms"], p["cost_usd"], p["agent_name"], p["items_total"]) == (
        660_000, 0.92, "Assay", 1)
    assert p["source_ticket"] == {"key": "PROJ-142",
                                  "url": "https://tickets.example.test/browse/PROJ-142"}
    assert (p["workflow_run_id"], p["pr_url"]) == ("wfr_1", PR)
    assert acc_report.card_payload({"verdict": "met", "items": []})["source_ticket"] is None


class _ToolCtx:
    def __init__(self, engine):
        self.engine = engine
        self.settings = _Settings()

    def begin(self):
        return self.engine.begin()


def test_mcp_tools_are_thin_clients_of_the_console(eng, proj):
    from boss_engine.tools.builtin import build_default_registry

    reg = build_default_registry()
    with eng.begin() as c:
        w = _world(c, proj)
    ctx = _ToolCtx(eng)
    got = reg.invoke("get_acceptance", ctx, project_id=proj, actor="mcp",
                     args={"run_id": w["wf"]["id"]})
    assert got["check"]["id"] == w["acc_id"] and got["flow"][2]["detail"] == "not accepted"
    page = reg.invoke("list_findings", ctx, project_id=proj, actor="mcp",
                      args={"severity": "major"})
    assert [i["id"] for i in page["items"]] == [w["gap"]["id"], w["review"]["id"]]
    key = w["review"]["key"]
    refused = reg.invoke("waive_finding", ctx, project_id=proj, actor="acceptance_agent",
                         args={"finding_id": key, "reason": "fine"}, operator_confirmed=True)
    assert refused["ok"] is False and "person" in refused["error"]
    waived = reg.invoke("waive_finding", ctx, project_id=proj, actor=PERSON,
                        args={"finding_id": key, "reason": "Mesh checks JWKS"},
                        operator_confirmed=True)
    assert waived["finding"]["status"] == "waived"
    filed = reg.invoke("file_finding", ctx, project_id=proj, actor=PERSON,
                       args={"finding_id": w["minor"]["key"]})
    assert filed["mode"] in ("boss_work_items_only", "already_filed")
    assert reg.invoke("file_finding", ctx, project_id=proj, actor=PERSON,
                      args={"finding_id": "F-99999"})["ok"] is False


def test_two_file_presses_at_once_make_one_work_item(eng, proj):
    """Two file requests for the same finding at the same moment (two presses, the console and
    an MCP call) end with ONE work item: the second waits for the first and reuses its item."""
    import threading

    lineage = f"crun_acon_{uuid.uuid4().hex[:8]}"
    with eng.begin() as c:
        row, _ = acc_ledger.upsert(c, project_id=proj, lineage=lineage, kind="review", severity="major",
                                   fingerprint=f"rv:race-{lineage}", title="Race me", stage="review_code")
        c.execute(text("UPDATE findings SET work_item_id = NULL WHERE id = :i"), {"i": row["id"]})
    first = eng.connect()
    tx = first.begin()
    got_first = acc_filing._ensure_work_item(first, dict(row, work_item_id=None))  # holds the row's lock
    second: dict[str, str] = {}

    def press_again():
        with eng.begin() as c2:
            second["id"] = acc_filing._ensure_work_item(c2, dict(row, work_item_id=None))

    t = threading.Thread(target=press_again)
    t.start()
    t.join(timeout=1.5)
    assert t.is_alive(), "the second press must wait for the first"
    tx.commit()
    first.close()
    t.join(timeout=30)
    assert second["id"] == got_first
    with eng.begin() as c:
        n = c.execute(text("SELECT count(*) FROM work_items WHERE project_id = :p AND subject_type = 'finding' "
                           "AND subject_id = :s"), {"p": proj, "s": row["id"]}).scalar()
    assert n == 1
