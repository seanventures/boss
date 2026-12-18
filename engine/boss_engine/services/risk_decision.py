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
    (recorded on its `code_task.risk_tier_decided`), and the tier is re-derived from them under THIS attempt's profile.
  * A model is not asked when its answer cannot change the tier (`risk_tier_outcomes`: an
    explicit tier with nothing a sensitive verdict could raise; a web build whose caller set
    its tier).
  * Anything that fails degrades to the keyword tier, exactly as before — and so does a decider
    that has not answered within WAIT_SECONDS of the build needing the tier.

`code_task.risk_tier_decided.by` says which: model, keyword_fallback, lineage, no_choice or
wait_timeout.
"""
from __future__ import annotations

import contextlib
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
    """The model's answers to the same question (the same words, `key`): this run's, else its
    lineage's newest, else the project's first; or None."""
    try:
        with engine.begin() as c:
            # The attempt's own event, not its `state`: the quality gate rewrites the whole state.
            row = c.execute(sql(
                "SELECT e.data FROM events e JOIN code_task_runs r ON r.id = e.entity_id "
                "WHERE e.project_id = :p AND e.event_type = 'code_task.risk_tier_decided' "
                "AND e.data->>'key' = :k AND jsonb_typeof(e.data->'answers') = 'object' "
                "AND e.data->'answers' ? 'tier' "
                # THE SAME QUESTION GETS THE SAME ANSWER (video 2, 2026-12-03): this attempt's
                # own record, else its lineage's, else the FIRST answer any build of this project
                # got to the same words — one input, one tier, however often it is asked.
                "ORDER BY (r.id = :r) DESC, "
                "(r.id = :root OR r.finalize_ctx->>'root_run_id' = :root) DESC, "
                "(CASE WHEN r.id = :r OR r.id = :root OR r.finalize_ctx->>'root_run_id' = :root "
                "THEN e.created_at END) DESC NULLS LAST, e.created_at ASC LIMIT 1"),
                {"p": project_id, "r": run_id, "root": root_run, "k": key}).scalar()
    except Exception:  # noqa: BLE001 — unknown lineage: the model is asked
        log.debug("no lineage risk answers for %s", run_id, exc_info=True)
        return None
    if isinstance(row, str):
        row = json.loads(row)
    answers = (row or {}).get("answers") if isinstance(row, dict) else None
    return dict(answers) if isinstance(answers, dict) and answers.get("tier") else None


#: The longest a build waits for the decision once its sandbox is ready. Past it the keyword
#: tier stands (as on any failure) and a late answer is not used: the build does not hold its
#: sandbox and services hostage to a decider that hangs.
WAIT_SECONDS = 90.0


def _record(engine: Any, project_id: str, run_id: str, record: dict) -> None:
    """The decision on the attempt. Its own failure never changes the tier decided."""
    from .core import emit_event

    try:
        with engine.begin() as c:
            emit_event(c, project_id, "code_task.risk_tier_decided", "boss", "code_task_run",
                       run_id, record)
    except Exception:  # noqa: BLE001 — a lost record costs the lineage its reuse, nothing more
        log.warning("risk tier decided for %s but not recorded", run_id, exc_info=True)


def _keyword_tier(spec: dict, profile: dict, fctx: dict) -> int:
    from .pipeline_profiles import infer_risk_tier

    return _web_app_tier(infer_risk_tier(spec, profile), spec, fctx)


def decide(engine: Any, settings: Any, *, project_id: str, run_id: str, spec: dict,
           profile: dict, fctx: dict,
           decider_factory: Optional[Callable[[Any], Any]] = None,
           wanted: Callable[[], bool] = lambda: True) -> int:
    """The build's risk tier, recorded as `code_task.risk_tier_decided`. `spec` carries the
    run's title. Never raises: the keyword tier is the floor. `wanted()` False (the build
    stopped waiting) records nothing: the build already went on with the keyword tier."""
    from .pipeline_profiles import (model_risk_tier, risk_context_key, risk_tier_outcomes)

    try:
        from . import scripted_engine as _se

        _run_eng = str(spec.get("engine") or getattr(settings, "code_agent_engine", "") or "").lower()
        if _run_eng == _se.ENGINE and _se.enabled():
            return _keyword_tier(spec, profile, fctx)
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
            from .pipeline_profiles import rule_tier_reason

            rt = {"tier": next(iter(outcomes)), "sensitive": False, "ok": False, "answers": {},
                  "rule_tier": next(iter(outcomes)), "reason": rule_tier_reason(spec, profile)}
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
    except Exception:  # noqa: BLE001 — the keyword tier is the floor this never falls below
        log.warning("risk tier: the keyword answer stands for %s", run_id, exc_info=True)
        return _keyword_tier(spec, profile, fctx)
    if wanted():
        record = {"tier": tier, "sensitive": bool(rt.get("sensitive")), "by": by, "key": key,
                  # THE TIER AND ITS REASON ON THE BUILD (video 2): what the plan card shows.
                  "rule_tier": rt.get("rule_tier"),
                  "reason": str(rt.get("reason") or "")[:400]}
        if rt.get("ignored_raise"):
            # A raise the model gave no evidence for: recorded, never used.
            record["ignored_raise"] = rt["ignored_raise"]
        if rt.get("answers"):
            # What the model said, for the next attempt of the same question (`_lineage_answers`).
            record["answers"] = rt["answers"]
        _record(engine, project_id, run_id, record)
    return tier


def recorded(connection: Any, run_id: str) -> Optional[dict]:
    """The build's own risk decision (`code_task.risk_tier_decided`, newest), or None."""
    try:
        with connection.begin_nested():   # a failed read never poisons the caller's transaction
            row = connection.execute(sql(
                "SELECT data FROM events WHERE entity_id = :r "
                "AND event_type = 'code_task.risk_tier_decided' ORDER BY created_at DESC LIMIT 1"),
                {"r": run_id}).scalar()
    except Exception:  # noqa: BLE001 — no record: the card says the tier without a reason
        return None
    if isinstance(row, str):
        row = json.loads(row)
    return dict(row) if isinstance(row, dict) else None


