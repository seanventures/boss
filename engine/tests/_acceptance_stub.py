"""A met Acceptance check, for harnesses that drive a whole workflow without a worker.

The `acceptance` step (AA-L) waits on an `acceptance_checks` row the worker's `acceptance.check`
job writes. A harness that runs every step in-process has no worker, so it lands that row
itself, verdict `met`, and the step settles through the runner's own await path
(resume_awaited → _settle_acceptance_step), exactly as with a real check. The Acceptance
Agent's own behaviour is tested in test_bossapp_1222_acceptance_step_and_policy.py.
"""
from __future__ import annotations

from typing import Any


def accept_every_check(monkeypatch: Any, runner: Any, connection: Any, project_id: str) -> None:
    from boss_engine.services.acceptance import checks

    def _met(_c, _ctx, *, project_id: str = project_id, actor: str = "", step=None,
             context=None, inputs=None) -> dict[str, Any]:
        lineage = str((context or {}).get("run_id") or "lineage")
        row = checks.record_check(
            connection, project_id=project_id, lineage_root_run_id=lineage, layer="step",
            mode="static", workflow_run_id=(context or {}).get("run_id"),
            step_id=(step or {}).get("id"),
            record={"verdict": "met", "counts": {"met": 1},
                    "items": [{"n": 1, "id": "AC-1", "text": "it works", "status": "met",
                               "evidence": "stubbed check"}]})
        return {"capability": "acceptance", "tool": None, "status": "started",
                "acceptance_check_id": row["id"], "mode": "static",
                "policy": {"profile": "lean"}, "auto_rounds_done": 0}

    monkeypatch.setattr(runner, "_start_acceptance", _met)
