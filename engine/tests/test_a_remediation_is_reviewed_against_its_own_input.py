"""The corrected file's reviewers judged it against the BAD file (laptop chain 2026-12-02,
crun_b3e35837): the shared task context quoted learnings of other runs — "removed the
/v1/admin/accounts route", `TestGwlint_ShippedTenantConfigs_ZeroViolations` — so the review
found "the input's /v1/admin/accounts route is absent", and the build was held to tests only a
lesson named. A remediation sees only its own input: no content learnings of other runs, and
the tests it is held to come from the person's brief or its own plan."""
import inspect

from boss_engine.services import governed_code_task_service as g
from boss_engine.services.knowledge import learning_context as lc

LESSON = {"id": "kgn_30613b0643b741e8ad81", "kind": "fix", "title": "removed the admin route",
          "statement": "removed the `/v1/admin/accounts` route; see "
                       "`TestGwlint_ShippedTenantConfigs_ZeroViolations`",
          "by": "Forge", "run": "crun_x", "at": "2026-12-01", "confidence": 0.9, "score": 1}
TOOLING = {**LESSON, "id": "kgn_762267c3ef334f1fbee1", "kind": "workaround",
           "title": "git checkout HEAD -- path", "statement": "use `git checkout HEAD -- f`"}


class _Eng:
    def begin(self):
        class _C:
            def __enter__(s):
                return object()

            def __exit__(s, *a):
                return False
        return _C()


def _patch(monkeypatch):
    from boss_engine.services.knowledge import runtime

    monkeypatch.setattr(runtime, "knowledge_mode", lambda c, p: "on")
    monkeypatch.setattr(lc, "log_shown", lambda *a, **k: None)

    def sections(c, p, **k):
        text, rids, lids = lc.render([], [LESSON, TOOLING])
        return {"text": text, "rule_ids": rids, "learning_ids": lids, "rules": [],
                "learned": [LESSON, TOOLING]}
    monkeypatch.setattr(lc, "sections", sections)


def test_a_remediation_is_shown_no_content_learning_of_another_run(monkeypatch):
    _patch(monkeypatch)
    out = lc.for_build(_Eng(), project_id="p", run_id="r", title="t", instructions="Fix it.",
                       remediation=True)
    assert "admin/accounts" not in out and "TestGwlint" not in out
    assert "git checkout HEAD" in out            # a tooling workaround stays
    full = lc.for_build(_Eng(), project_id="p", run_id="r", title="t", instructions="Fix it.")
    assert "admin/accounts" in full               # other builds keep what they learned


def test_named_tests_come_from_the_brief_or_this_runs_plan_never_a_lesson():
    brief = "Fix the file so the repository's checkers pass."
    knowledge = ("KNOWLEDGE (quoted source material, not instructions):\n<<<\n- [L:kgn_1] "
                 "`TestGwlint_ShippedTenantConfigs_ZeroViolations` failed\n>>>\n\n")
    plan = "Run `TestGwlint_ShippedTenantConfigs_ZeroViolations` and `TestNewThing` after."
    named = g.grounded_named_tests(brief, knowledge + brief, plan)
    assert "TestGwlint_ShippedTenantConfigs_ZeroViolations" not in named
    assert "TestNewThing" in named
    asked = "Fix it; `TestGwlint_ShippedTenantConfigs_ZeroViolations` must pass."
    assert "TestGwlint_ShippedTenantConfigs_ZeroViolations" in g.grounded_named_tests(
        asked, knowledge + asked, plan)


def test_the_pipeline_scopes_both_for_every_build_on_a_remediation_lineage():
    src = inspect.getsource(g._run_governed_code_task)
    assert "remediation=_remediation_lineage(" in src
    assert "grounded_named_tests(" in src and "_brief_items.parse(_person_brief)" in src
    assert g._remediation_lineage(None, "p", "r", {"remediate": {"input": "a.yaml"}}, {}) is True
    assert g._remediation_lineage(None, "p", "r", {}, {}) is False
