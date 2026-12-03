"""What the "Onboard a config file" chain hit when it was run end to end on its own stack with the
scripted engine (bad file rejected → corrected file → merge → staging → contract tests →
Acceptance → production): each a class, fixed where it is decided.

  * a suite that RAN NO TESTS (a config repo with no test files) is not a failing test: it never
    holds the merge (review_packet) and, on a config-only change, never spawns a follow-up build;
  * a gate that does not apply to a config-only change is not "needed" at production;
  * a step that names only the environment deploys to the project's one config target there;
  * a check with nothing to hold the work to reads "Couldn't check: no contract", never
    "Accepted"; the step's
    note is a sentence, not the report's "VERDICT:" marker;
  * the Acceptance Agent's plan is told where the deployed target is;
  * a run that ends REJECTED withdraws the merge cards of the builds it started;
  * a rejected run's benchmark result says rejected, not "still running";
  * the PR comment does not say its heading twice;
  * the demo checker has the mechanical fixer BOSS seeds before an agent edits.
"""
from __future__ import annotations

import json
import shutil
import subprocess

from pathlib import Path

import pytest
from sqlalchemy import text

from boss_engine.services import config_deploy, quality_bar, remediation_guards, review_packet
from boss_engine.services.acceptance import report as acc_report
from boss_engine.services.acceptance import session as acc_session

from .test_a_finished_run_reads_right_on_camera import _build, _merge_decision
from .test_every_build_gets_a_more_tests_pass import _run
from .test_workflow_capability_runner import eng, project  # noqa: F401 - fixtures by name

REPO = Path(__file__).resolve().parents[2]
DEMO = REPO / "examples" / "api-gateway-onboarding"


# ── a suite that ran no tests ─────────────────────────────────────────────────────────────────

def test_a_suite_that_ran_no_tests_never_holds_the_merge():
    rows = review_packet.from_tests([
        {"command": "python3 -m unittest discover -v", "exit_code": 5, "ok": False,
         "failed_check": {"line": "NO TESTS RAN"}},
        {"command": "python3 -m pytest -q", "exit_code": 1, "ok": False,
         "failed_check": {"line": "FAILED tests/test_x.py::test_y"}}], "abc")
    assert rows[0]["ok"] is None and rows[0]["no_tests"] is True
    assert rows[1]["ok"] is False and "no_tests" not in rows[1]
    reasons = review_packet.verdict({"tests": rows}).get("reasons") or []
    assert "tests_failed:T-2" in reasons and "tests_failed:T-1" not in reasons
    for said in ("collected 0 items", "no tests ran in 0.01s", "?   pkg [no test files]"):
        assert review_packet.ran_no_tests({"ok": False, "exit_code": 5, "output_tail": said})
    assert not review_packet.ran_no_tests({"ok": True, "output_tail": "NO TESTS RAN"})


def test_a_gate_that_does_not_apply_is_not_needed_at_production():
    evidence = {"gates_skipped": {"consistent": "not run: a config-only change",
                                  "nothing_broke": "not applicable: no failing test named",
                                  "code_review_passed": "the profile did not seat it"},
                "gates_not_applicable": {"consistent": "not run: a config-only change",
                                         "nothing_broke": "not applicable"}}
    needs = quality_bar.production_needs(evidence)
    assert not any("'consistent'" in n or "'nothing_broke'" in n for n in needs)
    assert any("'code_review_passed'" in n for n in needs)       # not run is still needed


def test_the_config_only_suite_rule_is_in_the_pipeline():
    src = (REPO / "engine" / "boss_engine" / "services" /
           "governed_code_task_service.py").read_text()
    i = src.index("_co_guards.config_only_suite_outcome(_suite_out)")
    rule = src[i:i + 900]
    # Only "ran no tests" is not applicable; "could not run here" is couldn't check; a crash
    # FAILS the gate (PR #436 review).
    assert 'if _outcome == "no_tests":\n                    gates.not_applicable_because(' in rule
    assert ('elif _outcome == "could_not_run":\n                    gates["nothing_broke"] = True'
            '\n                    _old_tests.update({"state": "unknown"') in rule
    assert 'else:\n                    gates["nothing_broke"] = False' in rule
    assert 'evidence["gates_not_applicable"] = dict(gates.not_applicable)' in src
    # Every re-judgement of the gate goes through the same door.
    assert 'gates["nothing_broke"] = tests_passed' not in src


