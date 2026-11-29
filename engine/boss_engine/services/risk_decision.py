"""THE BUILD'S RISK TIER IS DECIDED BESIDE ITS WORKSPACE, NOT IN FRONT OF IT (BOSSAPP-1513).

WHY. The typed risk decision (pipeline_profiles.model_risk_tier, BOSSAPP-960) is a model call:
on the laptop's recorded runs (30 days, 149 builds) a build's job was leased 6.5 s p50 / 12.2 s
p90 before `code_task.risk_tier_decided`, and the first agent prompt came 0.5 s after it — the
decision was most of "claimed -> first prompt" (7.8 s p50). Every attempt asked again: a retry, a
repair round and a re-entry after a lease reclaim each paid the same call for the same words.
Nothing between the decision and the checkout needs the tier, so the checkout waited for nothing.

THE RULE.

  * The decision starts where it always did and runs on its own thread (the build's context
    copied: its telemetry, its owner — Stop ends the decider's process with the build) while
    the workspace is cloned and its services start; the build takes the answer when the
    sandbox is ready (`tier()`), before anything that depends on it.
  * The same question is asked once per lineage: a repair, retry or re-entry of the same task
    (the same words, `risk_context_key`) reuses the answers an earlier attempt's model gave
    (`state.risk_decision`), and the tier is re-derived from them under THIS attempt's profile.
  * A model is not asked when its answer cannot change the tier (`risk_tier_outcomes`: an
    explicit tier with nothing a sensitive verdict could raise; a web build whose caller set
    its tier).
  * Anything that fails degrades to the keyword tier, exactly as before.

`code_task.risk_tier_decided.by` says which: model, keyword_fallback, lineage or no_choice.
"""
from __future__ import annotations

import contextvars
import json
import logging
import threading
from typing import Any, Callable, Optional

from ..ports import sql

log = logging.getLogger(__name__)


def _web_app_tier(tier: int, spec: dict, fctx: dict) -> int:
    """WEB-APP TIER: a scaffolded marketing/web build carries innocent words ("design tokens",
    "deployability", "no auth/secret handling") that the substring-based sensitive-marker check
    false-positives on, forcing tier 2 (strict review + mutation gates) and blocking the PR. For
    web_app builds, honor the caller's intended tier instead (review=False -> 0, review=True ->
    2); if none was passed (decomposed slices), cap rigor at tier 1. `npm run build` is the gate."""
    if fctx.get("web_app_build"):
        intended = spec.get("risk_tier")
        return (intended if isinstance(intended, int) and 0 <= intended <= 3
                else min(tier, 1))
    return tier


def _lineage_answers(engine: Any, *, project_id: str, run_id: str, root_run: str,
                     key: str) -> Optional[dict]:
    """The model's answers an attempt of this lineage (this run included) gave to the same
    question, or None."""
    try:
        with engine.begin() as c:
            row = c.execute(sql(
                "SELECT state->'risk_decision' AS d FROM code_task_runs WHERE project_id = :p "
                "AND (id = :r OR id = :root OR finalize_ctx->>'root_run_id' = :root) "
                "AND state->'risk_decision'->>'key' = :k "
                "AND jsonb_typeof(state->'risk_decision'->'answers') = 'object' "
                "AND state->'risk_decision'->'answers' ? 'tier' "
                "ORDER BY (id = :r) DESC, created_at DESC LIMIT 1"),
                {"p": project_id, "r": run_id, "root": root_run, "k": key}).scalar()
    except Exception:  # noqa: BLE001 — unknown lineage: the model is asked
        log.debug("no lineage risk answers for %s", run_id, exc_info=True)
        return None
    if isinstance(row, str):
        row = json.loads(row)
    answers = (row or {}).get("answers") if isinstance(row, dict) else None
    return dict(answers) if isinstance(answers, dict) and answers.get("tier") else None


