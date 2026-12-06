"""A waiting merge step reads BOSS's own merge record on every wake; only GitHub is rationed.

No database: `_follow_merge` with its collaborators stubbed. The real-database race (BOSS's merge
committing while the step's first look is open) is in test_the_run_notices_its_own_merge.py.
"""
from __future__ import annotations

from boss_engine.services import pr_merge
from boss_engine.services import workflow_capability_runner as runner
from boss_engine.services import workflows


def test_follow_merge_reads_the_record_before_the_github_throttle(monkeypatch):
    """No database: a waiting merge step looked at a second ago is requeued at once when BOSS's
    record says merged; when it does not, GitHub is still not asked inside the throttle."""
    from boss_engine.services.core import now_utc

    moved: list[dict] = []
    asked: list[str] = []
    monkeypatch.setattr(runner, "_merge_question", lambda *a, **k: None)
    monkeypatch.setattr(runner, "merge_decided", lambda *a, **k: None)
    monkeypatch.setattr(runner, "_unmerged_build", lambda *a, **k: asked.append("github"))
    monkeypatch.setattr(workflows, "requeue_waiting_step", lambda c, **kw: moved.append(kw))
    step = {"id": "wsr_1", "step_id": "merge", "decision_id": None}
    handle = {"kind": runner.MERGE_AWAIT_KIND, "id": "crun_1",
              "looked_at": now_utc().isoformat()}

    monkeypatch.setattr(pr_merge, "merged_on_record", lambda *a, **k: "")
    assert runner._follow_merge(None, project_id="p", run_id="wfr_1", step=step, output={},
                                handle=handle) is None
    assert not moved and not asked, "inside the throttle: no requeue, GitHub not asked"

    monkeypatch.setattr(pr_merge, "merged_on_record", lambda *a, **k: "ecfff6e")
    out = runner._follow_merge(None, project_id="p", run_id="wfr_1", step=step, output={},
                               handle=handle)
    assert out == {"run_id": "wfr_1", "step_id": "merge", "outcome": "merged_on_record",
                   "build": "crun_1"}
    assert len(moved) == 1 and moved[0]["step_run_id"] == "wsr_1"
    assert moved[0]["event"] == "workflow.merge_landed" and moved[0]["data"]["by"] == "record"
    assert not asked, "the record answered: GitHub is not asked"