@pytest.mark.parametrize("output,outcome", [
    ("collected 0 items\n\nno tests ran in 0.01s", "no_tests"),
    ("?   example.com/gw [no test files]", "no_tests"),
    ("Error: Cannot find package 'js-yaml' imported from /w/src/cli.js", "could_not_run"),
    ("go: downloading example.com/x v1.0.0\ndial tcp: lookup proxy.golang.org", "could_not_run"),
    ("Traceback (most recent call last):\n  File \"app/config.py\", line 3\n"
     "yaml.scanner.ScannerError: mapping values are not allowed here", "crashed"),
    ("", "crashed"),
    ("[boss] the suite timed out after 600 s", "crashed"),
])
def test_a_config_only_suite_that_crashed_is_never_a_pass(output, outcome):
    got, why = remediation_guards.config_only_suite_outcome(output)
    assert got == outcome
    if outcome == "could_not_run":
        assert why.startswith("couldn't check")
    if outcome == "crashed":
        assert "not a pass" in why


# ── the config target an environment names ────────────────────────────────────────────────────

def test_a_step_that_names_only_the_environment_finds_the_one_target(eng, project, tmp_path,
                                                                     monkeypatch):  # noqa: F811
    from boss_engine.config import Settings

    monkeypatch.setenv("BOSS_CONFIG_DEPLOY_ROOTS", str(tmp_path))
    settings = Settings()
    with eng.begin() as c:
        with pytest.raises(config_deploy.ConfigDeployError, match="has none"):
            config_deploy.find_target(c, project, environment="staging")
        for app in ("Gateway",):
            (tmp_path / app).mkdir()
            config_deploy.create_config_target(
                c, settings, project_id=project, app_name=app, environment="staging",
                directory=str(tmp_path / app), reload_url=None,
                health_url="http://127.0.0.1:9/readyz", actor="executive_console")
        assert config_deploy.find_target(c, project, environment="staging")["app_name"] == \
            "Gateway"
        (tmp_path / "Other").mkdir()
        config_deploy.create_config_target(
            c, settings, project_id=project, app_name="Other", environment="staging",
            directory=str(tmp_path / "Other"), reload_url=None,
            health_url="http://127.0.0.1:9/readyz", actor="executive_console")
        with pytest.raises(config_deploy.ConfigDeployError, match="has 2 .Gateway, Other."):
            config_deploy.find_target(c, project, environment="staging")
        assert config_deploy.find_target(c, project, app_name="Other",
                                         environment="staging")["app_name"] == "Other"


# ── acceptance words ──────────────────────────────────────────────────────────────────────────

def test_nothing_to_check_reads_not_checked_and_the_note_is_a_sentence():
    banner = acc_report.verdict_banner({"verdict": "no_items", "counts": {}, "items": []})
    assert banner["headline"].startswith("VERDICT: ! Couldn't check: no contract")
    assert "Accepted" not in banner["headline"]
    met = acc_report.verdict_banner({"verdict": "met", "counts": {"met": 7}, "items": [
        {"n": i, "status": "met"} for i in range(1, 8)]})
    assert acc_report.plain_headline(met) == "Accepted — 7 met"
    src = (REPO / "engine" / "boss_engine" / "services" /
           "workflow_capability_runner.py").read_text()
    assert '"note": banner["headline"]' not in src


def test_the_plan_is_told_where_the_deployed_target_is():
    items = [{"n": 1, "id": "AC-1", "text": "/healthz returns 200"}]
    with_target = acc_session.plan_prompt(items, title="t", head_sha=None, replayed={},
                                          egress=acc_session.LOOPBACK_TARGET,
                                          target="http://staging.test:8080/")
    assert "THE RUN'S TARGET: http://staging.test:8080 " in with_target
    assert "HTTP: GET http://staging.test:8080/<path>" in with_target
    assert "THE RUN'S TARGET" not in acc_session.plan_prompt(items, title="t", head_sha=None,
                                                             replayed={})


# ── a rejected run ────────────────────────────────────────────────────────────────────────────

def test_a_rejected_run_withdraws_its_builds_merge_cards_a_completed_one_keeps_them(
        eng, project):  # noqa: F811
    from boss_engine.services.run_decisions import withdraw_with_run

    with eng.begin() as c:
        run = _run(c, project)
        card = _merge_decision(c, project)
        _build(c, project, run["id"], decision=card)
        # Completed (a workflow that ends at its pull request): the merge stays the person's.
        assert withdraw_with_run(c, project, run["id"], why="done", actor="t") == []
        assert withdraw_with_run(c, project, run["id"], why="rejected", actor="t",
                                 with_builds=True) == [card]
        status = c.execute(text("SELECT status FROM decisions WHERE id = :d"),
                           {"d": card}).scalar()
    assert status == "withdrawn"
    src = (REPO / "engine" / "boss_engine" / "services" / "workflows.py").read_text()
    assert 'with_builds=(final_status == "rejected"))' in src