def recorded_many(connection: Any, run_ids: list[str]) -> dict[str, Optional[dict]]:
    """`recorded` for several builds in one read, {run_id: record or None} (a page of plan
    gates: the Approvals inbox read one event per card)."""
    ids = list(dict.fromkeys(str(r) for r in run_ids if r))
    out: dict[str, Optional[dict]] = {r: None for r in ids}
    if not ids:
        return out
    try:
        with connection.begin_nested():   # a failed read never poisons the caller's transaction
            rows = connection.execute(sql(
                "SELECT DISTINCT ON (entity_id) entity_id, data FROM events "
                "WHERE entity_id = ANY(:r) AND event_type = 'code_task.risk_tier_decided' "
                "ORDER BY entity_id, created_at DESC"), {"r": ids}).all()
    except Exception:  # noqa: BLE001 — no record: the cards say the tier without a reason
        return out
    for entity_id, data in rows:
        if isinstance(data, str):
            data = json.loads(data)
        out[str(entity_id)] = dict(data) if isinstance(data, dict) else None
    return out


class RiskTierDecision:
    """`decide` on its own thread. `tier()` waits for it, at most `wait_seconds`; `peek()`
    never waits (None until decided). `fallback` (the keyword tier) answers if the thread dies
    or the wait runs out; a late answer is then never used."""

    def __init__(self, fn: Callable[[Callable[[], bool]], int], fallback: Callable[[], int],
                 *, wait_seconds: Optional[float] = None,
                 on_timeout: Optional[Callable[[int], None]] = None):
        self._value: Optional[int] = None
        self._fallback = fallback
        self._wait = WAIT_SECONDS if wait_seconds is None else float(wait_seconds)
        self._on_timeout = on_timeout
        self._done = threading.Event()
        self._abandoned = threading.Event()
        ctx = contextvars.copy_context()

        def _body() -> None:
            try:
                value = int(ctx.run(fn, lambda: not self._abandoned.is_set()))
                if not self._abandoned.is_set():
                    self._value = value
            except BaseException:  # noqa: BLE001 — `fn` never raises; this is belt and braces
                log.warning("risk tier decision crashed", exc_info=True)
            finally:
                self._done.set()

        self._thread = threading.Thread(target=_body, name="boss-risk-tier", daemon=True)
        self._thread.start()

    def done(self) -> bool:
        return self._done.is_set() or self._abandoned.is_set()

    def peek(self) -> Optional[int]:
        return self._value if self.done() else None

    def tier(self) -> int:
        if self._value is not None:
            return self._value
        if not self._done.wait(self._wait):
            self._abandoned.set()
            self._value = int(self._fallback())
            log.warning("risk tier: no answer within %.0fs; the keyword tier %s stands",
                        self._wait, self._value)
            if self._on_timeout is not None:
                with contextlib.suppress(Exception):
                    self._on_timeout(self._value)
            return self._value
        if self._value is None:
            self._value = int(self._fallback())
        return self._value


def start(engine: Any, settings: Any, *, project_id: str, run_id: str, spec: dict,
          profile: dict, fctx: dict, wait_seconds: Optional[float] = None) -> RiskTierDecision:
    """The decider's own process (a CLI) is spawned on the thread under the build's copied
    context, so it is owned by the build (owned_process): Stop and the build's end end it."""
    return RiskTierDecision(
        lambda wanted: decide(engine, settings, project_id=project_id, run_id=run_id,
                              spec=spec, profile=profile, fctx=fctx, wanted=wanted),
        lambda: _keyword_tier(spec, profile, fctx), wait_seconds=wait_seconds,
        on_timeout=lambda tier: _record(engine, project_id, run_id,
                                        {"tier": tier, "sensitive": False, "by": "wait_timeout",
                                         "key": None}))


__all__ = ["RiskTierDecision", "decide", "recorded", "start"]
