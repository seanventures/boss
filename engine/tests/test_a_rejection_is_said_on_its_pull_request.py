"""Video 2 on the laptop (wfr_a2053065, 2026-12-01): the onboarding run was rejected and its
"Report the rejection" step said "Told on the pull request: BOSS's comment on change #27 says
why" — while it had posted nothing (posted: false), the bad file's findings were never shown, and
the PR link was the unopenable `http://boss-local/local_northgate-gateway/…/pull/27`.

1. With no channel set, a notify step POSTS its message on the pull request the run's build
   opened (the rejection with the validator's findings table) and only then says it told them.
2. A comment that could not be posted fails the step, said — never a claim that it was told.
3. Every local change-set URL in text a person reads is said as its name and BOSS's own page.
"""
from __future__ import annotations

from boss_engine.services import github_actions, repo_links, validators, workflows
from boss_engine.services import workflow_capability_runner as runner
from boss_engine.services.github_adapter import IssueCommentResult
from boss_engine.services.workflow_catalogue import ONBOARD_REPORTS

from .test_every_build_gets_a_more_tests_pass import _run
from .test_workflow_capability_runner import eng, project  # noqa: F401 - fixtures by name

PR = "http://boss-local/local_northgate-gateway/northgate-gateway/pull/27"

RECORD = {"schema": "boss.validation/v1", "target": "config/tenants/lumen-pay.yaml",
          "input": {"file": "config/tenants/lumen-pay.yaml"}, "validator": {"id": "gwlint"},
          "findings": [
              {"id": "V-01", "severity": "P0", "status": "open", "title": "Inlined secret",
               "source": {"rule_id": "no-inlined-secrets"}, "location": {"partner_line": 18}},
              {"id": "V-02", "severity": "P1", "status": "fixed", "fix_kind": "auto",
               "title": "No rate limit", "source": {"rule_id": "rate-limit-required"},
               "location": {"partner_line": 8}}]}


class _Host:
    def __init__(self, fail: bool = False):
        self.comments: list[tuple[int, str]] = []
        self.fail = fail

    def create_issue_comment(self, number, body):
        if self.fail:
            raise RuntimeError("the host is down")
        self.comments.append((number, body))
        return IssueCommentResult(url=f"{PR}#comment-1", id=1)


def _bind(monkeypatch, host):
    monkeypatch.setattr(github_actions, "adapter_for_repository",
                        lambda db, s, p, repository: github_actions.BoundRepository(
                            "bind_local", str(repository), "main", host))


def _context(run_id):
    fix = {"pull_request_url": PR, "pull_request_number": 27,
           "validation_report": validators.report_markdown(RECORD), "checks_passed": False}
    return {"run_id": run_id, "workflow_name": "Onboard a config file",
            "input": {"title": "Lumen Pay tenant onboarding"}, "steps": {"fix": fix}}


def test_a_rejection_is_posted_on_the_runs_pull_request_with_its_findings(eng, project,  # noqa: F811
                                                                          monkeypatch):
    host = _Host()
    _bind(monkeypatch, host)
    with eng.begin() as c:
        run = _run(c, project)
        ctx = _context(run["id"])
        message = workflows.render_step_text(ONBOARD_REPORTS["rejected"],
                                             runner.template_view(ctx))
        out = runner._notify(c, None, project, {"id": "not_passing"}, ctx,  # noqa: SLF001
                             {"message": message})
    assert out["posted"] is True and out["status"] == "succeeded"
    assert out["told_via"] == "pull_request_comment" and out["receipt"]
    assert out["note"].startswith("Told on change #27")
    [(number, body)] = host.comments
    assert number == 27
    assert "Not onboarded: Lumen Pay tenant onboarding" in body
    # The findings themselves, as a table: the rule, the level, the status.
    assert "no-inlined-secrets" in body and "**P0**" in body and "rate-limit-required" in body
    # Never the unopenable host: the fix is named and linked to BOSS's change page.
    assert "boss-local" not in body
    assert "change #27 (/changes/northgate-gateway/27)" in body


def test_a_comment_that_could_not_be_posted_is_never_said_as_told(eng, project,  # noqa: F811
                                                                  monkeypatch):
    _bind(monkeypatch, _Host(fail=True))
    with eng.begin() as c:
        run = _run(c, project)
        out = runner._notify(c, None, project, {"id": "not_passing"}, _context(run["id"]),  # noqa: SLF001
                             {"message": "Not onboarded: x"})
    assert out["status"] == "failed" and out["posted"] is False
    assert "Could not comment on change #27" in out["error"]
    assert "Told" not in str(out.get("note") or "")


def test_a_local_change_url_is_said_as_its_name_and_page():
    said = repo_links.said_links(f"The proposed fix is {PR}: review it.")
    assert said == "The proposed fix is change #27 (/changes/northgate-gateway/27): review it."
    gh = "https://github.com/acme/gw/pull/3"
    assert repo_links.said_links(gh) == gh
    # A step's text goes through it, whatever field carried the URL.
    view = {"input": {}, "steps": {"fix": {"output": {"pull_request_url": PR}}}}
    assert "boss-local" not in workflows.render_step_text("{steps.fix.output.pull_request_url}",
                                                          view)