def test_a_rejected_runs_result_is_rejected():
    src = (REPO / "engine" / "boss_engine" / "services" / "benchmark.py").read_text()
    assert '"rejected" if status == "rejected"' in src


def test_the_pr_comment_says_its_heading_once():
    src = (REPO / "engine" / "boss_engine" / "services" /
           "workflow_capability_runner.py").read_text()
    assert 'body[len(subject):].lstrip("\\n") if body.startswith(subject) else body' in src


# ── the demo's mechanical fixer ───────────────────────────────────────────────────────────────

def test_the_demo_checker_fixes_only_the_mechanical_rules(tmp_path):
    from boss_engine.services import validators

    v = validators.for_path(DEMO / "tenant-repo", "config/tenants/lumen-pay.yaml")
    assert v["fix"] == "python3 tools/tenantlint.py {file} --fix"
    f = tmp_path / "t.yaml"
    shutil.copy(DEMO / "partner" / "lumen-pay.bad.yaml", f)
    tool = DEMO / "tenant-repo" / "tools" / "tenantlint.py"
    assert subprocess.run(["python3", str(tool), str(f), "--fix"]).returncode == 0
    out = json.loads(subprocess.run(["python3", str(tool), str(f), "--json"],
                                    capture_output=True, text=True).stdout)
    left = {x["rule_id"] for x in out["violations"]}
    assert left == {"no-inlined-secrets", "cors-no-wildcard-with-credentials",
                    "no-sensitive-paths-exposed", "pii-fields-declared"}
    assert "https://lumen-pay-core" in f.read_text()


# ── the scripted engine plays a one-file remediation and the staging probes ───────────────────

def test_the_scripted_engine_never_writes_its_fixture_into_a_remediation(tmp_path, monkeypatch):
    from boss_engine.services import scripted_engine

    monkeypatch.setenv("BOSS_SCRIPTED_ENGINE", "1")
    root = tmp_path / "r"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    agent = scripted_engine.ScriptedEngine()
    rr = agent.run_role("INPUT FIDELITY (remediation): this task remediates ONE given input file.",
                        root, read_only=False)
    assert not [p for p in root.rglob("*") if p.is_file() and ".git" not in p.parts]
    assert "Kept the mechanical fixer's output" in rr["summary"]


def test_the_scripted_acceptance_agent_asks_the_target_and_judges_the_status():
    from boss_engine.services.scripted_engine import _acceptance_agent_reply

    contract = ("THE CONTRACT:\nAC-1 [criterion]: Staging answers (/healthz returns 200)\n"
                "AC-2 [criterion]: /v1/admin/accounts is not published (403 or 404)\n")
    plan = _acceptance_agent_reply("PLAN one line per item\nTHE RUN'S TARGET: http://h:1 — x\n"
                                   + contract)
    assert "HTTP: GET http://h:1/healthz" in plan and "HTTP: GET http://h:1/v1/admin/accounts" in plan
    judge = _acceptance_agent_reply(
        "THE RECORD:\n[E1] HTTP 200 · 3 ms · HTTP GET http://h:1/healthz\nHTTP 200\nok\n"
        "[E2] HTTP 500 · 3 ms · HTTP GET http://h:1/v1/admin/accounts\nHTTP 500\nno\n\n"
        "OPEN LEDGER ROWS (match your findings to these):\n(none)\n\n" + contract)
    assert 'AC-1: MET — evidence: E1 (HTTP 200) "HTTP 200"' in judge
    assert "AC-2: MISSING" in judge and judge.rstrip().endswith("ACCEPTANCE: NOT MET")


def test_scripted_review_cites_files_the_tree_has(tmp_path, monkeypatch):
    from boss_engine.services import scripted_engine

    monkeypatch.setenv("BOSS_SCRIPTED_ENGINE", "1")
    root = tmp_path / "r"
    (root / "config").mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    (root / "config" / "t.yaml").write_text("a: 1\n")
    assert scripted_engine._tree_changed_files(root) == ["config/t.yaml"]
    out = scripted_engine.ScriptedEngine().run_role(
        "ACCEPTANCE REVIEWER\nITEM 1 [criterion]: the file is valid\n", root, read_only=True)
    assert "ITEM 1: MET — config/t.yaml:1" in out["summary"]
