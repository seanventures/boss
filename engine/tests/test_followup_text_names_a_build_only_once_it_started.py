"""Text never claims an action that did not happen (laptop chain wfr_a2053065, 2026-12-01).

PR #27 said "BOSS has queued a follow-up build that fixes them on this branch." while the
follow-up was refused (its workflow run had already ended): the PR body is written before the
spawn. The follow-ups sentence now names a follow-up build only by the run id it started as;
finalize rewrites the description once the spawn returns that id."""
from __future__ import annotations

import inspect

from boss_engine.services import governed_code_task_service as g
from boss_engine.services import quality_bar as qb

_EVIDENCE = {"deferred_findings": [{"severity": "major", "path": "a.yaml", "line": 3,
                                    "text": "no rate limit"}],
             qb.KEY: {"bar": "standard", "followups": {}, "flaky": []}}


def test_a_queued_follow_up_with_no_run_is_listed_for_later():
    for queued in ("queued", True):
        body = qb.pr_section({**_EVIDENCE, qb.QUEUED_KEY: queued})
        assert qb.FOLLOWUPS_NOT_STARTED in body
        assert "queued" not in body.lower() and "follow-up build" not in body


def test_a_started_follow_up_is_named_by_its_run_id():
    body = qb.pr_section({**_EVIDENCE, qb.QUEUED_KEY: "queued", "followup_run_id": "crun_abc"})
    assert "BOSS started follow-up build `crun_abc`" in body


def test_the_description_is_rewritten_with_the_id_after_the_spawn():
    body = "intro\n\n" + qb.pr_section({**_EVIDENCE, qb.QUEUED_KEY: "queued"}) + "\nmore"
    out = qb.followup_started_body(body, "crun_xyz")
    assert "crun_xyz" in out and qb.FOLLOWUPS_NOT_STARTED not in out
    assert out.startswith("intro") and out.endswith("more")
    assert qb.followup_started_body("no section here", "crun_xyz") == "no section here"


class _Host:
    def __init__(self, body):
        self.body, self.updates = body, []

    def pull_request_meta(self, n):
        return {"body": self.body}

    def update_pull_request_body(self, n, body):
        self.updates.append((n, body))


def test_finalize_names_the_follow_up_on_the_pr_only_when_one_started():
    host = _Host("x\n" + qb.pr_section({**_EVIDENCE, qb.QUEUED_KEY: "queued"}))
    g._name_followup_on_pr(host, 27, "crun_f1")
    assert host.updates and "crun_f1" in host.updates[0][1]
    src = inspect.getsource(g)
    assert "if followup_run_id and proposal.get(\"pull_request_number\"):" in src


def test_no_follow_up_sentence_claims_a_build_without_an_id():
    for how in ("queued", "pass_two", "owner", None, False, True):
        sentence = qb.followup_sentence({qb.QUEUED_KEY: how})
        assert "queued a follow-up build" not in sentence
        assert "started follow-up build" not in sentence
