"""/v1/estimates (G10): pre-work cost estimates, and how past estimates held up.

    POST /v1/estimates                       {project_id, title?, instructions?, workflow_key?}
                                             -> low / expected / high cost per pipeline stage
                                             (plan, build, review, acceptance, deploy), from the
                                             project's cost-ledger history (the install's when the
                                             project's is thin), else the static in-repo pricing
                                             table — never a live fetch. Carries `budget`:
                                             a warning when the expected cost crosses a budget's
                                             warn threshold, a refusal when a hard stop would be
                                             passed (the same judgement that refuses the create).
    GET  /v1/estimates/variance?project_id=  estimate vs actual for settled runs that stored one
                                             (&run_id= for one run), so estimates can be judged.

Both are reads (the POST computes and writes nothing). The engine's `cost_estimates` module is
the one source; `POST /v1/code-tasks` stores the same estimate on the run it creates.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import APIRouter, Body, Request
from fastapi.responses import JSONResponse

from boss_engine.identity import P, Scope, permit
from .request_bodies import WorkEstimateBody


def build_cost_estimates_router(engine_getter: Optional[Callable[[], Any]] = None,
                                settings_getter: Optional[Callable[[], Any]] = None) -> APIRouter:
    from boss_engine.services import cost_estimates

    router = APIRouter(tags=["budget"])

    def _engine() -> Any:
        if engine_getter is not None:
            return engine_getter()
        from boss_engine.db import get_engine

        return get_engine()

    def _settings() -> Any:
        if settings_getter is not None:
            return settings_getter()
        try:
            from boss_engine.config import get_settings

            return get_settings()
        except Exception:  # noqa: BLE001 — the fallback prices at the table's default rate
            return None

    @router.post("/v1/estimates")
    @permit(P.BUDGET_READ, scope=Scope.project(body="project_id"), readonly_post=True)
    def estimate_work(request: Request, payload: WorkEstimateBody = Body(...)) -> Any:
        body = payload.payload() or {}
        project_id = str(body.get("project_id") or "")
        if not project_id:
            return JSONResponse({"error": "project_id_required"}, status_code=422)
        with _engine().begin() as c:
            found = cost_estimates.estimate_work(
                c, _settings(), project_id,
                title=str(body.get("title") or ""),
                instructions=str(body.get("instructions") or ""),
                workflow_key=str(body.get("workflow_key") or "") or None)
            found["budget"] = cost_estimates.budget_judgement(
                c, _settings(), project_id, found["expected_usd_micros"])
        return found

    @router.get("/v1/estimates/variance")
    @permit(P.BUDGET_READ, scope=Scope.project(query="project_id"))
    def estimate_variance(request: Request, project_id: str,
                          run_id: Optional[str] = None, limit: int = 50) -> Any:
        with _engine().begin() as c:
            return cost_estimates.variance(c, project_id, run_id=run_id or None,
                                           limit=max(1, min(int(limit), 200)))

    return router
