"""AN UNREACHABLE TARGET IS SAID WITH ITS FIX, UP FRONT (BOSSAPP-1593, gap 7).

A design partner's staging target answered on `localhost`. The Acceptance Agent's sealed sandbox
may reach the run's target but never loopback, and on an install `localhost` is BOSS's own
container — so every item read "no response" and nobody was told why. Now:

  * the Acceptance step does not open its sandbox for a loopback target: the check is `not_run`
    with the reason and the fix (Infra › Fleet, the gateway's own address or
    host.docker.internal) — no model is asked, nothing is spent;
  * a target that does not answer is said in words: refused, unresolvable, timed out, TLS;
  * a contract test that got no answer says the same words.
"""
from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import text

from boss_engine.services import contract_tests, target_reach
from boss_engine.services.acceptance import contract as acc_contract
from boss_engine.services.acceptance import session as acc_session

from .test_bossapp_1222_acceptance_step_and_policy import _Settings, eng, proj  # noqa: F401


@pytest.mark.parametrize("url", ["http://localhost:8443/readyz", "http://127.0.0.1/readyz",
                                 "http://[::1]:9/x", "http://gw.localhost/x"])
def test_a_loopback_target_is_named_with_the_fix(url):
    said = target_reach.loopback_problem(url)
    assert said and "loopback" in said and "never loopback" in said
    assert "Infra › Fleet" in said and "host.docker.internal" in said


@pytest.mark.parametrize("url", ["https://192.0.2.10:8443/readyz", "http://host.docker.internal/x",
                                 "", None, "not a url"])
def test_any_other_target_is_not_a_loopback_problem(url):
    assert target_reach.loopback_problem(url) is None


@pytest.mark.parametrize("error,words", [
    ("[Errno 61] Connection refused", "nothing answers at https://192.0.2.10:8443"),
    ("<urlopen error [Errno 8] nodename nor servname provided, or not known>", "cannot resolve"),
    ("timed out", "did not answer in time"),
    ("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed", "BOSS_EXTRA_CA_FILE"),
    ("[Errno 51] Network is unreachable", "no route"),
    ("something else", "could not reach https://192.0.2.10:8443"),
])
def test_no_response_is_said_in_words(error, words):
    assert words in target_reach.no_response_words("https://192.0.2.10:8443/readyz", error)


def test_a_contract_test_that_got_no_answer_says_why():
    case = {"name": "healthy", "url": "https://192.0.2.10:8443/healthz", "expect_status": (200,),
            "expect_body_contains": None, "expect_json": {}, "expect_json_exists": []}
    (said,) = contract_tests._judge(case, {"status": None, "error": "[Errno 61] Connection refused",
                                           "body": "", "headers": {}})
    assert said.startswith("did not answer: nothing answers at https://192.0.2.10:8443")


def test_the_acceptance_step_says_a_loopback_target_up_front_and_opens_no_sandbox(eng, proj):  # noqa: F811
    build_id = f"crun_lb_{uuid.uuid4().hex[:8]}"
    spec = {"title": "Example partner onboarding",
            "acceptance_criteria": ["The staging gateway answers /readyz with 200"]}
    with eng.begin() as c:
        c.execute(text(
            "INSERT INTO code_task_runs (id, project_id, title, status, spec, finalize_ctx, state) "
            "VALUES (:id, :p, 'Example partner onboarding', 'completed', CAST(:sp AS JSONB), "
            "CAST(:fc AS JSONB), '{}'::jsonb)"),
            {"id": build_id, "p": proj, "sp": json.dumps(spec),
             "fc": json.dumps({"root_run_id": build_id})})
        acc_contract.freeze(c, project_id=proj, root_run_id=build_id,
                            sources=acc_contract.gather_sources(spec))

    def no_sandbox(*a, **k):
        raise AssertionError("a loopback target must not open the sealed sandbox")

    def no_model(prompt):
        raise AssertionError("a loopback target must not spend a model call")

    result = acc_session.run_job(
        eng, _Settings(),
        {"project_id": proj, "run_id": build_id, "lineage_root_run_id": build_id,
         "profile": "lean", "mode": "environment", "deployed_url": "http://localhost:8443/readyz",
         "title": "Example partner onboarding"},
        ask=no_model, sandbox_opener=no_sandbox)
    assert result["verdict"] in ("not_run", "no_items")
    if result["verdict"] == "no_items":
        pytest.skip("the frozen contract had no items to check")
    with eng.begin() as c:
        why = c.execute(text("SELECT why FROM acceptance_checks WHERE id = :i"),
                        {"i": result["acceptance_check_id"]}).scalar()
    assert why.startswith("the run's target cannot be reached:")
    assert "localhost" in why and "Infra › Fleet" in why and "host.docker.internal" in why
    try:
        with eng.begin() as c:
            c.execute(text("DELETE FROM acceptance_checks WHERE project_id = :p"), {"p": proj})
            c.execute(text("DELETE FROM code_task_runs WHERE project_id = :p"), {"p": proj})
    except Exception:  # noqa: BLE001 — the project fixture cleans the rest
        pass


def test_a_urls_user_and_password_are_never_said():
    """Security review of PR #484: a target or error URL with user:password@ never reaches a
    record, a card or the check report."""
    secret = "s3cr3t-not-real"
    url = f"https://gw-user:{secret}@192.0.2.10:8443/readyz?token={secret}"
    assert target_reach.safe_url(url) == "https://192.0.2.10:8443/readyz"
    for said in (target_reach.no_response_words(url, f"refused at {url}"),
                 target_reach.no_response_words(url, "timed out"),
                 target_reach.loopback_problem(f"http://u:{secret}@localhost:9/x") or ""):
        assert secret not in said and "gw-user" not in said and "@" not in said
    case = {"name": "x", "url": url, "expect_status": (200,), "expect_body_contains": None,
            "expect_json": {}, "expect_json_exists": []}
    (said,) = contract_tests._judge(case, {"status": None, "error": f"refused: {url}",
                                           "body": "", "headers": {}})
    assert secret not in said


def test_the_check_report_never_carries_a_targets_credentials():
    from boss_engine.config import Settings
    from boss_engine.services import onboarding_check

    report = onboarding_check.check({}, settings=Settings(), paths=None, targets=[
        {"id": "t", "app_name": "Gw", "environment": "staging",
         "health_url": "https://a:b-secret@192.0.2.10/readyz"}])
    assert "b-secret" not in str(report)
    assert report["targets"][0]["health_url"] == "https://192.0.2.10/readyz"
