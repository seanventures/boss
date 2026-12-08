"""A BROKEN `.boss/` SETTING OR A CHECKER THAT COULD NOT RUN IS SAID, NOT ONLY LOGGED (BOSSAPP-1593).

Gap 5: a `.boss/validators.yaml` that did not parse was logged (`input_fidelity: … not read`) and
the run went on with no checker: the partner file reached the merge unchecked, and nothing on
the run said why. Now it is a CONFIG ERROR on the run's validation record: the file, the line,
and what to do; `checks_passed` is False, so "Checks pass?" stops the run before any merge (a
setup error, not a review gate: the light lane is unchanged).

Gap 6: a checker that could not run (`checks_passed = None`) still goes to the person's merge by
design, but every later card and the run page now say "Not validated here" with the reason
(`checks_state`, validation_notice).
No database.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

from boss_engine.services import input_fidelity, validation_notice, validators

PARTNER = """partner: example
routes:
  - path: /v1/accounts
    auth: jwt
"""
VALIDATORS = """validators:
  - id: partner-lint
    applies_to: ["config/partners/*.yaml"]
    run: "python3 tools/partner_lint.py {file}"
    ruleset: gateway
"""
RULESET = """ruleset: gateway
version: 1
rules:
  auth-required: {severity: P0, autofix: human}
"""
TARGET = "config/partners/example.yaml"


def _spec():
    return {"remediate": {"input": TARGET, "start_from": True, "content": PARTNER,
                          "original_path": ""}}


def _contract(tmp_path, base: dict, branch: dict | None = None):
    for path, text in (branch or {}).items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    return input_fidelity.contract(_spec(), "Onboard the example partner", tmp_path,
                                   trusted=lambda p: base.get(p))


def _clean_runner(cmd):
    return SimpleNamespace(exit_code=0, stdout=json.dumps({"violations": []}), stderr="")


def test_a_validators_file_that_does_not_parse_is_a_config_error_with_its_line(tmp_path):
    c = _contract(tmp_path, {validators.FILE: "validators:\n  - id: x\n    run: [unclosed\n"})
    err = c["config_error"]
    assert err["file"] == ".boss/validators.yaml"
    assert "does not parse (line" in err["message"]
    assert c.get("validator") in (None, {}) or c["validator"].get("source") != validators.FILE


def test_the_run_record_says_it_and_stops_before_the_merge(tmp_path):
    c = _contract(tmp_path, {validators.FILE: "validators: [\n"})
    rec = input_fidelity.run_validation(tmp_path, c, _clean_runner)
    assert rec["config_error"]["file"] == validators.FILE
    assert "checker settings are broken" in rec["error"]
    assert "boss check-onboarding" in rec["error"] and "start a new run" in rec["error"]
    assert validators.checks_passed(rec) is False          # "Checks pass?" → the rejection
    state, why = validators.checks_state(rec)
    assert state == "config_error" and "does not parse" in why
    assert "Checker settings broken" in validators.report_markdown(rec)


def test_a_broken_ruleset_is_a_config_error_too(tmp_path):
    broken = _contract(tmp_path, {validators.FILE: VALIDATORS,
                                  ".boss/rulesets/gateway.yaml": "rules: {a: {severity: P9}}\n"})
    assert broken["config_error"]["file"] == ".boss/rulesets/gateway.yaml"
    # A ruleset named but not there is `boss check-onboarding`'s error; a run keeps the
    # checker's own severities for it, as before.
    missing = _contract(tmp_path, {validators.FILE: VALIDATORS})
    assert "config_error" not in missing and missing["validator"]["name"] == "partner-lint"
    good = _contract(tmp_path, {validators.FILE: VALIDATORS,
                                ".boss/rulesets/gateway.yaml": RULESET})
    assert "config_error" not in good and good["validator"]["name"] == "partner-lint"


def test_a_file_broken_only_on_the_runs_branch_never_replaces_the_base_branchs(tmp_path):
    c = _contract(tmp_path, {validators.FILE: VALIDATORS, ".boss/rulesets/gateway.yaml": RULESET},
                  branch={validators.FILE: "validators: [\n"})
    assert "config_error" not in c
    assert c["validator"]["name"] == "partner-lint"
    assert {"file": validators.FILE, "applied": False} in c["pending_config"]


def test_every_state_of_the_checks_in_words():
    assert validators.checks_state(None) == ("none", None)
    assert validators.checks_state({"findings": []}) == ("passed", None)
    unrun = {"could_not_run": {"phase": "before", "reason": "its program is not installed here"},
             "error": "couldn't validate here: its program is not installed here"}
    assert validators.checks_state(unrun) == (
        "unvalidated", "couldn't validate here: its program is not installed here")
    blocking = {"findings": [{"status": "open", "severity": "P0"}]}
    assert validators.checks_state(blocking) == ("failed", "1 blocking finding open")


def test_the_notice_every_later_card_carries():
    assert validation_notice.of_output({"checks_state": "passed"}) is None
    assert validation_notice.of_output({"checks_state": "failed"}) is None
    assert validation_notice.of_output("not json") is None
    n = validation_notice.of_output(json.dumps({"checks_state": "unvalidated",
                                                "checks_problem": "couldn't validate here: x"}))
    assert n == {"state": "unvalidated", "words": "Not validated here",
                 "reason": "couldn't validate here: x"}


class _Conn:
    """The two calls for_run makes: a savepoint and one SELECT of step outputs."""

    def __init__(self, outputs):
        self.outputs, self.sql = outputs, []

    def begin_nested(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, statement, params):
        self.sql.append((str(statement), params))
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(self.outputs)))


def test_a_cards_notice_is_the_runs_latest_build():
    # The newest step without checks (a deploy, say) is passed over: the newest BUILD decides.
    conn = _Conn([{"deployed": True},
                  {"checks_state": "config_error", "checks_problem": "broken"},
                  {"checks_state": "passed"}])
    n = validation_notice.for_run(conn, "wfr_1")
    assert n == {"state": "config_error", "words": "Checker settings broken", "reason": "broken",
                 "workflow_run_id": "wfr_1"}
    # The key is tested in Python, never in SQL: the step output is sealed at rest (§5).
    assert conn.sql[0][1] == {"r": "wfr_1"} and "checks_state" not in conn.sql[0][0]
    assert validation_notice.for_run(_Conn([{"checks_state": "passed"}]), "wfr_2") is None
    assert validation_notice.for_run(_Conn([]), None) is None


class _BrokenConn(_Conn):
    def execute(self, statement, params):
        raise RuntimeError("the database went away")


def test_a_notice_that_cannot_be_read_fails_closed():
    """Security review of PR #484: a production approver is never shown silence that only means
    BOSS could not look."""
    n = validation_notice.for_run(_BrokenConn([]), "wfr_9")
    assert n["state"] == "unavailable" and n["words"] == "Validation notice unavailable"
    assert "open the run" in n["reason"] and n["workflow_run_id"] == "wfr_9"