def decide(engine: Any, settings: Any, *, project_id: str, run_id: str, spec: dict,
           profile: dict, fctx: dict,
           decider_factory: Optional[Callable[[Any], Any]] = None) -> int:
    """The build's risk tier, recorded on the attempt and as `code_task.risk_tier_decided`.
    `spec` carries the run's title. Never raises: the keyword tier is the floor."""
    from .core import emit_event
    from .pipeline_profiles import (infer_risk_tier, model_risk_tier, risk_context_key,
                                    risk_tier_outcomes)

    try:
        key = risk_context_key(spec)
        outcomes = {_web_app_tier(t, spec, fctx) for t in risk_tier_outcomes(spec, profile)}
        by = "model"
        answers = None
        if len(outcomes) == 1:
            by = "no_choice"
            answers = {}
        else:
            prior = _lineage_answers(engine, project_id=project_id, run_id=run_id,
                                     root_run=str(fctx.get("root_run_id") or run_id), key=key)
            if prior is not None:
                by, answers = "lineage", prior
        if by == "no_choice":
            rt = {"tier": next(iter(outcomes)), "sensitive": False, "ok": False, "answers": {}}
        else:
            if answers is None:
                if decider_factory is None:
                    from .typed_decisions import make_decider as decider_factory
                rt = model_risk_tier(spec, profile, decider_factory(settings))
            else:
                rt = model_risk_tier(spec, profile, None, answers=answers)
            if by == "model" and not rt.get("ok"):
                by = "keyword_fallback"
        tier = _web_app_tier(int(rt["tier"]), spec, fctx)
        record = {"key": key, "tier": tier, "by": by, "sensitive": bool(rt.get("sensitive"))}
        if rt.get("answers"):
            record["answers"] = rt["answers"]
        with engine.begin() as c:
            c.execute(sql(
                "UPDATE code_task_runs SET state = COALESCE(state, '{}'::jsonb) "
                "|| jsonb_build_object('risk_decision', CAST(:d AS JSONB)) WHERE id = :r"),
                {"d": json.dumps(record), "r": run_id})
            emit_event(c, project_id, "code_task.risk_tier_decided", "boss", "code_task_run",
                       run_id, {"tier": tier, "sensitive": record["sensitive"], "by": by})
        return tier
    except Exception:  # noqa: BLE001 — the keyword tier is the floor this never falls below
        log.warning("risk tier: the keyword answer stands for %s", run_id, exc_info=True)
        return _web_app_tier(infer_risk_tier(spec, profile), spec, fctx)


class RiskTierDecision:
    """`decide` on its own thread. `tier()` waits for it; `peek()` never waits (None until
    decided). `fallback` (the keyword tier) answers if the thread itself dies."""

    def __init__(self, fn: Callable[[], int], fallback: Callable[[], int]):
        self._value: Optional[int] = None
        self._fallback = fallback
        self._done = threading.Event()
        ctx = contextvars.copy_context()

        def _body() -> None:
            try:
                self._value = int(ctx.run(fn))
            except BaseException:  # noqa: BLE001 — `fn` never raises; this is belt and braces
                log.warning("risk tier decision crashed", exc_info=True)
            finally:
                self._done.set()

        self._thread = threading.Thread(target=_body, name="boss-risk-tier", daemon=True)
        self._thread.start()

    def done(self) -> bool:
        return self._done.is_set()

    def peek(self) -> Optional[int]:
        return self._value if self._done.is_set() else None

    def tier(self) -> int:
        self._done.wait()
        if self._value is None:
            self._value = int(self._fallback())
        return self._value


def start(engine: Any, settings: Any, *, project_id: str, run_id: str, spec: dict,
          profile: dict, fctx: dict) -> RiskTierDecision:
    from .pipeline_profiles import infer_risk_tier

    return RiskTierDecision(
        lambda: decide(engine, settings, project_id=project_id, run_id=run_id, spec=spec,
                       profile=profile, fctx=fctx),
        lambda: _web_app_tier(infer_risk_tier(spec, profile), spec, fctx))


__all__ = ["RiskTierDecision", "decide", "start"]
